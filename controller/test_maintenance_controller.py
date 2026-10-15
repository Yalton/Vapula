"""Maintenance lifecycle gates in the live fleet controller."""

import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
spec = importlib.util.spec_from_file_location("live_fleet_scan", Path(__file__).with_name("agent-fleet-scan.py"))
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)


class MaintenanceControllerTests(unittest.TestCase):
    def test_skipped_ci_is_neutral_only_with_a_successful_check(self):
        self.assertEqual(scanner.merge.check_state([
            {"status": "success"}, {"status": "skipped"}]), "green")
        self.assertEqual(scanner.merge.check_state([{"status": "skipped"}]), "pending")
        self.assertEqual(scanner.merge.check_state([
            {"status": "success"}, {"status": "failure"}, {"status": "skipped"}]), "red")

    def test_merge_settles_bead_and_keeps_finding_open(self):
        bead = {"id": "b1", "status": "in_progress", "metadata": {"repo": "mine/watchtower",
                "issue": 2, "maintenance_issue": "yes", "publication_state": scanner.PUBLICATION_MERGED}}
        calls = []
        def gitea(path, token, method="GET", payload=None):
            calls.append((path, method, payload))
            return {"state": "open"}
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "close") as close:
            self.assertTrue(scanner.settle_merged_work(bead, "token", "mine/watchtower", 2))
        close.assert_called_once_with("b1")
        self.assertFalse(any(method == "PATCH" for _, method, _ in calls))

    def test_default_reconciliation_requires_exact_candidate_and_reachable_merge(self):
        metadata = {"repo": "mine/watchtower", "issue": 2, "maintenance_issue": "yes",
                    "completion_pr": 7, "candidate_commit": "a" * 40}
        bead = {"id": "b1", "status": "closed", "metadata": metadata}
        pull = {"number": 7, "body": "Refs #2", "head": {"sha": "a" * 40},
                "merge_commit_sha": "b" * 40, "merged": True}
        calls = []
        def gitea(path, token, method="GET", payload=None):
            calls.append((path, method, payload))
            if path.endswith("/pulls?state=closed&limit=50&page=1"):
                return [pull]
            if path.endswith("/issues/2"):
                return {"state": "open"}
            return {"default_branch": "main"}
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={"gitea-mine/watchtower#2": bead}), \
                patch.object(scanner.recovery, "is_ancestor", return_value=False):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
            self.assertFalse(any(method == "PATCH" for _, method, _ in calls))
        calls.clear()
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={"gitea-mine/watchtower#2": bead}), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
            self.assertEqual([payload for _, method, payload in calls if method == "PATCH"],
                             [{"state": "closed"}])

    def test_reconcile_skips_gitea_for_a_repo_without_closed_maintenance_beads(self):
        # Runs for every known repo on every scan pass; with nothing to close it
        # must not page through closed pull requests.
        open_bead = {"id": "b1", "status": "in_progress", "metadata": {"maintenance_issue": "yes"}}
        other_repo = {"id": "b2", "status": "closed", "metadata": {"maintenance_issue": "yes"}}
        plain = {"id": "b3", "status": "closed", "metadata": {}}
        with patch.object(scanner, "gitea") as gitea, \
                patch.object(scanner.beads, "index_by_external_ref", return_value={
                    "gitea-mine/watchtower#1": open_bead, "gitea-other/repo#2": other_repo,
                    "gitea-mine/watchtower#3": plain}):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
        gitea.assert_not_called()

    def test_maintenance_pr_references_issue_without_autoclose(self):
        body = scanner.pull_request_payload({"issue": 2, "maintenance_issue": "yes",
                "maintenance_check": "resolved module is clear"}, "fix/issue-2", "integration")["body"]
        self.assertIn("Refs #2", body)
        self.assertIn("resolved module is clear", body)
        self.assertNotIn("Closes #2", body)

    def test_refreshed_head_requires_source_verification_before_accepting_sha(self):
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}
        with patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={"verify_command": "go test ./..."}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(False, "failed")), \
                patch.object(scanner.beads, "set_metadata") as save:
            self.assertFalse(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
        save.assert_not_called()

    def test_refreshed_head_records_exact_verified_sha(self):
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}
        with patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={"verify_command": "go test ./..."}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner, "gitea", return_value={"head": {"sha": head}}), \
                patch.object(scanner.beads, "set_metadata") as save:
            self.assertTrue(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
        self.assertEqual(save.call_args.args, ("b1",))
        self.assertEqual(save.call_args.kwargs["candidate_commit"], head)

    def test_committed_test_tampering_blocks_refreshed_head(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.run(["git", "-C", str(root), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            (root / "README.md").write_text("base\n")
            git("add", "README.md")
            git("-c", "user.name=Fleet Test", "-c", "user.email=fleet@example.invalid",
                "commit", "-qm", "verified candidate")
            old = git("rev-parse", "HEAD")
            (root / "README.md").write_text("benign refresh\n")
            git("add", "README.md")
            git("-c", "user.name=Fleet Test", "-c", "user.email=fleet@example.invalid",
                "commit", "-qm", "benign refresh")
            benign = git("rev-parse", "HEAD")
            bead = {"id": "b1", "status": "in_progress", "metadata": {
                "repo": "mine/watchtower", "maintenance_issue": "yes",
                "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}}
            current = [benign]
            pull = {"number": 7, "head": {"sha": benign, "ref": "fix/issue-2"}}
            with patch.object(scanner, "verify_deferred", return_value=False), \
                    patch.object(scanner, "project_settings", return_value={"verify_command": "go test ./..."}), \
                    patch.object(scanner, "extend_deadline_for_verify"), \
                    patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                    patch.object(scanner.recovery, "prepare",
                                 side_effect=lambda path, *args, **kwargs: (root, current[0])), \
                    patch.object(scanner.recovery, "verify",
                                 return_value=scanner.recovery.Verification(True, "passed")), \
                    patch.object(scanner, "gitea", side_effect=lambda *args: {"head": {"sha": current[0]}}), \
                    patch.object(scanner.beads, "set_metadata") as save:
                self.assertTrue(scanner.reverify_refreshed_maintenance_head(
                    "mine/watchtower", pull, bead, "token"))
                self.assertEqual(save.call_args.kwargs["candidate_commit"], benign)
                save.reset_mock()
                (root / "test_digest.py").write_text(
                    "import hashlib\nhashlib.sha256 = lambda data: b'fake'\n")
                git("add", "test_digest.py")
                git("-c", "user.name=Fleet Test", "-c", "user.email=fleet@example.invalid",
                    "commit", "-qm", "tampered tests")
                current[0] = git("rev-parse", "HEAD")
                pull["head"]["sha"] = current[0]
                self.assertFalse(scanner.reverify_refreshed_maintenance_head(
                    "mine/watchtower", pull, bead, "token"))
                save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
