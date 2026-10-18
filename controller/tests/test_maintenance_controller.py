"""Maintenance lifecycle gates in the live fleet controller."""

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

    def test_refreshed_upkeep_head_fails_closed_without_raising(self):
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "maintenance_target_kind": "end_of_support", "maintenance_target_id": "v2.5.0",
            "maintenance_target_component": "example.test/kiloton",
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
                patch.object(scanner.beads, "set_metadata") as save, \
                patch("builtins.print") as printed:
            self.assertFalse(scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token"))
        save.assert_not_called()
        self.assertIn("end-of-support", str(printed.call_args_list))

    LIVE_POLICY = {"ecosystem": "go", "host": [{"component": "docker-engine",
                                                 "range": "supported"}],
                   "scenario": {"path": "scripts/live-check.sh",
                                "steps": [{"name": "Run once", "source": "README.md"}]}}

    def refresh(self, kind, proof, extra=None):
        """Reverify a refreshed head of `kind` whose live proof returns `proof`."""
        old, head = "a" * 40, "b" * 40
        bead = {"id": "b1", "status": "in_progress", "metadata": {
            "repo": "mine/watchtower", "maintenance_issue": "yes",
            "maintenance_target_kind": kind, "maintenance_target_id": "29",
            "maintenance_target_component": "docker-engine", "starting_sha": "c" * 40,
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
                patch.object(scanner.recovery, "verify", return_value=scanner.recovery.Verification(True, "passed")), \
                patch.object(scanner.tamper, "committed_findings", return_value=[]), \
                patch.object(scanner.maintenance, "verify_host_breakage_change",
                             return_value=(True, "scope ok")) as scope, \
                patch.object(scanner.maintenance, "verify_dependency_change",
                             return_value=(True, "gone")), \
                patch.object(scanner.maintenance_live, "prove", return_value=proof) as prove, \
                patch.object(scanner, "gitea", return_value={"head": {"sha": head}}), \
                patch.object(scanner.beads, "set_metadata") as save, \
                patch("builtins.print") as printed:
            accepted = scanner.reverify_refreshed_maintenance_head(
                "mine/watchtower", pull, bead, "token")
        return SimpleNamespace(accepted=accepted, save=save, prove=prove, scope=scope,
                               printed=str(printed.call_args_list), extend=extend)

    def test_refreshed_host_breakage_head_needs_the_live_check_at_both_ends(self):
        live = scanner.maintenance_live
        run = self.refresh("host_breakage", live.Proof(live.PASSED,
                                                       "Live check passed on docker-engine 25.0 and 29."))
        self.assertTrue(run.accepted)
        self.assertEqual(run.scope.call_args.kwargs["scope_base"], "origin/integration")
        self.assertEqual(run.prove.call_args.args[1:], (self.LIVE_POLICY, "c" * 40))
        self.assertEqual(run.prove.call_args.kwargs, {"scope_base": "origin/integration",
                                                      "required": True})
        self.assertIn("Live check passed", run.save.call_args.kwargs["maintenance_check"])
        # Room for both live-check runs on top of the verifier's own timeout.
        self.assertEqual(run.extend.call_args.args[0],
                         scanner.recovery.VERIFY_TIMEOUT_SECONDS + live.PROOF_SECONDS)
        for status in (live.REFUSED, live.DEFERRED, live.UNPROVABLE):
            run = self.refresh("host_breakage", live.Proof(status, "engine 25.0 failed"))
            self.assertFalse(run.accepted)
            run.save.assert_not_called()
            self.assertIn(f"refreshed live check {status}", run.printed)

    def test_refreshed_advisory_head_in_a_scenario_repo_needs_the_live_check(self):
        live = scanner.maintenance_live
        run = self.refresh("dependency", live.Proof(live.DEFERRED, "no sysbox-runc"),
                           {"maintenance_target_component": "golang.org/x/text"})
        self.assertFalse(run.accepted)
        run.save.assert_not_called()
        self.assertFalse(run.prove.call_args.kwargs["required"])
        run = self.refresh("dependency", live.Proof(live.PASSED, "Live check passed."),
                           {"maintenance_target_component": "golang.org/x/text"})
        self.assertTrue(run.accepted)

    def finalize(self, kind, proof, *, policy=None, scope=(True, "scope ok")):
        """Finalize a maintenance candidate of `kind` whose live proof returns `proof`."""
        candidate = scanner.recovery.Candidate(Path("/projects/c"), "base", True, "dirty")
        bead = {"id": "fleet-9", "title": "Fix docker-engine breakage on 29",
                "description": "x", "status": "in_progress", "labels": ["tier:local"],
                "metadata": {"repo": "mine/watchtower", "issue": 31, "issue_title": "Fix",
                             "source_bead": "", "source_database": "",
                             "phase": scanner.PHASE_RUNNING, "attempt_kind": "normal",
                             "maintenance_issue": "yes", "maintenance_target_kind": kind,
                             "maintenance_target_id": "29",
                             "maintenance_target_component": "docker-engine",
                             "candidate_workspace": "/projects/c",
                             "candidate_branch": "fix/issue-31", "starting_sha": "base",
                             "worker_container": "fleet-test-worker",
                             "worker_endpoint": "http://127.0.0.1:1234",
                             "worker_key": "test-key", "conversation_id": "worker-1"}}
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
            fake(scanner, "extend_deadline_for_verify")
            fake(scanner.recovery, "verify",
                 return_value=scanner.recovery.Verification(True, "ok"))
            fake(scanner.tamper, "candidate_findings", return_value=[])
            fake(scanner.maintenance, "verify_host_breakage_change", return_value=scope)
            prove = fake(scanner.maintenance_live, "prove", return_value=proof)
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
        return SimpleNamespace(handled=handled, prove=prove, repair=repair, stuck=stuck,
                               commit=commit, push=push, gitea=gitea, phases=phases)

    def test_host_breakage_candidate_is_published_after_both_ends_pass(self):
        live = scanner.maintenance_live
        run = self.finalize("host_breakage", live.Proof(
            live.PASSED, "Live check passed on docker-engine 25.0 and 29."))
        self.assertTrue(run.handled)
        self.assertEqual(run.prove.call_args.args, (Path("/projects/c"), self.LIVE_POLICY, "base"))
        self.assertEqual(run.prove.call_args.kwargs, {"required": True})
        run.commit.assert_called_once()
        run.push.assert_called_once()
        payload = [call.args[3] for call in run.gitea.call_args_list
                   if call.args[0].endswith("/pulls") and call.args[2] == "POST"][0]
        self.assertIn("Live check passed on docker-engine 25.0 and 29.", payload["body"])
        self.assertEqual(run.phases[-1]["phase"], scanner.PHASE_AWAITING_CI)

    def test_host_breakage_candidate_failing_one_end_goes_to_repair(self):
        live = scanner.maintenance_live
        run = self.finalize("host_breakage", live.Proof(
            live.REFUSED, "the live-check scenario failed on docker-engine 25.0:\nlog"))
        self.assertTrue(run.handled)
        self.assertIn("docker-engine 25.0", run.repair.call_args.args[2])
        run.commit.assert_not_called()
        run.push.assert_not_called()
        run.stuck.assert_not_called()

    def test_host_breakage_candidate_outside_its_paths_goes_to_repair_unproven(self):
        live = scanner.maintenance_live
        run = self.finalize("host_breakage", live.Proof(live.PASSED, "passed"),
                            scope=(False, "host-breakage candidate changes files it may not: "
                                          ".fleet.json"))
        self.assertIn(".fleet.json", run.repair.call_args.args[2])
        run.prove.assert_not_called()
        run.commit.assert_not_called()

    def test_infrastructure_failure_retains_the_candidate_for_a_later_scan(self):
        live = scanner.maintenance_live
        run = self.finalize("host_breakage", live.Proof(
            live.DEFERRED, "the live check on docker-engine 25.0 did not finish: no sysbox-runc"))
        self.assertTrue(run.handled)
        run.commit.assert_not_called()
        run.push.assert_not_called()
        run.repair.assert_not_called()
        run.stuck.assert_not_called()
        # Back to a phase the next scan finalizes again, with the reason recorded.
        self.assertEqual(run.phases[-1]["phase"], scanner.PHASE_RUNNING)
        self.assertIn("no sysbox-runc", run.phases[-1]["recovery_result"])

    def test_unprovable_host_breakage_candidate_is_left_for_a_human(self):
        live = scanner.maintenance_live
        run = self.finalize("host_breakage", live.Proof(
            live.UNPROVABLE, "host-breakage fixes need a scenario in .fleet.json to prove them"))
        self.assertIn("need a scenario", run.stuck.call_args.args[2])
        run.commit.assert_not_called()
        run.repair.assert_not_called()

    def test_any_maintenance_candidate_in_a_scenario_repo_needs_both_ends(self):
        live = scanner.maintenance_live
        with patch.object(scanner.maintenance, "verify_application_candidate",
                          return_value=(True, "regression proven")):
            run = self.finalize("application", live.Proof(
                live.REFUSED, "the live-check scenario failed on docker-engine 29:\nlog"))
            self.assertFalse(run.prove.call_args.kwargs["required"])
            run.commit.assert_not_called()
            self.assertIn("docker-engine 29", run.repair.call_args.args[2])
            run = self.finalize("application", live.Proof(live.NONE, ""), policy={})
            run.commit.assert_called_once()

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
        self.assertIn("not change .fleet.json or the live-check scenario script", broken)
        advisory = scanner.maintenance_step("<!-- maintenance:abc -->")
        self.assertIn(scanner.maintenance.REGRESSION_FILE, advisory)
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
        self.assertIn("missing_lockfile", scanner.UNPROVEN_TARGET_KINDS)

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

        def spawn(repo, issue, *args, **kwargs):
            spawned.append(issue["id"])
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


if __name__ == "__main__":
    unittest.main()
