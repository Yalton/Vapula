"""Direct-task launch: queued -> starting -> running."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import launch as launch_mod
from fleet.isolation import Worker
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),
              Contact("claude", "Claude", "frontier", "claude", ("direct",))),
             ("o/r",), "x:y", 1)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("local", "")
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap,
                                 workspace_root=Path(self.dir.name), token="T")

    def tearDown(self):
        self.dir.cleanup()

    def launch(self, tid, worker=Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")):
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.step(self.store.thread(tid))
        return prep, start

    def test_queued_thread_launches_on_integration(self):
        tid = self.store.create_direct("local", "o/r", "add a --verbose flag")
        prep, start = self.launch(tid)
        self.git.ensure_branch.assert_called_once_with("o/r", "integration")
        self.assertEqual(prep.call_args.args[2], f"direct/{tid}")
        self.assertEqual(prep.call_args.kwargs["source"], "integration")
        self.assertIn("add a --verbose flag", start.call_args.args[1])
        self.assertEqual(start.call_args.args[2], "local")
        thread, attempt = self.store.thread(tid), self.store.current_attempt(tid)
        self.assertEqual(thread["state"], "running")
        self.assertEqual((attempt["container"], attempt["conversation"], attempt["starting_sha"]),
                         ("fleet-direct-0123456789abcdef", "conv", "sha0"))

    def test_existing_repo_keeps_its_own_caps_and_verification(self):
        custom = dict(SETTINGS, verify_command="make check", broker_budget=10**8,
                      broker_deadline_seconds=10**6)
        self.git.settings.return_value = custom
        tid = self.store.create_direct("local", "o/r", "x")
        _, start = self.launch(tid)
        self.assertEqual(start.call_args.kwargs["settings"], custom)
        self.assertIn("make check", start.call_args.args[1])

    def test_capacity_refusal_keeps_thread_queued_with_reason(self):
        self.cap.decide.return_value = (None, "claude at 5h 92%")
        tid = self.store.create_direct("claude", "o/r", "x")
        _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("queued", "claude at 5h 92%"))

    def test_worker_limit_holds_thread(self):
        first = self.store.create_direct("local", "o/r", "a")
        self.launch(first)
        second = self.store.create_direct("local", "o/r", "b")
        _, start = self.launch(second)
        start.assert_not_called()
        self.assertIn("direct worker limit", self.store.thread(second)["reason"])

    def test_launch_failure_requeues_and_revokes(self):
        tid = self.store.create_direct("claude", "o/r", "x")
        self.cap.decide.return_value = ("claude", "")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", side_effect=RuntimeError("broker down")), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(tid))
        stop.assert_called_once_with("fleet-direct-0123456789abcdef")
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("broker down", thread["reason"])
        self.assertIsNotNone(self.store.current_attempt(tid)["finished_at"])

    def fail_launches(self, eng, tid, times, gap):
        clock = [1000.0]
        eng.clock = lambda: clock[0]
        with patch("fleet.recovery.prepare", side_effect=RuntimeError("clone failed: bad ref")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.launch.stop_and_revoke"):
            for _ in range(times):
                eng.step(self.store.thread(tid))
                clock[0] += gap

    def test_an_always_failing_launch_stalls_with_its_last_reason(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES, gap=engine.GIVE_UP_AFTER_SECONDS / 4)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "stalled")
        self.assertIn(f"gave up after {engine.MAX_STEP_FAILURES} failed launches", thread["reason"])
        self.assertIn("bad ref", thread["reason"])

    def test_launch_failures_inside_the_window_keep_the_thread_queued(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES * 2, gap=10)
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def test_a_successful_launch_resets_the_launch_failure_count(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES - 1, gap=engine.GIVE_UP_AFTER_SECONDS)
        with patch("fleet.isolation.running_containers", return_value=set()):
            self.launch(tid)
        self.assertEqual(self.store.thread(tid)["state"], "running")
        self.assertNotIn(tid, self.eng._launch_failures)

    def test_a_retry_after_giving_up_counts_launches_afresh(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES, gap=engine.GIVE_UP_AFTER_SECONDS)
        self.assertEqual(self.store.thread(tid)["state"], "stalled")
        self.eng.retry(tid)
        self.eng._start_follow_ups()
        self.fail_launches(self.eng, tid, 1, gap=0)
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def test_token_never_reaches_reason_detail_or_stderr(self):
        import contextlib
        import io
        eng = engine.Engine(self.store, CFG, self.git, self.cap,
                            workspace_root=Path(self.dir.name), token="ghp_secret123")
        tid = self.store.create_direct("local", "o/r", "x")
        err = io.StringIO()
        with patch("fleet.recovery.prepare",
                   side_effect=RuntimeError("clone https://u:ghp_secret123@g/o/r.git failed")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.stop_and_revoke",
                   side_effect=RuntimeError("stop ghp_secret123 failed")), \
             contextlib.redirect_stderr(err):
            eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        for text in (thread["reason"], self.store.current_attempt(tid)["detail"], err.getvalue()):
            self.assertNotIn("ghp_secret123", text)
        self.assertIn("[redacted]", thread["reason"])

    def test_failed_cleanup_is_recorded_and_container_kept(self):
        tid = self.store.create_direct("local", "o/r", "x")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", side_effect=RuntimeError("broker down")), \
             patch("fleet.launch.stop_and_revoke", side_effect=launch_mod.StopFailed("docker hung")):
            self.eng.step(self.store.thread(tid))
        thread, attempt = self.store.thread(tid), self.store.current_attempt(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("cleanup failed", thread["reason"])
        self.assertIn("cleanup failed: docker hung", attempt["detail"])
        self.assertEqual(attempt["container"], "fleet-direct-0123456789abcdef")
        self.assertIsNotNone(attempt["finished_at"])

    def test_thread_waits_while_old_container_runs_then_launches(self):
        tid = self.store.create_direct("local", "o/r", "x")
        old = "fleet-direct-0123456789abcdef"
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, container=old, finished_at="2026-01-01T00:00:00Z")
        with patch("fleet.isolation.running_containers", return_value={old}):
            _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertEqual(thread["reason"], f"waiting for cleanup of {old}")
        with patch("fleet.isolation.running_containers", return_value=set()):
            _, start = self.launch(tid)
        start.assert_called_once()
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_pending_messages_go_into_the_first_prompt(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_message(tid, "also update the README")
        _, start = self.launch(tid)
        self.assertIn("also update the README", start.call_args.args[1])
        self.assertEqual(self.store.pending_messages(tid), [])

    def test_a_repository_gone_from_gitea_fails_the_thread(self):
        from messenger.gitea import GiteaError
        tid = self.store.create_direct("local", "o/r", "x")
        self.git.ensure_branch.side_effect = GiteaError(404, "GET /repos/o/r: not found")
        self.git.repo_exists.return_value = False
        _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]),
                         ("failed", "repository o/r no longer exists in Gitea"))
        self.assertIsNone(self.store.current_attempt(tid))

    def test_a_404_for_an_existing_repository_is_an_ordinary_error(self):
        from messenger.gitea import GiteaError
        tid = self.store.create_direct("local", "o/r", "x")
        self.git.ensure_branch.side_effect = GiteaError(404, "POST branches: no default branch")
        self.git.repo_exists.return_value = True
        self.launch(tid)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("no default branch", thread["reason"])

    def test_a_waiting_thread_is_not_rewritten_every_tick(self):
        self.cap.decide.return_value = (None, "claude at 5h 92%")
        tid = self.store.create_direct("claude", "o/r", "x")
        self.launch(tid)
        version = self.store.thread(tid)["version"]
        self.launch(tid)
        self.launch(tid)
        self.assertEqual(self.store.thread(tid)["version"], version)
        self.cap.decide.return_value = (None, "claude at 5h 95%")
        self.launch(tid)
        self.assertEqual(self.store.thread(tid)["reason"], "claude at 5h 95%")

    def test_unknown_contact_fails_thread(self):
        tid = self.store.create_direct("ghost", "o/r", "x")
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "failed")

    def test_prompt_forbids_questions(self):
        from messenger import prompts
        text = prompts.direct_prompt(repo="o/r", instruction="do X", follow_ups=["and Y"],
                                     verify_command="make test")
        self.assertIn("Never ask", text)
        self.assertIn(".fleet-assumptions.md", text)
        self.assertIn("and Y", text)
        self.assertIn("make test", text)
