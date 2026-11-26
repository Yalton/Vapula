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
from vapula import engine
from vapula.config import Config, Contact
from vapula.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y")
SETTINGS = {"integration_branch": "integration", "verify_command": "make test"}


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)  # subtests call setUp again for a fresh thread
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
                                  conversation="c", starting_sha="sha0", stage="launched",
                                  runtime="opencode-worker")
        self.store.set_state(self.tid, "running")
        self.trusted = self.root / "w-controller"
        self.trusted.mkdir()
        subprocess.run(["git", "init", "-q", str(self.trusted)], check=True)
        subprocess.run(["git", "-C", str(self.trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        self.sha0 = subprocess.run(["git", "-C", str(self.trusted), "rev-parse", "HEAD"],
                                   capture_output=True, text=True, check=True).stdout.strip()
        self.store.update_attempt(self.aid, starting_sha=self.sha0)
        fetch = patch("vapula.worker_events.fetch_events", return_value=[])  # no real worker API
        fetch.start()
        self.addCleanup(fetch.stop)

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
        push.assert_called_once_with(self.trusted, f"direct/{self.tid}", token="T",
                                     remote_url="https://g/o/r.git", sha="c0ffee")
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"direct/{self.tid}", "integration"))
        self.assertIn("Used argparse, not click.", kwargs["body"])
        self.assertIn("add flag", kwargs["body"])
        self.assertFalse((self.trusted / ".fleet-assumptions.md").exists())
        thread, attempt = self.store.thread(self.tid), self.store.current_attempt(self.tid)
        self.assertEqual((thread["state"], thread["pr_number"]), ("awaiting-ci", 9))
        self.assertEqual((attempt["stage"], attempt["commit_sha"]), ("pr", "c0ffee"))
        self.assertIsNotNone(attempt["finished_at"])

    def test_owner_messages_given_to_the_run_are_in_the_pr_body(self):
        # vap-dxu8: a steering message changed what was built, but the body
        # quoted only the original task.
        attempt = self.store.current_attempt(self.tid)
        steer = self.store.add_message(self.tid, "also raise ValueError, see #4 @bob")
        self.store.mark_delivered(steer, attempt["id"])
        self.store.add_message(self.tid, "not yet delivered")
        self.stage()
        self.finish()
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("**Messages from the owner during the run**", body)
        self.assertIn("> also raise ValueError, see #\u200b4 @\u200bbob", body)
        self.assertNotIn("not yet delivered", body)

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

    def test_a_needs_owner_note_is_never_committed_by_a_direct_task(self):
        # Only plan beads can be handed to the owner; elsewhere the note is dropped before the commit.
        (self.trusted / ".fleet-needs-owner.md").write_text("Which flag name?\n")
        self.stage()
        with patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
             patch("fleet.isolation.reclaim_candidate"), patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.recovery.import_candidate",
                   return_value=Candidate(self.trusted, self.sha0, True, "")), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify") as verify:
            self.eng.step(self.store.thread(self.tid))
            self.eng.step(self.store.thread(self.tid))
        verify.assert_not_called()
        self.assertFalse((self.trusted / ".fleet-needs-owner.md").exists())
        reason = self.store.thread(self.tid)["reason"]
        self.assertIn("no change", reason)
        self.assertIn("the agent asked the owner: Which flag name?", reason)
        said = [row["event"]["text"] for row in self.store.events(self.tid)
                if row["event"].get("type") == "fleet.say"]
        self.assertTrue(any("Which flag name?" in text for text in said), said)

    def test_assumptions_are_capped_and_quoted(self):
        (self.trusted / ".fleet-assumptions.md").write_text("## Fake heading\n" + "x" * 9000)
        text = engine.extract_assumptions(self.trusted)
        self.assertLessEqual(len(text), engine.ASSUMPTION_LIMIT + 200)
        self.assertTrue(all(line.startswith(">") for line in text.splitlines() if line))
        body = engine.pr_body(self.store.thread(self.tid), text)
        self.assertIn("Requested in Vapula thread", body)

    def test_pr_body_cannot_reference_issues_or_mention_users(self):
        self.store.set_state(self.tid, "queued")
        thread = {**self.store.thread(self.tid), "instruction": "fixes #7 @alice\nsee #12"}
        (self.trusted / ".fleet-assumptions.md").write_text("closes #7, ask @alice\n")
        body = engine.pr_body(thread, engine.extract_assumptions(self.trusted))
        for needle in ("#7", "#12", "@alice"):
            self.assertNotIn(needle, body)
        self.assertIn("#\u200b7", body)
        self.assertIn("@\u200balice", body)
        self.assertIn("Requested in Vapula thread", body)
        self.assertNotIn("#7", engine.pr_title(thread))

    def test_directory_at_assumptions_path_is_removed(self):
        d = self.trusted / ".fleet-assumptions.md"
        d.mkdir()
        (d / "x").write_text("y")
        self.assertEqual(engine.extract_assumptions(self.trusted), "")
        self.assertFalse(d.exists())

    def test_pr_body_is_kept_beside_the_checkout_not_in_it(self):
        self.finish()
        self.assertFalse((self.trusted / ".fleet-pr-body.md").exists())
        self.assertIn("add flag", engine.pr_body_path(self.trusted).read_text())
        self.assertEqual(engine.pr_body_path(self.trusted), self.root / "w-controller.pr-body.md")

    def test_direct_pr_body_includes_verifier_evidence(self):
        with patch("vapula.engine.evidence.render", return_value="**Evidence**\n\nE2E passed"):
            self.finish()
        self.assertIn("**Evidence**\n\nE2E passed", engine.pr_body_path(self.trusted).read_text())

    def test_worker_evidence_is_copied_outside_git_and_attached_to_pr(self):
        proof = self.root / "w" / ".fleet-evidence"
        proof.mkdir(parents=True)
        (proof / "evidence.md").write_text("Ran make test: 8 passed\n")
        (proof / "screen.png").write_bytes(b"png")
        self.finish()
        archive = engine.worker_evidence_path(self.trusted)
        self.assertIn("8 passed", engine.evidence.render_worker(archive))
        self.git.attach_worker_evidence.assert_called_once_with(
            "o/r", 9, [archive])
        self.assertIn(engine.WORKER_EVIDENCE_PENDING, self.git.open_pull.call_args.kwargs["body"])
        self.assertFalse((self.trusted / ".fleet-evidence").exists())

    def test_a_committed_symlink_at_the_old_body_path_is_never_written_through(self):
        outside = self.root / "outside.txt"
        outside.write_text("untouched\n")
        (self.trusted / ".fleet-pr-body.md").symlink_to(outside)
        self.stage()
        self.finish()
        self.assertEqual(outside.read_text(), "untouched\n")
        self.assertTrue((self.trusted / ".fleet-pr-body.md").is_symlink())
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("add flag", body)
        self.assertNotIn("untouched", body)

    def resume(self, stage, *, legacy=False):
        self.store.update_attempt(self.aid, stage=stage, commit_sha="c0ffee", finished_at=1.0)
        self.store.set_state(self.tid, "publishing")
        path = self.trusted / ".fleet-pr-body.md" if legacy else engine.pr_body_path(self.trusted)
        path.write_text("> Used argparse, not click.\n")
        with patch("fleet.recovery.import_candidate") as imp, patch("fleet.recovery.verify") as verify, \
             patch("fleet.recovery.commit") as commit, patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        for mock in (imp, verify, commit):
            mock.assert_not_called()
        self.assertIn("Used argparse, not click.", self.git.open_pull.call_args.kwargs["body"])
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        return push

    def test_resume_from_committed_pushes_then_opens_pr(self):
        self.resume("committed").assert_called_once_with(
            self.trusted, f"direct/{self.tid}", token="T",
            remote_url="https://g/o/r.git", sha=self.store.current_attempt(self.tid)["commit_sha"])

    def test_resume_from_pushed_only_opens_pr(self):
        self.resume("pushed").assert_not_called()

    def test_resume_mid_upgrade_reads_the_body_from_the_old_location(self):
        self.resume("pushed", legacy=True).assert_not_called()

    def test_resume_never_reads_a_symlink_at_the_old_location(self):
        secret = self.root / "secret.txt"
        secret.write_text("do not leak\n")
        (self.trusted / ".fleet-pr-body.md").symlink_to(secret)
        self.store.update_attempt(self.aid, stage="pushed", commit_sha="c0ffee", finished_at=1.0)
        self.store.set_state(self.tid, "publishing")
        with patch("fleet.recovery.push"):
            self.eng.step(self.store.thread(self.tid))
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertNotIn("do not leak", body)
        self.assertIn("add flag", body)

    def test_errored_worker_is_a_failed_attempt_not_published(self):
        stop, commit, push = self.finish(status="ERROR")
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
        self.assertIn("ended ERROR", thread["reason"])
        commit.assert_not_called()
        self.git.open_pull.assert_not_called()

    def test_final_events_are_cached_before_the_worker_is_stopped(self):
        order = []
        events = [{"id": "e-last", "timestamp": "2026-10-02T00:00:09"}]
        self.store.add_events(self.tid, [{"id": "e-first", "timestamp": "2026-10-02T00:00:01"}])
        with patch("vapula.worker_events.fetch_events",
                   side_effect=lambda w, since: order.append(("fetch", w.container, since)) or events), \
             patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.launch.stop_and_revoke", side_effect=lambda c: order.append(("stop", c))):
            self.eng.step(self.store.thread(self.tid))
        self.assertEqual(order, [("fetch", "fleet-direct-a", "2026-10-02T00:00:01"),
                                 ("stop", "fleet-direct-a")])
        self.assertEqual([e["event"]["id"] for e in self.store.events(self.tid)], ["e-first", "e-last"])
        self.assertEqual(self.store.thread(self.tid)["state"], "publishing")

    def test_final_event_fetch_failure_never_blocks_the_stop(self):
        with patch("vapula.worker_events.fetch_events", side_effect=RuntimeError("worker API -> 500")), \
             patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(self.tid))
        stop.assert_called_once_with("fleet-direct-a")
        self.assertEqual(self.store.thread(self.tid)["state"], "publishing")

    def test_a_legacy_agent_server_attempt_fails_and_is_never_published(self):
        # Attempts recorded before the runtime column hold the store default
        # "openhands": no image runs that server any more, so the attempt
        # reads as ERROR, its worker is stopped, and nothing is published.
        self.store.update_attempt(self.aid, runtime="openhands")
        with patch("fleet.isolation.subprocess.run", side_effect=AssertionError("no docker call")), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.launch.stop_and_revoke") as stop, \
             patch("fleet.recovery.import_candidate") as imp, \
             patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        stop.assert_called_once_with("fleet-direct-a")
        imp.assert_not_called()
        push.assert_not_called()
        self.assertEqual(self.store.current_attempt(self.tid)["status"], "ERROR")
        self.assertIn("ended ERROR", self.store.thread(self.tid)["reason"])

    def test_a_status_the_api_reports_as_failed_still_fails_the_attempt(self):
        for status in ("STOPPED", "PAUSED", "FAILED"):
            with self.subTest(status=status):
                self.setUp()
                _, commit, _ = self.finish(status=status)
                commit.assert_not_called()
                thread = self.store.thread(self.tid)
                self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
                self.assertIn(f"ended {status}", thread["reason"])

    def test_an_unimportable_candidate_is_a_failed_attempt_retried_once(self):
        for retries, expected in ((0, "queued"), (1, "stalled")):
            self.store.update_attempt(self.aid, stage="launched", finished_at="t")
            self.store.set_state(self.tid, "publishing", retries_used=retries)
            with patch("fleet.recovery.import_candidate",
                       side_effect=RuntimeError("candidate symlink points outside the checkout: .venv")), \
                 patch("fleet.recovery.verify") as verify:
                self.eng.step(self.store.thread(self.tid))
            verify.assert_not_called()
            thread = self.store.thread(self.tid)
            self.assertEqual(thread["state"], expected)
            self.assertIn("could not be imported", thread["reason"])
            self.assertIn(".venv", thread["reason"])

    def test_a_gitea_outage_during_import_waits_without_burning_an_attempt(self):
        outages = (
            subprocess.CalledProcessError(128, ["git", "clone"], stderr=(
                "fatal: unable to access 'https://g/o/r.git/': Failed to connect to g port 443")),
            engine.GiteaError(502, "GET /repos/o/r: bad gateway"),
            ConnectionRefusedError("connection refused"),
        )
        for exc in outages:
            with self.subTest(exc=type(exc).__name__):
                self.store.update_attempt(self.aid, stage="launched", finished_at="t")
                self.store.set_state(self.tid, "publishing", retries_used=1)
                for _ in range(engine.MAX_STEP_FAILURES + 1):
                    with patch("fleet.recovery.import_candidate", side_effect=exc):
                        self.eng.step(self.store.thread(self.tid))
                thread = self.store.thread(self.tid)
                self.assertEqual((thread["state"], thread["retries_used"]), ("publishing", 1))
                self.assertEqual(self.store.attempt(self.aid)["stage"], "launched")
                self.assertNotIn(self.tid, self.eng._failures)

    def test_a_git_failure_that_is_not_the_network_is_still_a_failed_attempt(self):
        self.store.update_attempt(self.aid, stage="launched", finished_at="t")
        self.store.set_state(self.tid, "publishing")
        exc = subprocess.CalledProcessError(128, ["git", "checkout"], stderr="fatal: bad revision 'sha0'")
        with patch("fleet.recovery.import_candidate", side_effect=exc):
            self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
        self.assertIn("could not be imported", thread["reason"])

    def test_publication_rejected_raising_is_a_failed_attempt(self):
        self.store.update_attempt(self.aid, finished_at="t")
        self.store.set_state(self.tid, "publishing")
        with patch("fleet.recovery.import_candidate",
                   return_value=Candidate(self.trusted, "head", True, "")), \
             patch("fleet.recovery.publication_rejected", side_effect=OSError("unreadable")):
            self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))

    def test_stage_pr_with_state_publishing_reopens_the_existing_pull(self):
        self.store.update_attempt(self.aid, stage="pr", commit_sha="c0ffee", finished_at="t")
        self.store.set_state(self.tid, "publishing")
        with patch("fleet.recovery.import_candidate") as imp, patch("fleet.recovery.push") as push:
            self.eng.step(self.store.thread(self.tid))
        imp.assert_not_called()
        push.assert_not_called()
        self.git.open_pull.assert_called_once()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["pr_number"]), ("awaiting-ci", 9))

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

    def test_direct_opencode_attempt_past_wall_clock_limit_times_out_and_stops(self):
        from datetime import datetime
        from unittest.mock import MagicMock

        self.store.update_attempt(self.aid, runtime="opencode")
        created_ts = datetime.fromisoformat(self.store.attempt(self.aid)["created_at"]).timestamp()
        runtime = MagicMock()
        runtime.status.return_value = None
        self.eng.opencode_runtime = runtime
        self.eng.clock = lambda: created_ts + engine.DIRECT_OPENCODE_MAX_SECONDS + 5
        with patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(self.tid))
        runtime.stop.assert_called_once()
        att = self.store.attempt(self.aid)
        self.assertEqual(att["status"], "TIMED_OUT")
        self.assertIn("wall-clock limit", att["detail"])
        thread = self.store.thread(self.tid)
        self.assertNotEqual(thread["state"], "running")
        self.assertIn("TIMED_OUT", thread["reason"])

    def test_direct_opencode_attempt_within_wall_clock_limit_keeps_running(self):
        from datetime import datetime
        from unittest.mock import MagicMock

        self.store.update_attempt(self.aid, runtime="opencode")
        created_ts = datetime.fromisoformat(self.store.attempt(self.aid)["created_at"]).timestamp()
        runtime = MagicMock()
        runtime.status.return_value = None
        self.eng.opencode_runtime = runtime
        self.eng.clock = lambda: created_ts + engine.DIRECT_OPENCODE_MAX_SECONDS - 60
        self.eng.step(self.store.thread(self.tid))
        runtime.stop.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "running")

    def test_direct_opencode_attempt_without_runtime_fails_and_stops_container(self):
        self.store.update_attempt(self.aid, runtime="opencode")
        self.eng.opencode_runtime = None
        with patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(self.tid))
        stop.assert_called_once_with("fleet-direct-a")
        self.assertEqual(self.store.attempt(self.aid)["status"], "ERROR")
        self.assertNotEqual(self.store.thread(self.tid)["state"], "running")


if __name__ == "__main__":
    unittest.main()
