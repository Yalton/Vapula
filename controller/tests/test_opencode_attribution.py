"""Compaction and Task-child attribution, driven by real OpenCode captures.

fixtures/opencode/ holds one live local-tier turn of each kind (OpenCode
1.18.29, recorded 2026-10-04 with fixtures/opencode/capture.py).
"""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fleet import isolation, opencode_worker
from fleet.opencode_attribution import AssistantMessageDisposition, MessageAttribution
from fleet.opencode_harness import SNAPSHOT_INTERVAL_SECONDS, OpenCodeEventTranslator

FIXTURES = Path(__file__).parent / "fixtures" / "opencode"
TASK_CALL = "call_xnqp91cy"


def load(name):
    folder = FIXTURES / name
    meta = json.loads((folder / "meta.json").read_text())
    events = [json.loads(line) for line in (folder / "sse.jsonl").read_text().splitlines()]
    return folder, meta, events


def replay(meta, events, *, started="meta"):
    """Feed *events* in order; a streaming fixture's receivedAt drives the translator's clock."""
    now = [0.0]
    translator = OpenCodeEventTranslator(
        meta["session"], meta["prompt_user_id"], "local_1",
        prompt_started_epoch_ms=meta["prompt_started_epoch_ms"] if started == "meta" else started,
        clock=lambda: now[0])
    activities, finished_at = [], None
    for index, event in enumerate(events):
        now[0] = event.get("receivedAt", now[0])
        found, done = translator.feed(event)
        activities.extend(activity for _, activity in found)
        if done and finished_at is None:
            finished_at = index
    return translator, activities, finished_at


def tool_calls(activities):
    return {(a["callId"], a["status"]) for a in activities if a["type"] == "tool_call"}


class CompactionFixtureTests(unittest.TestCase):
    def setUp(self):
        _, self.meta, self.events = load("compaction")

    def test_summary_is_not_output_and_the_post_compaction_chain_is(self):
        translator, activities, finished_at = replay(self.meta, self.events)
        text = "".join(a["content"] for a in activities if a["type"] == "token")
        self.assertNotIn("## Objective", text)  # The compaction summary.
        self.assertIn("ERROR count in data/log.txt", text)  # The final answer, after compaction.
        calls = tool_calls(activities)
        self.assertIn(("call_lqfzrwm0", "completed"), calls)  # Before compaction.
        self.assertIn(("call_1aj82lzr", "completed"), calls)  # The edit, after compaction.
        self.assertEqual([a for a in activities if a["type"] == "compaction"],
                         [{"type": "compaction", "messageId": "local_1"}])
        self.assertEqual(finished_at, len(self.events) - 1)
        self.assertIsNone(translator.error)

    def test_time_fallback_claims_the_chain_when_its_user_messages_were_missed(self):
        prompt = self.meta["prompt_user_id"]
        events = [e for e in self.events if not (
            e["type"] == "message.updated" and e["properties"]["info"]["role"] == "user"
            and e["properties"]["info"]["id"] != prompt)]
        _, activities, _ = replay(self.meta, events)
        text = "".join(a["content"] for a in activities if a["type"] == "token")
        self.assertNotIn("## Objective", text)
        self.assertIn(("call_1aj82lzr", "completed"), tool_calls(activities))

    def test_without_a_prompt_start_nothing_after_compaction_is_claimed(self):
        _, activities, _ = replay(self.meta, self.events, started=None)
        calls = tool_calls(activities)
        self.assertIn(("call_lqfzrwm0", "completed"), calls)
        self.assertNotIn(("call_1aj82lzr", "completed"), calls)

    def test_fetch_events_attributes_the_chain_to_the_prompt_and_drops_the_summary(self):
        folder = FIXTURES / "compaction"
        messages = json.loads((folder / "messages.json").read_text())
        worker = isolation.Worker("c", "http://x", "k", self.meta["session"], isolation.OPENCODE)
        with patch.object(opencode_worker, "_request", return_value=messages):
            events = opencode_worker.fetch_events(worker)
        self.assertEqual({e["messageId"] for e in events}, {self.meta["prompt_user_id"]})
        text = "".join(e["content"] for e in events if e["type"] == "token")
        self.assertNotIn("## Objective", text)
        self.assertIn("ERROR count in data/log.txt", text)
        self.assertIn(("call_1aj82lzr", "completed"), tool_calls(events))
        self.assertEqual(len({e["id"] for e in events}), len(events))


OVERFLOW_MESSAGE = "This model's maximum context length is 20000 tokens"


class OverflowFixtureTests(unittest.TestCase):
    """A ContextOverflowError session.error announces auto-compaction, not a failed turn."""

    def setUp(self):
        self.folder, self.meta, self.events = load("overflow")
        self.overflow = next(i for i, e in enumerate(self.events) if e["type"] == "session.error")
        self.compacted = next(i for i, e in enumerate(self.events) if e["type"] == "session.compacted")

    def test_the_capture_overflows_before_compacting(self):
        error = self.events[self.overflow]["properties"]["error"]
        self.assertEqual(error["name"], "ContextOverflowError")
        self.assertLess(self.overflow, self.compacted)

    def test_an_overflow_that_compaction_recovers_does_not_fail_the_turn(self):
        translator, activities, finished_at = replay(self.meta, self.events)
        self.assertIsNone(translator.error)
        self.assertFalse([a for a in activities if a["type"] == "error"])
        self.assertEqual(finished_at, len(self.events) - 1)  # Not at the overflow.
        text = "".join(a["content"] for a in activities if a["type"] == "token")
        self.assertNotIn("## Objective", text)  # The compaction summary.
        self.assertIn("The previous conversation was compacted", text)  # The answer after compaction.
        self.assertIn({"type": "compaction", "messageId": "local_1"}, activities)

    def test_an_overflow_without_compaction_fails_the_turn_at_idle(self):
        events = self.events[:self.overflow + 1] + [
            {"type": "session.status", "properties": {"sessionID": self.meta["session"], "status": {"type": "idle"}}}]
        translator, activities, finished_at = replay(self.meta, events)
        self.assertEqual(finished_at, len(events) - 1)
        self.assertTrue(translator.error.startswith(OVERFLOW_MESSAGE))
        self.assertEqual([a for a in activities if a["type"] == "error"],
                         [{"type": "error", "error": translator.error}])

    def test_an_error_after_an_overflow_is_reported_once(self):
        failure = {"type": "session.error", "properties": {"sessionID": self.meta["session"], "error": "boom"}}
        idle = {"type": "session.idle", "properties": {"sessionID": self.meta["session"]}}
        events = self.events[:self.overflow + 1] + [failure, idle]
        translator, activities, finished_at = replay(self.meta, events)
        self.assertEqual(finished_at, len(events) - 2)
        self.assertEqual(translator.error, "boom")
        self.assertEqual([a["error"] for a in activities if a["type"] == "error"], ["boom"])

    def test_a_child_overflow_is_ignored(self):
        translator = OpenCodeEventTranslator("ses_1", "msg_user", "local_1")
        translator.feed({"type": "session.created", "properties": {"info": {"id": "ses_child", "parentID": "ses_1"}}})
        error = self.events[self.overflow]["properties"]["error"]
        found, done = translator.feed({"type": "session.error", "properties": {"sessionID": "ses_child", "error": error}})
        self.assertEqual((found, done), ([], False))
        self.assertIsNone(translator.error)
        self.assertEqual(translator.children.flush(), [])

    def test_fetch_events_shows_no_error_for_a_recovered_overflow(self):
        # OpenCode keeps the overflow off the assistant message when it auto-compacts.
        messages = json.loads((self.folder / "messages.json").read_text())
        worker = isolation.Worker("c", "http://x", "k", self.meta["session"], isolation.OPENCODE)
        with patch.object(opencode_worker, "_request", return_value=messages):
            events = opencode_worker.fetch_events(worker)
        self.assertFalse([e for e in events if e["type"] == "error"])
        self.assertEqual({e["messageId"] for e in events}, {self.meta["prompt_user_id"]})
        self.assertIn("The previous conversation was compacted",
                      "".join(e["content"] for e in events if e["type"] == "token"))


class StreamingFixtureTests(unittest.TestCase):
    """Text streamed as message.part.delta shows as it grows, in a bounded number of snapshots."""

    def setUp(self):
        self.folder, self.meta, self.events = load("streaming")
        final = [e["properties"]["part"] for e in self.events if e["type"] == "message.part.updated"
                 and e["properties"]["part"]["type"] == "text" and (e["properties"]["part"].get("time") or {}).get("end")
                 and e["properties"]["part"]["messageID"] != self.meta["prompt_user_id"]]
        self.part = final[-1]
        self.deltas = [e for e in self.events if e["type"] == "message.part.delta"]
        self.streamed = [e for e in self.deltas if e["properties"]["partID"] == self.part["id"]]

    def snapshots(self, activities):
        return [a["content"] for a in activities if a["type"] == "token" and a["partId"] == self.part["id"]]

    def test_the_capture_streams_its_answer_as_deltas(self):
        self.assertEqual("".join(e["properties"]["delta"] for e in self.streamed), self.part["text"])
        self.assertGreater(self.streamed[-1]["receivedAt"] - self.streamed[0]["receivedAt"],
                           2 * SNAPSHOT_INTERVAL_SECONDS)
        self.assertGreater(len(self.deltas), len(self.streamed))  # Reasoning streams too.

    def test_text_is_emitted_progressively_and_ends_whole(self):
        translator, activities, finished_at = replay(self.meta, self.events)
        snapshots = self.snapshots(activities)
        self.assertGreaterEqual(len(snapshots), 3)  # At least two partial snapshots, then the final.
        self.assertEqual(snapshots[-1], self.part["text"])
        self.assertEqual(len(set(snapshots)), len(snapshots))  # The final is not repeated.
        for shorter, longer in zip(snapshots, snapshots[1:]):
            self.assertTrue(longer.startswith(shorter) and len(longer) >= len(shorter) * 1.25)
        duration = self.streamed[-1]["receivedAt"] - self.streamed[0]["receivedAt"]
        self.assertLessEqual(len(snapshots), duration / SNAPSHOT_INTERVAL_SECONDS + 2)
        self.assertEqual(finished_at, len(self.events) - 1)
        self.assertIsNone(translator.error)

    def test_reasoning_deltas_are_not_shown(self):
        _, activities, _ = replay(self.meta, self.events)
        tokens = [a for a in activities if a["type"] == "token"]
        self.assertEqual({a["partId"] for a in tokens}, {self.part["id"]})

    def test_snapshots_are_throttled_per_part(self):
        _, activities, _ = replay(self.meta, [{**e, "receivedAt": 0.0} for e in self.events])
        self.assertEqual(self.snapshots(activities), [self.part["text"]])  # Same instant: only the final.

    def test_without_deltas_the_text_shows_once_complete(self):
        _, activities, _ = replay(self.meta, [e for e in self.events if e["type"] != "message.part.delta"])
        self.assertEqual(self.snapshots(activities), [self.part["text"]])

    def test_deltas_of_a_message_from_another_prompt_are_not_shown(self):
        meta = {**self.meta, "prompt_user_id": "msg_other_prompt"}
        _, activities, _ = replay(meta, self.events, started=None)  # No time fallback adopts it.
        self.assertEqual(self.snapshots(activities), [])

    def test_a_delta_before_its_part_started_is_ignored(self):
        translator = OpenCodeEventTranslator(self.meta["session"], self.meta["prompt_user_id"], "local_1")
        for part_id in ("prt_unseen", ["not", "an", "id"], None):
            delta = {**self.streamed[0], "properties": {**self.streamed[0]["properties"], "partID": part_id}}
            self.assertEqual(translator.feed(delta), ([], False))


class TaskFixtureTests(unittest.TestCase):
    def setUp(self):
        self.folder, self.meta, self.events = load("task-tool")
        self.child = json.loads((self.folder / "children.json").read_text())[0]["id"]

    def child_calls(self, activities):
        return [a for a in activities if a.get("childSessionId") == self.child and a["type"] == "tool_call"
                and a["callId"] != TASK_CALL]

    def test_child_tool_calls_are_emitted_under_the_task_call(self):
        translator, activities, finished_at = replay(self.meta, self.events)
        children = self.child_calls(activities)
        self.assertEqual({a["tool"] for a in children}, {"glob", "grep", "write"})
        self.assertTrue(all(a["parentCallId"] == TASK_CALL for a in children))
        self.assertTrue(all(a["type"] != "token" for a in activities if a.get("childSessionId") == self.child
                            and "parentCallId" in a))
        task = [a for a in activities if a.get("callId") == TASK_CALL]
        self.assertEqual(task[-1]["status"], "completed")
        self.assertEqual(task[-1]["childSessionId"], self.child)
        self.assertIn("calc", "".join(a["content"] for a in activities if a["type"] == "token"))
        # The child's own idle arrives mid-turn; only the parent's ends it.
        self.assertEqual(finished_at, len(self.events) - 1)
        self.assertIsNone(translator.error)

    def is_task_link(self, event):
        part = event["properties"].get("part") or {}
        return event["type"] == "message.part.updated" and part.get("callID") == TASK_CALL \
            and (part.get("state") or {}).get("metadata")

    def test_child_activity_before_the_task_names_its_child_is_queued_then_tagged(self):
        links = [e for e in self.events if self.is_task_link(e)]
        child_idle = next(i for i, e in enumerate(self.events)
                          if e["type"] == "session.idle" and e["properties"]["sessionID"] == self.child)
        rest = [e for e in self.events if not self.is_task_link(e)]
        cut = rest.index(self.events[child_idle]) + 1
        _, activities, _ = replay(self.meta, rest[:cut] + links + rest[cut:])
        children = self.child_calls(activities)
        self.assertEqual({a["tool"] for a in children}, {"glob", "grep", "write"})
        self.assertTrue(all(a["parentCallId"] == TASK_CALL for a in children))

    def test_a_child_its_task_never_names_is_flushed_untagged_at_idle(self):
        unlinked = [e for e in self.events if not self.is_task_link(e)]
        _, activities, finished_at = replay(self.meta, unlinked)
        children = self.child_calls(activities)
        self.assertEqual({a["tool"] for a in children}, {"glob", "grep", "write"})
        self.assertTrue(all("parentCallId" not in a for a in children))
        self.assertEqual(finished_at, len(unlinked) - 1)

    def test_a_failed_child_shows_under_its_task_without_failing_the_turn(self):
        child_idle = next(i for i, e in enumerate(self.events)
                          if e["type"] == "session.idle" and e["properties"]["sessionID"] == self.child)
        failure = {"type": "session.error", "properties": {"sessionID": self.child, "error": "child-boom"}}
        translator, activities, finished_at = replay(
            self.meta, self.events[:child_idle] + [failure] + self.events[child_idle:])
        self.assertIn({"type": "error", "error": "child-boom", "childSessionId": self.child,
                       "parentCallId": TASK_CALL}, activities)
        self.assertIsNone(translator.error)
        self.assertEqual(finished_at, len(self.events))

    def test_fetch_events_reads_the_child_session_and_tags_its_tool_calls(self):
        parent = json.loads((self.folder / "messages.json").read_text())
        child = json.loads((self.folder / f"child-{self.child}-messages.json").read_text())
        worker = isolation.Worker("c", "http://x", "k", self.meta["session"], isolation.OPENCODE)
        paths = {f"/session/{self.meta['session']}/message": parent, f"/session/{self.child}/message": child}
        with patch.object(opencode_worker, "_request", side_effect=lambda w, path, **kw: paths[path]):
            events = opencode_worker.fetch_events(worker)
        children = self.child_calls(events)
        self.assertEqual({a["tool"] for a in children}, {"glob", "grep", "write"})
        self.assertTrue(all(a["parentCallId"] == TASK_CALL and a["messageId"] == self.meta["prompt_user_id"]
                            for a in children))
        self.assertFalse([e for e in events if e["type"] == "token" and e.get("childSessionId")])

    def test_an_unreadable_child_still_returns_the_parent_events(self):
        parent = json.loads((self.folder / "messages.json").read_text())
        worker = isolation.Worker("c", "http://x", "k", self.meta["session"], isolation.OPENCODE)

        def request(w, path, **kw):
            if path.endswith(f"{self.child}/message"):
                raise RuntimeError("OpenCode GET -> 500")
            return parent
        with patch.object(opencode_worker, "_request", side_effect=request):
            events = opencode_worker.fetch_events(worker)
        self.assertTrue([e for e in events if e.get("callId") == TASK_CALL])
        self.assertFalse(self.child_calls(events))


class MessageAttributionTests(unittest.TestCase):
    def test_fallback_is_strictly_after_the_prompt_start_and_needs_a_timestamp(self):
        attribution = MessageAttribution("msg_user", 1000)
        attribution.mark_compacted()
        reject, output = AssistantMessageDisposition.REJECT, AssistantMessageDisposition.OUTPUT
        self.assertIs(attribution.assistant_disposition("a", "other", is_summary=False, created_epoch_ms=1000), reject)
        self.assertIs(attribution.assistant_disposition("b", "other", is_summary=False, created_epoch_ms=None), reject)
        self.assertIs(attribution.assistant_disposition("c", "other", is_summary=False, created_epoch_ms=1001), output)

    def test_fallback_waits_for_compaction(self):
        attribution = MessageAttribution("msg_user", 1000)
        self.assertIs(attribution.assistant_disposition("a", "other", is_summary=False, created_epoch_ms=5000),
                      AssistantMessageDisposition.REJECT)

    def test_an_earlier_turns_user_message_is_not_adopted(self):
        attribution = MessageAttribution("msg_user", 1000)
        self.assertFalse(attribution.add_user_message("old", 999))
        self.assertFalse(attribution.add_user_message("unknown", None))
        self.assertTrue(attribution.add_user_message("continue", 1001))
        self.assertIs(attribution.assistant_disposition("s", "continue", is_summary=True, created_epoch_ms=1002),
                      AssistantMessageDisposition.ERROR_ONLY)
        self.assertIs(attribution.assistant_disposition("s2", "elsewhere", is_summary=True, created_epoch_ms=1002),
                      AssistantMessageDisposition.REJECT)


if __name__ == "__main__":
    unittest.main()
