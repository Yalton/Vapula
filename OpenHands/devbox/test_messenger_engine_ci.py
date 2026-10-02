"""Direct-task CI, merge, steering, follow-ups, restart recovery, orphans."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)


class CiTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = {"integration_branch": "integration", "verify_command": "t"}
        # The fake PR below was created at 2026-10-02T00:00:00Z; start the clock there.
        self.clock = [datetime(2026, 10, 2, tzinfo=timezone.utc).timestamp()]
        cap = MagicMock()
        cap.decide.return_value = (None, "held for test")  # follow-ups stay queued
        self.eng = engine.Engine(self.store, CFG, self.git, cap, workspace_root=self.root,
                                 token="T", clock=lambda: self.clock[0])
        self.tid = self.store.create_direct("local", "o/r", "add flag")
        self.aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.store.update_attempt(self.aid, stage="pr", commit_sha="c0ffee", finished_at="t")
        self.store.set_state(self.tid, "awaiting-ci", pr_number=9)

    def tearDown(self):
        self.dir.cleanup()

    def pull(self, **extra):
        base = {"number": 9, "merged": False, "state": "open", "mergeable": True,
                "head": {"sha": "c0ffee"}, "created_at": "2026-10-02T00:00:00Z"}
        base.update(extra)
        self.git.pull.return_value = base

    def test_green_pull_is_merged(self):
        self.pull()
        self.git.check_state.return_value = "green"
        self.eng.step(self.store.thread(self.tid))
        self.git.merge.assert_called_once_with("o/r", 9)
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_pull_merged_elsewhere_counts_as_merged(self):
        self.pull(merged=True, state="closed")
        self.eng.step(self.store.thread(self.tid))
        self.git.merge.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_red_or_conflicting_pull_stalls_without_retry(self):
        self.pull()
        self.git.check_state.return_value = "red"
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("stalled", 0))
        self.assertIn("CI", thread["reason"])
        self.store.set_state(self.tid, "awaiting-ci", pr_number=9)
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        self.eng.step(self.store.thread(self.tid))
        self.assertIn("conflict", self.store.thread(self.tid)["reason"])

    def test_no_checks_waits_then_stalls_after_30_minutes(self):
        self.pull()
        self.git.check_state.return_value = "none"
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.clock[0] += engine.NO_CHECKS_SECONDS + 1
        self.eng.step(self.store.thread(self.tid))
        self.assertIn("no CI checks", self.store.thread(self.tid)["reason"])

    def test_message_while_running_goes_to_worker(self):
        self.store.set_state(self.tid, "running")
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", finished_at=None)
        with patch("messenger.worker_events.send_message") as send:
            self.assertEqual(self.eng.post_message(self.tid, "use pytest"), "delivered")
        self.assertEqual(send.call_args.args[1], "use pytest")
        self.assertEqual(self.store.pending_messages(self.tid), [])

    def test_send_failure_leaves_message_pending_and_returns_queued(self):
        self.store.set_state(self.tid, "running")
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", finished_at=None)
        with patch("messenger.worker_events.send_message", side_effect=RuntimeError("down T")):
            result = self.eng.post_message(self.tid, "use pytest")
        self.assertEqual(result, "queued")
        self.assertEqual(len(self.store.pending_messages(self.tid)), 1)

    def test_message_during_awaiting_ci_becomes_follow_up_after_merge(self):
        with patch("messenger.worker_events.send_message") as send:
            self.eng.post_message(self.tid, "also add docs")
        send.assert_not_called()
        self.pull()
        self.git.check_state.return_value = "green"
        self.eng.tick()  # merges
        self.eng.tick()  # pending message -> follow-up queued
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["followups"]), ("queued", 1))
        self.assertEqual(self.eng._branch(thread), f"direct/{self.tid}-2")

    def test_message_on_stalled_thread_requeues_it(self):
        self.store.set_state(self.tid, "stalled", "CI failed")
        self.eng.post_message(self.tid, "try again with a smaller change")
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")

    def test_message_rules(self):
        self.store.upsert_ticket("t-x", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-worker-x", started_at="s", stopped_at=None)
        with self.assertRaises(PermissionError):
            self.eng.post_message("t-x", "hi")
        with self.assertRaises(ValueError):
            self.eng.post_message(self.tid, "x" * 8001)
        with self.assertRaises(ValueError):
            self.eng.post_message(self.tid, "   ")

    def test_retry_with_pr_uses_fresh_branch_and_closes_old_pull(self):
        self.store.set_state(self.tid, "stalled", "CI failed")
        self.git.close_pull.side_effect = RuntimeError("boom T")  # must not block the requeue
        self.eng.retry(self.tid)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["followups"]), ("queued", 1))
        self.assertEqual((thread["pr_number"], thread["pr_url"]), (None, None))
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 9))
        self.assertIn(self.tid, self.git.close_pull.call_args.args[2])
        self.assertEqual(self.eng._branch(thread), f"direct/{self.tid}-2")

    def test_message_on_stalled_pr_thread_gets_fresh_branch(self):
        self.store.set_state(self.tid, "stalled", "CI failed", pr_number=9)
        self.eng.post_message(self.tid, "again")
        self.eng.tick()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["followups"], thread["pr_number"]), (1, None))
        self.git.close_pull.assert_called_once()

    def test_post_message_waits_for_engine_lock(self):
        import threading
        done = threading.Event()
        self.eng.lock.acquire()
        worker = threading.Thread(target=lambda: (self.eng.post_message(self.tid, "hi"), done.set()))
        worker.start()
        self.assertFalse(done.wait(0.3))
        self.eng.lock.release()
        worker.join(5)
        self.assertTrue(done.is_set())

    def test_retry_moves_stalled_to_queued(self):
        self.store.set_state(self.tid, "stalled", "CI failed", pr_number=None)
        self.eng.retry(self.tid)
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")
        self.assertEqual(self.store.thread(self.tid)["followups"], 0)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = {"integration_branch": "integration", "verify_command": "t"}
        self.git.open_pull.return_value = {"number": 5, "html_url": "u"}
        cap = MagicMock()
        cap.decide.return_value = (None, "held for test")
        self.eng = engine.Engine(self.store, CFG, self.git, cap, workspace_root=self.root, token="T")

    def tearDown(self):
        self.dir.cleanup()

    def test_starting_without_container_goes_back_to_queue(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.set_state(tid, "starting")
        self.eng.recover()
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        self.assertIsNotNone(self.store.current_attempt(tid)["finished_at"])

    def test_starting_with_container_is_watched_as_running(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c")
        self.store.set_state(tid, "starting")
        self.eng.recover()
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_starting_with_half_recorded_container_is_interrupted_and_kept_for_reaping(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-half")  # no endpoint/conversation
        self.store.set_state(tid, "starting")
        self.eng.recover()
        attempt = self.store.attempt(aid)
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        self.assertEqual((attempt["status"], attempt["container"]), ("interrupted", "fleet-direct-half"))
        self.assertIsNotNone(attempt["finished_at"])

    def test_resume_publishing_after_push_opens_pr_without_repushing(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(self.root / "w"), "local")
        self.store.update_attempt(aid, stage="pushed", commit_sha="c0ffee", finished_at="t")
        self.store.set_state(tid, "publishing")
        with patch("fleet.recovery.push") as push, patch("fleet.recovery.import_candidate") as imp:
            self.eng.recover()
            self.eng.tick()
        push.assert_not_called()
        imp.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "awaiting-ci")

    def test_orphan_direct_containers_are_stopped(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-live")
        with patch("fleet.isolation.running_containers",
                   return_value={"fleet-direct-live", "fleet-direct-orphan"}) as listed, \
             patch("fleet.launch.stop_and_revoke") as stop:
            stopped = self.eng.reap_orphans()
        listed.assert_called_once_with("fleet-direct-")
        stop.assert_called_once_with("fleet-direct-orphan")
        self.assertEqual(stopped, ["fleet-direct-orphan"])

    def test_finished_attempts_running_container_is_reaped(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-done", finished_at="t")
        with patch("fleet.isolation.running_containers", return_value={"fleet-direct-done"}), \
             patch("fleet.launch.stop_and_revoke") as stop:
            stopped = self.eng.reap_orphans()
        stop.assert_called_once_with("fleet-direct-done")
        self.assertEqual(stopped, ["fleet-direct-done"])
