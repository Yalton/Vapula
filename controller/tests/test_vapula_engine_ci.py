"""Direct-task CI, merge, steering, follow-ups, restart recovery, orphans."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
import fleet_test_guard
from fleet.isolation import Worker
from vapula import engine
from vapula.config import Config, Contact
from settings_fixture import EngineConfig
from vapula.store import Store

# Reaping must never read the developer's real unconfirmed-container state.
_STATE_TMP = tempfile.TemporaryDirectory()
os.environ["FLEET_OPENCODE_UNCONFIRMED"] = os.path.join(_STATE_TMP.name, "opencode-unconfirmed.json")

CFG = EngineConfig((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y")


def setUpModule():
    # Recovery stops fixture containers; never let them reach the host's docker.
    fleet_test_guard.install(unittest.addModuleCleanup)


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
        self.git.merge.assert_called_once_with("o/r", 9, head="c0ffee")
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

    def test_conflict_stalls_only_when_the_same_head_stays_unmergeable(self):
        self.git.check_state.return_value = "green"
        self.pull(mergeable=False)
        self.eng.step(self.store.thread(self.tid))  # Gitea may still be checking
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["reason"]),
                         ("awaiting-ci", "waiting for Gitea to confirm mergeability"))
        self.clock[0] += 60
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.pull(mergeable=False, head={"sha": "newhead"})  # a new head starts over
        self.clock[0] += engine.MERGEABILITY_CONFIRM_SECONDS
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.clock[0] += engine.MERGEABILITY_CONFIRM_SECONDS
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("stalled", 0))
        self.assertIn("conflict", thread["reason"])
        self.git.merge.assert_not_called()

    def test_a_transient_unmergeable_report_then_merges(self):
        self.git.check_state.return_value = "green"
        self.pull(mergeable=False)
        self.eng.step(self.store.thread(self.tid))
        self.pull(mergeable=True)
        self.eng.step(self.store.thread(self.tid))
        self.git.merge.assert_called_once_with("o/r", 9, head="c0ffee")
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_no_checks_waits_then_stalls_after_30_minutes(self):
        self.pull()
        self.git.check_state.return_value = "none"
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.clock[0] += engine.NO_CHECKS_SECONDS + 1
        self.eng.step(self.store.thread(self.tid))
        self.assertIn("no CI checks", self.store.thread(self.tid)["reason"])

    def test_no_workflows_finishes_to_owner_inbox_instead_of_stalling(self):
        self.pull(base={"ref": "main", "repo": {"has_actions": True}}, html_url="https://g/o/r/pulls/9")
        self.git.check_state.return_value = "none"
        self.git.has_workflows.return_value = False
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "done")
        self.assertIn("no CI checks configured", thread["reason"])
        self.git.merge.assert_not_called()

    def test_actions_disabled_finishes_to_owner_inbox_without_workflow_lookup(self):
        self.pull(base={"ref": "main", "repo": {"has_actions": False}}, html_url="https://g/o/r/pulls/9")
        self.git.check_state.return_value = "none"
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "done")
        self.assertIn("no CI checks configured", thread["reason"])
        self.git.has_workflows.assert_not_called()
        self.git.merge.assert_not_called()

    def make_running(self):
        self.store.set_state(self.tid, "running")
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", finished_at=None, runtime="opencode-worker")

    def run_step(self, status=None, send=None):
        with patch("fleet.isolation.terminal_status", return_value=status), \
             patch("vapula.worker_events.send_message", side_effect=send) as sent, \
             patch("vapula.worker_events.fetch_events", return_value=[]), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(self.tid))
        return sent

    def test_message_while_running_is_sent_on_the_next_tick(self):
        self.make_running()
        with patch("vapula.worker_events.send_message") as send:
            self.assertEqual(self.eng.post_message(self.tid, "use pytest"), "queued")
        send.assert_not_called()  # never from the HTTP thread
        sent = self.run_step()
        self.assertEqual(sent.call_args.args[1], "use pytest")
        self.assertEqual(self.store.pending_messages(self.tid), [])
        self.assertEqual(self.store.messages(self.tid)[0]["attempt_id"], self.aid)

    def test_send_failure_leaves_message_pending_for_the_next_tick(self):
        self.make_running()
        self.eng.post_message(self.tid, "use pytest")
        self.eng.post_message(self.tid, "and docs")
        sent = self.run_step(send=RuntimeError("down T"))
        self.assertEqual(sent.call_count, 1)  # order kept: stop at the first failure
        self.assertEqual(len(self.store.pending_messages(self.tid)), 2)
        self.assertEqual(self.store.thread(self.tid)["state"], "running")
        self.run_step()
        self.assertEqual(self.store.pending_messages(self.tid), [])

    def test_a_terminal_worker_is_never_sent_a_message(self):
        self.make_running()
        self.eng.post_message(self.tid, "too late")
        sent = self.run_step(status="FINISHED")
        sent.assert_not_called()
        self.assertEqual(len(self.store.pending_messages(self.tid)), 1)  # becomes a follow-up
        self.assertEqual(self.store.thread(self.tid)["state"], "publishing")

    def test_message_during_awaiting_ci_becomes_follow_up_after_merge(self):
        with patch("vapula.worker_events.send_message") as send:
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
        self.git.close_pull.assert_not_called()  # the engine thread closes it
        self.eng.tick()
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

    def blocked_call(self, call):
        """Run *call* on another thread while this one holds Engine.lock."""
        import threading
        done = threading.Event()
        with self.eng.lock:
            worker = threading.Thread(target=lambda: (call(), done.set()))
            worker.start()
            # Generous: a call that needs the lock never finishes here, while
            # one that does not can still take seconds on a disk-starved runner.
            finished = done.wait(15)
        worker.join(5)
        return finished

    def test_post_message_returns_while_the_engine_holds_its_lock(self):
        import threading
        self.eng.wake = threading.Event()
        self.make_running()
        self.assertTrue(self.blocked_call(lambda: self.eng.post_message(self.tid, "hi")))
        self.assertTrue(self.eng.wake.is_set())
        self.assertEqual(len(self.store.pending_messages(self.tid)), 1)

    def test_retry_returns_while_the_engine_holds_its_lock(self):
        self.store.set_state(self.tid, "stalled", "CI failed", pr_number=None)
        self.assertTrue(self.blocked_call(lambda: self.eng.retry(self.tid)))
        self.git.close_pull.assert_not_called()

    def test_retry_moves_stalled_to_queued(self):
        self.store.set_state(self.tid, "stalled", "CI failed", pr_number=None)
        self.eng.retry(self.tid)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["reason"]), ("stalled", "retry requested"))
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")
        self.assertEqual(self.store.thread(self.tid)["followups"], 0)

    def test_stop_ends_worker_before_terminal_state_and_retry_resumes(self):
        self.make_running()
        with patch("fleet.launch.stop_and_revoke") as stopped, \
             patch("vapula.worker_events.fetch_events", return_value=[]), \
             patch("fleet.isolation.reclaim_candidate"):
            self.eng.stop(self.tid)
        self.assertEqual(stopped.call_args.args, ("fleet-direct-a",))
        self.assertTrue(stopped.call_args.kwargs["require_revoke"])
        self.assertEqual(self.store.attempt(self.aid)["status"], "stopped")
        self.assertEqual(self.store.thread(self.tid)["state"], "stopped")
        self.assertEqual(self.store.thread(self.tid)["pr_number"], 9)
        self.assertFalse(any(t["id"] == self.tid for t in self.store.open_direct()))
        self.eng.retry(self.tid)
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")

    def test_only_a_message_after_stop_resumes_the_chat(self):
        self.store.add_message(self.tid, "sent before Stop")
        self.eng.stop(self.tid)
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["state"], "stopped")
        self.eng.post_message(self.tid, "sent after Stop")
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")

    def test_failed_worker_stop_keeps_chat_running(self):
        self.make_running()
        with patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("docker unavailable")), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "docker unavailable"):
                self.eng.stop(self.tid)
        self.assertEqual(self.store.thread(self.tid)["state"], "running")
        self.assertIsNone(self.store.attempt(self.aid)["finished_at"])

    def test_finished_launch_with_live_container_must_be_cleaned_before_stop_or_delete(self):
        self.store.update_attempt(self.aid, container="fleet-direct-leftover", status="launch-failed")
        workdir = self.root / "w"
        workdir.mkdir()
        self.store.set_state(self.tid, "queued")
        with patch("fleet.isolation.container_state", return_value="running"), \
             patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("docker unavailable")):
            with self.assertRaisesRegex(RuntimeError, "docker unavailable"):
                self.eng.stop(self.tid)
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")
        self.assertEqual(self.store.attempt(self.aid)["cleanup_done"], 0)
        self.store.set_state(self.tid, "stalled")
        with patch("fleet.isolation.container_states", return_value={"fleet-direct-leftover": "running"}), \
             patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("docker unavailable")):
            with self.assertRaisesRegex(RuntimeError, "docker unavailable"):
                self.eng.delete(self.tid)
        self.assertTrue(workdir.exists())
        self.assertIsNotNone(self.store.attempt(self.aid))
        with patch("fleet.isolation.container_states", return_value={"fleet-direct-leftover": "running"}), \
             patch("fleet.launch.stop_and_revoke") as stopped:
            self.eng.delete(self.tid)
        self.assertTrue(stopped.call_args.kwargs["require_revoke"])
        self.assertIsNone(self.store.thread(self.tid))
        self.assertFalse(workdir.exists())

    def test_stop_retries_failed_grant_revocation(self):
        self.make_running()
        with patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("broker unavailable")), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "broker unavailable"):
                self.eng.stop(self.tid)
        self.assertEqual(self.store.thread(self.tid)["state"], "running")
        self.assertEqual(self.store.attempt(self.aid)["cleanup_done"], 0)
        with patch("fleet.launch.stop_and_revoke"), \
             patch("vapula.worker_events.fetch_events", return_value=[]), \
             patch("fleet.isolation.reclaim_candidate"):
            self.eng.stop(self.tid)
        self.assertEqual(self.store.attempt(self.aid)["cleanup_done"], 1)
        self.assertEqual(self.store.thread(self.tid)["state"], "stopped")

    def test_workspace_reclaim_failure_does_not_restart_stopped_worker(self):
        self.make_running()
        with patch("fleet.launch.stop_and_revoke") as stopped, \
             patch("vapula.worker_events.fetch_events", return_value=[]), \
             patch("fleet.isolation.reclaim_candidate", side_effect=OSError("permission")):
            self.eng.stop(self.tid)
        self.assertEqual(stopped.call_args.args, ("fleet-direct-a",))
        self.assertTrue(stopped.call_args.kwargs["require_revoke"])
        self.assertEqual(self.store.thread(self.tid)["state"], "stopped")
        self.assertIsNotNone(self.store.attempt(self.aid)["finished_at"])

    def test_delete_removes_only_the_terminal_chats_local_state(self):
        workdir = self.root / f"o-r-{self.tid}-1"
        workdir.mkdir()
        (workdir / "work.txt").write_text("work")
        (self.root / f"{workdir.name}-controller").mkdir()
        for suffix in (".pr-body.md", ".repo-request.json"):
            (self.root / f"{workdir.name}-controller{suffix}").write_text("private")
        (self.root / f"{workdir.name}.claude-state").mkdir()
        (self.root / f"{self.tid}-1-thread.tmp").mkdir()
        outside = self.root / "another-chat"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        (workdir / "link").symlink_to(outside, target_is_directory=True)
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE attempts SET workspace = ? WHERE id = ?", (str(workdir), self.aid))
        self.store.add_message(self.tid, "remember this")
        self.store.add_events(self.tid, [{"id": "event-1", "type": "text"}])
        self.store.set_state(self.tid, "stopped")
        self.eng.delete(self.tid)
        self.assertIsNone(self.store.thread(self.tid))
        self.assertEqual(self.store.attempts(self.tid), [])
        self.assertEqual(self.store.messages(self.tid), [])
        self.assertEqual(self.store.events(self.tid), [])
        self.assertFalse(workdir.exists())
        self.assertFalse((self.root / f"{workdir.name}-controller").exists())
        self.assertFalse((self.root / f"{workdir.name}-controller.pr-body.md").exists())
        self.assertFalse((self.root / f"{workdir.name}-controller.repo-request.json").exists())
        self.assertFalse((self.root / f"{workdir.name}.claude-state").exists())
        self.assertFalse((self.root / f"{self.tid}-1-thread.tmp").exists())
        self.assertEqual((outside / "keep.txt").read_text(), "keep")
        self.git.close_pull.assert_not_called()

    def ended(self, state, days):
        """Put the chat in *state*, last changed *days* before the engine's clock."""
        self.store.set_state(self.tid, state)
        changed = datetime(2026, 10, 2, tzinfo=timezone.utc) - timedelta(days=days)
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE threads SET updated_at = ? WHERE id = ?",
                       (changed.isoformat(timespec="seconds"), self.tid))

    def checkouts(self):
        workdir = self.root / f"o-r-{self.tid}-1"
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE attempts SET workspace = ? WHERE id = ?", (str(workdir), self.aid))
        made = [workdir, self.root / f"{workdir.name}-controller", self.root / f"{self.tid}-1-thread"]
        for path in made:
            path.mkdir()
            (path / "work.txt").write_text("work")
        made.append(self.root / f"{workdir.name}-controller.pr-body.md")
        made[-1].write_text("body")
        return made

    def test_checkouts_of_a_chat_merged_over_a_week_ago_are_removed_and_the_chat_kept(self):
        self.store.add_message(self.tid, "remember this")
        other = self.root / "another-chat"
        other.mkdir()
        for state in ("merged", "failed"):
            with self.subTest(state=state):
                made = self.checkouts()
                self.ended(state, days=8)
                self.assertEqual(self.eng.prune_workspaces(), [self.tid])
                for path in made:
                    self.assertFalse(path.exists(), path)
                self.assertTrue(other.exists())
                self.assertEqual(self.store.thread(self.tid)["state"], state)
                self.assertEqual(len(self.store.messages(self.tid)), 1)
                self.assertEqual(len(self.store.attempts(self.tid)), 1)
                self.assertEqual(self.eng.prune_workspaces(), [])  # nothing left to remove

    def test_recent_and_running_chats_keep_their_checkouts(self):
        for state, days in (("done", 0), ("merged", 0), ("failed", 0), ("stopped", 0),
                            ("stalled", 6), ("running", 30)):
            with self.subTest(state=state, days=days):
                made = self.checkouts()
                self.ended(state, days)
                self.assertEqual(self.eng.prune_workspaces(), [])
                for path in made:
                    self.assertTrue(path.exists(), path)
                    shutil.rmtree(path) if path.is_dir() else path.unlink()

    def test_finished_and_stopped_chats_prune_after_one_day_and_clean_review_side_files(self):
        for state in ("done", "merged", "failed", "stopped"):
            with self.subTest(state=state):
                made = self.checkouts()
                thread_repo = self.root / f"{self.tid}-1-thread"
                side_files = [
                    self.root / f"{thread_repo.name}.review-contracts.json",
                    self.root / f"{thread_repo.name}.review-1.json",
                    self.root / f"{thread_repo.name}.worker-evidence.bead-1",
                ]
                for sf in side_files:
                    sf.write_text("{}")
                    made.append(sf)
                self.ended(state, days=2)
                self.assertEqual(self.eng.prune_workspaces(), [self.tid])
                for path in made:
                    self.assertFalse(path.exists(), path)
                self.assertEqual(self.eng.prune_workspaces(), [])

    def test_stopped_chat_checkouts_and_repair_base_are_removed_after_grace_period(self):
        made = self.checkouts()
        workdir = Path(self.store.attempt(self.aid)["workspace"])
        repair_base = self.root / f"{workdir.name}-controller-repair-base"
        thread_repair_base = self.root / f"{self.tid}-1-thread-repair-base"
        wip = self.root / f"{workdir.name}-wip"
        for extra in (repair_base, thread_repair_base, wip):
            extra.mkdir()
            (extra / "x.txt").write_text("x")
            made.append(extra)
        self.ended("stopped", days=8)
        self.assertEqual(self.eng.prune_workspaces(), [self.tid])
        for path in made:
            self.assertFalse(path.exists(), path)
        self.assertEqual(self.eng.prune_workspaces(), [])

    def test_stalled_direct_chat_keeps_only_newest_workspace_for_resume(self):
        old_dir = self.root / f"o-r-{self.tid}-1-old"
        new_dir = self.root / f"o-r-{self.tid}-1-new"
        review_dir = self.root / f"{new_dir.name}-controller-publication-review-1"
        repair_dir = self.root / f"{new_dir.name}-controller-publication-repair-1"
        repair_base = self.root / f"{new_dir.name}-controller-repair-base"
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE attempts SET workspace = ? WHERE id = ?", (str(old_dir), self.aid))
        new_id = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(new_dir), "local")
        self.store.update_attempt(new_id, finished_at="t")
        rev_id = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(review_dir), "local",
                                        role="publication-review", continuation_of=new_id)
        self.store.update_attempt(rev_id, finished_at="t")
        rep_id = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(repair_dir), "local",
                                        role="publication-repair", continuation_of=new_id)
        self.store.update_attempt(rep_id, finished_at="t")
        pruned_dirs = [old_dir, self.root / f"{old_dir.name}-controller",
                       self.root / f"{new_dir.name}-controller", repair_base, review_dir, repair_dir]
        for path in [new_dir, *pruned_dirs]:
            path.mkdir()
            (path / "work.txt").write_text("work")
        self.ended("stalled", days=8)
        self.assertEqual(self.eng.prune_workspaces(), [self.tid])
        self.assertTrue(new_dir.exists())
        for path in pruned_dirs:
            self.assertFalse(path.exists(), path)
        # Second sweep sees only the kept workspace and does nothing.
        self.assertEqual(self.eng.prune_workspaces(), [])
        self.assertTrue(new_dir.exists())

    def test_stalled_beaded_chat_with_committed_work_keeps_thread_repo_and_prunes_copies(self):
        self.eng.beads = True
        thread_repo = self.root / f"{self.tid}-1-thread"
        plan_dir = self.root / f"{self.tid}-1-plan"
        bead_dir = self.root / f"{self.tid}-1-bead1-4"
        bead_ctrl = self.root / f"{bead_dir.name}-controller"
        repair_base = self.root / f"{thread_repo.name}-repair-base"
        review_dir = self.root / f"{thread_repo.name}-publication-review-1"
        repair_dir = self.root / f"{thread_repo.name}-publication-repair-1"
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE attempts SET workspace = ?, role = 'plan' WHERE id = ?",
                       (str(plan_dir), self.aid))
        bead_id = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(bead_dir), "local", bead_seq=1)
        self.store.update_attempt(bead_id, finished_at="t", commit_sha="abc1234")
        rev_id = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(review_dir), "local",
                                        bead_seq=1, role="publication-review", continuation_of=bead_id)
        self.store.update_attempt(rev_id, finished_at="t")
        rep_id = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(repair_dir), "local",
                                        bead_seq=1, role="publication-repair", continuation_of=bead_id)
        self.store.update_attempt(rep_id, finished_at="t")
        pruned_dirs = [plan_dir, bead_dir, bead_ctrl, repair_base, review_dir, repair_dir]
        for path in [thread_repo, *pruned_dirs]:
            path.mkdir()
            (path / "work.txt").write_text("work")
        self.ended("stalled", days=8)
        self.assertEqual(self.eng.prune_workspaces(), [self.tid])
        self.assertTrue(thread_repo.exists())
        for path in pruned_dirs:
            self.assertFalse(path.exists(), path)
        self.assertEqual(self.eng.prune_workspaces(), [])

    def test_workspace_disk_alert_fires_before_90_percent(self):
        Usage = shutil._ntuple_diskusage
        gib = 1024 ** 3
        alerts = []
        self.eng.alert = alerts.append
        self.eng.disk_usage = lambda _p: Usage(100 * gib, 84 * gib, 16 * gib)
        self.assertIsNone(self.eng.check_workspace_disk())
        self.assertEqual(alerts, [])
        # Linux ext4 reserves ~5% for root: used=82 GiB, free=13 GiB -> 87% full for non-root.
        self.eng.disk_usage = lambda _p: Usage(100 * gib, 82 * gib, 13 * gib)
        with patch("sys.stderr"):
            msg = self.eng.check_workspace_disk()
        self.assertIsNotNone(msg)
        self.assertIn("87%", msg)
        self.assertEqual(alerts, [msg])

    def test_disk_pressure_prunes_oldest_checkouts_ignoring_grace_until_target(self):
        Usage = shutil._ntuple_diskusage
        gib = 1024 ** 3
        # Below trigger threshold: pressure pruning is a no-op.
        self.eng.disk_usage = lambda _p: Usage(100 * gib, 80 * gib, 20 * gib)
        made0 = self.checkouts()
        self.ended("stopped", days=0)
        self.assertEqual(self.eng.prune_workspaces_under_pressure(), [])
        self.assertTrue(all(p.exists() for p in made0))

        # Create three recent (0-day-old) threads: oldest stopped, middle stalled (with 2 checkouts),
        # newest stopped, plus an active running thread.
        older_tid = self.tid
        stalled_tid = self.store.create_direct("local", "o/r", "stalled job")
        stalled_old = self.root / f"o-r-{stalled_tid}-1-old"
        stalled_new = self.root / f"o-r-{stalled_tid}-1-new"
        a1 = self.store.new_attempt(stalled_tid, f"direct/{stalled_tid}", str(stalled_old), "local")
        self.store.update_attempt(a1, finished_at="t")
        a2 = self.store.new_attempt(stalled_tid, f"direct/{stalled_tid}", str(stalled_new), "local")
        self.store.update_attempt(a2, finished_at="t")
        for p in (stalled_old, stalled_new):
            p.mkdir()
            (p / "work.txt").write_text("work")
        self.store.set_state(stalled_tid, "stalled")

        newest_tid = self.store.create_direct("local", "o/r", "newest stopped")
        newest_dir = self.root / f"o-r-{newest_tid}-1"
        a3 = self.store.new_attempt(newest_tid, f"direct/{newest_tid}", str(newest_dir), "local")
        self.store.update_attempt(a3, finished_at="t")
        newest_dir.mkdir()
        self.store.set_state(newest_tid, "stopped")

        running_tid = self.store.create_direct("local", "o/r", "active job")
        running_dir = self.root / f"o-r-{running_tid}-1"
        self.store.new_attempt(running_tid, f"direct/{running_tid}", str(running_dir), "local")
        running_dir.mkdir()
        self.store.set_state(running_tid, "running")

        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE threads SET updated_at = '2026-10-01T01:00:00+00:00' WHERE id = ?", (older_tid,))
            db.execute("UPDATE threads SET updated_at = '2026-10-01T02:00:00+00:00' WHERE id = ?", (stalled_tid,))
            db.execute("UPDATE threads SET updated_at = '2026-10-01T03:00:00+00:00' WHERE id = ?", (newest_tid,))
            db.execute("UPDATE threads SET updated_at = '2026-10-01T00:00:00+00:00' WHERE id = ?", (running_tid,))

        # Simulate disk usage dropping as checkouts are removed:
        # starts at 90% (10 GiB free); removing older_tid frees 10 GiB -> 80% (still >= 75%);
        # removing stalled_old frees 10 GiB -> 70% (< 75% target), so newest_tid is spared.
        def fake_usage(_p):
            used = 70
            if any(p.exists() for p in made0):
                used += 10
            if stalled_old.exists():
                used += 10
            return Usage(100 * gib, used * gib, (100 - used) * gib)

        self.eng.disk_usage = fake_usage
        pruned = self.eng.prune_workspaces_under_pressure()
        self.assertEqual(pruned, [older_tid, stalled_tid])
        self.assertFalse(any(p.exists() for p in made0))
        self.assertFalse(stalled_old.exists())
        self.assertTrue(stalled_new.exists())  # stalled resume workspace preserved even under pressure
        self.assertTrue(newest_dir.exists())  # spared once usage fell below 75% target
        self.assertTrue(running_dir.exists())  # active job untouched

    def test_intermediate_checkouts_are_pruned_immediately_on_end_or_stall(self):
        self.eng.beads = True
        for state in ("done", "merged", "failed", "stopped", "stalled"):
            with self.subTest(state=state):
                tid = self.store.create_direct("local", "o/r", f"multi-attempt {state}")
                thread_repo = self.root / f"{tid}-1-thread"
                plan_dir = self.root / f"{tid}-1-plan"
                bead_dir = self.root / f"{tid}-1-bead1-1"
                bead_ctrl = self.root / f"{bead_dir.name}-controller"
                repair_base = self.root / f"{thread_repo.name}-repair-base"
                review_dir = self.root / f"{thread_repo.name}-publication-review-1"
                repair_dir = self.root / f"{thread_repo.name}-publication-repair-1"

                plan_id = self.store.new_attempt(tid, f"direct/{tid}", str(plan_dir), "local", role="plan")
                self.store.update_attempt(plan_id, finished_at="t")
                bead_id = self.store.new_attempt(tid, f"direct/{tid}", str(bead_dir), "local", bead_seq=1)
                self.store.update_attempt(bead_id, finished_at="t", commit_sha="abc1234")
                rev_id = self.store.new_attempt(tid, f"direct/{tid}", str(review_dir), "local",
                                                bead_seq=1, role="publication-review", continuation_of=bead_id)
                self.store.update_attempt(rev_id, finished_at="t")
                rep_id = self.store.new_attempt(tid, f"direct/{tid}", str(repair_dir), "local",
                                                bead_seq=1, role="publication-repair", continuation_of=bead_id)
                self.store.update_attempt(rep_id, finished_at="t")
                intermediates = [plan_dir, bead_dir, bead_ctrl, repair_base, review_dir, repair_dir]
                for path in [thread_repo, *intermediates]:
                    path.mkdir()
                    (path / "work.txt").write_text("work")
                self.store.set_state(tid, state)

                # Immediately (0 days old), all intermediate copies go while the latest -thread stays.
                self.assertEqual(self.eng.prune_intermediate_workspaces(), [tid])
                self.assertTrue(thread_repo.exists())
                for path in intermediates:
                    self.assertFalse(path.exists(), path)
                # Second pass is a no-op.
                self.assertEqual(self.eng.prune_intermediate_workspaces(), [])
                self.assertTrue(thread_repo.exists())

    def test_a_chat_with_a_running_worker_or_verification_keeps_its_checkouts(self):
        made = self.checkouts()
        self.ended("merged", days=8)
        self.store.update_attempt(self.aid, finished_at=None)
        self.assertEqual(self.eng.prune_workspaces(), [])
        self.assertTrue(all(path.exists() for path in made))
        self.store.update_attempt(self.aid, finished_at="t")
        self.ended("merged", days=8)
        with patch.object(self.eng.verifications, "busy", return_value=True), \
                patch("sys.stderr") as err:
            self.assertEqual(self.eng.prune_workspaces(), [])
        self.assertTrue(all(path.exists() for path in made))
        self.assertIn("verification", "".join(str(c) for c in err.write.call_args_list))

    def test_a_bead_verification_in_the_thread_repo_keeps_the_checkouts(self):
        made = self.checkouts()
        self.ended("merged", days=8)
        repo = str(self.root / f"{self.tid}-1-thread")
        with patch.object(self.eng.verifications, "busy", side_effect=lambda path: str(path) == repo), \
                patch("sys.stderr"):
            self.assertEqual(self.eng.prune_workspaces(), [])
        self.assertTrue(all(path.exists() for path in made))

    def test_a_workspace_outside_the_root_is_refused_before_any_worker_is_touched(self):
        self.ended("merged", days=8)
        self.store.update_attempt(self.aid, container="fleet-direct-a")
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE attempts SET workspace = '/elsewhere/w' WHERE id = ?", (self.aid,))
        with patch.object(self.eng, "_quiesce_attempt") as quiesce, patch("sys.stderr") as err:
            self.assertEqual(self.eng.prune_workspaces(), [])
        quiesce.assert_not_called()
        self.assertIn("outside the fleet workspace", "".join(str(c) for c in err.write.call_args_list))

    def test_one_sweep_removes_at_most_a_capped_number_of_threads(self):
        for n in range(engine.PRUNE_PER_PASS + 2):
            tid = self.store.create_direct("local", "o/r", f"task {n}")
            aid = self.store.new_attempt(tid, f"direct/{tid}", str(self.root / f"o-r-{tid}-1"), "local")
            self.store.update_attempt(aid, finished_at="t")
            (self.root / f"o-r-{tid}-1").mkdir()
            self.store.set_state(tid, "merged")
        with sqlite3.connect(self.root / "m.db") as db:
            db.execute("UPDATE threads SET updated_at = '2026-09-01T00:00:00+00:00' WHERE state = 'merged'")
        self.assertEqual(len(self.eng.prune_workspaces()), engine.PRUNE_PER_PASS)
        self.assertEqual(len(self.eng.prune_workspaces()), 2)

    def test_a_chat_that_changed_since_the_sweep_listed_it_keeps_its_checkouts(self):
        made = self.checkouts()
        for state in ("queued", "merged"):  # a follow-up started, or one already merged again
            with self.subTest(state=state):
                self.ended("merged", days=8)
                listed = self.store.ended_threads(engine.PRUNABLE, "2026-10-01T00:00:00+00:00")
                self.assertEqual([t["id"] for t in listed], [self.tid])
                self.store.set_state(self.tid, state)
                with sqlite3.connect(self.root / "m.db") as db:
                    db.execute("UPDATE threads SET updated_at = ? WHERE id = ?",
                               ("2026-10-01T12:00:00+00:00", self.tid))
                with patch.object(self.store, "ended_threads", return_value=listed):
                    self.assertEqual(self.eng.prune_workspaces(), [])
                self.assertTrue(all(path.exists() for path in made))

    def test_delete_requires_a_terminal_chat(self):
        self.make_running()
        with self.assertRaisesRegex(ValueError, "stop this chat"):
            self.eng.delete(self.tid)
        self.assertIsNotNone(self.store.thread(self.tid))

    def test_owner_retry_restores_the_automatic_retry(self):
        # An owner's Retry gets the same two attempts as a new task.
        self.store.set_state(self.tid, "stalled", "verification failed", pr_number=None, retries_used=1)
        self.eng.retry(self.tid)
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["retries_used"], 0)

    def test_retry_of_an_open_thread_does_nothing(self):
        self.eng.retry(self.tid)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["reason"]), ("awaiting-ci", ""))

    def fail(self, exc, n, gap=0):
        self.git.pull.side_effect = exc
        for _ in range(n):
            self.eng.step(self.store.thread(self.tid))
            self.clock[0] += gap

    def test_persistent_step_errors_give_the_thread_up_after_the_window(self):
        from vapula.gitea import GiteaError
        err = GiteaError(404, "GET /repos/o/r/pulls/9: not found")
        self.fail(err, engine.MAX_STEP_FAILURES, gap=120)  # 5 failures inside 10 minutes
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "awaiting-ci")
        self.assertIn("404", thread["reason"])
        self.clock[0] = self.first_failure_at() + engine.GIVE_UP_AFTER_SECONDS
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "stalled")
        self.assertTrue(thread["reason"].startswith("gave up after repeated errors: Gitea 404"))

    def first_failure_at(self):
        return self.eng._failures[self.tid][1]

    def test_many_failures_inside_the_window_do_not_give_up(self):
        self.fail(ValueError("bad"), 20, gap=10)
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")

    def test_gitea_server_errors_never_give_up_an_awaiting_ci_thread(self):
        from vapula.gitea import GiteaError
        self.fail(GiteaError(500, "down"), 10, gap=30)  # spread over 5 minutes
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "awaiting-ci")
        self.assertIn("500", thread["reason"])
        self.clock[0] += 5 * engine.GIVE_UP_AFTER_SECONDS
        self.fail(GiteaError(0, "refused"), 3)
        self.fail(GiteaError(429, "slow down"), 3)
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")

    def test_network_errors_never_give_up_a_queued_thread(self):
        self.store.set_state(self.tid, "queued")
        self.eng.capacity.decide.side_effect = OSError("refused")
        for _ in range(10):
            self.eng.step(self.store.thread(self.tid))
            self.clock[0] += engine.GIVE_UP_AFTER_SECONDS
        self.assertIn("refused", self.store.thread(self.tid)["reason"])
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")

    def test_transient_errors_neither_count_nor_reset_the_tracking(self):
        from vapula.gitea import GiteaError
        self.fail(ValueError("bad"), 2, gap=10)
        before = self.eng._failures[self.tid]
        self.fail(GiteaError(503, "restarting"), 3, gap=10)
        self.assertEqual(self.eng._failures[self.tid], before)

    def test_a_clean_step_restarts_the_give_up_window(self):
        self.fail(RuntimeError("merge 405"), engine.MAX_STEP_FAILURES - 1, gap=10)
        self.git.pull.side_effect = None
        self.pull()
        self.git.check_state.return_value = "pending"
        self.eng.step(self.store.thread(self.tid))
        self.assertNotIn(self.tid, self.eng._failures)
        self.clock[0] += engine.GIVE_UP_AFTER_SECONDS
        self.fail(RuntimeError("merge 405"), engine.MAX_STEP_FAILURES, gap=10)  # new window starts here
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.clock[0] += engine.GIVE_UP_AFTER_SECONDS
        self.fail(RuntimeError("merge 405"), 1)
        self.assertEqual(self.store.thread(self.tid)["state"], "stalled")

    def test_a_running_thread_is_given_up_only_once_its_worker_is_stopped(self):
        from fleet.launch import StopFailed
        self.make_running()
        broken = {"side_effect": RuntimeError("docker inspect hung")}
        with patch("fleet.isolation.terminal_status", **broken), \
             patch("fleet.launch.stop_and_revoke", side_effect=StopFailed("docker hung")) as stop:
            for _ in range(engine.MAX_STEP_FAILURES + 1):
                self.eng.step(self.store.thread(self.tid))
                self.clock[0] += engine.GIVE_UP_AFTER_SECONDS
        self.assertEqual(stop.call_count, 2)
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "running")
        self.assertIn("could not stop the worker", thread["reason"])
        with patch("fleet.isolation.terminal_status", **broken), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(self.tid))
        stop.assert_called_once_with("fleet-direct-a")
        thread, attempt = self.store.thread(self.tid), self.store.attempt(self.aid)
        self.assertEqual(thread["state"], "stalled")
        self.assertIn("gave up after repeated errors: docker inspect hung", thread["reason"])
        self.assertIsNotNone(attempt["finished_at"])

    def test_a_step_that_moved_the_thread_before_failing_keeps_its_new_state(self):
        self.pull()
        self.git.check_state.return_value = "green"
        original = self.store.set_state

        def flaky(tid, state, reason="", **fields):
            original(tid, state, reason, **fields)
            if state == "merged":
                raise RuntimeError("after the write")
        with patch.object(self.store, "set_state", side_effect=flaky):
            self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_merged_follow_up_clears_the_old_pull_request(self):
        self.store.set_state(self.tid, "merged", pr_number=9, pr_url="https://g/o/r/pulls/9")
        self.eng.post_message(self.tid, "also add docs")
        self.eng.tick()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["pr_number"], thread["pr_url"]), ("queued", None, None))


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

    def test_a_starting_thread_seen_by_tick_is_resumed_like_recover(self):
        full = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(full, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c")
        self.store.set_state(full, "starting")
        half = self.store.create_direct("local", "o/r", "y")
        hid = self.store.new_attempt(half, "b", str(self.root / "w2"), "local")
        self.store.update_attempt(hid, container="fleet-direct-half")
        self.store.set_state(half, "starting")
        self.eng.step(self.store.thread(full))
        self.eng.step(self.store.thread(half))
        self.assertEqual(self.store.thread(full)["state"], "running")
        self.assertEqual(self.store.thread(half)["state"], "queued")
        self.assertEqual(self.store.attempt(hid)["container"], "fleet-direct-half")
        self.assertIsNotNone(self.store.attempt(hid)["finished_at"])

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

    def test_a_container_this_store_never_named_is_left_alone(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-live")
        with patch("fleet.isolation.running_containers",
                   return_value={"fleet-direct-live", "fleet-direct-foreign"}) as listed, \
             patch("fleet.launch.stop_and_revoke") as stop:
            stopped = self.eng.reap_orphans()
        listed.assert_called_once_with("fleet-direct-")
        stop.assert_not_called()
        self.assertEqual(stopped, [])

    def test_the_reaper_sweeps_antigravity_homes(self):
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.antigravity.sweep", return_value=["fleet-direct-0123456789abcdef"]) as sweep:
            self.eng.reap_orphans()
        sweep.assert_called_once_with()

    def test_two_controllers_sharing_docker_reap_only_their_own_orphans(self):
        class Crash(BaseException):
            """The controller process dying between `docker run` and recording the worker."""

        def controller(name):
            store = Store(self.root / name / "m.db")
            cap = MagicMock()
            cap.decide.return_value = ("local", "")
            return store, engine.Engine(store, CFG, self.git, cap, workspace_root=self.root / name, token="T")

        store_a, eng_a = controller("a")
        store_b, eng_b = controller("b")
        live, lost = "fleet-direct-aaaaaaaaaaaaaaaa", "fleet-direct-bbbbbbbbbbbbbbbb"
        worker = Worker(live, "http://e", "k", "conv")
        ta, tb = store_a.create_direct("local", "o/r", "x"), store_b.create_direct("local", "o/r", "y")
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")):
            with patch("fleet.isolation.new_direct_name", return_value=live), \
                 patch("fleet.launch.start", return_value=(worker, "")):
                eng_a.step(store_a.thread(ta))
            with patch("fleet.isolation.new_direct_name", return_value=lost), \
                 patch("fleet.launch.start", side_effect=Crash), self.assertRaises(Crash):
                eng_b.step(store_b.thread(tb))
        self.assertEqual(store_a.thread(ta)["state"], "running")
        # Controller B restarts: its half-launched worker is now a confirmed orphan.
        cap = MagicMock()
        eng_b = engine.Engine(store_b, CFG, self.git, cap, workspace_root=self.root / "b", token="T")
        eng_b.recover()
        for eng, expected in ((eng_a, []), (eng_b, [lost])):
            with patch("fleet.isolation.running_containers", return_value={live, lost}), \
                 patch("fleet.launch.stop_and_revoke") as stop:
                self.assertEqual(eng.reap_orphans(), expected)
            self.assertEqual([c.args[0] for c in stop.call_args_list], expected)

    def test_reap_reconciles_uncertain_opencode_launches_first(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-orphan", finished_at="t")
        with patch("fleet.opencode_docker.reconcile_unconfirmed",
                   side_effect=RuntimeError("daemon")) as reconcile, \
             patch("fleet.isolation.running_containers", return_value={"fleet-direct-orphan"}), \
             patch("fleet.launch.stop_and_revoke"), patch("builtins.print"):
            stopped = self.eng.reap_orphans()
        reconcile.assert_called_once_with()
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
