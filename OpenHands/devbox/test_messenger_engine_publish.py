"""Direct-task finalization: verify, commit, push, open the pull request."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.recovery import Candidate, Verification
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test"}


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.git.open_pull.return_value = {"number": 9, "html_url": "https://g/o/r/pulls/9"}
        self.eng = engine.Engine(self.store, CFG, self.git, MagicMock(), workspace_root=self.root, token="T")
        self.tid = self.store.create_direct("local", "o/r", "add flag")
        self.aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", starting_sha="sha0", stage="launched")
        self.store.set_state(self.tid, "running")
        self.trusted = self.root / "w-controller"
        self.trusted.mkdir()
        subprocess.run(["git", "init", "-q", str(self.trusted)], check=True)
        subprocess.run(["git", "-C", str(self.trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        self.sha0 = subprocess.run(["git", "-C", str(self.trusted), "rev-parse", "HEAD"],
                                   capture_output=True, text=True, check=True).stdout.strip()
        self.store.update_attempt(self.aid, starting_sha=self.sha0)

    def tearDown(self):
        self.dir.cleanup()

    def stage(self):
        subprocess.run(["git", "-C", str(self.trusted), "add", "-A"], check=True)

    def finish(self, *, status="FINISHED", candidate="changed", verified=True):
        if candidate == "changed":
            (self.trusted / "change.txt").write_text("new\n")  # the worker's real change
            self.stage()
        cand = None if candidate is None else Candidate(self.trusted, "head", candidate == "changed", "")
        with patch("fleet.isolation.terminal_status", return_value=status), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.launch.stop_and_revoke") as stop, \
             patch("fleet.recovery.import_candidate", return_value=cand), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify", return_value=Verification(verified, "log")), \
             patch("fleet.recovery.commit", return_value="c0ffee") as commit, \
             patch("fleet.recovery.push") as push:
            for _ in range(3):  # running -> publishing -> awaiting-ci
                thread = self.store.thread(self.tid)
                if thread["state"] not in {"running", "publishing"}:
                    break
                self.eng.step(thread)
        return stop, commit, push

    def test_still_running_worker_is_left_alone(self):
        with patch("fleet.isolation.terminal_status", return_value=None), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(self.tid))
        stop.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "running")

    def test_finished_worker_is_published_as_pr_into_integration(self):
        (self.trusted / ".fleet-assumptions.md").write_text("Used argparse, not click.\n")
        self.stage()
        stop, commit, push = self.finish()
        stop.assert_called_once_with("fleet-direct-a")
        push.assert_called_once_with(self.trusted, f"direct/{self.tid}", token="T")
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"direct/{self.tid}", "integration"))
        self.assertIn("Used argparse, not click.", kwargs["body"])
        self.assertIn("add flag", kwargs["body"])
        self.assertFalse((self.trusted / ".fleet-assumptions.md").exists())
        thread, attempt = self.store.thread(self.tid), self.store.current_attempt(self.tid)
        self.assertEqual((thread["state"], thread["pr_number"]), ("awaiting-ci", 9))
        self.assertEqual((attempt["stage"], attempt["commit_sha"]), ("pr", "c0ffee"))
        self.assertIsNotNone(attempt["finished_at"])

    def test_failed_verification_retries_once_then_stalls(self):
        self.finish(verified=False)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
        self.assertIn("verification failed", thread["reason"])
        aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-b", endpoint="http://e", key="k",
                                  conversation="c", starting_sha=self.sha0, stage="launched")
        self.store.set_state(self.tid, "running")
        self.finish(verified=False)
        self.assertEqual(self.store.thread(self.tid)["state"], "stalled")

    def test_unchanged_worker_counts_as_a_failed_attempt(self):
        self.finish(candidate=None)
        self.assertIn("no change", self.store.thread(self.tid)["reason"])

    def test_assumptions_only_change_is_no_change(self):
        (self.trusted / ".fleet-assumptions.md").write_text("Nothing to do.\n")
        self.stage()  # inspect_trusted leaves the candidate staged
        with patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
             patch("fleet.isolation.reclaim_candidate"), patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.recovery.import_candidate",
                   return_value=Candidate(self.trusted, self.sha0, True, "")), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify") as verify:
            self.eng.step(self.store.thread(self.tid))
            self.eng.step(self.store.thread(self.tid))
        verify.assert_not_called()
        thread = self.store.thread(self.tid)
        self.assertIn("no change", thread["reason"])
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))

    def test_assumptions_are_capped_and_quoted(self):
        (self.trusted / ".fleet-assumptions.md").write_text("## Fake heading\n" + "x" * 9000)
        text = engine.extract_assumptions(self.trusted)
        self.assertLessEqual(len(text), engine.ASSUMPTION_LIMIT + 200)
        self.assertTrue(all(line.startswith(">") for line in text.splitlines() if line))
        body = engine.pr_body(self.store.thread(self.tid), text)
        self.assertIn("Requested in Fleet Messenger thread", body)

    def test_pr_body_cannot_reference_issues_or_mention_users(self):
        self.store.set_state(self.tid, "queued")
        thread = {**self.store.thread(self.tid), "instruction": "fixes #7 @alice\nsee #12"}
        (self.trusted / ".fleet-assumptions.md").write_text("closes #7, ask @alice\n")
        body = engine.pr_body(thread, engine.extract_assumptions(self.trusted))
        for needle in ("#7", "#12", "@alice"):
            self.assertNotIn(needle, body)
        self.assertIn("#\u200b7", body)
        self.assertIn("@\u200balice", body)
        self.assertIn("Requested in Fleet Messenger thread", body)
        self.assertNotIn("#7", engine.pr_title(thread))

    def test_directory_at_assumptions_path_is_removed(self):
        d = self.trusted / ".fleet-assumptions.md"
        d.mkdir()
        (d / "x").write_text("y")
        self.assertEqual(engine.extract_assumptions(self.trusted), "")
        self.assertFalse(d.exists())

    def resume(self, stage):
        self.store.update_attempt(self.aid, stage=stage, commit_sha="c0ffee", finished_at=1.0)
        self.store.set_state(self.tid, "publishing")
        (self.trusted / ".fleet-pr-body.md").write_text("> Used argparse, not click.\n")
        with patch("fleet.recovery.import_candidate") as imp, patch("fleet.recovery.verify") as verify, \
             patch("fleet.recovery.commit") as commit, patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        for mock in (imp, verify, commit):
            mock.assert_not_called()
        self.assertIn("Used argparse, not click.", self.git.open_pull.call_args.kwargs["body"])
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        return push

    def test_resume_from_committed_pushes_then_opens_pr(self):
        self.resume("committed").assert_called_once_with(self.trusted, f"direct/{self.tid}", token="T")

    def test_resume_from_pushed_only_opens_pr(self):
        self.resume("pushed").assert_not_called()

    def test_errored_worker_is_a_failed_attempt_not_published(self):
        stop, commit, push = self.finish(status="ERROR")
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
        self.assertIn("ended ERROR", thread["reason"])
        commit.assert_not_called()
        self.git.open_pull.assert_not_called()

    def test_stop_failure_blocks_import_and_keeps_running(self):
        from fleet.launch import StopFailed
        with patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
             patch("fleet.isolation.reclaim_candidate") as reclaim, \
             patch("fleet.launch.stop_and_revoke", side_effect=StopFailed("cannot prove stopped")), \
             patch("fleet.recovery.import_candidate") as imp:
            self.eng.step(self.store.thread(self.tid))
        imp.assert_not_called()
        reclaim.assert_not_called()
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "running")
        self.assertIn("cannot prove stopped", thread["reason"])


if __name__ == "__main__":
    unittest.main()
