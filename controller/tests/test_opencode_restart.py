"""A restarted controller observes an existing OpenCode turn without resubmitting it."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fleet import isolation
from fleet.opencode_client import OpenCodeClient
from fleet.opencode_docker import OpenCodeDockerWorker
from fleet.opencode_harness import reconcile_transcript
from fleet.harness_contract import TurnOutcome
from vapula import config, engine, server
from vapula.config import Config, Contact
from vapula.opencode_runtime import OpenCodeRuntime
from vapula.store import Store


FIXTURES = Path(__file__).parent / "fixtures/opencode"


class TranscriptRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_overflow_copied_input_replays_final_answer_and_covers_push(self):
        base = 1791150957035
        def user(uid, text, at, *, kind="text"):
            return {"info": {"id": uid, "role": "user", "time": {"created": at}},
                    "parts": [{"id": f"part-{uid}", "messageID": uid, "type": kind, "text": text}]}
        messages = [user("original", "First request", base),
                    user("urgent", "Urgent copied request", base + 1),
                    user("compact", "", base + 2, kind="compaction"),
                    {"info": {"id": "summary", "role": "assistant", "parentID": "compact",
                              "summary": True, "finish": "stop",
                              "time": {"created": base + 3, "completed": base + 4}}, "parts": []},
                    user("replay", "Urgent copied request", base + 5),
                    {"info": {"id": "final", "role": "assistant", "parentID": "replay",
                              "finish": "stop", "time": {"created": base + 6, "completed": base + 7}},
                     "parts": [{"id": "part-final", "messageID": "final", "type": "text", "text": "DONE"}]}]
        events = []
        async def emit(event):
            events.append(event)
        unanswered = []
        last = await reconcile_transcript(MagicMock(), "ses-test", "original", "initial", base - 1,
                                          messages, emit, same_turn_users={"urgent"}, unanswered=unanswered)
        self.assertEqual(last["id"], "final")
        self.assertEqual(unanswered, [])
        self.assertTrue(any(event.get("content") == "DONE" for event in events))
        later = user("later", "A different request", base + 8)
        after = {"info": {"id": "other", "role": "assistant", "parentID": "later",
                          "finish": "stop", "time": {"created": base + 9, "completed": base + 10}},
                 "parts": [{"id": "part-other", "messageID": "other", "type": "text", "text": "OTHER"}]}
        last = await reconcile_transcript(MagicMock(), "ses-test", "original", "initial", base - 1,
                                          [*messages, later, after], emit, same_turn_users={"urgent"})
        self.assertEqual(last["id"], "final")

    async def test_accepted_urgent_user_and_its_answer_remain_in_same_turn(self):
        original = json.loads((FIXTURES / "streaming/messages.json").read_text())
        user, answer = copy.deepcopy(original)
        pushed = copy.deepcopy(user)
        pushed["info"]["id"] = "msg_urgent"
        pushed["info"]["time"]["created"] += 1
        pushed["parts"][0]["id"] = "part_urgent"
        pushed["parts"][0]["messageID"] = "msg_urgent"
        pushed["parts"][0]["text"] = "Urgent instruction"
        answer["info"]["parentID"] = "msg_urgent"
        answer["info"]["time"]["created"] += 2
        answer["info"]["time"]["completed"] += 2
        events = []
        async def emit(event):
            events.append(event)
        unanswered = []
        last = await reconcile_transcript(MagicMock(), "ses-test", user["info"]["id"], "initial",
                                          user["info"]["time"]["created"] - 1,
                                          [user, pushed, answer], emit,
                                          same_turn_users={"msg_urgent"}, unanswered=unanswered)
        self.assertEqual(last["id"], answer["info"]["id"])
        self.assertEqual(unanswered, [])
        self.assertTrue(any(event["type"] == "token" for event in events))

        unanswered.clear()
        await reconcile_transcript(MagicMock(), "ses-test", user["info"]["id"], "initial",
                                   user["info"]["time"]["created"] - 1,
                                   [user, answer, pushed], emit,
                                   same_turn_users={"msg_urgent"}, unanswered=unanswered)
        self.assertEqual(unanswered, ["msg_urgent"])

    async def test_replayed_parts_keep_the_same_id_across_reconnections(self):
        for name in ("streaming", "compaction", "task-tool"):
            with self.subTest(name=name):
                messages = json.loads((FIXTURES / name / "messages.json").read_text())
                first = messages[0]["info"]
                child_files = (FIXTURES / name).glob("child-*-messages.json")
                child_messages = {path.name.split("-messages.json")[0][6:]: json.loads(path.read_text())
                                  for path in child_files}

                class Client:
                    async def messages(self, session_id):
                        return child_messages[session_id]

                async def replay():
                    found = []
                    async def emit(event):
                        found.append(event)
                    last = await reconcile_transcript(Client(), "ses-test", first["id"], "attempt-7-initial",
                                                      first["time"]["created"] - 1, messages, emit)
                    return found, last

                first_events, last = await replay()
                second_events, _ = await replay()
                self.assertEqual(first_events, second_events)
                self.assertEqual(len({event["id"] for event in first_events}), len(first_events))
                self.assertEqual(last["finish"], "stop")
                self.assertTrue(any(event["type"] == "token" for event in first_events))
                if name == "compaction":
                    self.assertTrue(any(event["type"] == "compaction" for event in first_events))
                if name == "task-tool":
                    self.assertTrue(any(event.get("childSessionId") for event in first_events))


class ReattachedRuntimeTests(unittest.TestCase):
    def test_missing_container_with_queued_steering_settles_without_disposal(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local", runtime="opencode")
            message_id = store.add_message(thread_id, "queued steering")
            store.mark_delivered(message_id, attempt_id, via="steered")
            store.update_attempt(attempt_id, container="fleet-direct-missing", endpoint="http://127.0.0.1:4096",
                                 key="secret", conversation="ses-test", opencode_turn_id="initial",
                                 opencode_user_id="original", opencode_started_ms=1)
            store.set_state(thread_id, "running")
            client = MagicMock()
            client.aclose = AsyncMock()
            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value=""), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=client):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "ERROR":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "ERROR")
                self.assertEqual([row["id"] for row in store.pending_messages(thread_id)], [message_id])
                self.assertEqual(sum(row["event"]["type"] == "execution_complete"
                                     for row in store.events(thread_id)), 1)
                client.dispose_instance.assert_not_called()
            finally:
                runtime.close()

    def test_permanently_missing_session_settles_after_grace(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local", runtime="opencode")
            store.update_attempt(attempt_id, container="fleet-direct-missing-session",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-gone",
                                 opencode_turn_id="initial", opencode_user_id="original", opencode_started_ms=1)
            store.set_state(thread_id, "running")
            class Client:
                async def session_exists(self, _session_id):
                    return False
                async def aclose(self):
                    pass
            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=Client()), \
                     patch("vapula.opencode_runtime.MISSING_SESSION_GRACE_SECONDS", 0), \
                     patch("vapula.opencode_runtime.asyncio.sleep", new=AsyncMock()):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "ERROR":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "ERROR")
                events = [row["event"] for row in store.events(thread_id)]
                self.assertEqual(sum(event["type"] == "execution_complete" for event in events), 1)
                self.assertIn("session disappeared", events[-1].get("error", ""))
            finally:
                runtime.close()

    def test_unposted_steering_returns_current_and_later_messages_for_retry(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local")
            first = store.add_message(thread_id, "first instruction")
            second = store.add_message(thread_id, "second instruction")
            for message_id in (first, second):
                store.mark_delivered(message_id, attempt_id, via="steered")
            store.update_attempt(attempt_id, runtime="opencode", container="fleet-direct-test",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-test",
                                 opencode_turn_id=f"messenger-{first}",
                                 opencode_user_id="msg_not_posted", opencode_started_ms=1)
            store.set_state(thread_id, "running")

            class Client:
                async def session_exists(self, _session_id):
                    return True
                async def messages(self, _session_id):
                    return []
                async def session_status(self, _session_id):
                    return {"type": "idle"}
                async def aclose(self):
                    pass

            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=Client()), \
                     patch("vapula.opencode_runtime.EMPTY_TURN_GRACE_SECONDS", 0):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "ERROR":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "ERROR")
                self.assertEqual([row["id"] for row in store.pending_messages(thread_id)], [first, second])
            finally:
                runtime.close()

    def test_initial_prompt_follow_up_is_not_replayed_as_steering(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local")
            message_id = store.add_message(thread_id, "included in initial prompt")
            store.mark_delivered(message_id, attempt_id, via="prompt")
            self.assertEqual(store.steered_messages(attempt_id), [])
            self.assertEqual(store.messages(thread_id)[0]["delivery_kind"], "prompt")

    def test_empty_session_before_prompt_submission_fails_for_safe_retry(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local")
            store.update_attempt(attempt_id, runtime="opencode", container="fleet-direct-test",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-test",
                                 opencode_turn_id=f"attempt-{attempt_id}-initial",
                                 opencode_user_id="msg_not_posted", opencode_started_ms=1)
            store.set_state(thread_id, "running")

            class Client:
                async def session_exists(self, _session_id):
                    return True
                async def messages(self, _session_id):
                    return []
                async def session_status(self, _session_id):
                    return {"type": "idle"}
                async def aclose(self):
                    pass

            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=Client()), \
                     patch("vapula.opencode_runtime.EMPTY_TURN_GRACE_SECONDS", 0):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "ERROR":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "ERROR")
            finally:
                runtime.close()

    def test_accepted_push_identity_survives_restart(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local", runtime="opencode",
                                           role="builder", piece_id="p1")
            store.update_attempt(attempt_id, opencode_turn_id="turn-1")
            with sqlite3.connect(Path(root) / "vapula.db") as db:
                message_id = db.execute(
                    "INSERT INTO agent_messages (thread_id, from_role, from_piece, from_attempt,"
                    " to_role, to_piece, text, urgent, created_at) VALUES (?, 'owner', '', 0,"
                    " 'builder', 'p1', 'urgent', 1, 'now')", (thread_id,)).lastrowid
            self.assertTrue(store.reserve_agent_push(message_id, attempt_id, "msg_urgent", "turn-1"))
            self.assertTrue(store.finish_agent_push(message_id, attempt_id, "msg_urgent", accepted=True))
            self.assertEqual([(row["id"], row["push_id"]) for row in store.attempt_pushes(attempt_id, "turn-1")],
                             [(message_id, "msg_urgent")])
            self.assertEqual(store.attempt_pushes(attempt_id, "another-turn"), [])
            self.assertTrue(store.unsteer_agent_message(message_id, attempt_id))
            self.assertEqual(store.attempt_pushes(attempt_id, "turn-1"), [])

    def test_failed_recovered_turn_returns_unanswered_push_to_inbox(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local",
                                           runtime="opencode", role="builder", piece_id="p1")
            messages = json.loads((FIXTURES / "streaming/messages.json").read_text())
            user, answer = copy.deepcopy(messages)
            answer["info"]["error"] = {"name": "ProviderError", "message": "failed"}
            push = copy.deepcopy(user)
            push["info"]["id"] = "msg_urgent"
            push["info"]["time"]["created"] += 10
            push["parts"][0]["id"] = "part_urgent"
            push["parts"][0]["messageID"] = "msg_urgent"
            messages = [user, answer, push]
            turn_id = f"attempt-{attempt_id}-initial"
            store.update_attempt(attempt_id, container="fleet-direct-test",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-test",
                                 opencode_turn_id=turn_id, opencode_user_id=user["info"]["id"],
                                 opencode_started_ms=user["info"]["time"]["created"] - 1)
            store.set_state(thread_id, "running")
            steering_id = store.add_message(thread_id, "queued after provider error")
            store.mark_delivered(steering_id, attempt_id, via="steered")
            with sqlite3.connect(Path(root) / "vapula.db") as db:
                push_id = db.execute(
                    "INSERT INTO agent_messages (thread_id, from_role, from_piece, from_attempt,"
                    " to_role, to_piece, text, urgent, created_at) VALUES (?, 'owner', '', 0,"
                    " 'builder', 'p1', 'urgent', 1, 'now')", (thread_id,)).lastrowid
            self.assertTrue(store.reserve_agent_push(push_id, attempt_id, "msg_urgent", turn_id))
            self.assertTrue(store.finish_agent_push(push_id, attempt_id, "msg_urgent", accepted=True))

            class Client:
                async def session_exists(self, _session_id):
                    return True
                async def messages(self, _session_id):
                    return messages
                async def session_status(self, _session_id):
                    return {"type": "idle"}
                async def aclose(self):
                    pass

            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=Client()):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "ERROR":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "ERROR")
                self.assertEqual([row["id"] for row in store.pending_messages(thread_id)], [steering_id])
                with sqlite3.connect(Path(root) / "vapula.db") as db:
                    row = db.execute("SELECT delivered_attempt FROM agent_messages WHERE id = ?", (push_id,)).fetchone()
                self.assertIsNone(row[0])
            finally:
                runtime.close()

    def test_acknowledged_steering_is_submitted_once_after_restart(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local")
            messages = json.loads((FIXTURES / "streaming/messages.json").read_text())
            user = messages[0]["info"]
            store.update_attempt(attempt_id, runtime="opencode", container="fleet-direct-test",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-test",
                                 opencode_turn_id=f"attempt-{attempt_id}-initial",
                                 opencode_user_id=user["id"],
                                 opencode_started_ms=user["time"]["created"] - 1)
            store.set_state(thread_id, "running")
            message_id = store.add_message(thread_id, "Finish the pending instruction")
            store.mark_delivered(message_id, attempt_id, via="steered")

            class Client:
                disposes = 0
                async def session_exists(self, _session_id):
                    return True
                async def messages(self, _session_id):
                    return messages
                async def session_status(self, _session_id):
                    return {"type": "idle"}
                async def dispose_instance(self):
                    self.disposes += 1
                async def aclose(self):
                    pass

            prompts = []
            async def run_prompt(_harness, prompt, _emit, **_kwargs):
                prompts.append(prompt.text)
                return TurnOutcome(success=True)

            client = Client()
            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=client), \
                     patch("fleet.opencode_harness.OpenCodeHarness.run_prompt", run_prompt):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "FINISHED":
                        time.sleep(0.05)
                self.assertEqual(prompts, ["Finish the pending instruction"])
                self.assertEqual(client.disposes, 1)
                self.assertEqual(store.attempt(attempt_id)["status"], "FINISHED")
                self.assertEqual(sum(row["event"]["type"] == "execution_complete"
                                     for row in store.events(thread_id)), 2)
            finally:
                runtime.close()

    def test_recovered_early_abort_disposes_then_submits_steering_once(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local", runtime="opencode")
            user = copy.deepcopy(json.loads((FIXTURES / "streaming/messages.json").read_text())[0])
            store.update_attempt(attempt_id, container="fleet-direct-test",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-test",
                                 opencode_turn_id=f"attempt-{attempt_id}-initial",
                                 opencode_user_id=user["info"]["id"],
                                 opencode_started_ms=user["info"]["time"]["created"] - 1)
            store.set_state(thread_id, "running")
            message_id = store.add_message(thread_id, "steer after abort")
            store.mark_delivered(message_id, attempt_id, via="steered")

            class Client:
                disposes = 0
                async def session_exists(self, _session_id):
                    return True
                async def messages(self, _session_id):
                    return [user]
                async def session_status(self, _session_id):
                    return {"type": "idle"}
                async def dispose_instance(self):
                    self.disposes += 1
                async def aclose(self):
                    pass

            client = Client()
            prompts = []
            async def run_prompt(_harness, prompt, _emit, **_kwargs):
                prompts.append(prompt.text)
                return TurnOutcome(success=True)
            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=client), \
                     patch("fleet.opencode_harness.OpenCodeHarness.run_prompt", run_prompt):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "FINISHED":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "FINISHED")
                self.assertEqual(client.disposes, 1)
                self.assertEqual(prompts, ["steer after abort"])
                self.assertEqual(sum(row["event"]["type"] == "execution_complete"
                                     for row in store.events(thread_id)), 2)
            finally:
                runtime.close()

    def test_recovered_message_aborted_error_resumes_queued_steering(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local", runtime="opencode")
            user = copy.deepcopy(json.loads((FIXTURES / "streaming/messages.json").read_text())[0])
            answer = {"info": {"id": "aborted", "role": "assistant", "parentID": user["info"]["id"],
                               "error": {"name": "MessageAbortedError", "message": "aborted"},
                               "time": {"created": user["info"]["time"]["created"] + 1,
                                        "completed": user["info"]["time"]["created"] + 2}}, "parts": []}
            store.update_attempt(attempt_id, container="fleet-direct-test", endpoint="http://127.0.0.1:4096",
                                 key="secret", conversation="ses-test",
                                 opencode_turn_id=f"attempt-{attempt_id}-initial",
                                 opencode_user_id=user["info"]["id"],
                                 opencode_started_ms=user["info"]["time"]["created"] - 1)
            store.set_state(thread_id, "running")
            message_id = store.add_message(thread_id, "steer after abort error")
            store.mark_delivered(message_id, attempt_id, via="steered")

            class Client:
                def __init__(self):
                    self.disposes = 0
                async def session_exists(self, _session_id):
                    return True
                async def messages(self, _session_id):
                    return [user, answer]
                async def session_status(self, _session_id):
                    return {"type": "idle"}
                async def dispose_instance(self):
                    self.disposes += 1
                async def aclose(self):
                    pass

            client = Client()
            prompts = []
            async def run_prompt(_harness, prompt, _emit, **_kwargs):
                prompts.append(prompt.text)
                return TurnOutcome(success=True)
            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=client), \
                     patch("fleet.opencode_harness.OpenCodeHarness.run_prompt", run_prompt):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "FINISHED":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "FINISHED")
                self.assertEqual(store.attempt(attempt_id)["container"], "fleet-direct-test")
                self.assertEqual(store.attempt(attempt_id)["conversation"], "ses-test")
                self.assertEqual(client.disposes, 1)
                self.assertEqual(prompts, ["steer after abort error"])
            finally:
                runtime.close()

    def test_existing_busy_turn_settles_once_without_a_new_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "vapula.db")
            thread_id = store.create_direct("local", "o/r", "answer")
            attempt_id = store.new_attempt(thread_id, "direct/test", root, "local")
            messages = json.loads((FIXTURES / "streaming/messages.json").read_text())
            user = messages[0]["info"]
            store.update_attempt(attempt_id, runtime="opencode", container="fleet-direct-test",
                                 endpoint="http://127.0.0.1:4096", key="secret", conversation="ses-test",
                                 opencode_turn_id=f"attempt-{attempt_id}-initial",
                                 opencode_user_id=user["id"],
                                 opencode_started_ms=user["time"]["created"] - 1)
            store.set_state(thread_id, "running")

            class Client:
                idle = False
                posts = 0
                lookups = 0

                async def session_exists(self, _session_id):
                    self.lookups += 1
                    if self.lookups == 1:
                        raise ConnectionError("transient API outage")
                    return True

                async def messages(self, _session_id):
                    return messages

                async def session_status(self, _session_id):
                    return None if self.idle else {"type": "busy"}

                async def post_prompt(self, *_args, **_kwargs):
                    self.posts += 1
                    raise AssertionError("recovery must not submit a prompt")

                async def aclose(self):
                    pass

            client = Client()
            runtime = OpenCodeRuntime(store)
            try:
                with patch("fleet.isolation.container_state", return_value="running"), \
                     patch("fleet.opencode_docker.OpenCodeDockerWorker.client", return_value=client):
                    runtime.recover_attempt(store.attempt(attempt_id))
                    time.sleep(0.1)
                    self.assertEqual(store.attempt(attempt_id)["status"], "")
                    client.idle = True
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "FINISHED":
                        time.sleep(0.05)
                self.assertEqual(store.attempt(attempt_id)["status"], "FINISHED")
                self.assertEqual(client.posts, 0)
                self.assertGreaterEqual(client.lookups, 2)
                events = [row["event"] for row in store.events(thread_id)]
                self.assertEqual(sum(event["type"] == "execution_complete" for event in events), 1)
                self.assertTrue(any(event["type"] == "token" for event in events))
            finally:
                runtime.close()


@unittest.skipUnless(os.environ.get("FLEET_TEST_OPENCODE_IMAGE") and
                     os.environ.get("FLEET_TEST_OLLAMA_URL"),
                     "real OpenCode worker and model endpoint are not configured")
class RealWorkerRestartTests(unittest.TestCase):
    def test_restart_keeps_the_container_and_one_original_prompt(self):
        """The actual Docker worker survives a controller runtime restart."""
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root) / "workspace"
            workspace.mkdir()
            isolation.make_worker_writable(workspace)
            store = Store(Path(root) / "vapula.db")
            cfg = Config((Contact("local", "Local", "local", None, ("direct",)),),
                         ("o/r",), config.hash_password("test-password"))
            app = server.App(cfg, store, MagicMock(), wake=threading.Event(), ui_dir=None)
            status, headers, _ = app.handle("POST", "/login", {"Content-Type": "application/json"},
                                            b'{"password":"test-password"}')
            self.assertEqual(status, 200)
            status, _, body = app.handle("POST", "/api/contacts/local/threads",
                                         {"Content-Type": "application/json",
                                          "Cookie": headers["Set-Cookie"].split(";", 1)[0]},
                                         b'{"repo":"o/r","instruction":"answer"}')
            self.assertEqual(status, 201)
            thread_id = json.loads(body)["id"]
            attempt_id = store.new_attempt(thread_id, "direct/test", str(workspace), "local")
            model = os.environ.get("FLEET_TEST_OLLAMA_MODEL", "test-local-model")
            name = "fleet-direct-restarttest"
            runtime = OpenCodeRuntime(store, model=model, base_url=os.environ["FLEET_TEST_OLLAMA_URL"],
                                      image=os.environ["FLEET_TEST_OPENCODE_IMAGE"], network="bridge")
            restarted = None
            worker = None
            try:
                worker = runtime.launch(str(workspace), name)
                store.update_attempt(attempt_id, runtime="opencode", container=worker.container,
                                     endpoint=worker.endpoint, key=worker.key,
                                     conversation=worker.conversation, model=model)
                store.set_state(thread_id, "running")
                runtime.start_turn(store.attempt(attempt_id),
                                   "Reply with 30 numbered lines. Each line should say exactly LINE and its number.")
                deadline = time.monotonic() + 45
                async def user_messages():
                    client = OpenCodeClient(worker.endpoint, username="opencode", password=worker.key)
                    try:
                        rows = await client.messages(worker.conversation)
                        return [row for row in rows if (row.get("info") or {}).get("role") == "user"
                                and not any(part.get("synthetic") or part.get("type") == "compaction"
                                            for part in row.get("parts") or [])]
                    finally:
                        await client.aclose()
                while time.monotonic() < deadline:
                    if store.attempt(attempt_id)["opencode_user_id"] and asyncio.run(user_messages()):
                        break
                    time.sleep(0.1)
                else:
                    self.fail("OpenCode did not accept the original prompt")
                self.assertEqual(store.attempt(attempt_id)["status"], "", "turn finished before restart")
                runtime.close()
                runtime = None
                self.assertEqual(isolation.container_state(name), "running")
                restarted = OpenCodeRuntime(store, model=model, base_url=os.environ["FLEET_TEST_OLLAMA_URL"],
                                            image=os.environ["FLEET_TEST_OPENCODE_IMAGE"], network="bridge")
                controller = engine.Engine(store, cfg, MagicMock(), MagicMock(), workspace_root=Path(root),
                                           token="test-token", opencode_runtime=restarted)
                controller.recover()
                deadline = time.monotonic() + 180
                while time.monotonic() < deadline and store.attempt(attempt_id)["status"] != "FINISHED":
                    time.sleep(0.5)
                self.assertEqual(store.attempt(attempt_id)["status"], "FINISHED")
                self.assertEqual(store.attempt(attempt_id)["container"], name)
                self.assertEqual(sum(row["event"]["type"] == "execution_complete"
                                     for row in store.events(thread_id)), 1)
                self.assertEqual(len(asyncio.run(user_messages())), 1)
                self.assertIn("LINE", " ".join(row["event"].get("content", "")
                                                 for row in store.events(thread_id)
                                                 if row["event"]["type"] == "token"))
            finally:
                if restarted is not None:
                    if worker is not None:
                        restarted.stop(store.attempt(attempt_id))
                    restarted.close()
                if runtime is not None:
                    if worker is not None:
                        runtime.stop(store.attempt(attempt_id))
                    runtime.close()


if __name__ == "__main__":
    unittest.main()
