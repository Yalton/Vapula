"""Maintenance lifecycle gates in the live fleet controller."""

import base64
import contextlib
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
spec = importlib.util.spec_from_file_location("live_fleet_scan", Path(__file__).resolve().parents[1] / "agent-fleet-scan.py")
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)


# What a host-breakage worker records; without it the candidate is refused.
BEHAVIOUR_CHANGES = "Docker 29 dropped API 1.24; the client now negotiates. No setup dropped."

class MaintenanceControllerTests(unittest.TestCase):
    def setUp(self):
        # The protected default branch's policy, read from Gitea; these tests
        # fake Gitea per call, so each one that needs a policy patches it.
        self.policy_patch = patch.object(scanner, "maintenance_policy", return_value=None)
        self.policy_patch.start()
        self.addCleanup(self.policy_patch.stop)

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
                patch.object(scanner.beads, "set_metadata") as mark, \
                patch.object(scanner.recovery, "is_ancestor", return_value=False):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
            self.assertFalse(any(method == "PATCH" for _, method, _ in calls))
        calls.clear()
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={"gitea-mine/watchtower#2": bead}), \
                patch.object(scanner.beads, "set_metadata") as mark, \
                patch.object(scanner.recovery, "is_ancestor", return_value=True):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
            self.assertEqual([payload for _, method, payload in calls if method == "PATCH"],
                             [{"state": "closed"}])
            mark.assert_called_once_with("b1", maintenance_default_closed="7")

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

    def test_default_reconciliation_marks_closed_findings_without_git_and_then_skips(self):
        metadata = {"repo": "mine/watchtower", "issue": 2, "maintenance_issue": "yes",
                    "completion_pr": 7, "candidate_commit": "a" * 40}
        bead = {"id": "b1", "status": "closed", "metadata": metadata}
        pull = {"number": 7, "body": "Refs #2", "head": {"sha": "a" * 40},
                "merge_commit_sha": "b" * 40, "merged": True}
        def gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=closed&limit=50&page=1"):
                return [pull]
            if path.endswith("/issues/2"):
                return {"state": "closed"}
            return {"default_branch": "main"}
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={"gitea-mine/watchtower#2": bead}), \
                patch.object(scanner.beads, "set_metadata") as mark, \
                patch.object(scanner.recovery, "is_ancestor", side_effect=AssertionError("no git")):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
        mark.assert_called_once_with("b1", maintenance_default_closed="7")
        done = {**bead, "metadata": {**metadata, "maintenance_default_closed": "7"}}
        with patch.object(scanner, "gitea", side_effect=AssertionError("no Gitea call")), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={"gitea-mine/watchtower#2": done}):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
        # Reopened and fixed again by PR 8: the old marker no longer applies.
        redone = {**bead, "metadata": {**metadata, "completion_pr": 8,
                                       "maintenance_default_closed": "7"}}
        pulled = []
        def gitea_again(path, token, method="GET", payload=None):
            pulled.append(path)
            return [] if "/pulls?" in path else {"default_branch": "main"}
        with patch.object(scanner, "gitea", side_effect=gitea_again), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={"gitea-mine/watchtower#2": redone}):
            scanner.reconcile_maintenance_default("mine/watchtower", "token")
        self.assertTrue(any("/pulls?state=closed" in path for path in pulled))


    def test_default_reconciliation_failure_does_not_stop_other_repositories(self):
        seen = []
        def reconcile_default(repo, token):
            seen.append(repo)
            raise RuntimeError("gitea down")
        with patch.object(scanner, "known_repos", return_value={"mine/a", "mine/b"}), \
                patch.object(scanner, "project_settings", return_value={"integration_branch": "integration"}), \
                patch.object(scanner, "reconcile_merged_pulls"), \
                patch.object(scanner, "reconcile_maintenance_default", side_effect=reconcile_default), \
                patch.object(scanner.view_registry, "record_alert") as alert, \
                patch("builtins.print"):
            scanner.reconcile_known_merges(["mine/a", "mine/b"], "bot", "token")
        self.assertEqual(seen, ["mine/a", "mine/b"])
        self.assertEqual(alert.call_count, 2)

    def test_ancestry_fetch_failure_reports_repo_and_reconciles_next_repo(self):
        pull = {"number": 7, "user": {"login": "bot"},
                "base": {"ref": "integration"}, "merged": True,
                "merge_commit_sha": "merge-sha"}
        def ancestry(url, ancestor, branch, *, token):
            if "mine/a" in url:
                raise subprocess.CalledProcessError(128, ["git", "fetch"])
            return True
        with patch.object(scanner, "known_repos", return_value={"mine/a", "mine/b"}), \
                patch.object(scanner, "project_settings", return_value={"integration_branch": "integration"}), \
                patch.object(scanner, "gitea", return_value=[pull]), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                patch.object(scanner.recovery, "is_ancestor", side_effect=ancestry), \
                patch.object(scanner, "complete_merged_pull") as complete, \
                patch.object(scanner, "reconcile_maintenance_default") as default, \
                patch.object(scanner.view_registry, "record_alert") as alert, \
                patch("builtins.print") as output:
            scanner.reconcile_known_merges(["mine/a", "mine/b"], "bot", "token")
        complete.assert_called_once_with("mine/b", pull, {}, "token")
        default.assert_called_once_with("mine/b", "token")
        self.assertIn("mine/a", alert.call_args.args[0])
        self.assertTrue(any("mine/a" in str(call.args[0]) for call in output.call_args_list))


    def test_maintenance_pr_references_issue_without_autoclose(self):
        body = scanner.pull_request_payload({"issue": 2, "maintenance_issue": "yes",
                "maintenance_check": "resolved module is clear"}, "fix/issue-2", "integration")["body"]
        self.assertIn("Refs #2", body)
        self.assertIn("resolved module is clear", body)
        self.assertNotIn("Closes #2", body)

    def test_a_host_breakage_fix_must_record_its_host_change_and_behaviour_changes(self):
        # Spec, "Proving fixes": the PR names the host change and lists every
        # behaviour change. Like a removal without users_lose, it is refused.
        metadata = {"maintenance_target_kind": "host_breakage", "starting_sha": "base"}
        with patch.object(scanner.maintenance, "verify_host_breakage_change",
                          return_value=(True, "scope ok")) as scope:
            passed, detail = scanner.verify_host_breakage_candidate("/w", metadata)
            self.assertFalse(passed)
            self.assertIn('status "host_fixed" and a non-empty behaviour_changes', detail)
            scope.assert_not_called()
            self.assertEqual(scanner.verify_host_breakage_candidate(
                "/w", {**metadata, "maintenance_behaviour_changes": BEHAVIOUR_CHANGES},
                scope_base="base"), (True, "scope ok"))
        self.assertEqual(scope.call_args.kwargs["scope_base"], "base")
        with tempfile.TemporaryDirectory() as directory:
            outcome = Path(directory, scanner.maintenance.OUTCOME_FILE)
            self.assertIsNone(scanner.maintenance.read_behaviour_changes(directory))
            outcome.write_text(scanner.json.dumps({"status": "not_applicable", "evidence": "x"}))
            self.assertIsNone(scanner.maintenance.read_behaviour_changes(directory))
            outcome.write_text(scanner.json.dumps({"status": "host_fixed",
                                                   "behaviour_changes": " "}))
            with self.assertRaisesRegex(ValueError, "behaviour_changes"):
                scanner.maintenance.read_behaviour_changes(directory)
            outcome.write_text(scanner.json.dumps({"status": "host_fixed",
                                                   "behaviour_changes": BEHAVIOUR_CHANGES}))
            self.assertEqual(scanner.maintenance.read_behaviour_changes(directory),
                             BEHAVIOUR_CHANGES)
        # The worker is asked for it, and the PR carries it fenced, comments broken.
        self.assertIn('"status": "host_fixed"', scanner.UPKEEP_STEPS["host_breakage"])
        body = scanner.pull_request_payload({
            "issue": 2, "maintenance_issue": "yes",
            "maintenance_behaviour_changes": "Docker 29.\nCloses #9 <!-- fleet-owner-merge -->"},
            "fix/issue-2", "integration")["body"]
        self.assertIn("Host change and behaviour changes:\n\n```\nDocker 29.\nCloses #9 <!- -",
                      body)
        self.assertNotIn("<!--", body)

    def test_maintenance_pr_carries_the_worker_explanation_and_what_users_lose(self):
        body = scanner.pull_request_payload({
            "issue": 2, "maintenance_issue": "yes",
            "maintenance_check": "live check passed. Dockerfiles changed: Dockerfile.",
            "maintenance_users_lose": "The --notify flag.",
            "maintenance_explanation": "Dropped Go 1.21 builds.\nCloses #9\n```\nfixes #10"},
            "fix/issue-2", "integration")["body"]
        self.assertTrue(body.startswith("Refs #2\n"))
        self.assertIn("Dockerfiles changed: Dockerfile.", body)
        self.assertIn("What users lose:\n\n```\nThe --notify flag.\n```", body)
        self.assertIn("The worker's explanation:\n\n```\nDropped Go 1.21 builds.", body)
        # The worker cannot close the fence its text sits in.
        self.assertEqual(body.count("```"), 4)
        self.assertTrue(body.rstrip().endswith("fixes #10\n```"))
        self.assertEqual(scanner.pull_work_ref("mine/a", {"body": body}),
                         scanner.sync.external_ref("mine/a", 2))

    def test_worker_text_cannot_carry_the_owner_merge_marker(self):
        marker = scanner.maintenance_scenario.OWNER_MERGE_MARKER
        body = scanner.pull_request_payload({
            "issue": 2, "maintenance_issue": "yes", "maintenance_users_lose": marker,
            "maintenance_explanation": f"Done.\n{marker}\n<!-- other -->"},
            "fix/issue-2", "integration")["body"]
        self.assertNotIn(marker, body)
        self.assertNotIn("<!--", body)
        self.assertIn("<!- - fleet-owner-merge -->", body)

    def test_pr_without_maintenance_text_adds_no_sections(self):
        body = scanner.pull_request_payload({"issue": 2, "maintenance_issue": "yes",
                                             "maintenance_explanation": "  "},
                                            "fix/issue-2", "integration")["body"]
        self.assertEqual(body, "Refs #2")
        ordinary = scanner.pull_request_payload({"issue": 2, "maintenance_explanation": "x"},
                                                "fix/issue-2", "integration")["body"]
        self.assertEqual(ordinary, "Closes #2")

    def test_read_explanation_removes_the_file_and_ignores_bad_ones(self):
        name = scanner.maintenance.EXPLANATION_FILE
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, name)
            self.assertEqual(scanner.maintenance.read_explanation(directory), "")
            path.write_text("  Why v2.6.1.\n")
            self.assertEqual(scanner.maintenance.read_explanation(directory), "Why v2.6.1.")
            self.assertFalse(path.exists())
            cap = scanner.maintenance.MAX_EXPLANATION_CHARS
            path.write_text("x" * cap)
            self.assertEqual(scanner.maintenance.read_explanation(directory), "x" * cap)
            path.write_text("x" * (cap + 1) + "tail")
            with patch("builtins.print") as log:
                self.assertEqual(scanner.maintenance.read_explanation(directory),
                                 "x" * cap + "\n[truncated]")
            self.assertIn("truncated", log.call_args.args[0])
            self.assertFalse(path.exists())
            target = Path(directory, "secret")
            target.write_text("not for the pull request")
            path.symlink_to(target)
            self.assertEqual(scanner.maintenance.read_explanation(directory), "")
            self.assertFalse(path.is_symlink())
            self.assertTrue(target.exists())
            path.mkdir()
            self.assertEqual(scanner.maintenance.read_explanation(directory), "")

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

    def test_accepted_refresh_updates_new_explanation_in_existing_pr_once(self):
        old, head = "a" * 40, "b" * 40
        metadata = {"repo": "mine/watchtower", "issue": 2,
                    "maintenance_issue": "yes", "phase": scanner.PHASE_AWAITING_CI,
                    "candidate_commit": old, "maintenance_check": "source verified",
                    "maintenance_explanation": "New repair explanation"}
        bead = {"id": "b1", "status": "in_progress", "metadata": metadata}
        prior = scanner.pull_request_payload(
            {**metadata, "maintenance_explanation": "Old explanation"},
            "fix/issue-2", "integration")["body"]
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"},
                "base": {"ref": "integration"}, "body": prior}
        patches = []

        def gitea(path, token, method="GET", payload=None):
            self.assertEqual(path, "/repos/mine/watchtower/pulls/7")
            if method == "PATCH":
                patches.append(payload)
                pull.update(payload)
            return pull

        def save(bead_id, **fields):
            self.assertEqual(bead_id, "b1")
            metadata.update(fields)

        with patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "go test ./...", "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "set_metadata", side_effect=save):
            self.assertTrue(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
            self.assertTrue(scanner.accept_refreshed_head(
                "mine/watchtower", 7, bead, head, "", "token"))
        expected = scanner.pull_request_payload(metadata, "fix/issue-2", "integration")["body"]
        self.assertEqual(patches, [{"body": expected}])
        self.assertIn("New repair explanation", pull["body"])
        self.assertNotIn("Old explanation", pull["body"])

    def test_refreshed_head_retains_e2e_files_after_checkout_cleanup_and_updates_pr(self):
        old, head = "a" * 40, "b" * 40
        metadata = {"repo": "mine/watchtower", "issue": 2,
                    "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}
        bead = {"id": "b1", "status": "in_progress", "metadata": metadata}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"},
                "base": {"ref": "integration"}, "body": "old body"}

        def prepare(path, *args, **kwargs):
            path.mkdir(parents=True)
            return path, head

        def verify(candidate, *args, **kwargs):
            run = scanner.evidence.new_run(candidate.workspace)
            (run / "proof.txt").write_text("fresh proof")
            scanner.evidence.finish(run, passed=True, output="flow passed",
                                    files=[{"path": "proof.txt", "bytes": 11,
                                            "sha256": "a" * 64}], omitted=0)
            return scanner.recovery.Verification(True, "passed")

        def gitea(path, token, method="GET", payload=None):
            if method == "PATCH":
                pull.update(payload)
            return pull

        def save(bead_id, **fields):
            metadata.update(fields)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(scanner, "STATE_DIR", Path(directory)), \
                patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "true", "e2e_command": "browser-test",
                    "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=prepare), \
                patch.object(scanner.recovery, "verify", side_effect=verify), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "set_metadata", side_effect=save):
            self.assertTrue(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
            retained = list((Path(directory) / "e2e-evidence").rglob("proof.txt"))
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0].read_text(), "fresh proof")
            self.assertIn("Retained on controller:", metadata["e2e_evidence"])
            self.assertIn(str(retained[0].parent), pull["body"])

    def test_failed_refreshed_e2e_retains_failure_proof_without_accepting_head(self):
        old, head = "a" * 40, "b" * 40
        metadata = {"repo": "mine/watchtower", "issue": 2,
                    "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}
        bead = {"id": "b1", "status": "in_progress", "metadata": metadata}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}

        def prepare(path, *args, **kwargs):
            path.mkdir(parents=True)
            return path, head

        def verify(candidate, *args, **kwargs):
            run = scanner.evidence.new_run(candidate.workspace)
            (run / "failure.txt").write_text("screen failed")
            scanner.evidence.finish(run, passed=False, output="screen failed",
                                    files=[{"path": "failure.txt", "bytes": 13,
                                            "sha256": "a" * 64}], omitted=0)
            return scanner.recovery.Verification(False, "E2E failed")

        def save(bead_id, **fields):
            metadata.update(fields)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(scanner, "STATE_DIR", Path(directory)), \
                patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "true", "e2e_command": "browser-test",
                    "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=prepare), \
                patch.object(scanner.recovery, "verify", side_effect=verify), \
                patch.object(scanner.beads, "set_metadata", side_effect=save), \
                patch.object(scanner, "accept_refreshed_head") as accept:
            self.assertFalse(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
            accept.assert_not_called()
            self.assertEqual(metadata["candidate_commit"], old)
            retained = list((Path(directory) / "e2e-evidence").rglob("failure.txt"))
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0].read_text(), "screen failed")
            self.assertEqual(metadata["e2e_last_archive"], str(retained[0].parent))

    def test_an_unanswered_end_of_support_proof_defers_then_goes_stuck_at_the_cap(self):
        down = scanner.isolation.InfrastructureError("PyPI did not answer for requests")
        for failures, stuck_expected in ((0, False), (1, False), (2, True)):
            bead = {"id": "b1", "metadata": {
                "maintenance_target_kind": "end_of_support", "starting_sha": "base",
                "maintenance_target_id": "2.31.0", "maintenance_target_component": "requests",
                "maintenance_ecosystem": "python", "verify_infra_failures": failures}}
            with patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                              side_effect=down), \
                    patch.object(scanner.beads, "set_metadata") as save, \
                    patch.object(scanner, "mark_repair_stuck") as stuck:
                if stuck_expected:
                    self.assertIsNone(scanner.verify_upkeep_change(bead, "t", "/w"))
                else:
                    with self.assertRaises(scanner.isolation.InfrastructureError):
                        scanner.verify_upkeep_change(bead, "t", "/w")
            save.assert_called_once_with("b1", verify_infra_failures=failures + 1)
            self.assertEqual(stuck.called, stuck_expected)
        self.assertIn("did not answer after 3 attempts", stuck.call_args.args[2])

    def test_refreshed_head_whose_proof_source_is_down_is_deferred_not_refused(self):
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "maintenance_target_kind": "end_of_support", "maintenance_target_id": "v2.5.0",
            "maintenance_target_component": "example.test/kiloton", "starting_sha": "c" * 40,
            "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}
        with patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "go test ./...", "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                             side_effect=scanner.isolation.InfrastructureError("proxy down")), \
                patch.object(scanner, "mark_repair_stuck") as stuck, \
                patch.object(scanner.beads, "set_metadata") as save, \
                patch("builtins.print") as printed:
            self.assertFalse(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
        save.assert_called_once_with("b1", verify_infra_failures=1)
        stuck.assert_not_called()
        self.assertIn("refreshed verification deferred", str(printed.call_args_list))

    def test_refreshed_upkeep_head_fails_closed_without_raising(self):
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "maintenance_target_kind": "end_of_support", "maintenance_target_id": "v2.5.0",
            "maintenance_target_component": "example.test/kiloton", "starting_sha": "c" * 40,
            "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}
        with patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "go test ./...", "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                             return_value=(False, "example.test/kiloton still resolves retired "
                                                  "v2.5.0")) as check, \
                patch.object(scanner, "gitea", return_value={"head": {"sha": head}}), \
                patch.object(scanner.beads, "set_metadata") as save, \
                patch("builtins.print") as printed:
            self.assertFalse(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
        save.assert_not_called()
        self.assertEqual(check.call_args.kwargs["scope_base"], "origin/integration")
        self.assertIn("still resolves retired v2.5.0", str(printed.call_args_list))

    LIVE_POLICY = {"ecosystem": "go", "host": [{"component": "docker-engine",
                                                 "range": "supported"}],
                   "scenario": {"path": "scripts/live-check.sh",
                                "steps": [{"name": "Run once", "source": "README.md"}]}}

    def scoped(self, status, detail="", dockerfiles=()):
        live = scanner.maintenance_live
        return live.Proof(getattr(live, status), detail, dockerfiles)

    def refresh(self, kind, scope, extra=None):
        """Reverify a refreshed head of `kind` whose live scope check returns `scope`."""
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "maintenance_target_kind": kind, "maintenance_target_id": "29",
            "maintenance_target_component": "docker-engine", "starting_sha": "c" * 40,
            "maintenance_behaviour_changes": BEHAVIOUR_CHANGES,
            "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old, **(extra or {})}}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}
        self.policy_patch.stop()
        with patch.object(scanner, "maintenance_policy", return_value=self.LIVE_POLICY), \
                patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "go test ./...", "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify") as extend, \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")) as verify, \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner.maintenance, "verify_host_breakage_change",
                             return_value=(True, "scope ok")) as host_scope, \
                patch.object(scanner.maintenance, "verify_dependency_change",
                             return_value=(True, "gone")), \
                patch.object(scanner.maintenance_live, "scope", return_value=scope) as live_scope, \
                patch.object(scanner.maintenance_live, "prove",
                             side_effect=AssertionError("no live check inline")) as prove, \
                patch.object(scanner, "gitea", return_value={"head": {"sha": head}}), \
                patch.object(scanner.beads, "set_metadata") as save, \
                patch("builtins.print") as printed:
            accepted = scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token")
        return SimpleNamespace(accepted=accepted, save=save, prove=prove, scope=live_scope,
                               host_scope=host_scope, verify=verify,
                               printed=str(printed.call_args_list), extend=extend)

    def test_refreshed_head_in_a_scenario_repo_waits_for_the_live_phase(self):
        for kind, required in (("host_breakage", True), ("dependency", False)):
            run = self.refresh(kind, self.scoped("PASSED"),
                               {"maintenance_target_component": "golang.org/x/text"}
                               if kind == "dependency" else None)
            self.assertFalse(run.accepted)
            run.prove.assert_not_called()
            self.assertNotIn("candidate_commit", run.save.call_args.kwargs)
            record = scanner.json.loads(run.save.call_args.kwargs["live_proof"])
            self.assertEqual((record["path"], record["commit"], record["pull"], record["ref"]),
                             ("refresh", "b" * 40, 7, "fix/issue-2"))
            self.assertEqual((record["base"], record["scope_base"], record["required"]),
                             ("c" * 40, "origin/integration", required))
            self.assertEqual(run.scope.call_args.kwargs["scope_base"], "origin/integration")
            # The verify gets its own budget only; the live check is not in it.
            self.assertIsNone(run.extend.call_args.args[0])
        self.assertEqual(run.host_scope.call_count, 0)

    def test_refreshed_head_outside_its_live_scope_is_not_merged(self):
        run = self.refresh("host_breakage", self.scoped(
            "REFUSED", "the candidate changes scripts/fixture.yml in the live-check scenario's "
                       "scripts/"))
        self.assertFalse(run.accepted)
        run.save.assert_not_called()
        self.assertIn("refreshed live check refused", run.printed)

    def test_refreshed_head_awaiting_its_proof_is_not_verified_again(self):
        record = scanner.json.dumps({"path": "refresh", "commit": "b" * 40})
        run = self.refresh("host_breakage", self.scoped("PASSED"), {"live_proof": record})
        self.assertFalse(run.accepted)
        run.verify.assert_not_called()
        run.save.assert_not_called()
        self.assertIn("awaits its live check", run.printed)

    def finalize(self, kind, scope, *, policy=None, host=(True, "scope ok"), extra=None):
        """Finalize a maintenance candidate of `kind` whose live scope check returns `scope`."""
        candidate = scanner.recovery.Candidate(Path("/projects/c"), "base", True, "dirty")
        bead = {"id": "fleet-9", "title": "Fix docker-engine breakage on 29",
                "description": "x", "status": "in_progress", "labels": ["tier:local"],
                "metadata": {"repo": "mine/watchtower", "issue": 31, "issue_title": "Fix",
                             "source_bead": "", "source_database": "",
                             "phase": scanner.PHASE_RUNNING, "attempt_kind": "normal",
                             "maintenance_issue": "yes", "maintenance_target_kind": kind,
                             "maintenance_target_id": "29",
                             "maintenance_target_component": "docker-engine",
                             "maintenance_behaviour_changes": BEHAVIOUR_CHANGES,
                             "candidate_workspace": "/projects/c",
                             "candidate_branch": "fix/issue-31", "starting_sha": "base",
                             "worker_container": "fleet-test-worker",
                             "worker_endpoint": "http://127.0.0.1:1234",
                             "worker_key": "test-key", "conversation_id": "worker-1",
                             **(extra or {})}}
        self.policy_patch.stop()
        settings = {"verify_command": "go test ./...", "integration_branch": "integration"}
        with contextlib.ExitStack() as stack:
            def fake(target, name, **kwargs):
                return stack.enter_context(patch.object(target, name, **kwargs))
            fake(scanner, "maintenance_policy",
                 return_value=self.LIVE_POLICY if policy is None else policy)
            fake(scanner, "worker_terminal_status", return_value="FINISHED")
            fake(scanner, "verify_deferred", return_value=False)
            fake(scanner, "stop_and_revoke")
            fake(scanner.isolation, "reclaim_candidate")
            fake(scanner, "ingest_discoveries", return_value=[])
            fake(scanner.maintenance, "read_outcome", return_value=None)
            fake(scanner.recovery, "import_candidate", return_value=candidate)
            fake(scanner, "project_settings", return_value=settings)
            extend = fake(scanner, "extend_deadline_for_verify")
            fake(scanner.recovery, "verify",
                 return_value=scanner.recovery.Verification(True, "ok"))
            fake(scanner.tamper, "candidate_findings", return_value=[])
            fake(scanner.maintenance, "verify_host_breakage_change", return_value=host)
            live_scope = fake(scanner.maintenance_live, "scope", return_value=scope)
            prove = fake(scanner.maintenance_live, "prove",
                         side_effect=AssertionError("no live check inline"))
            repair = fake(scanner, "queue_retained_repair")
            stuck = fake(scanner, "mark_repair_stuck")
            fake(scanner, "has_open_work_pr", return_value=False)
            commit = fake(scanner.recovery, "commit", return_value="published-sha")
            push = fake(scanner.recovery, "push")
            gitea = fake(scanner, "gitea", return_value={})
            save = fake(scanner.beads, "set_metadata")
            fake(scanner.view_registry, "record_alert")
            fake(scanner, "note_view_result")
            stack.enter_context(patch("builtins.print"))
            handled = scanner.finalize_terminal_candidate(bead, "token")
        phases = [call.kwargs for call in save.call_args_list]
        return SimpleNamespace(handled=handled, prove=prove, scope=live_scope, repair=repair,
                               stuck=stuck, commit=commit, push=push, gitea=gitea,
                               phases=phases, extend=extend, save=save)

    def test_maintenance_candidate_in_a_scenario_repo_is_held_for_the_live_phase(self):
        run = self.finalize("host_breakage", self.scoped("PASSED", "", ("Dockerfile",)))
        self.assertTrue(run.handled)
        run.prove.assert_not_called()
        self.assertEqual(run.scope.call_args.args, (Path("/projects/c"), self.LIVE_POLICY, "base"))
        self.assertTrue(run.scope.call_args.kwargs["required"])
        # Committed in the retained controller checkout, but neither pushed nor proposed.
        run.commit.assert_called_once()
        run.push.assert_not_called()
        run.gitea.assert_not_called()
        held = run.phases[-1]
        self.assertEqual(held["phase"], scanner.PHASE_AWAITING_LIVE_PROOF)
        record = scanner.json.loads(held["live_proof"])
        self.assertEqual((record["path"], record["workspace"], record["commit"], record["base"]),
                         ("finalize", "/projects/c", "published-sha", "base"))
        self.assertEqual((record["required"], record["dockerfiles"]), (True, ["Dockerfile"]))
        self.assertEqual(held["live_proof_deferrals"], 0)
        self.assertIsNone(run.extend.call_args.args[0])

    def test_candidate_outside_its_live_scope_goes_to_repair_unproven(self):
        with patch.object(scanner.maintenance, "verify_application_candidate",
                          return_value=(True, "regression proven")):
            run = self.finalize("application", self.scoped(
                "REFUSED", "only host-breakage fixes may change Dockerfiles: Dockerfile"))
        self.assertIn("Dockerfiles", run.repair.call_args.args[2])
        run.commit.assert_not_called()
        self.assertFalse(run.scope.call_args.kwargs["required"])

    def test_host_breakage_candidate_outside_its_paths_goes_to_repair_unproven(self):
        run = self.finalize("host_breakage", self.scoped("PASSED"),
                            host=(False, "host-breakage candidate changes files it may not: "
                                         ".fleet.json"))
        self.assertIn(".fleet.json", run.repair.call_args.args[2])
        run.scope.assert_not_called()
        run.commit.assert_not_called()

    def test_unprovable_host_breakage_candidate_is_left_for_a_human(self):
        run = self.finalize("host_breakage", self.scoped(
            "UNPROVABLE", "host-breakage fixes need a scenario in .fleet.json to prove them"))
        self.assertIn("need a scenario", run.stuck.call_args.args[2])
        run.commit.assert_not_called()
        run.repair.assert_not_called()

    # A host end-of-support fix: the Python pilot's python:3.9-slim base image.
    PYTHON_IMAGE = {"maintenance_target_id": "3.9",
                    "maintenance_target_component": "docker-image:python",
                    "maintenance_ecosystem": "python"}
    MOVED = ("docker-image:python moved off retired 3.9 to supported 3.10 Base image moved:\n"
             "```\nDockerfile: python:3.9-slim -> python:3.10-slim\n```\n")

    def test_a_base_image_bump_in_a_scenario_repo_waits_for_the_live_proof(self):
        with patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                          return_value=(True, self.MOVED)):
            run = self.finalize("end_of_support", self.scoped("PASSED", "", ("Dockerfile",)),
                                extra=self.PYTHON_IMAGE)
        run.prove.assert_not_called()
        run.push.assert_not_called()
        self.assertEqual(run.scope.call_args.kwargs["base_image_of"], "docker-image:python")
        self.assertFalse(run.scope.call_args.kwargs["required"])
        held = run.phases[-1]
        self.assertEqual(held["phase"], scanner.PHASE_AWAITING_LIVE_PROOF)
        record = scanner.json.loads(held["live_proof"])
        self.assertEqual((record["base_image_of"], record["dockerfiles"]),
                         ("docker-image:python", ["Dockerfile"]))
        # The live phase proves it at both ends with the same scope, then publishes.
        live = scanner.maintenance_live
        bead = self.held("finalize", base_image_of="docker-image:python", required=False)
        bead["metadata"].update({"maintenance_target_kind": "end_of_support",
                                 "maintenance_check": self.MOVED, **self.PYTHON_IMAGE})
        proved = self.prove_held(bead, live.Proof(
            live.PASSED, "Live check passed on docker-engine 25.0 and 29."))
        self.assertEqual(proved.prove.call_args.kwargs,
                         {"scope_base": None, "required": False,
                          "base_image_of": "docker-image:python"})
        check = proved.publish.call_args.args[1]["maintenance_check"]
        self.assertEqual(check, self.MOVED + " Live check passed on docker-engine 25.0 and 29.")
        body = scanner.pull_request_payload({"issue": 31, "maintenance_issue": "yes",
                                             "maintenance_check": check},
                                            "fix/issue-31", "integration")["body"]
        self.assertIn("```\nDockerfile: python:3.9-slim -> python:3.10-slim\n```\n Live check",
                      body)

    def test_a_base_image_bump_without_a_scenario_publishes_and_says_so(self):
        with patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                          return_value=(True, self.MOVED)):
            run = self.finalize("end_of_support", self.scoped("NONE"), policy={},
                                extra=self.PYTHON_IMAGE)
        run.scope.assert_not_called()
        run.push.assert_called_once()
        self.assertEqual(run.phases[-1]["phase"], scanner.PHASE_AWAITING_CI)
        check = next(c["maintenance_check"] for c in run.phases if "maintenance_check" in c)
        self.assertEqual(check, self.MOVED + " No live check: no scenario.")
        body = next(c.args[3]["body"] for c in run.gitea.call_args_list
                    if len(c.args) > 3 and isinstance(c.args[3], dict) and "body" in c.args[3])
        self.assertIn("No live check: no scenario.", body)
        self.assertIn("Dockerfile: python:3.9-slim -> python:3.10-slim", body)

    def test_a_base_image_refusal_goes_to_repair(self):
        refusal = "Dockerfile changes more than the base image in its FROM lines"
        with patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                          return_value=(False, refusal)):
            run = self.finalize("end_of_support", self.scoped("PASSED"),
                                extra=self.PYTHON_IMAGE)
        self.assertIn(refusal, run.repair.call_args.args[2])
        run.scope.assert_not_called()
        run.commit.assert_not_called()

    def test_a_dependency_end_of_support_fix_keeps_its_scope(self):
        target = {"maintenance_target_id": "2.31.0", "maintenance_target_component": "requests",
                  "maintenance_ecosystem": "python"}
        with patch.object(scanner.maintenance_upkeep, "verify_end_of_support_change",
                          return_value=(True, "requests moved")):
            run = self.finalize("end_of_support", self.scoped("PASSED"), extra=target)
            self.assertEqual(run.scope.call_args.kwargs["base_image_of"], "")
            run = self.finalize("end_of_support", self.scoped("NONE"), policy={}, extra=target)
        check = next(c["maintenance_check"] for c in run.phases if "maintenance_check" in c)
        self.assertEqual(check, "requests moved")

    def test_candidate_without_a_scenario_is_published_at_once(self):
        with patch.object(scanner.maintenance, "verify_application_candidate",
                          return_value=(True, "regression proven")):
            run = self.finalize("application", self.scoped("NONE"), policy={})
        run.scope.assert_not_called()
        run.commit.assert_called_once()
        run.push.assert_called_once()
        self.assertEqual(run.phases[-1]["phase"], scanner.PHASE_AWAITING_CI)

    # The live phase.

    def held(self, path, **extra):
        record = {"path": path, "base": "base", "scope_base": None, "required": True,
                  "ci": False, "dockerfiles": [], "commit": "published-sha",
                  "workspace": "/projects/c", "requested_at": "2026-10-17T00:00:00+00:00",
                  **extra}
        phase = (scanner.PHASE_AWAITING_CI if path == "refresh"
                 else scanner.PHASE_AWAITING_LIVE_PROOF)
        return {"id": "fleet-9", "status": "in_progress", "labels": ["tier:local"], "metadata": {
            "repo": "mine/watchtower", "issue": 31, "phase": phase,
            "maintenance_issue": "yes", "maintenance_target_kind": "host_breakage",
            "candidate_branch": "fix/issue-31", "maintenance_check": "scope ok",
            "conflict_pr": 7, "conflict_head_sha": "pr-head", "conflict_base_sha": "pr-base",
            "live_proof": scanner.json.dumps(record)}}

    def prove_held(self, bead, proof, head="published-sha", pull=None):
        """Run one held bead's live proof; the PR has not moved unless `pull` says so."""
        record = scanner.json.loads(bead["metadata"]["live_proof"])
        if pull is None:
            pull = ({"head": {"sha": "published-sha"}} if record["path"] == "refresh"
                    else {"head": {"sha": "pr-head"}, "base": {"sha": "pr-base"}})
        self.policy_patch.stop()
        with contextlib.ExitStack() as stack:
            def fake(target, name, **kwargs):
                return stack.enter_context(patch.object(target, name, **kwargs))
            fake(scanner, "maintenance_policy", return_value=self.LIVE_POLICY)
            fake(scanner, "project_settings", return_value={"integration_branch": "integration"})
            fake(scanner, "_head", return_value=head)
            prepare = fake(scanner.recovery, "prepare",
                           side_effect=lambda path, *args, **kwargs: (path, "published-sha"))
            prove = fake(scanner.maintenance_live, "prove", return_value=proof)
            publish = fake(scanner, "publish_committed_candidate")
            repair = fake(scanner, "queue_retained_repair")
            stuck = fake(scanner, "mark_repair_stuck")
            accept = fake(scanner, "accept_refreshed_head", return_value=True)
            gitea = fake(scanner, "gitea", return_value=pull)
            conflict = fake(scanner, "finalize_conflict_candidate", return_value=True)
            phase = fake(scanner, "set_phase")
            save = fake(scanner.beads, "set_metadata")
            stack.enter_context(patch("builtins.print"))
            scanner.prove_pending_candidate(bead, "token")
        return SimpleNamespace(prove=prove, publish=publish, repair=repair, stuck=stuck,
                               accept=accept, conflict=conflict, phase=phase, save=save,
                               prepare=prepare, gitea=gitea,
                               saved={k: v for c in save.call_args_list
                                      for k, v in c.kwargs.items()})

    def test_live_phase_publishes_a_candidate_proven_at_both_ends(self):
        live = scanner.maintenance_live
        run = self.prove_held(self.held("finalize"), live.Proof(
            live.PASSED, "Live check passed on docker-engine 25.0 and 29."))
        self.assertEqual(run.prove.call_args.args, ("/projects/c", self.LIVE_POLICY, "base"))
        self.assertEqual(run.prove.call_args.kwargs, {"scope_base": None, "required": True,
                                                      "base_image_of": ""})
        args = run.publish.call_args.args
        self.assertEqual((args[2], args[3], args[4], args[5]),
                         ("/projects/c", "published-sha", "fix/issue-31", False))
        self.assertEqual(args[1]["maintenance_check"],
                         "scope ok Live check passed on docker-engine 25.0 and 29.")
        # The publish clears the record in its pushed phase write, never alone.
        self.assertEqual(run.publish.call_args.kwargs["live_proof"], "")
        self.assertEqual(run.publish.call_args.kwargs["maintenance_check"],
                         "scope ok Live check passed on docker-engine 25.0 and 29.")
        run.save.assert_not_called()
        run.repair.assert_not_called()

    def test_live_proof_is_cleared_only_after_candidate_push(self):
        bead = self.held("finalize")
        fields = {"live_proof": "", "live_proof_result": "passed"}
        with patch.object(scanner, "set_phase") as phase, \
                patch.object(scanner.recovery, "push", side_effect=RuntimeError("push failed")):
            with self.assertRaisesRegex(RuntimeError, "push failed"):
                scanner.publish_committed_candidate(
                    bead, bead["metadata"], "/projects/c", "published-sha",
                    "fix/issue-31", True, "token", None, **fields)
        self.assertEqual(phase.call_count, 1)
        self.assertNotIn("live_proof", phase.call_args.kwargs)

        with patch.object(scanner, "set_phase") as phase, \
                patch.object(scanner.recovery, "push"):
            scanner.publish_committed_candidate(
                bead, bead["metadata"], "/projects/c", "published-sha",
                "fix/issue-31", True, "token", None, **fields)
        self.assertNotIn("live_proof", phase.call_args_list[0].kwargs)
        self.assertEqual(phase.call_args_list[1].kwargs["live_proof"], "")
        self.assertEqual(phase.call_args_list[1].kwargs["live_proof_result"], "passed")

    def test_live_phase_refuses_unproves_and_defers(self):
        live = scanner.maintenance_live
        run = self.prove_held(self.held("finalize"), live.Proof(
            live.REFUSED, "the live-check scenario failed on docker-engine 25.0:\nlog"))
        self.assertIn("docker-engine 25.0", run.repair.call_args.args[2])
        run.publish.assert_not_called()
        run = self.prove_held(self.held("finalize"), live.Proof(
            live.UNPROVABLE, f"the live check cannot run: {live.NO_CYCLE}"))
        self.assertIn("no supported docker-engine cycle in the policy range",
                      run.stuck.call_args.args[2])
        run.publish.assert_not_called()
        run = self.prove_held(self.held("finalize"), live.Proof(
            live.DEFERRED, "the live check on docker-engine 25.0 did not finish: no sysbox-runc"))
        run.publish.assert_not_called()
        run.repair.assert_not_called()
        run.stuck.assert_not_called()
        self.assertEqual(run.saved["live_proof_deferrals"], 1)
        self.assertIn("no sysbox-runc", run.saved["live_proof_result"])
        self.assertNotIn("live_proof", run.saved)  # still held

    def test_live_phase_holds_a_retained_candidate_that_changed(self):
        live = scanner.maintenance_live
        run = self.prove_held(self.held("finalize"), live.Proof(live.PASSED, "x"),
                              head="other-sha")
        run.prove.assert_not_called()
        self.assertIn("missing or changed", run.stuck.call_args.args[2])

    def test_live_phase_returns_a_proven_conflict_merge_to_be_pushed(self):
        live = scanner.maintenance_live
        bead = self.held("conflict", scope_base="integration-base",
                         workspace="/projects/c-controller")
        run = self.prove_held(bead, live.Proof(live.PASSED, "Live check passed."))
        self.assertEqual(run.prove.call_args.kwargs["scope_base"], "integration-base")
        self.assertEqual(run.phase.call_args.args[1], scanner.PHASE_CONFLICT_VERIFYING)
        self.assertEqual(run.phase.call_args.kwargs["candidate_commit"], "published-sha")
        pushed = run.conflict.call_args.args[0]["metadata"]
        self.assertEqual(pushed["phase"], scanner.PHASE_CONFLICT_VERIFYING)
        self.assertEqual(pushed["conflict_trusted_workspace"], "/projects/c-controller")
        run = self.prove_held(bead, live.Proof(live.REFUSED, "failed on docker-engine 29"))
        run.conflict.assert_not_called()
        self.assertIn("docker-engine 29", run.stuck.call_args.args[2])

    def test_live_phase_accepts_or_holds_a_refreshed_head(self):
        live = scanner.maintenance_live
        bead = self.held("refresh", pull=7, ref="fix/issue-31", check="regression proven",
                         scope_base="origin/integration")
        run = self.prove_held(bead, live.Proof(live.PASSED, "Live check passed."))
        self.assertEqual(run.prepare.call_args.kwargs["source"], "published-sha")
        self.assertEqual(run.prove.call_args.kwargs["scope_base"], "origin/integration")
        self.assertEqual(run.accept.call_args.args[1:5],
                         (7, bead, "published-sha", "regression proven Live check passed."))
        run = self.prove_held(bead, live.Proof(live.REFUSED, "failed on docker-engine 29"))
        run.accept.assert_not_called()
        self.assertEqual(scanner.json.loads(run.saved["live_proof"])["status"], "refused")
        run.repair.assert_not_called()

    def test_every_live_proof_outcome_clears_the_record_in_its_phase_write(self):
        live = scanner.maintenance_live
        cleared = {"live_proof": "", "live_proof_deferrals": 0, "live_proof_deferred_at": ""}
        def assert_cleared(kwargs):
            for key, value in cleared.items():
                self.assertEqual(kwargs[key], value)
        run = self.prove_held(self.held("finalize"), live.Proof(live.REFUSED, "failed"))
        assert_cleared(run.repair.call_args.kwargs)
        run.save.assert_not_called()
        run = self.prove_held(self.held("finalize"), live.Proof(live.UNPROVABLE, "no cycle"))
        assert_cleared(run.stuck.call_args.kwargs)
        run.save.assert_not_called()
        run = self.prove_held(self.held("conflict"), live.Proof(live.PASSED, "passed"))
        assert_cleared(run.phase.call_args.kwargs)
        self.assertEqual(run.phase.call_args.args[1], scanner.PHASE_CONFLICT_VERIFYING)
        run.save.assert_not_called()
        run = self.prove_held(self.held("refresh", pull=7), live.Proof(live.PASSED, "passed"))
        assert_cleared(run.accept.call_args.kwargs)
        run.save.assert_not_called()

    def test_a_held_bead_without_its_record_is_marked_stuck(self):
        now = scanner.datetime(2026, 10, 17, 12, tzinfo=scanner.timezone.utc)
        orphan = self.held("finalize")
        orphan["metadata"]["live_proof"] = ""
        broken = {**self.held("finalize"), "id": "b"}
        broken["metadata"]["live_proof"] = "{not json"
        with patch.object(scanner, "mark_repair_stuck") as stuck:
            self.assertEqual(scanner.pending_live_proofs([orphan, broken], now), [])
            stuck.assert_not_called()  # no token: only listing
            self.assertEqual(scanner.pending_live_proofs([orphan, broken], now, "token"), [])
        self.assertEqual([c.args[0]["id"] for c in stuck.call_args_list], ["fleet-9", "b"])
        self.assertIn("live-proof record is missing", stuck.call_args.args[2])
        self.assertEqual(stuck.call_args.kwargs["live_proof"], "")

    def test_a_conflicting_moved_pull_drops_the_proof_for_a_fresh_conflict_repair(self):
        live = scanner.maintenance_live
        for pull in ({"head": {"sha": "new-head"}, "base": {"sha": "pr-base", "ref": "integration"},
                      "mergeable": False},
                     {"head": {"sha": "pr-head"}, "base": {"sha": "new-base", "ref": "integration"},
                      "mergeable": False}):
            with patch.object(scanner.beads, "set_labels") as labels, \
                    patch.object(scanner, "report_work") as report:
                run = self.prove_held(self.held("conflict"), live.Proof(live.PASSED, "x"),
                                      pull=pull)
            run.prove.assert_not_called()
            run.conflict.assert_not_called()
            run.stuck.assert_not_called()  # not a repair give-up
            self.assertEqual(run.gitea.call_args_list[0].args[0],
                             "/repos/mine/watchtower/pulls/7")
            args, kwargs = run.phase.call_args
            # Exactly what handle_unmergeable_pull leaves, from which
            # recover_merge_conflicts launches a new bounded repair.
            self.assertEqual(args[1], scanner.PHASE_STUCK)
            self.assertEqual(kwargs["publication_state"], "merge-conflict")
            self.assertEqual(kwargs["merge_conflict_sha"], pull["head"]["sha"])
            self.assertEqual(kwargs["stuck_reason"],
                             "pull request #7 conflicts with integration")
            self.assertEqual(kwargs["live_proof"], "")
            self.assertIn(scanner.STUCK_LABEL, labels.call_args.args[1])
            self.assertIn("Merging stopped", report.call_args.args[1])
            self.assertNotIn("give_up", report.call_args.kwargs)

    def test_a_moved_pull_that_merges_cleanly_returns_to_ci(self):
        live = scanner.maintenance_live
        for mergeable in (True, None):  # None: Gitea is still checking
            pull = {"head": {"sha": "new-head"}, "base": {"sha": "pr-base"},
                    "mergeable": mergeable}
            with patch.object(scanner.beads, "set_labels") as labels, \
                    patch.object(scanner, "report_work") as report:
                run = self.prove_held(self.held("conflict"), live.Proof(live.PASSED, "x"),
                                      pull=pull)
            run.prove.assert_not_called()
            run.conflict.assert_not_called()
            labels.assert_not_called()
            report.assert_not_called()
            args, kwargs = run.phase.call_args
            self.assertEqual(args[1], scanner.PHASE_AWAITING_CI)
            # Back on its published head; the merge gate re-verifies the moved one.
            self.assertEqual(kwargs["candidate_commit"], "pr-head")
            self.assertEqual(kwargs["live_proof"], "")
            self.assertEqual(run.phase.call_count, 1)

    def test_a_refresh_proof_whose_head_moved_is_dropped_before_cloning(self):
        live = scanner.maintenance_live
        run = self.prove_held(self.held("refresh", pull=7), live.Proof(live.PASSED, "x"),
                              pull={"head": {"sha": "newer"}})
        run.prepare.assert_not_called()
        run.prove.assert_not_called()
        run.accept.assert_not_called()
        self.assertEqual(run.save.call_args.kwargs["live_proof"], "")

    def test_a_refresh_with_no_live_check_left_is_accepted(self):
        # The scenario was removed (or the repo unenrolled) while it waited.
        live = scanner.maintenance_live
        run = self.prove_held(self.held("refresh", pull=7, check="gone"),
                              live.Proof(live.NONE, ""))
        self.assertEqual(run.accept.call_args.args[3:5], ("published-sha", "gone"))
        self.assertNotIn("live_proof", run.saved)

    def test_a_live_job_marks_its_deadline_for_the_watchdog(self):
        state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state, True)
        seen = {}
        def job(bead, token):
            seen.update(scanner.json.loads((state / scanner.LIVE_JOB_FILE).read_text()))
            raise RuntimeError("sysbox gone")
        with patch.object(scanner, "STATE_DIR", state), \
                patch.object(scanner, "_set_alarm"), \
                patch.object(scanner.time, "time", return_value=1000.0), \
                patch.object(scanner, "prove_pending_candidate", side_effect=job), \
                patch.object(scanner, "_defer_live_proof"):
            scanner.run_live_phase("token", [], False, rows=[self.held("finalize")],
                                   state_dir=state / "maintenance")
        self.assertEqual(seen, {"started_at": 1000.0, "kind": "proof", "id": "fleet-9",
                                "deadline_at": 1000.0 + scanner.live_check.live_job_seconds(2)
                                + scanner.VERIFY_DEADLINE_MARGIN_SECONDS})
        self.assertFalse((state / scanner.LIVE_JOB_FILE).exists())

    def test_pending_proofs_are_oldest_first_and_back_off(self):
        now = scanner.datetime(2026, 10, 17, 12, tzinfo=scanner.timezone.utc)
        old = self.held("finalize", requested_at="2026-10-17T01:00:00+00:00")
        new = {**self.held("finalize", requested_at="2026-10-17T02:00:00+00:00"), "id": "b"}
        refresh = {**self.held("refresh"), "id": "r"}
        refused = {**self.held("refresh", status="refused"), "id": "x"}
        backing = {**self.held("finalize", requested_at="2026-10-17T00:00:00+00:00"), "id": "w"}
        backing["metadata"].update(live_proof_deferrals=2,
                                   live_proof_deferred_at="2026-10-17T09:00:00+00:00")
        rows = [new, refused, backing, old, refresh]
        self.assertEqual([b["id"] for b in scanner.pending_live_proofs(rows, now)],
                         ["r", "fleet-9", "b"])
        # Four hours after the second deferral it is due again.
        later = now + scanner.timedelta(hours=1)
        self.assertEqual(scanner.pending_live_proofs([backing], later)[0]["id"], "w")

    def test_live_phase_runs_one_job_under_its_own_alarm(self):
        bead = self.held("finalize")
        alarms = []
        with patch.object(scanner, "_set_alarm", side_effect=alarms.append), \
                patch.dict(scanner._deadline, {"at": 1.0}), \
                patch.object(scanner, "prove_pending_candidate") as prove, \
                patch.object(scanner, "run_live_detection") as detect:
            ran = scanner.run_live_phase("token", [{"repo": "mine/a"}], False, rows=[bead],
                                         state_dir=tempfile.mkdtemp())
        self.assertEqual(ran, "proof")
        prove.assert_called_once()
        detect.assert_not_called()  # one live job per scan, proofs first
        self.assertEqual(alarms, [scanner.live_check.live_job_seconds(2),
                                  scanner.VERIFY_DEADLINE_MARGIN_SECONDS])
        self.assertEqual(scanner.live_check.live_job_seconds(2),
                         2 * scanner.live_check.worst_case_seconds() + 300)

    def test_a_live_job_that_outlives_its_alarm_is_deferred_not_fatal(self):
        bead = self.held("finalize")
        with patch.object(scanner, "_set_alarm"), \
                patch.object(scanner, "prove_pending_candidate",
                             side_effect=scanner.ScanTimeout("scan exceeded")), \
                patch.object(scanner.beads, "set_metadata") as save, \
                patch("builtins.print"):
            self.assertEqual(scanner.run_live_phase("token", [], False, rows=[bead],
                                                    state_dir=tempfile.mkdtemp()), "proof")
        self.assertEqual(save.call_args.kwargs["live_proof_deferrals"], 1)

    def test_live_proof_deferrals_stop_at_the_cap_and_free_the_repository(self):
        # One infrastructure-retry policy: like a verify, three tries then stuck.
        self.assertEqual(scanner.LIVE_PROOF_ATTEMPTS, scanner.VERIFY_INFRA_ATTEMPTS)
        for previous in range(scanner.LIVE_PROOF_ATTEMPTS):
            bead = self.held("finalize")
            bead["metadata"]["live_proof_deferrals"] = previous
            with patch.object(scanner, "_set_alarm"), \
                    patch.object(scanner, "prove_pending_candidate",
                                 side_effect=RuntimeError("no sysbox-runc")), \
                    patch.object(scanner, "mark_repair_stuck") as stuck, \
                    patch.object(scanner.beads, "set_metadata") as save, \
                    patch("builtins.print"):
                scanner.run_live_phase("token", [], False, rows=[bead],
                                       state_dir=tempfile.mkdtemp())
            if previous + 1 < scanner.LIVE_PROOF_ATTEMPTS:
                stuck.assert_not_called()
                self.assertEqual(save.call_args.kwargs["live_proof_deferrals"], previous + 1)
                continue
            save.assert_not_called()
            reason = stuck.call_args.args[2]
            self.assertIn("could not run after 3 attempts", reason)
            self.assertIn("no sysbox-runc", reason)
            self.assertEqual(stuck.call_args.kwargs["live_proof"], "")  # no longer held
        # Stuck, the bead no longer keeps its repository busy.
        held = {**bead, "labels": [scanner.STUCK_LABEL],
                "metadata": {**bead["metadata"], "phase": scanner.PHASE_STUCK,
                             "maintenance_issue": "yes"}}
        with patch.object(scanner, "_is_maintenance_bead", return_value=True), \
                patch.object(scanner.maintenance_view, "suppressed_repos", return_value=set()):
            _, busy, _ = scanner._maintenance_gate_state([held])
        self.assertEqual(busy, set())

    def test_detections_rotate_across_repositories(self):
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        due = [{"repo": name, "period": "2026-W42"} for name in ("mine/c", "mine/a", "mine/b")]
        ran = []
        with patch.object(scanner, "_set_alarm"), \
                patch.object(scanner.maintenance_live, "detect",
                             side_effect=lambda repo, *args, **kwargs: ran.append(repo)
                             or scanner.maintenance_live.Detection("clear", "")), \
                patch.object(scanner.maintenance, "record_live_detection") as record, \
                patch("builtins.print"):
            for _ in range(4):
                scanner.run_live_phase("token", [dict(row, commit="c", policy={}, clone_url="u")
                                                 for row in due], False, rows=[],
                                       state_dir=state)
        self.assertEqual(ran, ["mine/a", "mine/b", "mine/c", "mine/a"])
        self.assertEqual(record.call_args.kwargs, {})  # finished: the period is done

    def test_detected_host_breakage_is_published_and_a_deferral_recorded(self):
        live = scanner.maintenance_live
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        finding = SimpleNamespace(version="29")
        request = {"repo": "mine/a", "commit": "c", "policy": {}, "clone_url": "u",
                   "period": "2026-W42"}
        with patch.object(live, "detect", return_value=live.Detection(live.FOUND, "x", finding)), \
                patch("fleet.maintenance_upkeep.publish_upkeep", return_value=1) as publish, \
                patch.object(scanner.maintenance, "record_live_detection") as record, \
                patch("builtins.print"):
            scanner.run_live_detection(request, "token", state)
        self.assertEqual(publish.call_args.args[:2], ("mine/a", [finding]))
        self.assertEqual(record.call_args.args[:3], (state, "mine/a", "2026-W42"))
        self.assertEqual(record.call_args.kwargs, {})
        with patch.object(live, "detect", return_value=live.Detection(live.DEFERRED, "pull")), \
                patch("fleet.maintenance_upkeep.publish_upkeep") as publish, \
                patch.object(scanner.maintenance, "record_live_detection") as record, \
                patch("builtins.print"):
            scanner.run_live_detection(request, "token", state)
        publish.assert_not_called()
        self.assertEqual(record.call_args.kwargs, {"deferred": True})

    def test_host_breakage_found_after_an_upstream_lead_cites_it(self):
        from fleet import maintenance_upkeep
        live = scanner.maintenance_live
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        finding = maintenance_upkeep.UpkeepFinding(
            "host_breakage", "docker-engine", "docker-engine", "29", {"log_tail": "x"},
            live.SOURCE)
        url = "https://github.com/containrrr/watchtower/issues/1448"
        request = {"repo": "mine/a", "commit": "c", "policy": {}, "clone_url": "u",
                   "period": "2026-W42",
                   "lead": {"url": url, "excerpt": "client version 1.25 is too old"}}
        with patch.object(live, "detect", return_value=live.Detection(live.FOUND, "x", finding)), \
                patch("fleet.maintenance_upkeep.publish_upkeep", return_value=1) as publish, \
                patch.object(scanner.maintenance, "record_live_detection"), \
                patch("builtins.print"):
            scanner.run_live_detection(request, "token", state)
        published = publish.call_args.args[1][0]
        self.assertEqual(published.evidence, {"log_tail": "x", "upstream_lead": url})
        self.assertEqual((published.kind, published.version), ("host_breakage", "29"))

    def test_filed_host_breakage_updates_the_maintenance_view_row(self):
        # vap-u6go: an issue the live phase files shows on the repository's row.
        live = scanner.maintenance_live
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        view = Path(state) / "maintenance.json"
        view.write_text(scanner.json.dumps({"mine/a": {"status": "maintained", "modules": 4,
                                                       "events": []}}))
        filed = {"number": 12, "id": "host breakage", "kind": "host_breakage",
                 "component": "docker-engine", "version": "29", "source": live.SOURCE,
                 "reason": "upkeep check"}

        def publish(repo, findings, token, gitea, created_rows=None, refreshed_rows=None):
            created_rows.append(filed)
            return 1
        request = {"repo": "mine/a", "commit": "c", "policy": {}, "clone_url": "u",
                   "period": "2026-W42"}
        with patch.dict(scanner.os.environ, {"FLEET_MAINTENANCE_VIEW": str(view)}), \
                patch.object(live, "detect", return_value=live.Detection(
                    live.FOUND, "x", SimpleNamespace(version="29"))), \
                patch("fleet.maintenance_upkeep.publish_upkeep", side_effect=publish), \
                patch.object(scanner.maintenance, "record_live_detection"), \
                patch("builtins.print"):
            scanner.run_live_detection(request, "token", state)
            row = scanner.maintenance_view.list_repos()["mine/a"]
        self.assertEqual((row["status"], row["modules"]), ("maintained", 4))
        self.assertEqual([(event["kind"], event["new_issues"]) for event in row["events"]],
                         [("live", [filed])])

    def closed_held(self, root, **changes):
        """A held bead closed before its proof, with its checkout and -controller copy."""
        for name in ("mine-watchtower-issue-31", "mine-watchtower-issue-31-controller"):
            (root / name / ".git").mkdir(parents=True)
        bead = self.held("finalize", workspace=str(root / "mine-watchtower-issue-31-controller"))
        bead.update(status="closed", closed_at="2026-10-22T00:00:00Z", **changes)
        return bead

    def release(self, rows, mounts=()):
        """Run the live phase over *rows*; return what remains under the workspace root."""
        temporary = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temporary, True)
        registry = temporary / "registry.json"
        registry.write_text("{}")
        with patch.object(scanner, "WORKSPACE_ROOT", self.root), \
                patch.dict(scanner.os.environ, {"FLEET_VIEW_REGISTRY": str(registry)}), \
                patch.object(scanner.isolation, "live_mount_sources", return_value=set(mounts)), \
                patch.object(scanner.isolation, "reclaim_candidate"), \
                patch.object(scanner, "prove_pending_candidate") as prove, \
                patch("builtins.print"):
            scanner.run_live_phase("token", [], False, rows=rows, state_dir=temporary / "m")
        prove.assert_not_called()
        return sorted(path.name for path in self.root.iterdir())

    def make_root(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        return self.root

    def test_a_closed_held_bead_releases_its_controller_copy_at_once(self):
        # vap-u6go: never proved, it need not wait for the 7-day prune; the
        # worker's checkout does.
        bead = self.closed_held(self.make_root())
        self.assertEqual(self.release([bead]), ["mine-watchtower-issue-31"])

    def test_a_closed_held_controller_copy_stays_while_anything_still_needs_it(self):
        kept = ["mine-watchtower-issue-31", "mine-watchtower-issue-31-controller"]
        # Retained for a human.
        bead = self.closed_held(self.make_root(), labels=[scanner.STUCK_LABEL])
        self.assertEqual(self.release([bead]), kept)
        # A newer bead for the same issue owns the name.
        bead = self.closed_held(self.make_root())
        newer = {**self.held("finalize"), "id": "fleet-10"}
        with patch.object(scanner, "pending_live_proofs", return_value=[]):
            self.assertEqual(self.release([bead, newer]), kept)
        # A live container mounts it.
        bead = self.closed_held(self.make_root())
        self.assertEqual(self.release([bead], mounts={self.root / kept[1]}), kept)
        # Still held, not closed: the live phase proves it instead.
        bead = {**self.closed_held(self.make_root()), "status": "in_progress"}
        with patch.object(scanner, "pending_live_proofs", return_value=[]):
            self.assertEqual(self.release([bead]), kept)

    def test_dry_run_skips_the_live_phase_with_a_note(self):
        bead = self.held("finalize")
        with patch.object(scanner, "prove_pending_candidate") as prove, \
                patch("builtins.print") as printed:
            self.assertIsNone(scanner.run_live_phase("token", [], True, rows=[bead]))
        prove.assert_not_called()
        self.assertIn("live check skipped in dry run", str(printed.call_args_list))

    def test_held_candidates_are_left_to_the_live_phase(self):
        bead = self.held("finalize")
        self.assertFalse(scanner.ci_phase_allows_retry(bead, {"head": {"sha": "x"}}))
        with patch.object(scanner.beads, "list_all", return_value=[bead]), \
                patch.object(scanner, "finalize_terminal_candidate") as finalize, \
                patch.object(scanner, "finalize_conflict_candidate") as conflict, \
                patch.object(scanner, "stop_and_revoke") as stop:
            scanner.recover_ci_candidates("token")
            with patch.object(scanner.beads, "reopen") as reopen, \
                    patch.object(scanner.isolation, "terminal_status",
                                 side_effect=AssertionError("not inspected")):
                scanner.reconcile("token")
            reopen.assert_not_called()
        finalize.assert_not_called()
        conflict.assert_not_called()
        stop.assert_not_called()

    def conflict(self, scope, policy=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        bead = {"id": "fleet-9", "status": "in_progress", "labels": ["tier:local"], "metadata": {
            "repo": "mine/watchtower", "issue": 31, "maintenance_issue": "yes",
            "maintenance_target_kind": "host_breakage", "starting_sha": "start",
            "maintenance_behaviour_changes": BEHAVIOUR_CHANGES,
            "phase": scanner.PHASE_CONFLICT_RUNNING, "candidate_branch": "fix/issue-31",
            "conflict_head_sha": "head", "conflict_base_sha": "base", "conflict_pr": 7,
            "candidate_workspace": str(Path(tmp) / "worker"),
            "worker_container": "w", "worker_endpoint": "http://127.0.0.1:1",
            "worker_key": "k", "conflict_conversation_id": "c1"}}
        candidate = scanner.recovery.Candidate(Path(tmp) / "worker-controller", "head", True,
                                               "candidate changes found")
        self.policy_patch.stop()
        with contextlib.ExitStack() as stack:
            def fake(target, name, **kwargs):
                return stack.enter_context(patch.object(target, name, **kwargs))
            fake(scanner, "maintenance_policy",
                 return_value=self.LIVE_POLICY if policy is None else policy)
            fake(scanner, "worker_terminal_status", return_value="FINISHED")
            fake(scanner, "verify_deferred", return_value=False)
            fake(scanner, "stop_and_revoke")
            fake(scanner.isolation, "reclaim_candidate")
            fake(scanner.recovery, "import_candidate", return_value=candidate)
            fake(scanner, "project_settings", return_value={"verify_command": "true"})
            fake(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "ok"))
            fake(scanner.tamper, "conflict_findings", return_value=[])
            host = fake(scanner.maintenance, "verify_host_breakage_change",
                        return_value=(True, "scope ok"))
            live_scope = fake(scanner.maintenance_live, "scope", return_value=scope)
            prove = fake(scanner.maintenance_live, "prove",
                         side_effect=AssertionError("no live check inline"))
            fake(scanner.recovery, "commit_conflict", return_value="merge-sha")
            push = fake(scanner.recovery, "push")
            stuck = fake(scanner, "mark_repair_stuck")
            fake(scanner, "gitea", return_value={})
            save = fake(scanner.beads, "set_metadata")
            stack.enter_context(patch("builtins.print"))
            scanner.finalize_conflict_candidate(bead, "token")
        return SimpleNamespace(host=host, scope=live_scope, prove=prove, push=push,
                               stuck=stuck, phases=[c.kwargs for c in save.call_args_list])

    def test_conflict_repair_of_a_maintenance_fix_waits_for_its_live_proof(self):
        run = self.conflict(self.scoped("PASSED"))
        run.prove.assert_not_called()
        run.push.assert_not_called()
        self.assertEqual(run.host.call_args.kwargs["scope_base"], "base")
        self.assertEqual(run.scope.call_args.kwargs["scope_base"], "base")
        held = run.phases[-1]
        self.assertEqual(held["phase"], scanner.PHASE_AWAITING_LIVE_PROOF)
        self.assertEqual(held["candidate_commit"], "merge-sha")
        record = scanner.json.loads(held["live_proof"])
        self.assertEqual((record["path"], record["commit"], record["scope_base"]),
                         ("conflict", "merge-sha", "base"))
        self.assertTrue(record["workspace"].endswith("worker-controller"))
        self.assertFalse(any(p.get("phase") == scanner.PHASE_CONFLICT_VERIFYING
                             for p in run.phases))

    def test_conflict_repair_outside_its_live_scope_is_left_for_a_human(self):
        run = self.conflict(self.scoped("REFUSED", "the candidate changes scripts/live-check.sh"))
        self.assertIn("scripts/live-check.sh", run.stuck.call_args.args[2])
        run.push.assert_not_called()
        self.assertFalse(any(p.get("phase") in (scanner.PHASE_CONFLICT_VERIFYING,
                                                scanner.PHASE_AWAITING_LIVE_PROOF)
                             for p in run.phases))

    def test_worker_prompt_carries_upkeep_instructions_by_target_kind(self):
        from fleet import maintenance_upkeep
        def body(kind):
            return maintenance_upkeep.body("mine/a", maintenance_upkeep.UpkeepFinding(
                kind, "go", "example.test/kiloton", "v2.5.0", {}, "go list"))
        retired = scanner.maintenance_step(body("end_of_support"))
        self.assertIn("oldest stable version that is still supported", retired)
        self.assertIn("Never choose a pre-release", retired)
        self.assertIn("Explain in your final report", retired)
        self.assertNotIn(scanner.maintenance.REGRESSION_FILE, retired)
        broken = scanner.maintenance_step(body("host_breakage"))
        self.assertIn("list every behaviour change", broken)
        self.assertIn("oldest supported host version", broken)
        self.assertIn("name the host change this answers", broken)
        self.assertIn("not change .fleet.json or anything in the live-check scenario script's", broken)
        self.assertIn("Change only dependency manifests, lockfiles and tests", retired)
        self.assertNotIn("FROM line", retired)
        image = scanner.maintenance_step(maintenance_upkeep.body(
            "mine/a", maintenance_upkeep.UpkeepFinding(
                "end_of_support", "python", "docker-image:python", "3.9", {}, "endoflife.date")))
        self.assertEqual(image.split("\n", 1)[1],
                         scanner.UPKEEP_STEPS["end_of_support:host"] + scanner.EXPLANATION_STEP)
        self.assertIn("oldest stable cycle that is still supported", image)
        self.assertIn("change only the tag or digest of the image in its FROM line", image)
        self.assertIn("do not add, delete or rename Dockerfiles", image)
        for step in (retired, broken, image):
            self.assertTrue(step.endswith(scanner.EXPLANATION_STEP))
            self.assertIn(scanner.maintenance.EXPLANATION_FILE, step)
        advisory = scanner.maintenance_step("<!-- maintenance:abc -->")
        self.assertIn(scanner.maintenance.REGRESSION_FILE, advisory)
        self.assertNotIn(scanner.maintenance.EXPLANATION_FILE, advisory)
        self.assertNotIn("pre-release", advisory)
        self.assertEqual(scanner.maintenance_step("plain ticket"), "")

    def test_lockfile_worker_pins_current_versions_without_upgrading(self):
        from fleet import maintenance_upkeep
        body = maintenance_upkeep.body("mine/a", maintenance_upkeep.UpkeepFinding(
            "missing_lockfile", "python", "requirements.txt", "unpinned",
            {"unpinned": ["requests"]}, "Python dependency inventory"))
        step = scanner.maintenance_step(body)
        self.assertIn("Add a lockfile", step)
        self.assertIn("do not upgrade", step)
        self.assertNotIn(scanner.maintenance.REGRESSION_FILE, step)
        self.assertIn("missing_lockfile", scanner.PROVEN_UPKEEP_KINDS)

    def test_upkeep_fixes_go_to_their_own_proof_and_assessments_stay_retained(self):
        metadata = {"maintenance_target_kind": "missing_lockfile", "starting_sha": "base",
                    "maintenance_target_id": "unpinned",
                    "maintenance_target_component": "python dependencies",
                    "maintenance_ecosystem": "python"}
        upkeep = scanner.maintenance_upkeep
        bead = {"id": "b1", "metadata": metadata}
        with patch.object(upkeep, "verify_lockfile_change", return_value=(True, "ok")) as lock, \
                patch.object(upkeep, "verify_lockfile_candidate",
                             return_value=(True, "ok")) as merged:
            self.assertEqual(scanner.verify_upkeep_change(bead, "t", "/w", scope_base="origin/i"),
                             (True, "ok"))
            scanner.verify_upkeep_candidate(bead, "t", "/w")
        lock.assert_called_once_with("/w", "base", scope_base="origin/i", ecosystem="python")
        merged.assert_called_once_with("/w", ecosystem="python")
        eos = {**metadata, "maintenance_target_kind": "end_of_support",
               "maintenance_target_id": "2.31.0", "maintenance_target_component": "requests"}
        with patch.object(upkeep, "verify_end_of_support_change",
                          return_value=(False, "no")) as change:
            scanner.verify_upkeep_change({"id": "b1", "metadata": eos}, "t", "/w")
        change.assert_called_once_with("/w", {"id": "2.31.0", "component": "requests"}, "base",
                                       scope_base=None, ecosystem="python")
        # Host breakage keeps its live proof; an owner-decision assessment publishes nothing.
        self.assertNotIn("host_breakage", scanner.PROVEN_UPKEEP_KINDS | scanner.UNPROVEN_TARGET_KINDS)
        self.assertTrue(scanner.maintenance_live.needs_proof({}, "host_breakage"))
        self.assertEqual(scanner.UNPROVEN_TARGET_KINDS, frozenset({"owner_decision"}))

    def test_maintenance_ecosystem_reads_the_policy_and_fails_on_outage(self):
        self.policy_patch.stop()
        policy = '{"maintenance": {"enabled": true, "ecosystems": ["python"]}}'
        with patch.object(scanner, "fetch_file_for_preflight", return_value=policy):
            self.assertEqual(scanner.maintenance_ecosystem("mine/a", "token"), "python")
        with patch.object(scanner, "fetch_file_for_preflight", return_value=None):
            self.assertEqual(scanner.maintenance_ecosystem("mine/a", "token"), "")
        with patch.object(scanner, "fetch_file_for_preflight", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                scanner.maintenance_ecosystem("mine/a", "token")

    def test_refreshed_python_dependency_head_uses_the_python_adapter(self):
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/pilot", "maintenance_issue": "yes",
            "maintenance_target_kind": "dependency", "maintenance_target_id": "GHSA-1",
            "maintenance_target_component": "gradio", "maintenance_ecosystem": "python",
            "starting_sha": "c" * 40,
            "phase": scanner.PHASE_AWAITING_CI, "candidate_commit": old}}
        pull = {"number": 7, "head": {"sha": head, "ref": "fix/issue-2"}}
        with patch.object(scanner, "verify_deferred", return_value=False), \
                patch.object(scanner, "project_settings", return_value={
                    "verify_command": "pytest", "integration_branch": "integration"}), \
                patch.object(scanner, "extend_deadline_for_verify"), \
                patch.object(scanner.recovery, "is_ancestor", return_value=True), \
                patch.object(scanner.recovery, "prepare", side_effect=lambda path, *args, **kwargs: (path, head)), \
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner.maintenance, "verify_dependency_change",
                             return_value=(True, "gone")) as check, \
                patch.object(scanner, "gitea", return_value={"head": {"sha": head}}), \
                patch.object(scanner.beads, "set_metadata"):
            self.assertTrue(scanner.reverify_refreshed_maintenance_head(
                "mine/pilot", pull, bead, "token"))
        self.assertEqual(check.call_args.kwargs["ecosystem"], "python")

    def test_advisory_prompt_sets_reachability_rules(self):
        step = scanner.maintenance_step("<!-- maintenance:abc -->")
        for text in ("Module level only", "not_applicable", "lists no symbols",
                     "write out whether this program can reach",
                     "Do not default to unresolved", "reachability is unknown", "analyse applicability by hand", "golang.org/x/net/idna",
                     "not to go.mod"):
            self.assertIn(text, step)
        target = scanner.maintenance._target({"id": "GHSA-1", "component": "application",
                                              "kind": "application"})
        self.assertNotIn("Module level only", scanner.maintenance_step(
            "<!-- maintenance:abc -->\n" + target))

    def test_owner_decision_worker_posts_a_recommendation_without_changes(self):
        from fleet import maintenance_upkeep
        body = maintenance_upkeep.body("mine/a", maintenance_upkeep.UpkeepFinding(
            "owner_decision", "go", "github.com/containrrr/shoutrrr", "v0.8.0",
            {"archived": True}, "GitHub repository API"))
        step = scanner.maintenance_step(body)
        for text in ('"recommendation"', scanner.maintenance.OUTCOME_FILE,
                     "Do not change any files", "Swap", "Fork and maintain",
                     "Remove the feature", "heaviest", "how many files and options",
                     "documentation presents the feature as core", "users depend on it",
                     "Never propose rewriting the library"):
            self.assertIn(text, step)
        self.assertNotIn(scanner.maintenance.REGRESSION_FILE, step)
        self.assertNotIn("not_applicable", step)

    def decision_issue(self, number=7):
        from fleet import maintenance_upkeep
        finding = maintenance_upkeep.UpkeepFinding(
            "owner_decision", "go", "github.com/containrrr/shoutrrr", "v0.8.0",
            {"archived": True}, "GitHub repository API")
        return {"number": number, "title": maintenance_upkeep.title(finding),
                "body": maintenance_upkeep.body("mine/watchtower", finding), "labels": []}

    def test_filed_owner_decision_queues_one_assessment_bead(self):
        issue = self.decision_issue()
        rows = [{"number": 7, "kind": "owner_decision"},
                {"number": 8, "kind": "end_of_support"}]
        gets = []
        def gitea(path, token, method="GET", payload=None):
            gets.append(path)
            self.assertEqual((path, method), ("/repos/mine/watchtower/issues/7", "GET"))
            return issue
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner, "project_settings", return_value={"tier": "local"}), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                patch.object(scanner.beads, "create", return_value="fleet-a1") as create:
            self.assertEqual(scanner.queue_decision_assessments("mine/watchtower", rows, "t"),
                             ["fleet-a1"])
        create.assert_called_once()
        call = create.call_args
        self.assertEqual(call.args[0], issue["title"])
        self.assertEqual(call.kwargs["body"], issue["body"])
        self.assertEqual(call.kwargs["labels"], ["tier:local"])
        # Its own reference: issue sync would close a gitea- bead whose issue
        # has no agent label as descoped.
        self.assertEqual(call.kwargs["external_ref"], "upkeep-assessment-mine/watchtower#7")
        self.assertFalse(call.kwargs["external_ref"].startswith(
            scanner.sync.external_ref("mine/watchtower", "")))
        metadata = call.kwargs["metadata"]
        self.assertEqual((metadata["repo"], metadata["issue"]), ("mine/watchtower", 7))
        self.assertEqual(metadata["upkeep_assessment"], "yes")
        # The controller wrote the text, so it is snapshotted like a trusted pickup.
        self.assertEqual(metadata[scanner.sync.SNAPSHOT_KEY],
                         scanner.sync.snapshot_digest(issue["title"], issue["body"]))
        bead = {"id": "fleet-a1", "title": issue["title"], "description": issue["body"],
                "metadata": metadata}
        with patch.object(scanner, "gitea", return_value=issue):
            task = scanner.work_task(bead, "t")
        self.assertEqual(task["number"], 7)
        self.assertTrue(scanner._is_maintenance_bead(bead))

    def test_assessment_is_not_queued_twice_or_for_other_issues(self):
        issue = self.decision_issue()
        with patch.object(scanner, "gitea", return_value=issue), \
                patch.object(scanner, "project_settings", return_value={"tier": "local"}), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={
                    "upkeep-assessment-mine/watchtower#7": {"id": "old"}}), \
                patch.object(scanner.beads, "create") as create:
            self.assertEqual(scanner.queue_decision_assessments(
                "mine/watchtower", [{"number": 7, "kind": "owner_decision"}], "t"), [])
            self.assertEqual(scanner.queue_decision_assessments(
                "mine/watchtower", [{"number": 9, "kind": "end_of_support"}], "t"), [])
        create.assert_not_called()
        plain = {**issue, "body": "edited by hand"}
        with patch.object(scanner, "gitea", return_value=plain), \
                patch.object(scanner, "project_settings", return_value={"tier": "local"}), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                patch.object(scanner.beads, "create") as create, patch("builtins.print"):
            self.assertEqual(scanner.queue_decision_assessments(
                "mine/watchtower", [{"number": 7, "kind": "owner_decision"}], "t"), [])
        create.assert_not_called()

    def test_maintenance_discovery_queues_assessments_for_new_decisions(self):
        result = {"status": "scanned", "inventory": {"modules": []}, "created": 0,
                  "deferred": 0, "new_issues": [{"number": 7, "kind": "owner_decision"}]}
        with patch.object(scanner.maintenance_view, "list_repos", return_value={}), \
                patch.object(scanner.maintenance_view, "scan"), \
                patch.object(scanner.maintenance, "scan_repo", return_value=result), \
                patch.object(scanner, "queue_decision_assessments", return_value=["b"]) as queue, \
                patch("builtins.print"):
            self.assertFalse(scanner.run_maintenance_discovery(["mine/watchtower"], "t", False))
        queue.assert_called_once_with("mine/watchtower", result["new_issues"], "t")
        with patch.object(scanner.maintenance_view, "list_repos", return_value={}), \
                patch.object(scanner.maintenance, "scan_repo", return_value=result), \
                patch.object(scanner, "queue_decision_assessments") as queue, \
                patch("builtins.print"):
            scanner.run_maintenance_discovery(["mine/watchtower"], "t", True)
        queue.assert_not_called()

    def test_maintenance_discovery_prints_gaps_from_a_current_scan(self):
        result = {"status": "current", "inventory": {"modules": []}, "deferred": 0,
                  "upkeep_gaps": ["upstream_leads did not answer: down"]}
        with patch.object(scanner.maintenance_view, "list_repos", return_value={}), \
                patch.object(scanner.maintenance_view, "scan"), \
                patch.object(scanner.maintenance, "scan_repo", return_value=result), \
                patch("builtins.print") as printed:
            self.assertFalse(scanner.run_maintenance_discovery(["mine/watchtower"], "tok-1",
                                                               False))
        self.assertIn("mine/watchtower: upkeep check gap (upstream_leads did not answer: down)",
                      str(printed.call_args_list))

    def test_maintenance_discovery_alerts_on_red_default_branch_ci(self):
        red = {"status": "current", "inventory": {"modules": []}, "deferred": 0,
               "default_ci": {"branch": "main", "commit": "07d131d6" + "0" * 32,
                              "state": "failure", "failing": ["Push to main / build (push)"],
                              "issue": 82, "filed": True}}
        for dry_run in (False, True):
            with patch.object(scanner.maintenance_view, "list_repos", return_value={}), \
                    patch.object(scanner.maintenance_view, "scan"), \
                    patch.object(scanner.maintenance, "scan_repo", return_value=red), \
                    patch.object(scanner.view_registry, "record_alert") as alert, \
                    patch("builtins.print"):
                self.assertFalse(scanner.run_maintenance_discovery(["mine/watchtower"], "t",
                                                                   dry_run))
            if dry_run:
                alert.assert_not_called()
            else:
                alert.assert_called_once_with(
                    "mine/watchtower: default branch main CI failing at 07d131d (issue #82)")
        gap = dict(red, default_ci={"branch": "main", "commit": "a" * 40, "gap": "HTTP 502"})
        with patch.object(scanner.maintenance_view, "list_repos", return_value={}), \
                patch.object(scanner.maintenance_view, "scan"), \
                patch.object(scanner.maintenance, "scan_repo", return_value=gap), \
                patch.object(scanner.view_registry, "record_alert") as alert, \
                patch("builtins.print") as printed:
            scanner.run_maintenance_discovery(["mine/watchtower"], "t", False)
        alert.assert_not_called()
        self.assertIn("mine/watchtower: default-branch CI not read (HTTP 502)",
                      str(printed.call_args_list))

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


def _bead(bead_id, repo, status="open", *, maintenance=True, labels=None, priority=2,
          created="2026-10-14T21:00:00Z", metadata=None):
    body = "<!-- maintenance:abc -->" if maintenance else "plain ticket"
    return {"id": bead_id, "status": status, "description": body, "priority": priority,
            "created_at": created, "labels": list(labels or ["tier:local"]),
            "metadata": {"repo": repo, "issue": 1, **(metadata or {})}}


class MaintenanceConcurrencyTests(unittest.TestCase):
    """One maintenance worker per repository; the next starts after it finishes."""

    W = scanner.MAINTENANCE_WAIT_LABEL

    def gate(self, rows):
        added, removed = [], []
        with patch.object(scanner.beads, "list_all", return_value=rows), \
                patch.object(scanner.beads, "add_label",
                             side_effect=lambda b, l: added.append((b, l))), \
                patch.object(scanner.beads, "remove_label",
                             side_effect=lambda b, l: removed.append((b, l))):
            busy = scanner.gate_maintenance_concurrency()
        return busy, sorted(added), sorted(removed)

    def test_running_maintenance_worker_holds_every_queued_one_in_its_repo(self):
        busy, added, removed = self.gate([
            _bead("run", "mine/a", "in_progress"), _bead("q1", "mine/a"), _bead("q2", "mine/a")])
        self.assertEqual(busy, {"mine/a"})
        self.assertEqual(added, [("q1", self.W), ("q2", self.W)])
        self.assertEqual(removed, [])

    def test_finished_worker_releases_its_repository(self):
        busy, added, removed = self.gate([
            _bead("done", "mine/a", "closed"),
            _bead("n1", "mine/a", labels=["tier:local", self.W]),
            _bead("n2", "mine/a", labels=["tier:local", self.W])])
        self.assertEqual(busy, set())
        self.assertEqual(removed, [("n1", self.W)])
        self.assertEqual(added, [])

    def test_repositories_are_independent_and_plain_tickets_untouched(self):
        busy, added, removed = self.gate([
            _bead("run", "mine/a", "in_progress"), _bead("qa", "mine/a"), _bead("qb", "mine/b"),
            _bead("plain", "mine/a", maintenance=False),
            _bead("plain-run", "mine/c", "in_progress", maintenance=False)])
        self.assertEqual(busy, {"mine/a"})
        self.assertEqual(added, [("qa", self.W)])
        self.assertEqual(removed, [])

    def test_maintenance_flag_from_launch_metadata_counts_as_running(self):
        busy, added, _ = self.gate([
            _bead("run", "mine/a", "in_progress", maintenance=False,
                  metadata={"maintenance_issue": "yes"}), _bead("q", "mine/a")])
        self.assertEqual(busy, {"mine/a"})
        self.assertEqual(added, [("q", self.W)])

    def test_stuck_maintenance_bead_does_not_block_the_chain(self):
        for stuck in (_bead("s", "mine/a", "in_progress", labels=["tier:local", scanner.STUCK_LABEL]),
                      _bead("s", "mine/a", "in_progress", metadata={"phase": scanner.PHASE_STUCK})):
            busy, added, removed = self.gate([stuck, _bead("q", "mine/a", labels=["tier:local", self.W])])
            self.assertEqual(busy, set())
            self.assertEqual(removed, [("q", self.W)])
            self.assertEqual(added, [])

    # -- dispatch with a fake bd queue that honours labels and claim order --

    def run_dispatch(self, rows, *, gate_error=None, max_spawn=5, ecosystem="go"):
        queue = {row["id"]: row for row in rows}
        spawned, reopened = [], []

        def ready_claim(*, actor, exclude_labels):
            for row in sorted(queue.values(), key=lambda r: (r["priority"], r["created_at"])):
                if row["status"] == "open" and not set(row["labels"]) & set(exclude_labels):
                    row["status"] = "in_progress"
                    return dict(row, labels=list(row["labels"]))
            return None

        def add_label(bead_id, label):
            if label not in queue[bead_id]["labels"]:
                queue[bead_id]["labels"].append(label)

        def remove_label(bead_id, label):
            queue[bead_id]["labels"] = [l for l in queue[bead_id]["labels"] if l != label]

        def reopen(bead_id):
            reopened.append(bead_id)
            queue[bead_id]["status"] = "open"

        self.bases = {}

        def spawn(repo, issue, *args, **kwargs):
            spawned.append(issue["id"])
            self.bases[issue["id"]] = kwargs.get("base")
            return SimpleNamespace(conversation="c-" + issue["id"]), "/w", "sha"

        gate = patch.object(scanner, "gate_maintenance_concurrency",
                            side_effect=gate_error) if gate_error else \
            patch.object(scanner.beads, "list_all", side_effect=lambda: list(queue.values()))
        with gate, patch.object(scanner, "provider_usage", return_value={}), \
                patch.object(scanner, "tiers_without_agent", return_value=[]), \
                patch.object(scanner.usage, "unavailable_tiers", return_value=[]), \
                patch.object(scanner, "refuse_unmergeable_work"), \
                patch.object(scanner.beads, "ready", side_effect=lambda **kwargs: [
                    row for row in queue.values() if row["status"] == "open"]), \
                patch.object(scanner.beads, "ready_claim", side_effect=ready_claim), \
                patch.object(scanner.beads, "add_label", side_effect=add_label), \
                patch.object(scanner.beads, "remove_label", side_effect=remove_label), \
                patch.object(scanner.beads, "reopen", side_effect=reopen), \
                patch.object(scanner.beads, "set_metadata") as set_metadata, \
                patch.object(scanner, "set_phase"), \
                patch.object(scanner, "work_task", side_effect=lambda b, t, bot=None: {
                    "id": b["id"], "title": "t", "body": b["description"]}), \
                patch.object(scanner, "project_settings", return_value={"integration_branch": "integration"}), \
                patch.object(scanner, "maintenance_ecosystem", return_value=ecosystem), \
                patch.object(scanner, "spawn", side_effect=spawn), \
                patch.object(scanner, "gitea", return_value={"default_branch": "main"}), \
                patch.object(scanner.isolation, "metadata", return_value={}), \
                patch("builtins.print"):
            count = scanner.dispatch("token", "bot", max_spawn, False)
        self.written = {}
        for call in set_metadata.call_args_list:
            self.written.setdefault(call.args[0], {}).update(call.kwargs)
        return count, spawned, reopened, queue

    def test_maintenance_bead_records_its_ecosystem_and_tickets_do_not(self):
        count, spawned, _, _ = self.run_dispatch([
            _bead("a1", "mine/a", created="1"),
            _bead("t1", "mine/b", maintenance=False, created="2")], ecosystem="python")
        self.assertEqual(sorted(spawned), ["a1", "t1"])
        self.assertEqual(self.written["a1"]["maintenance_ecosystem"], "python")
        self.assertEqual(self.written["t1"]["maintenance_ecosystem"], "")

    def test_scenario_work_starts_from_and_targets_the_default_branch(self):
        from fleet import maintenance_upkeep
        scenario = _bead("s1", "mine/a", created="1")
        scenario["description"] = maintenance_upkeep.body("mine/a", maintenance_upkeep.UpkeepFinding(
            "scenario", "live-check", ".fleet.json", "missing", {}, "maintenance policy"))
        self.run_dispatch([scenario, _bead("b1", "mine/b", created="2")])
        self.assertEqual(self.bases, {"s1": "main", "b1": "integration"})
        self.assertEqual((self.written["s1"]["destination_branch"],
                          self.written["s1"]["maintenance_target_kind"]), ("main", "scenario"))
        self.assertEqual(self.written["b1"]["destination_branch"], "integration")

    def test_one_maintenance_worker_per_repository_in_a_single_scan(self):
        count, spawned, reopened, queue = self.run_dispatch([
            _bead("a1", "mine/a", created="1"), _bead("a2", "mine/a", created="2"),
            _bead("b1", "mine/b", created="3"), _bead("t1", "mine/a", maintenance=False, created="4")])
        self.assertEqual(spawned, ["a1", "b1", "t1"])
        self.assertEqual(count, 3)
        self.assertEqual(reopened, [])
        self.assertIn(self.W, queue["a2"]["labels"])

    def test_busy_repository_launches_no_maintenance_but_still_runs_tickets(self):
        count, spawned, _, _ = self.run_dispatch([
            _bead("run", "mine/a", "in_progress"), _bead("a1", "mine/a"),
            _bead("t1", "mine/a", maintenance=False, created="9")])
        self.assertEqual(spawned, ["t1"])

    def test_unclaimable_head_does_not_stall_the_repository(self):
        # The oldest maintenance bead is excluded by another rule; the next one runs.
        count, spawned, _, _ = self.run_dispatch([
            _bead("edited", "mine/a", created="1", labels=["tier:local", scanner.sync.EDITED_LABEL]),
            _bead("a2", "mine/a", created="2")])
        self.assertEqual(spawned, ["a2"])

    def test_reopened_maintenance_gets_next_turn_before_fresh_sibling(self):
        count, spawned, _, queue = self.run_dispatch([
            _bead("fresh", "mine/a", created="1"),
            _bead("retry", "mine/a", created="2", metadata={"attempts_local": 1})])
        self.assertEqual((count, spawned), (1, ["retry"]))
        self.assertIn(self.W, queue["fresh"]["labels"])

    def test_security_assessment_runs_before_older_monthly_upkeep(self):
        upkeep = _bead("upkeep", "mine/a", created="1")
        upkeep["description"] = "<!-- maintenance-upkeep:mine/a:2026-10 -->"
        advisory = _bead("advisory", "mine/a", created="2")
        count, spawned, _, queue = self.run_dispatch([upkeep, advisory])
        self.assertEqual((count, spawned), (1, ["advisory"]))
        self.assertIn(self.W, queue["upkeep"]["labels"])

    def test_synced_security_issue_precedes_upkeep_without_changing_tier(self):
        rows = []
        def create(title, *, body, external_ref, metadata, labels):
            bead_id = f"b{len(rows) + 1}"
            rows.append({"id": bead_id, "status": "open", "description": body,
                         "priority": 2, "created_at": str(len(rows)), "labels": list(labels),
                         "metadata": metadata})
            return bead_id
        issues = [
            {"number": 6, "title": "Monthly upkeep",
             "body": "<!-- maintenance-upkeep:mine/a:2026-10 -->",
             "labels": ["agent", "tier:frontier"]},
            {"number": 2, "title": "Assess vulnerability",
             "body": "<!-- maintenance:abc -->", "labels": ["agent", "tier:frontier"]},
        ]
        with patch.object(scanner.beads, "create", side_effect=create):
            scanner.sync.sync_repo("mine/a", issues, existing={})
        count, spawned, _, queue = self.run_dispatch(rows)
        self.assertEqual((count, spawned), (1, ["b2"]))
        self.assertIn("tier:frontier", queue["b2"]["labels"])
        self.assertIn(self.W, queue["b1"]["labels"])

    def test_unavailable_retry_does_not_hold_fresh_sibling(self):
        count, spawned, _, _ = self.run_dispatch([
            _bead("retry", "mine/a", created="1", labels=["tier:claude"],
                  metadata={"attempts_claude": 1}),
            _bead("fresh", "mine/a", created="2")])
        self.assertEqual((count, spawned), (1, ["fresh"]))

    def test_dry_run_previews_busy_and_retry_gate_without_mutating_beads(self):
        rows = [_bead("run", "mine/a", "in_progress"),
                _bead("held", "mine/a", created="1"),
                _bead("fresh", "mine/b", created="1"),
                _bead("retry", "mine/b", created="2", metadata={"attempts_local": 1})]
        rows[-1]["metadata"]["issue"] = 4
        with patch.object(scanner, "provider_usage", return_value={}), \
                patch.object(scanner, "tiers_without_agent", return_value=[]), \
                patch.object(scanner.usage, "unavailable_tiers", return_value=[]), \
                patch.object(scanner.beads, "list_all", return_value=rows), \
                patch.object(scanner.beads, "ready", return_value=rows[1:]), \
                patch.object(scanner.beads, "add_label") as add, \
                patch.object(scanner.beads, "remove_label") as remove, \
                patch.object(scanner.beads, "ready_claim") as claim, \
                patch("builtins.print") as printed:
            count = scanner.dispatch("token", "bot", 3, True, used={})
        self.assertEqual(count, 1)
        self.assertTrue(any("mine/b#4: would spawn" in str(call)
                            for call in printed.call_args_list))
        add.assert_not_called()
        remove.assert_not_called()
        claim.assert_not_called()

    def test_dry_run_allows_only_one_fresh_upkeep_per_repository(self):
        rows = [_bead("first", "mine/a", created="1"),
                _bead("second", "mine/a", created="2")]
        for row in rows:
            row["description"] = "<!-- maintenance-upkeep:mine/a:2026-10 -->"
        rows[1]["metadata"]["issue"] = 2
        with patch.object(scanner, "provider_usage", return_value={}), \
                patch.object(scanner, "tiers_without_agent", return_value=[]), \
                patch.object(scanner.usage, "unavailable_tiers", return_value=[]), \
                patch.object(scanner.beads, "list_all", return_value=rows), \
                patch.object(scanner.beads, "ready", return_value=rows) as ready, \
                patch("builtins.print") as printed:
            count = scanner.dispatch("token", "bot", 3, True, used={})
        self.assertEqual(count, 1)
        self.assertTrue(any("mine/a#2: held" in str(call)
                            for call in printed.call_args_list))
        ready.assert_called_once_with(limit=0)

    def test_long_held_maintenance_claim_alerts_once(self):
        started = "2026-01-01T00:00:00Z"
        row = _bead("run", "mine/a", "in_progress",
                    metadata={"phase_started_at": started})
        def save(_bead_id, **fields):
            row["metadata"].update(fields)
        with patch.object(scanner.beads, "list_all", return_value=[row]), \
                patch.object(scanner.beads, "set_metadata", side_effect=save), \
                patch.object(scanner.view_registry, "record_alert") as alert:
            scanner.gate_maintenance_concurrency()
            scanner.gate_maintenance_concurrency()
        alert.assert_called_once()
        self.assertIn("mine/a", alert.call_args.args[0])

    def test_recent_retry_does_not_inherit_old_phase_alert_age(self):
        row = _bead("run", "mine/a", "in_progress",
                    metadata={"phase_started_at": "2026-01-01T00:00:00Z"})
        row["started_at"] = scanner.datetime.now(scanner.timezone.utc).isoformat()
        with patch.object(scanner.beads, "list_all", return_value=[row]), \
                patch.object(scanner.view_registry, "record_alert") as alert:
            scanner.gate_maintenance_concurrency()
        alert.assert_not_called()

    def test_gate_failure_holds_maintenance_but_not_tickets(self):
        count, spawned, reopened, queue = self.run_dispatch([
            _bead("a1", "mine/a", created="1"), _bead("t1", "mine/b", maintenance=False, created="2")],
            gate_error=RuntimeError("bd down"))
        self.assertEqual(spawned, ["t1"])
        self.assertEqual(reopened, ["a1"])
        self.assertIn(self.W, queue["a1"]["labels"])

    def retained(self, bead_id="held", repo="mine/a", **metadata):
        workspace = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workspace, True)
        return _bead(bead_id, repo, "in_progress", labels=["tier:frontier"], metadata={
            "phase": "verification-failed", "attempt_kind": "normal",
            "candidate_workspace": workspace, "recovery_result": "1 failed", **metadata})

    def repair(self, bead, rows, usable):
        """Run one retained repair with frontier usable or not; return the launches."""
        def save(_bead_id, **fields):
            bead["metadata"].update(fields)
        with patch.object(scanner, "advance_retained_tier", return_value=False), \
                patch.object(scanner, "project_settings", return_value={"verify_command": "t"}), \
                patch.object(scanner, "prepare_retained_repair", return_value={"title": "T"}), \
                patch.object(scanner, "provider_usage", return_value={}), \
                patch.object(scanner, "launch_tier", return_value="codex" if usable else None), \
                patch.object(scanner, "wait_for_ticket_agent", return_value=False), \
                patch.object(scanner, "start_isolated", side_effect=lambda *a, **k: (
                    k["on_launch"](), SimpleNamespace(conversation="c1"))[1]) as start, \
                patch.object(scanner.isolation, "metadata", return_value={}), \
                patch.object(scanner.beads, "list_all", return_value=rows), \
                patch.object(scanner.beads, "set_metadata", side_effect=save), \
                patch.object(scanner.view_registry, "record_alert") as alert, \
                patch("builtins.print"):
            scanner.repair_retained_candidate(bead, "token")
        return start.call_count, alert

    def test_repair_waiting_for_frontier_frees_its_repository(self):
        held = self.retained()
        launched, alert = self.repair(held, [held], usable=False)
        self.assertEqual(launched, 0)
        self.assertEqual(held["status"], "in_progress")  # the candidate is kept
        self.assertEqual(held["metadata"]["phase"], "verification-failed")
        self.assertTrue(held["metadata"]["capacity_wait_reason"])
        alert.assert_called_once()
        busy, added, _ = self.gate([held, _bead("q1", "mine/a")])
        self.assertEqual(busy, set())
        self.assertEqual(added, [])
        # A second blocked scan does not repeat the alert.
        _, alert = self.repair(held, [held], usable=False)
        alert.assert_not_called()

    def test_parked_repair_resumes_when_capacity_returns(self):
        held = self.retained(capacity_wait_reason="frontier usage unavailable")
        launched, _ = self.repair(held, [held], usable=True)
        self.assertEqual(launched, 1)
        self.assertEqual(held["metadata"]["capacity_wait_reason"], "")
        busy, _, _ = self.gate([held, _bead("q1", "mine/a")])
        self.assertEqual(busy, {"mine/a"})

    def test_parked_repair_waits_for_a_worker_that_took_its_turn(self):
        held = self.retained(capacity_wait_reason="frontier usage unavailable")
        other = _bead("run", "mine/a", "in_progress")
        launched, _ = self.repair(held, [held, other], usable=True)
        self.assertEqual(launched, 0)
        self.assertTrue(held["metadata"]["capacity_wait_reason"])
        launched, _ = self.repair(held, [held, {**other, "status": "closed"}], usable=True)
        self.assertEqual(launched, 1)

    def test_stale_wait_reason_does_not_free_a_running_repair(self):
        running = self.retained(phase=scanner.PHASE_RUNNING,
                                capacity_wait_reason="frontier usage unavailable")
        busy, _, _ = self.gate([running])
        self.assertEqual(busy, {"mine/a"})


@unittest.skipUnless(shutil.which("bd"), "needs bd for the real claim queue")
class RealMaintenanceClaimTests(unittest.TestCase):
    def test_synced_advisory_claims_before_upkeep_in_real_bd(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            subprocess.run([shutil.which("bd"), "init", "--prefix", "t",
                            "--non-interactive", "--init-if-missing", "--stealth"],
                           cwd=directory, check=True, capture_output=True, text=True)
            issues = [
                {"number": 6, "title": "Monthly upkeep",
                 "body": "<!-- maintenance-upkeep:mine/a:2026-10 -->",
                 "labels": ["agent", "tier:local"]},
                {"number": 2, "title": "Assess vulnerability",
                 "body": "<!-- maintenance:abc -->", "labels": ["agent", "tier:local"]},
            ]
            with patch.object(scanner.beads, "DB_DIR", Path(directory)), \
                    patch.object(scanner.beads, "BD_BIN", shutil.which("bd")), \
                    patch.object(scanner.maintenance_view, "suppressed_repos", return_value=set()):
                ids = scanner.sync.sync_repo("mine/a", issues, existing={})
                started = []
                def spawn(_repo, issue, *_args, **_kwargs):
                    started.append(issue["id"])
                    return SimpleNamespace(conversation="c"), "/workspace", "sha"
                with patch.object(scanner, "tiers_without_agent", return_value=[]), \
                        patch.object(scanner.usage, "unavailable_tiers", return_value=[]), \
                        patch.object(scanner, "refuse_unmergeable_work"), \
                        patch.object(scanner, "work_task", side_effect=lambda bead, _token, bot=None: {
                            "id": bead["id"], "title": bead["title"], "body": bead["description"]}), \
                        patch.object(scanner, "project_settings", return_value={"integration_branch": "integration"}), \
                        patch.object(scanner, "maintenance_ecosystem", return_value="go"), \
                        patch.object(scanner, "spawn", side_effect=spawn), \
                        patch.object(scanner.isolation, "metadata", return_value={}), \
                        patch("builtins.print"):
                    self.assertEqual(scanner.dispatch("token", "bot", 1, False, used={}), 1)
                advisory = ids["gitea-mine/a#2"]
                upkeep = ids["gitea-mine/a#6"]
                self.assertEqual(started, [advisory])
                rows = {row["id"]: row for row in scanner.beads.list_all()}
                self.assertEqual(rows[advisory]["status"], "in_progress")
                self.assertIn(scanner.MAINTENANCE_WAIT_LABEL, rows[upkeep]["labels"])
                self.assertIn("tier:local", rows[advisory]["labels"])


class ScenarioEnrollmentTests(unittest.TestCase):
    """A repo with no host list gets its host list and scenario from its docs, as an owner PR."""

    BASE_CONFIG = {"verify_command": "go test ./...",
                   "maintenance": {"enabled": True, "ecosystems": ["go"]}}
    HOST = [{"component": "docker-engine", "range": "supported"}]
    STEPS = [{"name": "Start a labelled container", "source": "README.md#quick-start"},
             {"name": "Run once and see it replaced", "source": "docs/arguments.md#run-once"}]

    def setUp(self):
        from fleet import maintenance_scenario, maintenance_upkeep
        self.scenario = maintenance_scenario
        self.upkeep = maintenance_upkeep
        policy = patch.object(scanner, "maintenance_policy", return_value=None)
        policy.start()
        self.addCleanup(policy.stop)

    # The trigger.

    def context(self, policy, files=None):
        files = {"Dockerfile": "FROM scratch\n"} if files is None else files
        return self.upkeep.UpkeepContext("mine/watchtower", "a" * 40, policy, {}, files.get)

    def test_a_policy_without_a_host_list_gets_one_scenario_issue(self):
        rows = self.upkeep.scenario_enrollment(self.context({"ecosystem": "go", "host": []}))
        self.assertEqual([(row.kind, row.component) for row in rows], [("scenario", ".fleet.json")])
        self.assertIn(self.upkeep.scenario_enrollment, self.upkeep.PRODUCERS)
        issues = []
        def gitea(path, token, method="GET", payload=None):
            if "/labels" in path:
                return [{"id": 1, "name": "agent"}]
            if method == "POST":
                issues.append({"number": len(issues) + 1, "state": "open", **payload})
                return issues[-1]
            state = "closed" if "state=closed" in path else "open"
            return [issue for issue in issues if issue["state"] == state] if "page=1" in path else []
        for _ in range(2):  # published once, open or closed
            self.upkeep.publish_upkeep("mine/watchtower", rows, "token", gitea)
            for issue in issues:
                issue["state"] = "closed"
        self.assertEqual([(issue["title"], issue["labels"]) for issue in issues],
                         [("Write the live-check scenario", [1])])
        target = scanner.maintenance.target_from_issue(issues[0]["body"])
        self.assertEqual(target["kind"], "scenario")
        self.assertIn("live-check/scenario.sh", issues[0]["body"])
        self.assertIn("directory of its own", issues[0]["body"])

    def test_a_repository_that_does_not_run_under_docker_gets_no_scenario_issue(self):
        # Its scenario would have to name docker-engine; a host list alone is valid.
        self.assertEqual(self.upkeep.scenario_enrollment(self.context(
            {"ecosystem": "go"}, files={"go.mod": "module example.test/cli\ngo 1.22\n"})), [])
        listed = self.upkeep.UpkeepContext(
            "mine/cli", "a" * 40, {"ecosystem": "go"}, {},
            {"docker/Dockerfile.ci": "FROM golang:1.22\n"}.get,
            list_files=lambda directory: {"": ["go.mod"], "docker": ["docker/Dockerfile.ci"]}
            .get(directory))
        self.assertEqual([row.kind for row in self.upkeep.scenario_enrollment(listed)],
                         ["scenario"])
        empty = self.upkeep.UpkeepContext("mine/cli", "a" * 40, {"ecosystem": "go"}, {},
                                          {}.get, list_files=lambda directory: {"": []}
                                          .get(directory))
        self.assertEqual(self.upkeep.scenario_enrollment(empty), [])

    def test_the_trigger_does_not_fire_when_a_host_list_exists(self):
        self.assertEqual(self.upkeep.scenario_enrollment(self.context(
            {"ecosystem": "go", "host": self.HOST, "scenario": None})), [])

    def test_the_worker_prompt_asks_for_cited_steps_within_scope(self):
        body = self.upkeep.body("mine/a", self.upkeep.UpkeepFinding(
            "scenario", "live-check", ".fleet.json", "missing", {}, "maintenance policy"))
        step = scanner.maintenance_step(body)
        self.assertEqual(step, scanner.SCENARIO_STEP)
        for text in ("maintenance.host", "maintenance.scenario", "live-check/scenario.sh",
                     "new directory of its own", "Never put it at the repository root",
                     "ENGINE_VERSION", "REGISTRY", "PROGRAM_IMAGE", "/work",
                     "cites the documentation", "Never cite a URL", "docker-engine",
                     "scenario script's directory", "cannot run the live check here",
                     scanner.maintenance.OUTCOME_FILE):
            self.assertIn(text, step)
        prompt = scanner.WORKER_PROMPT.format(
            number=4, repo="mine/a", workdir="/workspace", issue_title="t", issue_body=body,
            verify_command="go test ./...", memory_step="", module_step="", maintenance_step=step)
        self.assertIn("Never cite a URL", prompt)

    # The controller's checks on the candidate.

    def repo(self, directory, change, *, before=None, stage=True):
        """A real repository at its base commit, with `change(root)` applied (and staged)."""
        root = Path(directory) / "repo"
        root.mkdir()
        git = lambda *args: subprocess.run(["git", "-C", str(root), *args], check=True,
                                           capture_output=True)
        git("init", "-q")
        git("config", "user.email", "test@example.test")
        git("config", "user.name", "Test")
        (root / "README.md").write_text("# Watchtower\n\n## Quick start\n")
        (root / "docs").mkdir()
        (root / "docs" / "arguments.md").write_text("## Run once\n")
        (root / "main.go").write_text("package main\n")
        (root / ".fleet.json").write_text(scanner.json.dumps(self.BASE_CONFIG))
        if before:
            before(root)
        git("add", "-A")
        git("commit", "-qm", "base")
        base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        change(root)
        if stage:
            git("add", "-A")
        return root, base

    def write(self, root, *, steps=None, host=None, path="scripts/live-check.sh", **extra):
        config = scanner.json.loads(scanner.json.dumps(self.BASE_CONFIG))
        config.update(extra)
        config["maintenance"]["host"] = self.HOST if host is None else host
        config["maintenance"]["scenario"] = {"path": path,
                                             "steps": self.STEPS if steps is None else steps}
        (root / ".fleet.json").write_text(scanner.json.dumps(config))
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("#!/bin/sh\nset -e\n")

    def verify(self, change, **kwargs):
        with tempfile.TemporaryDirectory() as directory:
            root, base = self.repo(directory, change, **kwargs)
            return self.scenario.verify_change(root, base)

    def test_a_cited_scenario_within_scope_passes(self):
        passed, detail, policy = self.verify(lambda root: self.write(root))
        self.assertTrue(passed, detail)
        self.assertEqual(policy["host"], self.HOST)
        self.assertEqual(policy["scenario"]["path"], "scripts/live-check.sh")
        self.assertIn("2-step scenario", detail)

    def test_a_step_without_a_citation_is_refused(self):
        passed, detail, _ = self.verify(lambda root: self.write(root, steps=[
            self.STEPS[0], {"name": "Run once"}]))
        self.assertFalse(passed)
        self.assertIn("scenario step 2 (Run once) cites no documentation", detail)
        passed, detail, _ = self.verify(lambda root: self.write(root, steps=[
            {"name": "Run once", "source": "  "}]))
        self.assertIn("cites no documentation", detail)

    def test_a_citation_of_a_missing_or_foreign_file_is_refused(self):
        passed, detail, _ = self.verify(lambda root: self.write(root, steps=[
            {"name": "Run once", "source": "docs/usage.md#run-once"}]))
        self.assertFalse(passed)
        self.assertIn("cites docs/usage.md, which does not exist in the repository", detail)
        passed, detail, _ = self.verify(lambda root: self.write(root, steps=[
            {"name": "Run once", "source": "https://example.test/docs#run"}]))
        self.assertIn("cite a document in this repository", detail)
        passed, detail, _ = self.verify(lambda root: self.write(root, steps=[
            {"name": "Run once", "source": "scripts/live-check.sh"}]))
        self.assertIn("which the candidate wrote", detail)

    def test_a_policy_that_fails_validation_is_refused(self):
        passed, detail, _ = self.verify(lambda root: self.write(
            root, host=[{"component": "kubernetes", "range": "supported"}]))
        self.assertFalse(passed)
        self.assertIn("fails maintenance policy validation", detail)
        def no_host(root):
            self.write(root)
            config = scanner.json.loads((root / ".fleet.json").read_text())
            del config["maintenance"]["host"]
            (root / ".fleet.json").write_text(scanner.json.dumps(config))
        passed, detail, _ = self.verify(no_host)
        self.assertIn("maintenance.scenario requires maintenance.host", detail)
        passed, detail, _ = self.verify(lambda root: self.write(root, verify_command="true"))
        self.assertIn("may change only maintenance.host and maintenance.scenario", detail)

    def test_a_change_outside_its_scope_is_refused(self):
        def outside(root):
            self.write(root)
            (root / "main.go").write_text("package main // changed\n")
        passed, detail, _ = self.verify(outside)
        self.assertFalse(passed)
        self.assertIn("changes main.go; only .fleet.json and the script and new files in "
                      "scripts/ may change", detail)
        def helper(root):
            self.write(root)
            (root / "scripts" / "fixture.json").write_text("{}")
        self.assertTrue(self.verify(helper)[0])
        passed, detail, _ = self.verify(lambda root: None)
        self.assertIn("does not change .fleet.json", detail)

    def test_a_scenario_outside_a_directory_of_its_own_is_refused(self):
        # maintenance_live.scope freezes the script's whole directory: at the
        # root that protects only the script, in src/ it refuses every fix there.
        passed, detail, _ = self.verify(lambda root: self.write(root, path="live-check.sh"))
        self.assertFalse(passed)
        self.assertIn("live-check.sh is at the repository root; put it in a directory of "
                      "its own, such as live-check/scenario.sh", detail)
        def source(root):
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('hi')\n")
        passed, detail, _ = self.verify(lambda root: self.write(root, path="src/live-check.sh"),
                                        before=source)
        self.assertFalse(passed)
        self.assertIn("src/live-check.sh is in src/, which already holds src/app.py", detail)
        self.assertIn("new directory of its own", detail)
        passed, detail, _ = self.verify(lambda root: self.write(root, path="docs/check.sh"))
        self.assertIn("already holds docs/arguments.md", detail)
        passed, detail, _ = self.verify(lambda root: self.write(root, path="src/check/run.sh"),
                                        before=source)
        self.assertTrue(passed, detail)
        passed, detail, policy = self.verify(
            lambda root: self.write(root, path="live-check/scenario.sh"))
        self.assertTrue(passed, detail)
        self.assertEqual(policy["scenario"]["path"], "live-check/scenario.sh")

    def finalize(self, check):
        candidate = scanner.recovery.Candidate(Path("/projects/c"), "base", True, "dirty")
        bead = {"id": "fleet-9", "status": "in_progress", "labels": ["tier:local"],
                "metadata": {"repo": "mine/watchtower", "issue": 31,
                             "issue_title": "Write the live-check scenario",
                             "phase": scanner.PHASE_RUNNING, "attempt_kind": "normal",
                             "maintenance_issue": "yes", "maintenance_target_kind": "scenario",
                             "maintenance_target_id": "missing",
                             "maintenance_target_component": ".fleet.json",
                             "candidate_workspace": "/projects/c",
                             "candidate_branch": "fix/issue-31", "starting_sha": "base",
                             "worker_container": "w", "worker_endpoint": "http://127.0.0.1:1",
                             "worker_key": "k", "conversation_id": "worker-1"}}
        with contextlib.ExitStack() as stack:
            def fake(target, name, **kwargs):
                return stack.enter_context(patch.object(target, name, **kwargs))
            fake(scanner, "worker_terminal_status", return_value="FINISHED")
            fake(scanner, "verify_deferred", return_value=False)
            fake(scanner, "stop_and_revoke")
            fake(scanner.isolation, "reclaim_candidate")
            fake(scanner, "ingest_discoveries", return_value=[])
            fake(scanner.maintenance, "read_outcome", return_value=None)
            fake(scanner.recovery, "import_candidate", return_value=candidate)
            fake(scanner, "project_settings", return_value={"verify_command": "go test ./...",
                                                            "integration_branch": "integration"})
            fake(scanner, "extend_deadline_for_verify")
            fake(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "ok"))
            fake(scanner.tamper, "candidate_findings", return_value=[])
            verify = fake(self.scenario, "verify_change", return_value=check)
            request = fake(scanner, "live_proof_request",
                           side_effect=AssertionError("not the default branch's policy"))
            repair = fake(scanner, "queue_retained_repair")
            commit = fake(scanner.recovery, "commit", return_value="published-sha")
            push = fake(scanner.recovery, "push")
            save = fake(scanner.beads, "set_metadata")
            fake(scanner.view_registry, "record_alert")
            fake(scanner, "note_view_result")
            stack.enter_context(patch("builtins.print"))
            scanner.finalize_terminal_candidate(bead, "token")
        return SimpleNamespace(verify=verify, request=request, repair=repair, commit=commit,
                               push=push, phases=[call.kwargs for call in save.call_args_list])

    def test_a_refused_candidate_goes_to_repair(self):
        run = self.finalize((False, "scenario step 1 (Run) cites no documentation", None))
        self.assertEqual(run.verify.call_args.args, (Path("/projects/c"), "base"))
        self.assertIn("cites no documentation", run.repair.call_args.args[2])
        run.commit.assert_not_called()

    def test_a_checked_candidate_is_held_for_one_run_of_its_own_scenario(self):
        run = self.finalize((True, "scenario candidate writes 1 host component(s)", {}))
        run.repair.assert_not_called()
        run.push.assert_not_called()
        held = run.phases[-1]
        self.assertEqual(held["phase"], scanner.PHASE_AWAITING_LIVE_PROOF)
        record = scanner.json.loads(held["live_proof"])
        self.assertEqual((record["kind"], record["path"], record["commit"], record["workspace"]),
                         ("scenario", "finalize", "published-sha", "/projects/c"))

    # The live phase and the owner pull request.

    def held(self):
        record = {"path": "finalize", "kind": "scenario", "base": "base", "scope_base": None,
                  "required": False, "ci": False, "dockerfiles": [], "commit": "published-sha",
                  "workspace": "/projects/c", "requested_at": "2026-10-17T00:00:00+00:00"}
        return {"id": "fleet-9", "status": "in_progress", "labels": ["tier:local"], "metadata": {
            "repo": "mine/watchtower", "issue": 31, "phase": scanner.PHASE_AWAITING_LIVE_PROOF,
            "issue_title": "Write the live-check scenario",
            "maintenance_issue": "yes", "maintenance_target_kind": "scenario",
            "candidate_branch": "fix/issue-31",
            "maintenance_check": "every step cites documentation in the repository",
            "live_proof": scanner.json.dumps(record)}}

    def prove(self, proof, head="published-sha"):
        live = scanner.maintenance_live
        posted = []
        def gitea(path, token, method="GET", payload=None):
            if method == "POST":
                posted.append((path, payload))
                return {"number": 12}
            if path.endswith("/pulls?state=open&limit=50"):
                return []
            if path == "/repos/mine/watchtower":
                return {"default_branch": "main"}
            raise AssertionError(path)
        with contextlib.ExitStack() as stack:
            def fake(target, name, **kwargs):
                return stack.enter_context(patch.object(target, name, **kwargs))
            fake(scanner, "_head", return_value=head)
            candidate_policy = fake(self.scenario, "candidate_policy", return_value={"host": []})
            run = fake(live, "prove_scenario", return_value=proof)
            fake(live, "prove", side_effect=AssertionError("not proven at both ends"))
            fake(scanner, "project_settings", return_value={"integration_branch": "integration"})
            fake(scanner, "gitea", side_effect=gitea)
            push = fake(scanner.recovery, "push")
            phase = fake(scanner, "set_phase")
            save = fake(scanner.beads, "set_metadata")
            close = fake(scanner.beads, "close")
            fake(scanner.maintenance_view, "outcome")
            stuck = fake(scanner, "mark_repair_stuck")
            stack.enter_context(patch("builtins.print"))
            scanner.prove_pending_candidate(self.held(), "token")
        return SimpleNamespace(run=run, policy=candidate_policy, posted=posted, push=push,
                               close=close, stuck=stuck,
                               phases=[(c.args[1], c.kwargs) for c in phase.call_args_list],
                               saved={k: v for c in save.call_args_list for k, v in c.kwargs.items()})

    def test_a_passing_scenario_is_proposed_to_the_owner_on_the_default_branch(self):
        live = scanner.maintenance_live
        run = self.prove(live.Proof(live.PASSED, "passed on docker-engine 29."))
        self.assertEqual(run.run.call_args.args, ("/projects/c", {"host": []}))
        run.policy.assert_called_once_with("/projects/c")
        run.push.assert_called_once_with("/projects/c", "fix/issue-31", token="token")
        (path, pull), = run.posted
        self.assertEqual(path, "/repos/mine/watchtower/pulls")
        self.assertEqual((pull["base"], pull["head"], pull["title"]),
                         ("main", "fix/issue-31", "Write the live-check scenario"))
        self.assertIn("Closes #31", pull["body"])
        self.assertIn("Live check: passed on docker-engine 29.", pull["body"])
        self.assertIn(self.scenario.OWNER_MERGE_MARKER, pull["body"])
        # The record is cleared after push; the bead ends with the proposal.
        self.assertNotIn("live_proof", run.phases[0][1])
        self.assertEqual(run.phases[1][1]["live_proof"], "")
        self.assertEqual(run.phases[-1][0], scanner.PHASE_OWNER_REVIEW)
        self.assertEqual(run.phases[-1][1]["owner_pull"], 12)
        run.close.assert_called_once_with("fleet-9")

    def test_a_failing_scenario_is_still_proposed_marked_failing_with_its_log(self):
        live = scanner.maintenance_live
        run = self.prove(live.Proof(live.FAILING, "the scenario failed on docker-engine 29: "
                                    "container was not replaced",
                                    log="step 2\ncontainer was not replaced\n```"))
        (_, pull), = run.posted
        self.assertEqual(pull["base"], "main")
        self.assertEqual(pull["title"], "[failing] Write the live-check scenario")
        self.assertIn("the scenario failed on docker-engine 29", pull["body"])
        # The log is fenced, and cannot close its fence.
        self.assertIn("step 2\ncontainer was not replaced\n" + "'" * 3, pull["body"])
        run.close.assert_called_once_with("fleet-9")

    def test_an_infrastructure_failure_defers_with_backoff(self):
        live = scanner.maintenance_live
        run = self.prove(live.Proof(live.DEFERRED, "the live check on docker-engine 29 did not "
                                    "finish: no sysbox-runc"))
        self.assertEqual(run.posted, [])
        run.push.assert_not_called()
        run.close.assert_not_called()
        self.assertEqual(run.saved["live_proof_deferrals"], 1)
        self.assertIn("no sysbox-runc", run.saved["live_proof_result"])

    def test_a_changed_retained_candidate_is_left_for_a_human(self):
        live = scanner.maintenance_live
        run = self.prove(live.Proof(live.PASSED, "x"), head="other")
        run.run.assert_not_called()
        self.assertIn("missing or changed", run.stuck.call_args.args[2])
        self.assertEqual(run.posted, [])

    def test_prove_scenario_runs_once_at_the_newest_stable_engine(self):
        live, check = scanner.maintenance_live, scanner.live_check
        def result(reason, log=""):
            return check.LiveResult(reason == check.PASSED, log, "29", reason)
        def prove(outcome, ends=("25.0", "29")):
            with patch.object(check, "matrix", return_value=ends), \
                    patch.object(check, "run_scenario", return_value=outcome) as run:
                proof = live.prove_scenario("/projects/c", {"host": self.HOST})
            return proof, run
        proof, run = prove(result(check.PASSED))
        self.assertEqual((proof.status, proof.detail), (live.PASSED, "passed on docker-engine 29."))
        self.assertEqual(run.call_args.args, (Path("/projects/c"), {"host": self.HOST}, "29"))
        proof, _ = prove(result(check.SCENARIO, "boom\nnot replaced"))
        self.assertEqual(proof.status, live.FAILING)
        self.assertIn("failed on docker-engine 29: not replaced", proof.detail)
        self.assertEqual(proof.log, "boom\nnot replaced")
        proof, _ = prove(result(check.SETUP, "no Dockerfile"))
        self.assertEqual(proof.status, live.FAILING)
        self.assertIn("could not be set up", proof.detail)
        proof, _ = prove(result(check.INFRASTRUCTURE, "sysbox"))
        self.assertEqual(proof.status, live.DEFERRED)
        proof, run = prove(None, ends=None)
        self.assertEqual(proof.status, live.FAILING)
        run.assert_not_called()

    # Merging.

    def test_the_merge_gate_never_merges_a_scenario_pull_request(self):
        payload = self.scenario.pull_request_payload(
            {"issue": 31, "issue_title": "Write the live-check scenario",
             "live_proof_status": "passed", "live_proof_result": "passed on docker-engine 29."},
            "fix/issue-31", "main")
        merged, pulls = [], []
        def gitea(path, token, method="GET", payload=None):
            if path.endswith("/merge"):
                merged.append(path)
                return {}
            if "/pulls?state=open" in path:
                return pulls
            if path == "/repos/mine/watchtower/contents/.fleet.json":
                return {"encoding": "base64",
                        "content": base64.b64encode(b'{"git_authority":{"merge":"agent"}}').decode()}
            if path == "/repos/mine/watchtower/issues/12/comments?limit=50&page=1":
                return []
            if "/status" in path:
                return {"statuses": [{"status": "success"}]}
            raise AssertionError(path)
        # Proposed to the default branch, and (should integration ever be set
        # to the default branch) skipped for its marker whatever its base.
        for base in ("main", "integration"):
            pulls[:] = [{"number": 12, "user": {"login": "bot"}, "base": {"ref": base},
                         "head": {"sha": "s", "ref": "fix/issue-31"}, "mergeable": True,
                         "body": payload["body"]}]
            with patch.object(scanner, "gitea", side_effect=gitea), \
                    patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                    patch("builtins.print"):
                self.assertEqual(scanner.merge_ready_pulls("mine/watchtower", "integration",
                                                           "bot", "token"), 0)
        self.assertEqual(merged, [])
        # The same pull request without the marker would merge: the marker stops it.
        pulls[0]["body"] = "Refs #31"
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                patch.object(scanner, "complete_merged_pull"), patch("builtins.print"):
            scanner.merge_ready_pulls("mine/watchtower", "integration", "bot", "token")
        self.assertEqual(len(merged), 1)
    def test_a_proposed_bead_whose_close_failed_is_closed_not_requeued(self):
        bead = {"id": "fleet-9", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "issue": 31, "phase": scanner.PHASE_OWNER_REVIEW,
            "maintenance_issue": "yes", "maintenance_target_kind": "scenario",
            "conversation_id": "worker-1"}}
        with patch.object(scanner.beads, "list_all", return_value=[bead]), \
                patch.object(scanner.beads, "close") as close, \
                patch.object(scanner.beads, "reopen") as reopen, \
                patch.object(scanner, "finalize_terminal_candidate") as finalize, \
                patch("builtins.print"):
            scanner.reconcile("token")
            scanner.recover_ci_candidates("token")
        close.assert_called_once_with("fleet-9")
        reopen.assert_not_called()
        finalize.assert_not_called()

    def test_the_ci_precheck_never_holds_scenario_work(self):
        body = self.upkeep.body("mine/a", self.upkeep.UpkeepFinding(
            "scenario", "live-check", ".fleet.json", "missing", {}, "maintenance policy"))
        rows = [{"id": "s1", "description": body, "metadata": {"repo": "mine/a"}},
                {"id": "t1", "description": "plain ticket", "metadata": {"repo": "mine/a"}}]
        with patch.object(scanner.beads, "ready", return_value=rows), \
                patch.object(scanner, "project_settings",
                             return_value={"integration_branch": "integration"}), \
                patch.object(scanner, "ci_workflow_problem", return_value="no CI workflow"), \
                patch.object(scanner, "mark_ci_wait_stuck") as stuck:
            scanner.refuse_unmergeable_work("token", [])
        self.assertEqual([call.args[0]["id"] for call in stuck.call_args_list], ["t1"])
    def test_only_new_files_may_appear_beside_the_script(self):
        def program(root):
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text("print('hi')\n")
        def edits_program(root):
            self.write(root, path="live-check/scenario.sh")
            (root / "src" / "main.py").write_text("print('changed')\n")
        passed, detail, _ = self.verify(edits_program, before=program)
        self.assertFalse(passed)
        self.assertIn("changes src/main.py; only .fleet.json and the script and new files in "
                      "live-check/ may change", detail)
        def deletes_program(root):
            self.write(root, path="live-check/scenario.sh")
            (root / "src" / "main.py").unlink()
        self.assertIn("changes src/main.py", self.verify(deletes_program, before=program)[1])
        def adds_helpers(root):
            self.write(root, path="live-check/scenario.sh")
            (root / "live-check" / "fixtures").mkdir()
            (root / "live-check" / "fixtures" / "compose.yml").write_text("services: {}\n")
            (root / "live-check" / "helper.sh").write_text("")
        passed, detail, _ = self.verify(adds_helpers, before=program)
        self.assertTrue(passed, detail)
        def existing_script(root):
            (root / "scripts").mkdir()
            (root / "scripts" / "live-check.sh").write_text("#!/bin/sh\n")
        passed, detail, _ = self.verify(lambda root: self.write(root), before=existing_script)
        self.assertTrue(passed, detail)

    def test_renaming_an_existing_file_to_the_script_is_refused(self):
        body = "".join(f"echo step {n}\n" for n in range(40))
        def program(root):
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text(body)
        def renames_program(root):
            self.write(root, path="live-check/scenario.sh")
            (root / "src" / "main.py").unlink()
            # Close enough to the original that Git would call it a rename.
            (root / "live-check" / "scenario.sh").write_text("#!/bin/sh\n" + body)
        passed, detail, _ = self.verify(renames_program, before=program)
        self.assertFalse(passed)
        self.assertIn("changes src/main.py", detail)

    def test_a_scenario_in_ci_configuration_is_refused(self):
        for path in (".github/workflows/live-check.sh", ".gitea/live-check.sh"):
            passed, detail, _ = self.verify(lambda root: self.write(root, path=path))
            self.assertFalse(passed)
            self.assertIn("is in CI configuration", detail)

    def test_unstaged_and_untracked_files_are_seen(self):
        def outside(root):
            self.write(root)
            (root / "new-tool.sh").write_text("")
        passed, detail, _ = self.verify(outside, stage=False)
        self.assertFalse(passed)
        self.assertIn("changes new-tool.sh", detail)
        def helper(root):
            self.write(root)
            (root / "scripts" / "helper.sh").write_text("")
        passed, detail, _ = self.verify(helper, stage=False)
        self.assertTrue(passed, detail)

    def test_a_host_list_without_docker_engine_is_refused_for_repair(self):
        passed, detail, _ = self.verify(lambda root: self.write(
            root, host=[{"component": "python", "range": "supported"}]))
        self.assertFalse(passed)
        self.assertIn("maintenance.host has no docker-engine entry", detail)

    def test_an_owner_review_pull_request_gets_no_ci_or_conflict_worker(self):
        for metadata in ({"phase": scanner.PHASE_OWNER_REVIEW},
                         {"phase": scanner.PHASE_STUCK, "publication_state": "merge-conflict",
                          "merge_conflict_sha": "s", "maintenance_issue": "yes",
                          "maintenance_target_kind": "scenario"}):
            bead = {"id": "fleet-9", "status": "in_progress", "labels": ["tier:local"],
                    "metadata": {"repo": "mine/watchtower", "issue": 31, **metadata}}
            pull = {"number": 12, "user": {"login": "bot"}, "mergeable": False,
                    "head": {"sha": "s", "ref": "fix/issue-31"}, "base": {"sha": "b", "ref": "main"},
                    "body": "Closes #31"}
            with patch.object(scanner.beads, "index_by_external_ref",
                              return_value={"gitea-mine/watchtower#31": bead}), \
                    patch.object(scanner, "failing_bot_prs",
                                 return_value=[(pull, {"statuses": []})]), \
                    patch.object(scanner, "gitea", return_value=[pull]), \
                    patch.object(scanner, "spawn_ci_fix") as ci_fix, \
                    patch.object(scanner, "start_isolated") as conflict, \
                    patch.object(scanner, "set_phase") as phase, \
                    patch("builtins.print"):
                self.assertEqual(scanner.remediate_ci_failures(
                    ["mine/watchtower"], "bot", "token", False, 5, {}), 0)
                self.assertEqual(scanner.recover_merge_conflicts(
                    ["mine/watchtower"], "bot", "token", 5, {}), 0)
            ci_fix.assert_not_called()
            conflict.assert_not_called()
            phase.assert_not_called()

    def test_the_merge_gate_knows_owner_review_work_by_its_bead(self):
        merged = []
        pulls = [{"number": 12, "user": {"login": "bot"}, "base": {"ref": "integration"},
                  "head": {"sha": "s", "ref": "fix/issue-31"}, "mergeable": True,
                  "body": "Closes #31"}]  # no marker
        def gitea(path, token, method="GET", payload=None):
            if path.endswith("/merge"):
                merged.append(path)
                return {}
            if "/pulls?state=open" in path:
                return pulls
            if "/status" in path:
                return {"statuses": [{"status": "success"}]}
            raise AssertionError(path)
        for metadata in ({"maintenance_issue": "yes", "maintenance_target_kind": "scenario",
                          "phase": scanner.PHASE_AWAITING_CI},
                         {"phase": scanner.PHASE_OWNER_REVIEW}):
            bead = {"id": "fleet-9", "status": "closed",
                    "metadata": {"repo": "mine/watchtower", "issue": 31, **metadata}}
            with patch.object(scanner, "gitea", side_effect=gitea), \
                    patch.object(scanner.beads, "index_by_external_ref",
                                 return_value={"gitea-mine/watchtower#31": bead}), \
                    patch("builtins.print"):
                self.assertEqual(scanner.merge_ready_pulls("mine/watchtower", "integration",
                                                           "bot", "token"), 0)
        self.assertEqual(merged, [])

    def test_an_integration_branch_that_is_the_default_branch_is_refused(self):
        with patch.object(scanner, "project_settings",
                          return_value={"integration_branch": "main"}), \
                patch.object(scanner, "gitea", return_value={"default_branch": "main"}):
            with self.assertRaisesRegex(ValueError, "integration_branch is 'main', the default "
                                                    "branch"):
                scanner.integration_settings("mine/watchtower", "token")
        with patch.object(scanner, "project_settings",
                          return_value={"integration_branch": "integration"}), \
                patch.object(scanner, "gitea", return_value={"default_branch": "main"}):
            self.assertEqual(scanner.integration_settings("mine/watchtower", "token"),
                             {"integration_branch": "integration"})


class OwnerChoiceControllerTests(unittest.TestCase):
    """The scanner acting on the owner's swap, fork or remove label."""

    REPO = "mine/watchtower"
    SOURCE = "https://github.com/containrrr/shoutrrr"

    def setUp(self):
        from fleet import maintenance_choice, maintenance_upkeep
        self.choice = maintenance_choice
        self.upkeep = maintenance_upkeep
        policy = patch.object(scanner, "maintenance_policy", return_value=None)
        policy.start()
        self.addCleanup(policy.stop)
        user_owner = patch.object(scanner, "owner_is_user", return_value=True)
        self.owner_is_user = user_owner.start()
        self.addCleanup(user_owner.stop)

    def issue(self, *choices, number=7, agent=False, comments=0):
        finding = self.upkeep.UpkeepFinding(
            "owner_decision", "go", "github.com/containrrr/shoutrrr", "v0.8.0",
            {"archived": True, "source": self.SOURCE}, "GitHub repository API")
        names = ["maintenance-decision", *(f"maintenance-choice:{c}" for c in choices),
                 *(["agent"] if agent else [])]
        return {"number": number, "title": self.upkeep.title(finding),
                "body": self.upkeep.body(self.REPO, finding), "comments": comments,
                "labels": [{"name": name} for name in names]}

    def forge(self, issues, events=(), comments=()):
        calls = []
        def gitea(path, token, method="GET", payload=None):
            calls.append((path, method, payload))
            if "/issues?state=open" in path:
                return issues if "page=1" in path else []
            if path.endswith("/timeline?limit=50&page=1"):
                return list(events)
            if "/comments" in path and method == "GET":
                return list(comments)
            if path == f"/repos/{self.REPO}/labels?limit=100":
                return [{"id": 11, "name": "agent"}, {"id": 12, "name": "maintenance-decision"}]
            return {}
        return gitea, calls

    @staticmethod
    def added(name, login, event_id=5):
        return {"id": event_id, "type": "label", "body": "1", "label": {"name": name},
                "user": {"login": login}}

    def writes(self, calls):
        return [(path, method, payload) for path, method, payload in calls if method != "GET"]

    def test_the_owners_choice_adds_the_agent_label(self):
        issue = self.issue("fork")
        gitea, calls = self.forge([issue], [self.added("maintenance-choice:fork", "mine")])
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.maintenance, "_agent_label", return_value=11), \
                patch.object(scanner.beads, "index_by_external_ref") as index, patch("builtins.print"):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        self.assertEqual(self.writes(calls),
                         [(f"/repos/{self.REPO}/issues/7/labels", "POST", {"labels": [11]})])
        index.assert_not_called()  # an answered issue needs no assessment retry

    def test_a_choice_label_added_by_someone_else_is_ignored(self):
        issue = self.issue("remove")
        for login in ("mallory", "bot"):
            gitea, calls = self.forge([issue], [self.added("maintenance-choice:remove", login)])
            with patch.object(scanner, "gitea", side_effect=gitea), patch("builtins.print"):
                self.assertEqual(scanner.act_on_owner_choice(self.REPO, issue, "bot", "t"),
                                 "not-owner")
            self.assertEqual(self.writes(calls), [])

    def test_more_than_one_choice_gets_one_comment_and_nothing_else(self):
        issue = self.issue("swap", "remove")
        gitea, calls = self.forge([issue], [self.added("maintenance-choice:swap", "mine")])
        with patch.object(scanner, "gitea", side_effect=gitea), patch("builtins.print"):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        writes = self.writes(calls)
        self.assertEqual([(path, method) for path, method, _ in writes],
                         [(f"/repos/{self.REPO}/issues/7/comments", "POST")])
        posted = writes[0][2]["body"]
        self.assertIn("more than one choice label", posted)
        gitea, calls = self.forge([issue], comments=[{"body": posted, "user": {"login": "bot"}}])
        with patch.object(scanner, "gitea", side_effect=gitea), patch("builtins.print"):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        self.assertEqual(self.writes(calls), [])

    def test_a_repository_without_the_decision_label_is_not_listed(self):
        calls = []
        def gitea(path, token, method="GET", payload=None):
            calls.append(path)
            return [{"id": 11, "name": "agent"}] if path.endswith("/labels?limit=100") else [{}]
        with patch.object(scanner, "gitea", side_effect=gitea):
            self.assertEqual(scanner.decision_issues(self.REPO, "t"), [])
        self.assertEqual(calls, [f"/repos/{self.REPO}/labels?limit=100"])

    def test_an_issue_already_handed_to_the_fleet_is_left_alone(self):
        ref = scanner.sync.external_ref(self.REPO, 7)
        gitea, calls = self.forge([self.issue("swap", agent=True)])
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={ref: {}}):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        self.assertEqual(self.writes(calls), [])
        self.assertFalse(any("/timeline" in path for path, _, _ in calls))
        # The bot's own agent label, not yet synced: left for sync.
        gitea, calls = self.forge([self.issue("swap", agent=True)],
                                  [self.added("agent", "bot", 8)])
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        self.assertEqual(self.writes(calls), [])

    def test_a_changed_choice_after_the_bead_exists_is_answered_once(self):
        ref = scanner.sync.external_ref(self.REPO, 7)
        bead = {"id": "a1", "status": "open", "metadata": {"maintenance_choice": "swap"}}
        events = [self.added("maintenance-choice:swap", "mine", 5),
                  self.added("maintenance-choice:fork", "mine", 9)]
        posted = []
        for _ in range(3):  # repeated scans: one comment in all
            comments = [{"body": body, "user": {"login": "bot"}} for body in posted]
            gitea, calls = self.forge([self.issue("fork", agent=True)], events, comments)
            with patch.object(scanner, "gitea", side_effect=gitea), \
                    patch.object(scanner.beads, "index_by_external_ref",
                                 return_value={ref: bead}), \
                    patch("builtins.print"):
                scanner.act_on_owner_choices([self.REPO], "t", "bot")
            posted += [payload["body"] for _, _, payload in self.writes(calls)]
        self.assertEqual(len(posted), 1)
        self.assertIn("<!-- maintenance-choice-changed:swap:fork -->", posted[0])
        self.assertIn("`maintenance-choice:swap`", posted[0])
        self.assertEqual(bead["metadata"], {"maintenance_choice": "swap"})  # work unchanged

    def test_an_unchanged_or_non_owner_choice_on_a_bead_posts_nothing(self):
        ref = scanner.sync.external_ref(self.REPO, 7)
        bead = {"id": "a1", "status": "open", "metadata": {"maintenance_choice": "swap"}}
        cases = [("swap", [self.added("maintenance-choice:swap", "mine", 5)]),
                 ("fork", [self.added("maintenance-choice:swap", "mine", 5),
                           self.added("maintenance-choice:fork", "mallory", 9)]),
                 ("fork", [self.added("maintenance-choice:swap", "mine", 5),
                           self.added("maintenance-choice:fork", "bot", 9)])]
        for label, events in cases:
            gitea, calls = self.forge([self.issue(label, agent=True)], events)
            with patch.object(scanner, "gitea", side_effect=gitea), \
                    patch.object(scanner.beads, "index_by_external_ref",
                                 return_value={ref: bead}), \
                    patch("builtins.print"):
                scanner.act_on_owner_choices([self.REPO], "t", "bot")
            self.assertEqual(self.writes(calls), [], label)

    def test_a_stray_agent_label_is_removed_once_and_the_choice_still_counts(self):
        events = [self.added("agent", "mallory", 4)]
        gitea, calls = self.forge([self.issue(agent=True)], events)
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.maintenance, "_agent_label", return_value=11), \
                patch.object(scanner.beads, "index_by_external_ref",
                             return_value={"upkeep-assessment-mine/watchtower#7": {}}), \
                patch("builtins.print"):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        writes = self.writes(calls)
        self.assertEqual([(path, method) for path, method, _ in writes],
                         [(f"/repos/{self.REPO}/issues/7/labels/11", "DELETE"),
                          (f"/repos/{self.REPO}/issues/7/comments", "POST")])
        self.assertIn("<!-- maintenance-stray-agent:4 -->", writes[1][2]["body"])
        # Explained once per label event; and an owner choice beside it still acts.
        comment = {"body": writes[1][2]["body"], "user": {"login": "bot"}}
        events = [self.added("agent", "mallory", 4), self.added("maintenance-choice:swap", "mine", 6)]
        gitea, calls = self.forge([self.issue("swap", agent=True)], events, [comment])
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.maintenance, "_agent_label", return_value=11), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                patch("builtins.print"):
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        self.assertEqual([(path, method) for path, method, _ in self.writes(calls)],
                         [(f"/repos/{self.REPO}/issues/7/labels/11", "DELETE"),
                          (f"/repos/{self.REPO}/issues/7/labels", "POST")])

    def test_choices_on_an_organisation_repository_are_not_acted_on(self):
        self.owner_is_user.return_value = False
        issue = self.issue("swap")
        gitea, calls = self.forge([issue], [self.added("maintenance-choice:swap", "mine")])
        with patch.object(scanner, "gitea", side_effect=gitea), patch("builtins.print") as said:
            self.assertEqual(scanner.act_on_owner_choice(self.REPO, issue, "bot", "t"),
                             "organisation")
        self.assertEqual(self.writes(calls), [])
        self.assertIn("organisation", " ".join(str(call) for call in said.call_args_list))

    def test_choices_on_an_organisation_repository_count_from_its_named_owner(self):
        self.owner_is_user.return_value = False
        issue = self.issue("swap")
        from settings_fixture import sample
        raw = sample()
        raw["fleet"]["org_owners"] = {self.REPO.split("/")[0]: "mine"}
        settings = scanner.fleet_settings.validate(raw)
        for chooser, status in (("mine", "chosen"), ("someone", "not-owner")):
            gitea, _ = self.forge([issue], [self.added("maintenance-choice:swap", chooser)])
            with self.subTest(chooser=chooser), patch.object(scanner, "FLEET_SETTINGS", settings), \
                    patch.object(scanner, "gitea", side_effect=gitea), \
                    patch.object(scanner.maintenance, "_agent_label", return_value=11), \
                    patch("builtins.print"):
                self.assertEqual(scanner.act_on_owner_choice(self.REPO, issue, "bot", "t"), status)
        self.owner_is_user.assert_not_called()

    def test_intake_records_the_owners_choice_in_bead_metadata(self):
        issue = {**self.issue("fork", agent=True), "trusted_label_event": 9}
        owner = [self.added("maintenance-choice:fork", "mine"), self.added("agent", "bot", 8)]
        gitea, _ = self.forge([], owner)
        with patch.object(scanner, "gitea", side_effect=gitea), patch("builtins.print"):
            picked = scanner.owner_choice_pickup(self.REPO, issue, "bot", "t")
            self.assertNotIn("maintenance_choice", scanner.owner_choice_pickup(
                self.REPO, self.issue("fork", "swap", agent=True), "bot", "t"))
            self.assertNotIn("maintenance_choice", scanner.owner_choice_pickup(
                self.REPO, {"number": 7, "labels": [{"name": "agent"},
                                                    {"name": "maintenance-choice:fork"}]},
                "bot", "t"))
        self.assertEqual(picked["maintenance_choice"], "fork")
        with patch.object(scanner.beads, "create", return_value="b9") as create:
            scanner.sync.sync_repo(self.REPO, [picked], {})
        self.assertEqual(create.call_args.kwargs["metadata"]["maintenance_choice"], "fork")

    def test_a_trusted_labeler_who_is_not_the_owner_cannot_choose(self):
        # Both labels added by a trusted labeler: the pickup is taken, with no choice.
        issue = {**self.issue("remove", agent=True), "trusted_label_event": 9}
        events = [self.added("maintenance-choice:remove", "helper"), self.added("agent", "helper", 8)]
        gitea, _ = self.forge([], events)
        with patch.object(scanner, "gitea", side_effect=gitea), patch("builtins.print"):
            picked = scanner.owner_choice_pickup(self.REPO, issue, "bot", "t")
        self.assertNotIn("maintenance_choice", picked)
        def unreadable(*args, **kwargs):
            raise RuntimeError("timeline down")
        with patch.object(scanner, "gitea", side_effect=unreadable), patch("builtins.print"):
            self.assertNotIn("maintenance_choice", scanner.owner_choice_pickup(
                self.REPO, issue, "bot", "t"))

    def test_each_choice_has_its_own_worker_steps(self):
        body = self.issue()["body"]
        self.assertEqual(scanner.maintenance_step(body), scanner.OWNER_DECISION_STEP)
        self.assertEqual(scanner.maintenance_step(
            body, {"maintenance_choice": "swap", "upkeep_assessment": "yes"}),
            scanner.OWNER_DECISION_STEP)
        for choice in ("swap", "fork", "remove"):
            step = scanner.maintenance_step(body, {
                "maintenance_choice": choice, "maintenance_fork": "mine/shoutrrr",
                "maintenance_fork_clone": "https://repo.example.test/mine/shoutrrr.git",
                "maintenance_fork_module": "repo.example.test/mine/shoutrrr"})
            self.assertIn(scanner.UPKEEP_STEPS[f"owner_decision:{choice}"], step)
            self.assertNotIn("recommendation", step.split("\n", 1)[0])
            self.assertIn("unresolved", step)
            self.assertTrue(step.endswith(scanner.EXPLANATION_STEP))
        self.assertNotIn(scanner.maintenance.EXPLANATION_FILE, scanner.OWNER_DECISION_STEP)
        self.assertIn("What users lose", scanner.UPKEEP_STEPS["owner_decision:remove"])
        self.assertIn("one new direct dependency", scanner.UPKEEP_STEPS["owner_decision:swap"])
        fork = scanner.maintenance_step(body, {"maintenance_choice": "fork",
                                               "maintenance_fork": "mine/shoutrrr",
                                               "maintenance_fork_module": "repo.example.test/mine/shoutrrr"})
        self.assertIn("repo.example.test/mine/shoutrrr", fork)
        self.assertIn("replace directive", fork)

    def fork_bead(self, **metadata):
        issue = self.issue("fork", agent=True)
        return {"id": "b1", "description": issue["body"], "title": issue["title"], "labels": [],
                "metadata": {"repo": self.REPO, "issue": 7, "maintenance_choice": "fork",
                             **metadata}}

    def test_a_missing_fork_token_marks_the_bead_stuck_with_the_runbook(self):
        bead = self.fork_bead()
        posted = []
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(self.choice, "FORK_TOKEN_FILE", Path(directory) / "fork-token"), \
                patch.object(scanner.beads, "ready", return_value=[bead]), \
                patch.object(scanner.beads, "set_labels") as labels, \
                patch.object(scanner.beads, "set_metadata") as save, \
                patch.object(scanner, "gitea", side_effect=lambda path, token, method="GET",
                             payload=None: posted.append((path, method, payload))), \
                patch("builtins.print"):
            scanner.prepare_choice_forks("t", "bot", [])
        self.assertIn(scanner.STUCK_LABEL, labels.call_args.args[1])
        reason = save.call_args.kwargs["stuck_reason"]
        self.assertIn("~/.config/vapula/fork-token", reason)
        self.assertIn("docs/runbook.md", reason)
        self.assertEqual([(path, method) for path, method, _ in posted],
                         [(f"/repos/{self.REPO}/issues/7/comments", "POST")])
        self.assertIn("docs/runbook.md", posted[0][2]["body"])

    def test_the_fork_is_created_with_the_owner_token_and_recorded(self):
        bead = self.fork_bead()
        seen = []
        def ensure(owner, source, ecosystem, gitea, fork_token, bot, bot_token):
            seen.append((owner, source, ecosystem, fork_token, bot, bot_token))
            return {"repo": "mine/shoutrrr", "clone_url": "https://x/mine/shoutrrr.git", "pull": 3}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fork-token"
            path.write_text("owner-token\n")
            with patch.object(self.choice, "FORK_TOKEN_FILE", path), \
                    patch.object(self.choice, "ensure_fork", side_effect=ensure), \
                    patch.object(scanner.beads, "ready", return_value=[bead, self.fork_bead(
                        maintenance_fork="mine/done")]), \
                    patch.object(scanner.beads, "set_metadata") as save, patch("builtins.print"):
                scanner.prepare_choice_forks("t", "bot", [])
        self.assertEqual(seen, [("mine", self.SOURCE, "go", "owner-token", "bot", "t")])
        host = scanner.GITEA.split("//", 1)[-1]
        save.assert_called_once_with("b1", maintenance_fork="mine/shoutrrr",
                                     maintenance_fork_failures=0,
                                     maintenance_fork_clone="https://x/mine/shoutrrr.git",
                                     maintenance_fork_module=f"{host}/mine/shoutrrr",
                                     maintenance_fork_pull="3")

    def test_a_failed_fork_never_logs_the_owner_token(self):
        def ensure(*args):
            raise RuntimeError("POST /repos/migrate with owner-token refused")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fork-token"
            path.write_text("owner-token\n")
            with patch.object(self.choice, "FORK_TOKEN_FILE", path), \
                    patch.object(self.choice, "ensure_fork", side_effect=ensure):
                with self.assertRaises(RuntimeError) as raised:
                    scanner.create_choice_fork(self.REPO, self.fork_bead()["description"], "t",
                                               "bot")
        self.assertNotIn("owner-token", str(raised.exception))

    def test_a_fork_that_keeps_failing_is_stuck_after_three_attempts(self):
        def ensure(*args):
            raise RuntimeError("enrollment PR refused")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fork-token"
            path.write_text("owner-token\n")
            for failures, stuck in ((0, False), (1, False), (2, True)):
                bead = self.fork_bead(maintenance_fork_failures=failures)
                with patch.object(self.choice, "FORK_TOKEN_FILE", path), \
                        patch.object(self.choice, "ensure_fork", side_effect=ensure), \
                        patch.object(scanner.beads, "ready", return_value=[bead]), \
                        patch.object(scanner.beads, "set_labels") as labels, \
                        patch.object(scanner.beads, "set_metadata") as save, \
                        patch.object(scanner, "gitea"), patch("builtins.print"):
                    scanner.prepare_choice_forks("t", "bot", [])
                self.assertEqual(save.call_args_list[0].kwargs,
                                 {"maintenance_fork_failures": failures + 1})
                self.assertEqual(labels.called, stuck)
                if stuck:
                    self.assertIn("failed 3 times", save.call_args.kwargs["stuck_reason"])

    def test_a_choice_candidate_is_checked_not_left_unproven(self):
        metadata = {"maintenance_target_kind": "owner_decision", "maintenance_choice": "remove",
                    "starting_sha": "a" * 40, "maintenance_target_component": "github.com/x/y",
                    "maintenance_ecosystem": "go", "maintenance_users_lose": "The --x flag."}
        self.assertTrue(scanner.owner_choice_bead(metadata))
        self.assertFalse(scanner.owner_choice_bead({**metadata, "upkeep_assessment": "yes"}))
        self.assertFalse(scanner.owner_choice_bead({**metadata, "maintenance_choice": ""}))
        with patch.object(self.choice, "verify_choice_change", return_value=(True, "ok")) as check:
            self.assertEqual(scanner.verify_choice_candidate("/w", metadata, scope_base="origin/i"),
                             (True, "ok"))
        check.assert_called_once_with("/w", "a" * 40, "github.com/x/y", "remove", ecosystem="go",
                                      fork=None, scope_base="origin/i")
        # A removal with no record of what users lose is refused before any check.
        with patch.object(self.choice, "verify_choice_change") as check:
            passed, detail = scanner.verify_choice_candidate(
                "/w", {**metadata, "maintenance_users_lose": " "})
        self.assertFalse(passed)
        self.assertIn("users_lose", detail)
        check.assert_not_called()
        self.assertIn('"status": "removed"', scanner.UPKEEP_STEPS["owner_decision:remove"])

    # vap-cxyn.23: an assessment bead whose creation failed is created on a later scan.

    def test_a_missing_assessment_bead_is_created_once_on_a_later_scan(self):
        issue = self.issue()
        index = {}
        attempts = []
        def create(title, **kwargs):
            attempts.append(kwargs["external_ref"])
            if len(attempts) == 1:
                raise RuntimeError("bd unavailable")
            index[kwargs["external_ref"]] = {"id": "a1", "status": "open"}
            return "a1"
        gitea, calls = self.forge([issue])
        def gitea_issue(path, token, method="GET", payload=None):
            if path == f"/repos/{self.REPO}/issues/7":
                return issue
            return gitea(path, token, method, payload)
        result = {"status": "scanned", "inventory": {"modules": []}, "created": 1,
                  "deferred": 0, "new_issues": [{"number": 7, "kind": "owner_decision"}]}
        with patch.object(scanner, "gitea", side_effect=gitea_issue), \
                patch.object(scanner, "project_settings", return_value={"tier": "local"}), \
                patch.object(scanner.beads, "index_by_external_ref", side_effect=lambda: dict(index)), \
                patch.object(scanner.beads, "create", side_effect=create), \
                patch.object(scanner.maintenance_view, "list_repos", return_value={}), \
                patch.object(scanner.maintenance_view, "scan"), \
                patch.object(scanner.view_registry, "record_alert"), \
                patch.object(scanner.maintenance, "scan_repo", return_value=result), \
                patch("builtins.print"):
            scanner.run_maintenance_discovery([self.REPO], "t", False)  # filing: create fails
            self.assertEqual(index, {})
            for _ in range(3):  # later scans: created once, then left alone
                scanner.act_on_owner_choices([self.REPO], "t", "bot")
        ref = "upkeep-assessment-mine/watchtower#7"
        self.assertEqual(attempts, [ref, ref])
        self.assertIn(ref, index)

    def test_an_issue_with_a_recommendation_gets_no_new_assessment(self):
        issue = self.issue(comments=1)
        comment = {"body": "Maintenance assessment: Recommendation\n\nswap\n\n"
                           "<!-- maintenance-outcome:a0 -->", "user": {"login": "bot"}}
        gitea, calls = self.forge([issue], comments=[comment])
        with patch.object(scanner, "gitea", side_effect=gitea), \
                patch.object(scanner.beads, "index_by_external_ref", return_value={}), \
                patch.object(scanner.beads, "create") as create:
            scanner.act_on_owner_choices([self.REPO], "t", "bot")
        create.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class RefreshedIssueTests(unittest.TestCase):
    """vap-0dce: an issue rewritten in place keeps its bead in step with it."""

    ISSUE = {"number": 7, "title": "Assess GO-X in lib", "body": "new evidence",
             "labels": [{"id": 1, "name": "agent"}]}

    def requeue(self, bead, issue=None):
        calls = []
        record = lambda name: (lambda *args, **kwargs: calls.append((name, args, kwargs)))
        with patch.object(scanner.beads, "index_by_external_ref",
                          return_value={"gitea-mine/a#7": bead}), \
                patch.object(scanner.beads, "set_text", side_effect=record("set_text")), \
                patch.object(scanner.beads, "reopen_closed", side_effect=record("reopen_closed")), \
                patch.object(scanner.beads, "reopen", side_effect=record("reopen")), \
                patch.object(scanner.beads, "set_labels", side_effect=record("set_labels")), \
                patch.object(scanner, "project_settings", return_value={"tier": "local"}), \
                patch("builtins.print"):
            scanner.requeue_refreshed_issues("mine/a", [issue or self.ISSUE], "token")
        return calls

    def test_settled_bead_is_queued_again_from_the_start(self):
        bead = _bead("b1", "mine/a", "closed", labels=["tier:frontier", scanner.STUCK_LABEL],
                     metadata={"attempts_local": 2, "completion_pr": 3})
        calls = self.requeue(bead)
        self.assertEqual([name for name, _, _ in calls], ["set_text", "reopen_closed", "set_labels"])
        _, args, fields = calls[0]
        self.assertEqual(args, ("b1", "Assess GO-X in lib", "new evidence"))
        self.assertEqual(fields[scanner.sync.SNAPSHOT_KEY],
                         scanner.sync.snapshot_digest("Assess GO-X in lib", "new evidence"))
        self.assertEqual((fields["attempts_local"], fields["completion_pr"], fields["phase"]),
                         (0, "", "queued"))
        self.assertEqual(calls[2][1], ("b1", ["tier:local"]))

    def test_stuck_open_bead_is_reopened_not_reopened_closed(self):
        bead = _bead("b1", "mine/a", "in_progress", labels=["tier:frontier"],
                     metadata={"phase": scanner.PHASE_STUCK})
        self.assertEqual([name for name, _, _ in self.requeue(bead)],
                         ["set_text", "reopen", "set_labels"])

    def test_bead_with_work_under_way_only_takes_the_text(self):
        bead = _bead("b1", "mine/a", "in_progress", metadata={"phase": scanner.PHASE_RUNNING,
                                                               "attempts_local": 1})
        calls = self.requeue(bead)
        self.assertEqual([name for name, _, _ in calls], ["set_text"])
        self.assertNotIn("attempts_local", calls[0][2])

    def test_settled_bead_without_the_agent_label_stays_settled(self):
        bead = _bead("b1", "mine/a", "closed")
        decision = {**self.ISSUE, "labels": [{"id": 2, "name": "maintenance-decision"}]}
        self.assertEqual([name for name, _, _ in self.requeue(bead, decision)], ["set_text"])

    def test_refreshed_text_passes_the_launch_snapshot_check(self):
        bead = _bead("b1", "mine/a", "in_progress")
        _, _, fields = self.requeue(bead)[0]
        bead.update(title=self.ISSUE["title"], description=self.ISSUE["body"])
        bead["metadata"].update(fields)
        with patch.object(scanner, "gitea", return_value=dict(self.ISSUE)):
            task = scanner.work_task(bead, "token")
        self.assertEqual(task["body"], "new evidence")
