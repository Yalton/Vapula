"""Prompt attribution and streaming checks for the OpenCode harness."""

import asyncio
import os
from pathlib import Path
import re
import time
import unittest
from unittest.mock import AsyncMock

import httpx

from fleet.harness_contract import HarnessPrompt
from fleet import isolation
from fleet.opencode_client import OpenCodeClient
from fleet.opencode_docker import start_opencode_worker
from fleet.opencode_event_size import MAX_EVENT_BYTES, event_size_bytes
from fleet.opencode_config import REJECT_MESSAGE, local_model_config
from fleet.opencode_harness import OpenCodeEventTranslator, OpenCodeHarness, PUSH_COVERAGE_OPENCODE_VERSION
from fleet.opencode_identifier import OpenCodeIdentifier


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


class PinnedOpenCodeTests(unittest.TestCase):
    def test_push_coverage_rule_matches_the_worker_images_opencode(self):
        """covers_pushes encodes how this OpenCode release's run loop answers queued users. A new
        pin must re-check prompt.ts runLoop (and the real-worker push probes) before changing
        PUSH_COVERAGE_OPENCODE_VERSION."""
        dockerfile = (Path(__file__).resolve().parents[1] / "worker-image" / "Dockerfile").read_text()
        # The version is one ARG shared by the CLI and its seeded plugin package.
        self.assertEqual(re.findall(r"opencode-ai@([^\s\\]+)", dockerfile), ["${OPENCODE_VERSION}"])
        pins = re.findall(r"^ARG OPENCODE_VERSION=([0-9][0-9.]*)$", dockerfile, re.MULTILINE)
        self.assertEqual(len(pins), 1, f"expected one opencode-ai pin in worker-image/Dockerfile, found {pins}")
        self.assertEqual(pins[0], PUSH_COVERAGE_OPENCODE_VERSION,
                         "the worker image pins another OpenCode: re-verify OpenCodeEventTranslator.covers_pushes")


class FakeClient:
    def __init__(self):
        self.open_gate = asyncio.Event()
        self.posted = asyncio.Event()
        self.queue = asyncio.Queue()
        self.calls = []
        self.bodies = []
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
        self.bodies.append(body)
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

    async def test_no_wall_clock_cap_lets_a_long_turn_run(self):
        # vap-53ck: Vapula's runtime passes None, so only the stream's inactivity timeout applies.
        self.client.open_gate.set()
        harness = OpenCodeHarness(self.client, provider="fleet", model="model", max_duration_seconds=None)
        harness.session_id = "ses_1"
        running = asyncio.create_task(harness.run_prompt(HarnessPrompt("m1", "prompt"), self._emit))
        done, _ = await asyncio.wait({running}, timeout=0.2)
        self.assertEqual(done, set())  # still running, never timed out
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running

    async def test_a_prompt_cap_still_applies_without_a_harness_cap(self):
        self.client.open_gate.set()
        harness = OpenCodeHarness(self.client, provider="fleet", model="model", max_duration_seconds=None)
        harness.session_id = "ses_1"
        outcome = await harness.run_prompt(HarnessPrompt("m1", "prompt", max_duration_seconds=0.05), self._emit)
        self.assertIn("timed out", outcome.error)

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

    async def test_push_prompt_queues_without_aborting_and_is_part_of_live_turn(self):
        self.client.open_gate.set()
        events = []
        async def emit(event):
            events.append(event)
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "urgent follow-up")))
        self.assertEqual(self.client.calls, ["post", "post"])
        self.assertEqual(self.client.bodies[1]["parts"][0]["text"], "urgent follow-up")
        self.assertNotIn("abort", self.client.calls)
        first_id, pushed_id = (body["messageID"] for body in self.client.bodies)
        self.harness.finish_push(pushed_id, accepted=True)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-2", "role": "assistant", "parentID": pushed_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)
        self.assertNotIn("abort", self.client.calls)

    async def test_push_prompt_refusal_keeps_live_turn_usable(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        refused = httpx.HTTPStatusError("busy", request=httpx.Request("POST", "http://worker"),
                                        response=httpx.Response(409))
        self.client.post_prompt = AsyncMock(side_effect=refused)
        pushed_id = "msg_refused"
        self.assertFalse(await self.harness.push_prompt(
            HarnessPrompt("m2", "urgent follow-up"), user_id=pushed_id))
        self.harness.finish_push(pushed_id)
        self.assertNotIn("abort", self.client.calls)
        user_id = self.client.bodies[0]["messageID"]
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": user_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_two_accepted_pushes_can_share_one_assistant_response(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        for user_id in ("msg_urgent_one", "msg_urgent_two"):
            self.assertTrue(await self.harness.push_prompt(
                HarnessPrompt(user_id, user_id), user_id=user_id))
            self.harness.finish_push(user_id, accepted=True)
        first_id = self.client.bodies[0]["messageID"]
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done(), "original idle settled before queued answer")
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-2", "role": "assistant", "parentID": "msg_urgent_two"}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)
        self.assertEqual(self.client.calls, ["post", "post", "post"])

    async def test_push_cannot_enter_after_idle_during_stream_cleanup(self):
        self.client.open_gate.set()
        original_events = self.client.events
        cleaning = asyncio.Event()
        release = asyncio.Event()

        async def slow_cleanup_events(**kwargs):
            try:
                async for event in original_events(**kwargs):
                    yield event
            finally:
                cleaning.set()
                await release.wait()

        self.client.events = slow_cleanup_events
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": self.client.user_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.wait_for(cleaning.wait(), 2)
        self.assertFalse(await self.harness.push_prompt(HarnessPrompt("m2", "late")))
        self.assertEqual(self.client.calls, ["post"])
        release.set()
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_compaction_continuation_covers_prior_urgent_push(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        pushed_id = "msg_urgent"
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "urgent"), user_id=pushed_id))
        self.harness.finish_push(pushed_id, accepted=True)
        created = int(time.time() * 1000) + 1000

        async def user(user_id):
            await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
                "id": user_id, "role": "user", "time": {"created": created}}}})

        await user(pushed_id)
        await user("msg_compact")
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_compact", "messageID": "msg_compact", "type": "compaction"}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "summary", "role": "assistant", "parentID": "msg_compact", "summary": True,
            "finish": "stop", "time": {"created": created}}}})
        await user("msg_continue")
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_continue", "messageID": "msg_continue", "type": "text", "synthetic": True,
            "metadata": {"compaction_continue": True}, "text": "Continue"}}})
        await self.client.queue.put({"type": "session.compacted", "properties": {"sessionID": "ses_1"}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-after", "role": "assistant", "parentID": "msg_continue",
            "time": {"created": created}}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_earlier_compaction_cannot_cover_later_urgent_push(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        created = int(time.time() * 1000) + 1000
        for user_id in ("msg_compact", "msg_continue"):
            await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
                "id": user_id, "role": "user", "time": {"created": created}}}})
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_compact", "messageID": "msg_compact", "type": "compaction"}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "summary", "role": "assistant", "parentID": "msg_compact", "summary": True,
            "finish": "stop", "time": {"created": created}}}})
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_continue", "messageID": "msg_continue", "type": "text", "synthetic": True,
            "metadata": {"compaction_continue": True}, "text": "Continue"}}})
        await self.client.queue.put({"type": "session.compacted", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        pushed_id = "msg_later"
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "later"), user_id=pushed_id))
        self.harness.finish_push(pushed_id, accepted=True)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": pushed_id, "role": "user", "time": {"created": created}}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-old", "role": "assistant", "parentID": "msg_continue",
            "time": {"created": created}}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done())
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-new", "role": "assistant", "parentID": pushed_id,
            "time": {"created": created}}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_overflow_replay_covers_accepted_urgent_user(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        pushed_id = "msg_urgent"
        self.assertTrue(await self.harness.push_prompt(
            HarnessPrompt("m2", "Urgent copied request"), user_id=pushed_id))
        self.harness.finish_push(pushed_id, accepted=True)
        created = int(time.time() * 1000) + 1000

        async def user(user_id):
            await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
                "id": user_id, "role": "user", "time": {"created": created}}}})

        await user(pushed_id)
        await self.client.queue.put({"type": "session.error", "properties": {"sessionID": "ses_1", "error": {
            "name": "ContextOverflowError", "data": {"message": "too large"}}}})
        await user("msg_compact")
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_compact", "messageID": "msg_compact", "type": "compaction"}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "summary", "role": "assistant", "parentID": "msg_compact", "summary": True,
            "finish": "stop", "time": {"created": created}}}})
        await user("msg_replay")
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_replay", "messageID": "msg_replay", "type": "text",
            "text": "Urgent copied request"}}})
        await self.client.queue.put({"type": "session.compacted", "properties": {"sessionID": "ses_1"}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-replay", "role": "assistant", "parentID": "msg_replay",
            "time": {"created": created}}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_unrelated_user_after_compaction_cannot_cover_urgent_push(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        pushed_id = "msg_urgent"
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "Urgent"), user_id=pushed_id))
        self.harness.finish_push(pushed_id, accepted=True)
        created = int(time.time() * 1000) + 1000
        for user_id in (pushed_id, "msg_compact", "msg_unrelated"):
            await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
                "id": user_id, "role": "user", "time": {"created": created}}}})
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_compact", "messageID": "msg_compact", "type": "compaction"}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "summary", "role": "assistant", "parentID": "msg_compact", "summary": True,
            "finish": "stop", "time": {"created": created}}}})
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_unrelated", "messageID": "msg_unrelated", "type": "text", "text": "Other"}}})
        await self.client.queue.put({"type": "session.compacted", "properties": {"sessionID": "ses_1"}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-other", "role": "assistant", "parentID": "msg_unrelated",
            "time": {"created": created}}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done())
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-urgent", "role": "assistant", "parentID": pushed_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    async def test_original_idle_waits_for_pending_push_and_queued_answer(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        first_id = self.client.bodies[0]["messageID"]
        self.client.post_gate = asyncio.Event()
        pushed_id = "msg_queued"
        pushing = asyncio.create_task(self.harness.push_prompt(
            HarnessPrompt("m2", "urgent"), user_id=pushed_id))
        while len(self.client.bodies) < 2:
            await asyncio.sleep(0)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.sleep(0.02)
        self.assertFalse(running.done(), "original idle settled during urgent POST")
        self.client.post_gate.set()
        self.assertTrue(await asyncio.wait_for(pushing, 2))
        self.harness.finish_push(pushed_id, accepted=True)
        await asyncio.sleep(0.02)
        self.assertFalse(running.done(), "original idle settled before urgent answer")
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-2", "role": "assistant", "parentID": pushed_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)

    # The grace tests use a zero grace, so they need no timers: the grace runs out at the
    # harness's first wait on an empty stream, and every event queued before it is read first.
    async def test_accepted_push_opencode_drops_settles_after_grace_as_unanswered(self):
        self.harness.push_grace_seconds = 0
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        first_id = self.client.bodies[0]["messageID"]
        for user_id in ("msg_answered", "msg_dropped"):
            self.assertTrue(await self.harness.push_prompt(HarnessPrompt(user_id, user_id), user_id=user_id))
            self.harness.finish_push(user_id, accepted=True)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-2", "role": "assistant", "parentID": "msg_answered"}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await self.client.queue.put({"type": "server.heartbeat", "properties": {}})  # not activity
        outcome = await asyncio.wait_for(running, 2)
        self.assertTrue(outcome.success)
        self.assertEqual(self.harness.take_unanswered_pushes(), ["msg_dropped"])
        self.assertEqual(self.harness.take_unanswered_pushes(), [])
        self.assertNotIn("abort", self.client.calls)

    async def test_activity_after_an_uncovered_idle_lifts_the_grace(self):
        self.harness.push_grace_seconds = 0
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        first_id = self.client.bodies[0]["messageID"]
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "urgent"), user_id="msg_urgent"))
        self.harness.finish_push("msg_urgent", accepted=True)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await self.client.queue.put({"type": "session.status", "properties": {
            "sessionID": "ses_1", "status": {"type": "busy"}}})
        for _ in range(20):  # the stream is empty again: a grace still running would end the turn
            await asyncio.sleep(0)
        self.assertFalse(running.done(), "a busy session lost its pushed answer to the grace")
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-2", "role": "assistant", "parentID": "msg_urgent"}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        self.assertTrue((await asyncio.wait_for(running, 2)).success)
        self.assertEqual(self.harness.take_unanswered_pushes(), [])

    async def test_a_reasoning_delta_is_recorded_as_session_activity(self):
        # Reasoning streams as deltas the translator drops, so no event is stored; the
        # harness still records that the session is working.
        self.client.open_gate.set()
        self.assertIsNone(self.harness.last_activity_at)
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "server.heartbeat", "properties": {}})
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertIsNone(self.harness.last_activity_at)  # a heartbeat is not work
        await self.client.queue.put({"type": "message.part.delta", "properties": {
            "sessionID": "ses_1", "messageID": "assistant-1", "partID": "r1", "field": "text", "delta": "hmm"}})
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertIsNotNone(self.harness.last_activity_at)
        first_id = self.client.bodies[0]["messageID"]
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        await asyncio.wait_for(running, 2)

    async def _uncovered_idle(self, pushed_id="msg_urgent"):
        """A turn whose original prompt is answered, with an accepted push still unanswered at idle."""
        self.harness.push_grace_seconds = 0
        self.client.open_gate.set()
        self.emitted, self.emit_override = [], None

        async def emit(event):
            if self.emit_override is not None:
                return await self.emit_override(event)
            self.emitted.append(event)
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        first_id = self.client.bodies[0]["messageID"]
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "urgent"), user_id=pushed_id))
        self.assertTrue(self.harness.finish_push(pushed_id, accepted=True))
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        return running

    async def test_an_overflow_during_the_grace_fails_the_turn(self):
        running = await self._uncovered_idle()
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        # OpenCode overflowed answering the push, and its compaction never came.
        await self.client.queue.put({"type": "session.error", "properties": {"sessionID": "ses_1", "error": {
            "name": "ContextOverflowError", "data": {"message": "prompt is too long"}}}})
        outcome = await asyncio.wait_for(running, 2)
        self.assertFalse(outcome.success)
        self.assertIn("prompt is too long", outcome.error)
        # The timeline shows the error too, as an idle that never compacted would.
        self.assertIn({"type": "error", "error": outcome.error}, [
            {k: e.get(k) for k in ("type", "error")} for e in self.emitted])
        self.assertEqual(self.harness.take_unanswered_pushes(), ["msg_urgent"])

    async def test_the_echo_of_a_pushed_message_does_not_lift_the_grace(self):
        running = await self._uncovered_idle()
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        # OpenCode stores the queued user message (and its text part) after the idle.
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "msg_urgent", "role": "user"}}})
        await self.client.queue.put({"type": "message.part.updated", "properties": {"sessionID": "ses_1", "part": {
            "id": "part_urgent", "messageID": "msg_urgent", "type": "text", "text": "urgent"}}})
        outcome = await asyncio.wait_for(running, 2)
        self.assertTrue(outcome.success)
        self.assertEqual(self.harness.take_unanswered_pushes(), ["msg_urgent"])

    async def test_the_grace_waits_for_a_push_submitted_during_it(self):
        running = await self._uncovered_idle()
        late = None

        async def push_during_the_grace(event):
            nonlocal late
            self.emitted.append(event)
            if event.get("type") == "compaction" and late is None:
                self.client.post_gate = asyncio.Event()
                late = asyncio.create_task(self.harness.push_prompt(HarnessPrompt("m3", "later"),
                                                                    user_id="msg_during"))
                await asyncio.sleep(0)  # it is pending, its POST held, before the grace runs out
        await self.client.queue.put({"type": "session.idle", "properties": {"sessionID": "ses_1"}})
        # Not activity, so the grace stays on; its timeline event lets the test push mid-grace.
        await self.client.queue.put({"type": "session.compacted", "properties": {"sessionID": "ses_1"}})
        self.emit_override = push_during_the_grace
        for _ in range(50):  # the stream is empty and the grace is over: only the push holds it
            await asyncio.sleep(0)
        self.assertIsNotNone(late)
        self.assertFalse(running.done(), "the grace settled with a push still in flight")
        self.client.post_gate.set()
        self.assertTrue(await asyncio.wait_for(late, 2))
        self.assertTrue(self.harness.finish_push("msg_during", accepted=True))  # the turn took it
        self.assertTrue((await asyncio.wait_for(running, 2)).success)
        self.assertEqual(self.harness.take_unanswered_pushes(), ["msg_urgent", "msg_during"])

    async def test_a_push_resolved_after_its_turn_ended_is_refused(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        first_id = self.client.bodies[0]["messageID"]
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "urgent"), user_id="msg_late"))
        # The stream ends before the push's outcome is recorded: nothing will answer it.
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "assistant-1", "role": "assistant", "parentID": first_id}}})
        await self.client.queue.put(None)
        outcome = await asyncio.wait_for(running, 2)
        self.assertFalse(outcome.success)
        self.assertFalse(self.harness.finish_push("msg_late", accepted=True))
        self.assertEqual(self.harness.take_unanswered_pushes(), [])  # the caller reports it

    async def test_accepted_push_preserves_session_error_before_answer(self):
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m1", "first"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        pushed_id = "msg_failed"
        self.assertTrue(await self.harness.push_prompt(HarnessPrompt("m2", "urgent"), user_id=pushed_id))
        self.harness.finish_push(pushed_id, accepted=True)
        await self.client.queue.put({"type": "session.error", "properties": {
            "sessionID": "ses_1", "error": {"name": "ProviderError", "message": "provider unavailable"}}})
        outcome = await asyncio.wait_for(running, 2)
        self.assertFalse(outcome.success)
        self.assertIn("provider unavailable", outcome.error)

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

    async def test_noop_edit_loop_aborts_turn_with_error_detail(self):
        """vap-fd1o: repeated no-op edit (oldString == newString) aborts instead of spinning."""
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m-loop", "fix tests"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "asst-1", "role": "assistant", "parentID": self.client.user_id}}})
        for i in range(3):
            await self.client.queue.put({"type": "message.part.updated", "properties": {"part": {
                "id": f"prt-{i}", "sessionID": "ses_1", "messageID": "asst-1", "type": "tool",
                "callID": f"call-{i}", "tool": "edit",
                "state": {"status": "completed", "input": {
                    "filePath": "/workspace/tests/test_server.py",
                    "oldString": "(monpatch):", "newString": "(monpatch):", "replaceAll": True,
                }}}}})
        outcome = await asyncio.wait_for(running, 2)
        self.assertFalse(outcome.success)
        self.assertFalse(outcome.cancelled)
        self.assertIn("no-op edit loop", outcome.error)
        self.assertIn("test_server.py", outcome.error)
        self.assertIn("abort", self.client.calls)

    async def test_repeating_two_step_tool_cycle_aborts_turn(self):
        """vap-fd1o: repeating 2-step identical tool cycle aborts with clear detail."""
        self.client.open_gate.set()
        running = asyncio.create_task(self.harness.run_prompt(HarnessPrompt("m-cyc", "check"), self._emit))
        await asyncio.wait_for(self.client.posted.wait(), 2)
        await self.client.queue.put({"type": "message.updated", "properties": {"sessionID": "ses_1", "info": {
            "id": "asst-1", "role": "assistant", "parentID": self.client.user_id}}})
        for r in range(3):
            for idx, (tool, inp) in enumerate((
                ("read", {"filePath": "/workspace/a.py"}),
                ("grep", {"pattern": "foo", "path": "/workspace"}),
            )):
                n = r * 2 + idx
                await self.client.queue.put({"type": "message.part.updated", "properties": {"part": {
                    "id": f"prt-{n}", "sessionID": "ses_1", "messageID": "asst-1", "type": "tool",
                    "callID": f"call-{n}", "tool": tool,
                    "state": {"status": "completed", "input": inp}}}})
        outcome = await asyncio.wait_for(running, 2)
        self.assertFalse(outcome.success)
        self.assertIn("2-step tool-call cycle", outcome.error)
        self.assertIn("abort", self.client.calls)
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
    async def test_real_busy_session_queues_urgent_prompt_before_settlement(self):
        import json
        import tempfile
        model = os.environ.get("FLEET_TEST_OLLAMA_MODEL", "test-mini-model:7b")
        config = local_model_config(model, os.environ["FLEET_TEST_OLLAMA_URL"],
                                    context_tokens=32768, output_tokens=4096)
        parsed = json.loads(config)
        parsed["provider"]["fleet"]["models"][model]["temperature"] = True
        parsed.setdefault("agent", {}).setdefault("build", {})["temperature"] = 0
        with tempfile.TemporaryDirectory() as workspace:
            isolation.make_worker_writable(Path(workspace))
            worker = await start_opencode_worker(workspace, json.dumps(parsed),
                                                 image=os.environ["FLEET_TEST_OPENCODE_IMAGE"],
                                                 network="bridge", health_timeout=45)
            client = worker.client()
            try:
                harness = OpenCodeHarness(client, provider="fleet", model=model)
                await harness.create_session()
                events = []
                raw_events = []
                original_events = client.events
                async def recorded_events(**kwargs):
                    async for event in original_events(**kwargs):
                        raw_events.append(event)
                        yield event
                client.events = recorded_events
                first_token = asyncio.Event()
                async def emit(event):
                    events.append(event)
                    if event.get("type") == "token":
                        first_token.set()
                running = asyncio.create_task(harness.run_prompt(HarnessPrompt(
                    "original", "Write 30 numbered lines and finish with ORIGINAL_DONE.",
                    max_duration_seconds=300), emit))
                await asyncio.wait_for(first_token.wait(), 120)
                self.assertFalse(running.done(), "original step ended before urgent push")
                turn = harness._turn
                pushed_id = OpenCodeIdentifier.ascending("message")
                self.assertTrue(await harness.push_prompt(
                    HarnessPrompt("urgent", "After the current response, reply exactly URGENT_DONE."),
                    user_id=pushed_id))
                harness.finish_push(pushed_id, accepted=True)
                outcome = await asyncio.wait_for(running, 310)
                messages = await client.messages(harness.session_id)
                metadata = [(m.get("info", {}).get("id"), m.get("info", {}).get("role"),
                             m.get("info", {}).get("parentID")) for m in messages]
                self.assertTrue(outcome.success,
                                f"{outcome.error}; responses={turn.translator.responded_user_ids}; "
                                f"messages={metadata}; last_events={[e.get('type') for e in raw_events[-30:]]}")
                text = " ".join(str(event.get("content", "")) for event in events if event.get("type") == "token")
                self.assertIn("ORIGINAL_DONE", text)
                self.assertIn("URGENT_DONE", text)
                self.assertLess(text.index("ORIGINAL_DONE"), text.index("URGENT_DONE"))
            finally:
                await client.aclose()
                await worker.stop()

    async def test_real_prompt_stream_has_attributed_activity_and_terminal_outcome(self):
        model = os.environ.get("FLEET_TEST_OLLAMA_MODEL", "test-mini-model:7b")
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
