"""Prompt attribution and streaming checks for the OpenCode harness."""

import asyncio
import os
from pathlib import Path
import unittest

from fleet.harness_contract import HarnessPrompt
from fleet import isolation
from fleet.opencode_client import OpenCodeClient
from fleet.opencode_docker import start_opencode_worker
from fleet.opencode_event_size import MAX_EVENT_BYTES, event_size_bytes
from fleet.opencode_config import REJECT_MESSAGE, local_model_config
from fleet.opencode_harness import OpenCodeEventTranslator, OpenCodeHarness


class TranslatorTests(unittest.TestCase):
    def test_oversized_tool_output_is_bounded_without_changing_path(self):
        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        translator.feed({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_assistant", "role": "assistant", "parentID": "msg_user"}}})
        part = {"id": "prt_tool", "type": "tool", "sessionID": "ses_1", "messageID": "msg_assistant",
                "tool": "read", "callID": "call_1", "state": {"status": "completed",
                "input": {"path": "/workspace/file", "query": "Q" * 900_000}, "output": "O" * 900_000}}
        activities, _ = translator.feed({"type": "message.part.updated", "properties": {
            "sessionID": "ses_1", "part": part}})
        self.assertEqual(len(activities), 1)
        activity = activities[0][1]
        self.assertLessEqual(event_size_bytes(activity), MAX_EVENT_BYTES)
        self.assertEqual(activity["args"]["path"], "/workspace/file")
        self.assertIn("output", activity["truncated"]["fields"])

    def test_a_failed_tool_call_keeps_its_bounded_error_text(self):
        # OpenCode's failed MCP call, as stored: no output, the result's text in state.error.
        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        translator.feed({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_assistant", "role": "assistant", "parentID": "msg_user"}}})
        for n, (error, kept) in enumerate((("### Error\nError: Ref f1e31 not found", None), ("E" * 9000, 4000))):
            part = {"id": f"prt_{n}", "type": "tool", "sessionID": "ses_1", "messageID": "msg_assistant",
                    "tool": "team_send_to_agent", "callID": f"call_{n}",
                    "state": {"status": "error", "input": {"to": "p2", "text": "ok"}, "error": error,
                              "time": {"start": 1, "end": 2}}}
            activities, _ = translator.feed({"type": "message.part.updated", "properties": {
                "sessionID": "ses_1", "part": part}})
            activity = activities[0][1]
            self.assertEqual((activity["status"], activity["output"]), ("error", ""))
            self.assertEqual(activity["error"], error if kept is None else error[:kept])

    def test_filters_other_turns_and_deduplicates_replayed_parts(self):
        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        part = {"id": "prt_1", "type": "text", "text": "ready", "sessionID": "ses_1", "messageID": "msg_assistant"}
        update = {"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": part}}
        self.assertEqual(translator.feed(update), ([], False))
        other = {"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_assistant", "role": "assistant", "parentID": "older_prompt"}}}
        self.assertEqual(translator.feed(other), ([], False))
        current = {"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_assistant", "role": "assistant", "parentID": "msg_user"}}}
        activities, done = translator.feed(current)
        self.assertFalse(done)
        self.assertEqual([activity["type"] for _, activity in activities], ["token"])
        self.assertEqual(translator.feed(update), ([], False))
        self.assertEqual(translator.feed({"type": "message.part.updated", "properties": {"part": []}}), ([], False))
        self.assertEqual(translator.feed({"type": "message.part.updated", "properties": {
            "sessionID": "ses_1", "part": {"messageID": [], "id": "bad", "type": "text", "text": "bad"}}}), ([], False))
        self.assertEqual(translator.feed({"type": "session.updated", "properties": {
            "sessionID": "ses_1", "part": ["bad"]}}), ([], False))
        self.assertEqual(translator.feed({"type": "session.idle", "properties": {"sessionID": "other"}}), ([], False))
        self.assertEqual(translator.feed({"type": "session.idle", "properties": {"sessionID": "ses_1"}}), ([], True))

    def test_errors_report_the_named_error_message_not_its_dict(self):
        named = {"name": "APIError", "data": {"message": "rate limited", "statusCode": 429}}
        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        activities, done = translator.feed({"type": "session.error", "properties": {
            "sessionID": "ses_1", "error": named}})
        self.assertTrue(done)
        self.assertEqual(translator.error, "rate limited")
        self.assertEqual(activities[0][1]["error"], "rate limited")

        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        activities, _ = translator.feed({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_assistant", "role": "assistant", "parentID": "msg_user", "error": named}}})
        self.assertEqual(translator.error, "rate limited")
        self.assertEqual([a["error"] for _, a in activities if a["type"] == "error"], ["rate limited"])


class FakeClient:
    def __init__(self):
        self.open_gate = asyncio.Event()
        self.posted = asyncio.Event()
        self.queue = asyncio.Queue()
        self.calls = []
        self.user_id = None
        self.post_gate = None
        self.abort_gate = None
        self.abort_entered = asyncio.Event()
        self.abort_error = None
        self.abort_gates = []
        self.abort_started = []
        self.abort_errors = {}
        self.dispose_error = None
        self.order = []

    async def events(self, **_kwargs):
        self.order.append("subscribe")
        await self.open_gate.wait()
        yield {"type": "server.connected", "properties": {}}
        while True:
            event = await self.queue.get()
            if event is None:
                return
            yield event

    async def post_prompt(self, _session, body):
        self.calls.append("post")
        self.user_id = body["messageID"]
        self.posted.set()
        if self.post_gate is not None:
            await self.post_gate.wait()

    async def reject_permission(self, request_id, message):
        self.calls.append(("reject", request_id, message))

    async def dispose_instance(self):
        self.calls.append("dispose")
        self.order.append("dispose")
        if self.dispose_error is not None:
            raise self.dispose_error

    async def abort(self, _session):
        self.calls.append("abort")
        self.abort_entered.set()
        index = self.calls.count("abort") - 1
        if index < len(self.abort_gates):
            self.abort_started[index].set()
            await self.abort_gates[index].wait()
            if index in self.abort_errors:
                raise self.abort_errors[index]
        if self.abort_gate is not None:
            await self.abort_gate.wait()
        if self.abort_error is not None:
            raise self.abort_error


class HarnessTimingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = FakeClient()
        self.harness = OpenCodeHarness(self.client, provider="fleet", model="model")
        self.harness.session_id = "ses_1"

    async def test_stop_before_submission_prevents_post(self):
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.sleep(0)
        self.assertTrue(await self.harness.stop_execution(2))
        self.client.open_gate.set()
        outcome = await asyncio.wait_for(running, 2)
        self.assertTrue(outcome.cancelled)
        self.assertEqual(self.client.calls, [])

    async def test_total_prompt_budget_aborts_hung_turn(self):
        self.client.open_gate.set()
        self.harness.max_duration_seconds = 0.05
        outcome = await self.harness.run_prompt(HarnessPrompt("m1", "prompt", max_duration_seconds=10), self._emit)
        self.assertFalse(outcome.success)
        self.assertIn("timed out", outcome.error)
        self.assertEqual(self.client.calls, ["post", "abort"])

    async def test_cancellation_after_post_aborts_server_execution(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assertEqual(self.client.calls, ["post", "abort"])

    async def test_stop_racing_with_submission_aborts_posted_prompt(self):
        self.client.open_gate.set()
        self.client.post_gate = asyncio.Event()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        stopping = asyncio.create_task(self.harness.stop_execution(2))
        await asyncio.sleep(0)
        self.client.post_gate.set()
        self.assertTrue(await asyncio.wait_for(stopping, 2))
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant", "role": "assistant", "parentID": self.client.user_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).cancelled)
        self.assertEqual(self.client.calls, ["post", "abort"])

    async def test_stale_idle_does_not_finish_new_prompt(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done())
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant", "role": "assistant", "parentID": self.client.user_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_permission_request_is_rejected_so_the_turn_continues(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "permission.asked", "properties": {
            "id": "per_1", "sessionID": "ses_child", "permission": "doom_loop", "patterns": ["read"]}})
        await self.client.queue.put({"type": "permission.asked", "properties": {}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant", "role": "assistant", "parentID": self.client.user_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)
        self.assertEqual(self.client.calls, ["post", ("reject", "per_1", REJECT_MESSAGE)])

    async def test_abort_before_assistant_settles_cancelled_on_idle(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        self.assertTrue(await self.harness.stop_execution(2))
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).cancelled)
        self.assertEqual(self.client.calls, ["post", "abort"])

    async def test_idle_during_pending_abort_waits_for_acknowledgement(self):
        self.client.open_gate.set()
        self.client.abort_gate = asyncio.Event()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        stopping = asyncio.create_task(self.harness.stop_execution(2))
        await asyncio.wait_for(self.client.abort_entered.wait(), 2)
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done())
        self.client.abort_gate.set()
        self.assertTrue(await stopping)
        self.assertTrue((await asyncio.wait_for(running, 2)).cancelled)

    async def test_failed_abort_cannot_settle_cancelled_from_queued_idle(self):
        self.client.open_gate.set()
        self.client.abort_gate = asyncio.Event()
        self.client.abort_error = RuntimeError("abort failed")
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        stopping = asyncio.create_task(self.harness.stop_execution(2))
        await asyncio.wait_for(self.client.abort_entered.wait(), 2)
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done())
        self.client.abort_gate.set()
        with self.assertRaisesRegex(RuntimeError, "abort failed"):
            await stopping
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(running, 2)
        self.assertEqual(self.client.calls, ["post", "abort", "abort"])

    async def test_stream_eof_aborts_submitted_execution(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put(None)
        outcome = await asyncio.wait_for(running, 2)
        self.assertFalse(outcome.success)
        self.assertEqual(self.client.calls, ["post", "abort"])

    async def test_old_stop_cannot_acknowledge_new_turn_after_eof_cleanup(self):
        self.client.open_gate.set()
        self.client.abort_gates = [asyncio.Event() for _ in range(3)]
        self.client.abort_started = [asyncio.Event() for _ in range(3)]
        old = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("old", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put(None)
        await asyncio.wait_for(self.client.abort_started[0].wait(), 2)
        old_stop = asyncio.create_task(self.harness.stop_execution(2))
        await asyncio.sleep(0)
        self.client.abort_gates[0].set()
        await asyncio.sleep(0.02)
        if self.client.abort_started[1].is_set():
            self.assertFalse(old.done())
            self.client.abort_gates[1].set()
        await asyncio.wait_for(old_stop, 2)
        self.assertFalse((await asyncio.wait_for(old, 2)).success)

        new_abort_index = self.client.calls.count("abort")
        self.client.abort_errors[new_abort_index] = RuntimeError("new turn abort failed")
        self.client.posted.clear()
        self.client.queue = asyncio.Queue()
        new = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("new", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        self.assertFalse(self.harness._turn.abort_done.is_set())
        new_stop = asyncio.create_task(self.harness.stop_execution(2))
        await asyncio.wait_for(self.client.abort_started[new_abort_index].wait(), 2)
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(new.done())
        self.client.abort_gates[new_abort_index].set()
        if new_abort_index + 1 < len(self.client.abort_gates):
            self.client.abort_gates[new_abort_index + 1].set()  # cleanup retry
        with self.assertRaisesRegex(RuntimeError, "new turn abort failed"):
            await new_stop
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(new, 2)

    async def _stopped_turn(self):
        """Run one turn that is stopped after OpenCode received its prompt."""
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        self.assertTrue(await self.harness.stop_execution(2))
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).cancelled)
        self.client.posted.clear()

    async def _finish_next(self):
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m2", "steer"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-2", "role": "assistant", "parentID": self.client.user_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        return await asyncio.wait_for(running, 2)

    async def test_prompt_after_an_abort_disposes_the_instance_before_subscribing(self):
        # OpenCode 1.18 keeps an early abort and ends every later prompt with
        # MessageAbortedError until its instance is disposed.
        await self._stopped_turn()
        self.client.order.clear()
        self.assertTrue((await self._finish_next()).success)
        self.assertEqual(self.client.calls, ["post", "abort", "dispose", "post"])
        self.assertEqual(self.client.order, ["dispose", "subscribe"])

    async def test_only_the_first_prompt_after_an_abort_disposes(self):
        await self._stopped_turn()
        self.assertTrue((await self._finish_next()).success)
        self.client.posted.clear()
        self.assertTrue((await self._finish_next()).success)
        self.assertEqual(self.client.calls.count("dispose"), 1)

    async def test_stop_before_submission_needs_no_dispose(self):
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        await asyncio.sleep(0)
        self.assertTrue(await self.harness.stop_execution(2))
        self.client.open_gate.set()
        self.assertTrue((await asyncio.wait_for(running, 2)).cancelled)
        self.assertTrue((await self._finish_next()).success)
        self.assertEqual(self.client.calls, ["post"])

    async def test_failed_dispose_submits_nothing_and_is_retried(self):
        await self._stopped_turn()
        self.client.dispose_error = RuntimeError("dispose failed")
        with self.assertRaisesRegex(RuntimeError, "dispose failed"):
            await asyncio.wait_for(self.harness.run_prompt(HarnessPrompt("m2", "steer"), self._emit), 2)
        self.assertEqual(self.client.calls, ["post", "abort", "dispose"])
        self.client.dispose_error = None
        self.assertTrue((await self._finish_next()).success)
        self.assertEqual(self.client.calls, ["post", "abort", "dispose", "dispose", "post"])

    async def _emit(self, _event):
        return None


@unittest.skipUnless(os.environ.get("FLEET_TEST_OPENCODE_IMAGE") and os.environ.get("FLEET_TEST_OLLAMA_URL"),
                     "requires Docker image and FLEET_TEST_OLLAMA_URL")
class LiveHarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_prompt_stream_has_attributed_activity_and_terminal_outcome(self):
        model = os.environ.get("FLEET_TEST_OLLAMA_MODEL", "qwen2.5-coder:7b")
        config = local_model_config(model, os.environ["FLEET_TEST_OLLAMA_URL"],
                                    context_tokens=32768, output_tokens=4096)
        import json
        parsed = json.loads(config)
        parsed["provider"]["fleet"]["models"][model]["temperature"] = True
        parsed.setdefault("agent", {}).setdefault("build", {})["temperature"] = 0
        import tempfile
        with tempfile.TemporaryDirectory() as workspace:
            isolation.make_worker_writable(Path(workspace))
            worker = await start_opencode_worker(workspace, json.dumps(parsed),
                                                 image=os.environ["FLEET_TEST_OPENCODE_IMAGE"],
                                                 network="bridge",
                                                 health_timeout=45)
            client = worker.client()
            try:
                harness = OpenCodeHarness(client, provider="fleet", model=model)
                await harness.create_session()
                session_id = harness.session_id
                self.assertTrue(await harness.resume_session(session_id))
                events = []
                async def emit(event):
                    events.append(event)
                outcome = await harness.run_prompt(
                    HarnessPrompt("local-test-1", "Reply exactly READY.", max_duration_seconds=90), emit
                )
                self.assertTrue(outcome.success, outcome.error)
                self.assertTrue(any(event.get("type") == "token" for event in events))
                self.assertTrue(all(event.get("messageId") == "local-test-1" for event in events))
                self.assertEqual(len({event["id"] for event in events}), len(events))
                long_turn = asyncio.create_task(harness.run_prompt(
                    HarnessPrompt("local-test-2", "Write 200 numbered lines, one per line.", max_duration_seconds=90), emit
                ))
                await asyncio.sleep(0.5)
                self.assertFalse(long_turn.done(), "abort probe finished before stop request")
                self.assertTrue(await harness.stop_execution(10))
                aborted = await asyncio.wait_for(long_turn, 30)
                self.assertTrue(aborted.cancelled)
            finally:
                await client.aclose()
                await worker.stop()


if __name__ == "__main__":
    unittest.main()
