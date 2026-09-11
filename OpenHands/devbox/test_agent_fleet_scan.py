"""Focused regression tests for the fleet scanner's CI-remediation guardrails."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


# The scanner imports the `fleet` package that sits beside it. importlib does
# not put the loaded file's directory on sys.path, so without this the whole
# test module fails to import.
sys.path.insert(0, str(Path(__file__).parent))

MODULE_PATH = Path(__file__).with_name("agent-fleet-scan.py")
SPEC = importlib.util.spec_from_file_location("agent_fleet_scan", MODULE_PATH)
assert SPEC and SPEC.loader
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)


def pull(number, author="openhands-bot", head_sha="head", base_sha="base"):
    return {
        "number": number,
        "user": {"login": author},
        "head": {"ref": f"fix/pr-{number}", "sha": head_sha},
        "base": {"ref": "master", "sha": base_sha},
    }


class FailingBotPrsTests(unittest.TestCase):
    def test_only_bot_prs_with_branch_only_failure_are_eligible(self):
        responses = {
            "/repos/acme/widget/pulls?state=open&limit=50": [
                pull(1, head_sha="failed-head", base_sha="green-base"),
                pull(2, head_sha="failed-head", base_sha="failed-base"),
                pull(3, author="someone-else", head_sha="failed-head", base_sha="green-base"),
                pull(4, head_sha="success-head", base_sha="green-base"),
                pull(5, head_sha="pending-head", base_sha="green-base"),
            ],
            "/repos/acme/widget/commits/failed-head/status": {"state": "failure"},
            "/repos/acme/widget/commits/failed-base/status": {"state": "failure"},
            "/repos/acme/widget/commits/green-base/status": {"state": "success"},
            "/repos/acme/widget/commits/success-head/status": {"state": "success"},
            "/repos/acme/widget/commits/pending-head/status": {"state": "pending"},
        }

        def fake_gitea(path, token, method="GET", payload=None):
            self.assertEqual(method, "GET")
            return responses[path]

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            eligible = scan.failing_bot_prs("acme/widget", "openhands-bot", "token")

        self.assertEqual([pr["number"] for pr, _ in eligible], [1])

    def test_ci_fix_attempts_counts_only_marker_comments(self):
        first_page = [{"body": "ordinary comment"}] * 48 + [
            {"body": scan.CI_MARKER + " fixed import"},
            {"body": "Please " + scan.CI_MARKER},
        ]
        second_page = [{"body": scan.CI_MARKER + " second try"}]
        with patch.object(scan, "gitea", side_effect=[first_page, second_page, []]) as gitea:
            attempts = scan.ci_fix_attempts("acme/widget", 7, "token")
        self.assertEqual(attempts, 2)
        self.assertEqual(gitea.call_count, 3)

    def test_record_ci_fix_attempt_posts_the_durable_marker_before_launch(self):
        with patch.object(scan, "gitea", return_value={"id": 1}) as gitea:
            scan.record_ci_fix_attempt("acme/widget", 7, "token")
        self.assertEqual(
            gitea.call_args.args,
            ("/repos/acme/widget/issues/7/comments", "token", "POST",
             {"body": scan.CI_MARKER + "\nScanner queued CI remediation."}),
        )


class CiFixPromptTests(unittest.TestCase):
    def test_dry_run_does_not_create_a_conversation(self):
        status = {"statuses": [{"state": "failure", "context": "ci / unit", "target_url": "https://ci/log"}]}
        with patch.object(scan, "canvas") as canvas:
            result = scan.spawn_ci_fix("acme/widget", pull(7), status, "openhands-bot", "token", "key", True)
        self.assertIsNone(result)
        canvas.assert_not_called()

    def test_prompt_explicitly_protects_tests_and_target_branch(self):
        self.assertIn("Do not edit, delete or skip tests", scan.CI_FIX_PROMPT)
        self.assertIn("never push {base}", scan.CI_FIX_PROMPT)
        self.assertIn("never merge", scan.CI_FIX_PROMPT)


class WorkerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tempdir.name)
        self.state_patch = patch.object(scan, "STATE_DIR", self.state_dir)
        self.state_patch.start()

    def tearDown(self):
        self.state_patch.stop()
        self.tempdir.cleanup()

    def _record_launch(self):
        scan.record_worker_launch("acme/widget", 7, "conversation-7")

    def test_running_worker_keeps_claim_and_launch_record(self):
        self._record_launch()
        with patch.object(scan, "has_open_pr", return_value=False), \
                patch.object(scan, "canvas", return_value={"execution_status": "running"}), \
                patch.object(scan, "gitea") as gitea, \
                patch.object(scan, "release") as release:
            scan.reconcile_worker_launches("token", "canvas-key", "openhands-bot")

        release.assert_not_called()
        gitea.assert_not_called()
        self.assertEqual(scan._worker_launches(), {
            "acme/widget#7": {"conversation_id": "conversation-7"},
        })

    def test_terminal_worker_without_pr_releases_our_claim(self):
        self._record_launch()

        def fake_gitea(path, token, method="GET", payload=None):
            if path == "/repos/acme/widget/issues/7":
                return {"assignees": [{"login": "openhands-bot"}]}
            self.assertEqual(path, "/repos/acme/widget/issues/7/comments")
            self.assertEqual(method, "POST")
            self.assertIn("claim released", payload["body"])
            return {}

        with patch.object(scan, "has_open_pr", return_value=False), \
                patch.object(scan, "canvas", return_value={"execution_status": "error"}), \
                patch.object(scan, "gitea", side_effect=fake_gitea), \
                patch.object(scan, "release") as release:
            scan.reconcile_worker_launches("token", "canvas-key", "openhands-bot")

        release.assert_called_once_with("acme/widget", 7, "token")
        self.assertEqual(scan._worker_launches(), {})

    def test_terminal_worker_preserves_changed_issue_owner(self):
        self._record_launch()
        with patch.object(scan, "has_open_pr", return_value=False), \
                patch.object(scan, "canvas", return_value={"execution_status": "stopped"}), \
                patch.object(scan, "gitea", return_value={"assignees": [{"login": "human"}]}), \
                patch.object(scan, "release") as release:
            scan.reconcile_worker_launches("token", "canvas-key", "openhands-bot")

        release.assert_not_called()
        self.assertEqual(scan._worker_launches(), {})

    def test_corrupt_launch_ledger_keeps_claims_and_rejects_new_record(self):
        ledger = self.state_dir / scan.WORKER_LAUNCHES
        self.state_dir.mkdir(parents=True, exist_ok=True)
        ledger.write_text("not json")

        with patch.object(scan, "has_open_pr") as has_open_pr, \
                patch.object(scan, "canvas") as canvas:
            scan.reconcile_worker_launches("token", "canvas-key", "openhands-bot")

        has_open_pr.assert_not_called()
        canvas.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "unreadable"):
            self._record_launch()
        self.assertEqual(ledger.read_text(), "not json")


    def test_one_failing_entry_does_not_abort_the_rest_of_reconciliation(self):
        scan.record_worker_launch("acme/widget", 7, "conversation-7")
        scan.record_worker_launch("acme/widget", 8, "conversation-8")

        def fake_has_open_pr(repo, number, token):
            if number == 7:
                raise RuntimeError("gitea is briefly unavailable")
            return True

        with patch.object(scan, "has_open_pr", side_effect=fake_has_open_pr), \
                patch.object(scan, "canvas") as canvas, \
                patch.object(scan, "gitea") as gitea, \
                patch.object(scan, "release") as release:
            scan.reconcile_worker_launches("token", "canvas-key", "openhands-bot")

        canvas.assert_not_called()
        gitea.assert_not_called()
        release.assert_not_called()
        self.assertEqual(scan._worker_launches(), {
            "acme/widget#7": {"conversation_id": "conversation-7"},
        })

    def test_unparseable_ledger_key_is_skipped_without_losing_other_entries(self):
        scan.record_worker_launch("acme/widget", 8, "conversation-8")
        ledger = self.state_dir / scan.WORKER_LAUNCHES
        launches = json.loads(ledger.read_text())
        launches["garbage-key"] = {"conversation_id": "conversation-x"}
        ledger.write_text(json.dumps(launches))

        with patch.object(scan, "has_open_pr", return_value=True), \
                patch.object(scan, "canvas") as canvas, \
                patch.object(scan, "release") as release:
            scan.reconcile_worker_launches("token", "canvas-key", "openhands-bot")

        canvas.assert_not_called()
        release.assert_not_called()
        self.assertEqual(scan._worker_launches(), {
            "garbage-key": {"conversation_id": "conversation-x"},
        })

class AutomationWorkspacePruneTests(unittest.TestCase):
    """Canvas leaves a ~500 MB venv per automation run behind. At a 15-minute
    cron that filled devhost's 93 GB disk in a day, so each run prunes the rest."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "automation-runs"
        self.root.mkdir()

    def tearDown(self):
        self.tempdir.cleanup()

    def _run_dir(self, name, age_seconds):
        path = self.root / name
        (path / ".venv").mkdir(parents=True)
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path

    def test_keeps_the_newest_runs_and_deletes_the_rest(self):
        newest = self._run_dir("newest", 0)
        middle = self._run_dir("middle", 900)
        oldest = self._run_dir("oldest", 7200)

        with patch.object(scan, "AUTOMATION_RUNS", self.root):
            scan.prune_automation_workspaces(keep=2)

        self.assertTrue(newest.exists())
        self.assertTrue(middle.exists())
        self.assertFalse(oldest.exists())

    def test_refuses_a_root_that_is_not_the_automation_runs_directory(self):
        stray = Path(self.tempdir.name) / "projects"
        (stray / "important").mkdir(parents=True)

        with patch.object(scan, "AUTOMATION_RUNS", stray):
            scan.prune_automation_workspaces(keep=0)

        self.assertTrue((stray / "important").exists())

    def test_missing_root_is_not_an_error(self):
        with patch.object(scan, "AUTOMATION_RUNS", self.root / "automation-runs"):
            scan.prune_automation_workspaces(keep=1)


class BlockersTests(unittest.TestCase):
    def test_blockers_reads_giteas_native_dependency_endpoint(self):
        seen = {}

        def fake_gitea(path, token, method="GET", payload=None):
            seen["path"] = path
            return [{"number": 1}, {"number": 2}]

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            result = scan.blockers("o/r", 3, "token")

        self.assertEqual(seen["path"], "/repos/o/r/issues/3/dependencies")
        self.assertEqual(result, [1, 2])

    def test_no_dependencies_is_an_empty_list(self):
        with patch.object(scan, "gitea", return_value=None):
            self.assertEqual(scan.blockers("o/r", 3, "token"), [])


class SyncAllTests(unittest.TestCase):
    def test_each_enrolled_repo_is_synced_with_its_own_issues(self):
        synced = []

        def fake_sync_repo(repo, issues, blockers_for, existing):
            synced.append((repo, [i["number"] for i in issues]))
            return {}

        with patch.object(scan, "open_issues", side_effect=lambda r, t: [{"number": 1}]), \
                patch.object(scan.beads, "index_by_external_ref", return_value={}), \
                patch.object(scan.sync, "sync_repo", side_effect=fake_sync_repo):
            scan.sync_all(["o/a", "o/b"], "token")

        self.assertEqual(synced, [("o/a", [1]), ("o/b", [1])])


class SyncIsObservationalTests(unittest.TestCase):
    def test_a_failing_projection_does_not_abort_the_scan(self):
        """Phase 1 runs the sync alongside the working scheduler. A queue that is
        unreachable must cost the projection, never the fleet's actual work."""
        with patch.object(scan.beads, "index_by_external_ref",
                          side_effect=RuntimeError("bd not installed")):
            scan.sync_all_safely(["o/a"], "token")


if __name__ == "__main__":
    unittest.main()
