"""Production intake path with isolated advisory and Gitea fixtures."""

from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
import tempfile
import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import (isolation, maintenance, maintenance_go, maintenance_host, maintenance_upkeep,
                   project)


class GiteaFixture:
    def __init__(self):
        self.issues = []
        self.labels = [{"id": 1, "name": "agent"}]
        self.calls = []
        self.commit = "a" * 40
        self.protected = True

    def __call__(self, path, token, method="GET", payload=None):
        self.calls.append((path, method, payload))
        if path == "/repos/mine/watchtower":
            return {"default_branch": "main",
                    "clone_url": "https://gitea.example/mine/watchtower.git"}
        if path == "/repos/mine/watchtower/branches/main":
            return {"commit": {"id": self.commit}, "protected": self.protected}
        if "/labels" in path:
            return self.labels
        if "/issues?" in path:
            state = "closed" if "state=closed" in path else "open"
            page = int(path.rsplit("page=", 1)[1])
            rows = [row for row in self.issues if row["state"] == state]
            return rows[(page - 1) * 50:page * 50]
        if method == "POST" and path.endswith("/issues"):
            row = {"number": len(self.issues) + 1, "state": "open", **payload}
            self.issues.append(row)
            return row
        if method == "PATCH" and "/issues/" in path:
            row = self.issues[int(path.rsplit("/", 1)[1]) - 1]
            row.update(payload)
            return row
        raise AssertionError((path, method))


class PolicyTests(unittest.TestCase):
    def test_assessment_comment_replays_with_repeating_gitea_pages(self):
        comments = [{"id": i, "body": f"older comment {i}"} for i in range(60)]
        calls = []
        def gitea(path, token, method="GET", payload=None):
            calls.append((path, method))
            if method == "POST":
                comments.append({"id": 61, "body": payload["body"]})
                return comments[-1]
            if path.endswith("/issues/2"):
                return {"comments": len(comments)}
            self.assertIn("limit=1000&page=1", path)
            return comments
        outcome = {"status": "unresolved", "evidence": "No compatible patch is currently known."}
        maintenance.post_assessment("mine/watchtower", 2, "bead-1", outcome, "token", gitea)
        maintenance.post_assessment("mine/watchtower", 2, "bead-1", outcome, "token", gitea)
        self.assertEqual(sum(method == "POST" for _, method in calls), 1)

    def test_assessment_refuses_to_post_if_comment_read_is_capped(self):
        def gitea(path, token, method="GET", payload=None):
            if method == "POST":
                self.fail("comment absence was not proven")
            return {"comments": 60} if path.endswith("/issues/2") else [
                {"id": i, "body": f"older comment {i}"} for i in range(50)]
        with self.assertRaisesRegex(ValueError, "absence unproven"):
            maintenance.post_assessment("mine/watchtower", 2, "bead-1",
                                        {"status": "unresolved", "evidence": "No safe patch exists."},
                                        "token", gitea)

    def test_opt_in_is_strict_and_absence_does_nothing(self):
        self.assertIsNone(project.maintenance_policy(None))
        self.assertIsNone(project.maintenance_policy("{}"))
        valid = {"maintenance": {"enabled": True,
                                 "upstream": "https://github.com/containrrr/watchtower",
                                 "ecosystems": ["go"]}}
        self.assertEqual(project.maintenance_policy(json.dumps(valid))["upstream"],
                         "containrrr/watchtower")
        for upstream in ("http://github.com/o/r", "https://evil.test/o/r",
                         "https://github.com/o/r?x=1", "https://github.com/o/r/extra"):
            valid["maintenance"]["upstream"] = upstream
            with self.assertRaises(ValueError):
                project.maintenance_policy(json.dumps(valid))

    @unittest.skipUnless(shutil.which("go"), "needs a host Go toolchain; "
                         "the Go container path is covered behind FLEET_DOCKER_TESTS")
    def test_go_inventory_uses_real_go_parser_on_isolated_module(self):
        result = maintenance.go_inventory("module example.test/pilot\n\ngo 1.20\n")
        self.assertEqual(result["go"], "1.20")
        self.assertEqual(result["modules"], [])
        self.assertTrue(result["gaps"])

    @unittest.skipUnless(os.environ.get("FLEET_DOCKER_TESTS") == "1",
                         "set FLEET_DOCKER_TESTS=1 for the Go container")
    def test_go_inventory_without_host_toolchain_uses_go_container(self):
        with patch.object(maintenance.shutil, "which", return_value=None):
            result = maintenance.go_inventory("module example.test/pilot\n\ngo 1.20\n")
        self.assertEqual(result["go"], "1.20")
        self.assertEqual(result["modules"], [])

    def test_timed_out_go_inventory_reaps_named_container(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance.shutil, "which", return_value=None), \
                patch.object(maintenance.subprocess, "run") as run:
            run.side_effect = [subprocess.CompletedProcess(["docker", "image"], 0, "", ""),
                               subprocess.TimeoutExpired("docker run", 1),
                               subprocess.CompletedProcess(["docker", "rm"], 0, "", "")]
            with self.assertRaises(subprocess.TimeoutExpired):
                maintenance._run_go(["list", "-m", "-json", "all"], directory,
                                    {"PATH": "/bin"}, 1)
            launch = run.call_args_list[1].args[0]
            cleanup = run.call_args_list[2].args[0]
            self.assertIn("--name", launch)
            self.assertEqual(cleanup[:3], ["docker", "rm", "-f"])
            self.assertEqual(cleanup[3], launch[launch.index("--name") + 1])

    def test_outcome_is_constrained_and_symlinks_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, maintenance.OUTCOME_FILE)
            path.write_text(json.dumps({"status": "not_applicable",
                                        "evidence": "The affected code path is absent from this fork."}))
            self.assertEqual(maintenance.read_outcome(directory)["status"], "not_applicable")
            self.assertTrue(path.exists())  # controller persists it before deletion
            path.unlink()
            secret = Path(directory, "secret")
            secret.write_text("private")
            path.symlink_to(secret)
            with self.assertRaisesRegex(ValueError, "symlink"):
                maintenance.read_outcome(directory)

    def test_querybatch_pages_are_complete_before_matching(self):
        calls = []
        def public(url, payload=None):
            calls.append(payload)
            if len(calls) == 1:
                return {"results": [{"vulns": [{"id": "GO-2099-0001"}],
                                      "next_page_token": "next"}]}
            return {"results": [{"vulns": [{"id": "GO-2099-0002"}]}]}
        rows = maintenance._osv_matches([{"name": "example.test/lib", "version": "v1"}], public)
        self.assertEqual([row["id"] for row in rows], ["GO-2099-0001", "GO-2099-0002"])
        self.assertEqual(calls[1]["queries"][0]["page_token"], "next")

    def test_dependency_patch_must_clear_original_advisory(self):
        target = {"id": "GO-2099-0001", "component": "example.test/lib"}
        inventory = {"modules": [{"name": "example.test/lib", "version": "v1"}]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance_go, "go_inventory", return_value=inventory):
            Path(directory, "go.mod").write_text("module example.test/pilot\ngo 1.20\n")
            def vulnerable(url, payload=None):
                return {"results": [{"vulns": [{"id": "GO-2099-0001"}]}]}
            self.assertFalse(maintenance.verify_dependency_candidate(
                directory, target, vulnerable)[0])
            def patched(url, payload=None):
                return {"results": [{"vulns": []}]}
            self.assertTrue(maintenance.verify_dependency_candidate(
                directory, target, patched)[0])
            inventory["modules"] = [{"name": "example.test/fork", "original_name": "example.test/lib",
                                     "replacement": True, "version": "v1"}]
            self.assertFalse(maintenance.verify_dependency_candidate(
                directory, target, patched)[0])

    def test_application_regression_fails_on_old_source_and_passes_on_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in (["git", "init", "-q", str(root)],
                            ["git", "-C", str(root), "config", "user.email", "test@example.test"],
                            ["git", "-C", str(root), "config", "user.name", "Test"]):
                subprocess.run(command, check=True)
            (root / "result.txt").write_text("vulnerable")
            subprocess.run(["git", "-C", str(root), "add", "result.txt"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
            head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                           text=True).strip()
            (root / "result.txt").write_text("patched")
            (root / "result_test.go").write_text("package example\n")
            (root / maintenance.REGRESSION_FILE).write_text(json.dumps({
                "command": "test result.txt contains patched",
                "test_paths": ["result_test.go"],
                "expected_failure": "vulnerable",
                "evidence": "The vulnerable result is rejected by this focused check."}))
            def verifier(workspace, command):
                value = (Path(workspace) / "result.txt").read_text()
                success = value == "patched" and (Path(workspace) / "result_test.go").exists()
                return success, "OK" if success else "AssertionError: " + value
            passed, detail = maintenance.verify_application_candidate(
                SimpleNamespace(workspace=root, head=head), verifier)
            self.assertTrue(passed, detail)
            self.assertIn("fails on base", detail)
            (root / "result.txt").write_text("vulnerable")
            self.assertFalse(maintenance.verify_application_candidate(
                SimpleNamespace(workspace=root, head=head), verifier)[0])

    def test_application_setup_error_does_not_prove_a_regression(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in (["git", "init", "-q", str(root)],
                            ["git", "-C", str(root), "config", "user.email", "test@example.test"],
                            ["git", "-C", str(root), "config", "user.name", "Test"]):
                subprocess.run(command, check=True)
            (root / "value.txt").write_text("old")
            subprocess.run(["git", "-C", str(root), "add", "value.txt"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
            head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                           text=True).strip()
            (root / "test_value.py").write_text("# focused test")
            (root / maintenance.REGRESSION_FILE).write_text(json.dumps({
                "command": "python3 -m unittest test_value.py", "test_paths": ["test_value.py"],
                "expected_failure": "vulnerable", "evidence": "Specific old behavior is vulnerable."}))
            calls = iter([(True, "OK"), (False, "ModuleNotFoundError: vulnerable")])
            self.assertFalse(maintenance.verify_application_candidate(
                SimpleNamespace(workspace=root, head=head),
                lambda workspace, command: next(calls))[0])

    @unittest.skipUnless(os.environ.get("FLEET_DOCKER_TESTS") == "1",
                         "set FLEET_DOCKER_TESTS=1 for the real isolated verifier")
    def test_application_regression_through_real_docker_verifier(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for command in (["git", "init", "-q", str(root)],
                            ["git", "-C", str(root), "config", "user.email", "test@example.test"],
                            ["git", "-C", str(root), "config", "user.name", "Test"]):
                subprocess.run(command, check=True)
            (root / "result.txt").write_text("vulnerable")
            subprocess.run(["git", "-C", str(root), "add", "result.txt"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
            head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                           text=True).strip()
            (root / "result.txt").write_text("patched")
            (root / "test_result.py").write_text(
                'import pathlib, unittest\nclass Check(unittest.TestCase):\n'
                ' def test_result(self):\n'
                '  self.assertEqual(pathlib.Path("result.txt").read_text(), "patched")\n')
            (root / maintenance.REGRESSION_FILE).write_text(json.dumps({
                "command": "python3 -m unittest test_result.py", "test_paths": ["test_result.py"],
                "expected_failure": "'vulnerable' != 'patched'",
                "evidence": "Old source has vulnerable result; candidate has patched result."}))
            passed, detail = maintenance.verify_application_candidate(
                SimpleNamespace(workspace=root, head=head), isolation.verify)
            self.assertTrue(passed, detail)
            self.assertIn("FAILED (failures=1)", detail)
            self.assertIn("Candidate output:", detail)


class IntakeTests(unittest.TestCase):
    POLICY = json.dumps({"maintenance": {"enabled": True,
                         "upstream": "https://github.com/containrrr/watchtower",
                         "ecosystems": ["go"]}})
    INVENTORY = {"go": "1.20", "toolchain": "", "gaps": [],
                 "modules": [{"name": "example.test/lib", "version": "v1.2.3",
                              "indirect": False}]}

    def setUp(self):
        self.reachability_patch = patch.object(maintenance, "scan_reachability", return_value={})
        self.reachability_patch.start()
        self.addCleanup(self.reachability_patch.stop)
        # These scans exercise advisories; host end of life and abandonment
        # have their own tests.
        producers = patch.object(maintenance_upkeep, "PRODUCERS", [
            producer for producer in maintenance_upkeep.PRODUCERS
            if producer not in (maintenance_host.host_end_of_support,
                                maintenance_upkeep.abandoned_dependencies)])
        producers.start()
        self.addCleanup(producers.stop)
        # A Docker program, so the upkeep check asks for its live-check scenario.
        docker = patch.object(maintenance_host, "runs_under_docker", return_value=True)
        docker.start()
        self.addCleanup(docker.stop)

    def files(self, repo, path, token, ref=None):
        return {".fleet.json": self.POLICY, "go.mod": "module example.test/pilot\ngo 1.20\n",
                "go.sum": ""}[path]

    def public(self, url, payload=None):
        if url.endswith("/querybatch"):
            self.assertEqual(payload["queries"][0]["version"], "v1.2.3")
            return {"results": [{"vulns": [{"id": "GO-2099-0001",
                                             "modified": "2099-01-01T00:00:00Z"}]}]}
        if "/security-advisories?" in url:
            return []
        raise AssertionError(url)

    def test_scan_creates_issue_then_replay_and_restart_do_not_duplicate(self):
        api = GiteaFixture()
        now = datetime(2026, 10, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance_go, "go_inventory", return_value=self.INVENTORY):
            first = maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                          directory, now, fetch_public=self.public)
            self.assertEqual(first["created"], 1)
            # The policy has no host list: the upkeep check asks for one, once,
            # ahead of the advisory.
            self.assertTrue(first["upkeep_created"])
            self.assertEqual([issue["title"] for issue in api.issues][:1],
                             ["Write the live-check scenario"])
            second = maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                           directory, now + timedelta(days=1),
                                           fetch_public=self.public)
            self.assertEqual(second["created"], 0)
            self.assertEqual(len(api.issues), 2)
        security = api.issues[1]
        self.assertIn("GO-2099-0001", security["body"])
        self.assertIn("Establish applicability", security["body"])
        self.assertIn("Pinned source commit: `" + "a" * 40 + "`", security["body"])
        self.assertEqual(maintenance.target_from_issue(security["body"])["component"],
                         "example.test/lib")

    def test_closed_finding_is_reassessed_only_when_context_changes(self):
        api = GiteaFixture()
        row = {"id": "GO-2099-0001", "component": "example.test/lib", "version": "v1.2.3",
               "kind": "dependency", "modified": "t1", "source": "https://osv.dev/vulnerability/GO-2099-0001"}
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [row], "secret", api), 1)
        api.issues[0]["state"] = "closed"
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [row], "secret", api), 0)
        self.assertEqual(api.issues[0]["state"], "closed")
        changed = {**row, "modified": "t2"}
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [changed], "secret", api), 1)
        self.assertEqual(api.issues[0]["state"], "closed")
        self.assertEqual(api.issues[1]["state"], "open")
        self.assertIn("Reassess after #1", api.issues[1]["body"])
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [changed], "secret", api), 0)
        self.assertEqual(len(api.issues), 2)

    def test_open_assessment_is_refreshed_in_place_when_evidence_changes(self):
        # vap-0dce: filing beside a still-open issue left two tasks per advisory.
        api = GiteaFixture()
        row = {"id": "GO-2099-0001", "component": "example.test/lib", "version": "v1",
               "kind": "dependency", "modified": "t1", "source": "https://osv.dev/vulnerability/GO-2099-0001"}
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [row], "secret", api), 1)
        refreshed = []
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [{**row, "version": "v2"}],
                                                      "secret", api, limit=0,
                                                      refreshed_rows=refreshed), 0)
        self.assertEqual(len(api.issues), 1)
        self.assertIn("at `v2`", api.issues[0]["body"])
        self.assertNotIn("Reassess", api.issues[0]["body"])
        self.assertEqual([issue["number"] for issue in refreshed], [1])
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [{**row, "version": "v2"}],
                                                      "secret", api), 0)

    def test_application_source_change_gets_new_assessment(self):
        api = GiteaFixture()
        row = {"id": "GHSA-xxxx-yyyy-zzzz", "component": "application", "version": "unknown",
               "kind": "application", "modified": "t1", "source": "https://example.test/advisory",
               "source_commit": "a" * 40}
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [row], "secret", api), 1)
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [row], "secret", api), 0)
        # The open issue is rewritten for the new source rather than duplicated.
        self.assertEqual(maintenance.publish_findings("mine/watchtower", [
            {**row, "source_commit": "b" * 40}], "secret", api), 0)
        self.assertEqual(len(api.issues), 1)
        self.assertIn("`" + "b" * 40 + "`", api.issues[0]["body"])

    def test_changed_commit_rescans_inside_daily_interval(self):
        api = GiteaFixture()
        now = datetime(2026, 10, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance_go, "go_inventory", return_value=self.INVENTORY) as inventory:
            maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                  directory, now, fetch_public=self.public)
            api.commit = "b" * 40
            again = maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                          directory, now + timedelta(minutes=1),
                                          fetch_public=self.public)
            self.assertEqual(again["status"], "scanned")
            self.assertEqual(inventory.call_count, 2)

    def test_unprotected_default_branch_refuses_enrollment(self):
        api = GiteaFixture()
        api.protected = False
        with tempfile.TemporaryDirectory() as directory, \
                self.assertRaisesRegex(ValueError, "must be protected"):
            maintenance.scan_repo("mine/watchtower", "secret", api, self.files, directory)
        self.assertEqual(api.issues, [])

    def test_unenrolled_repo_never_fetches_go_or_calls_gitea(self):
        api = GiteaFixture()
        calls = []
        def fetch(repo, path, token, ref=None):
            calls.append(path)
            return "{}"
        with tempfile.TemporaryDirectory() as directory:
            result = maintenance.scan_repo("mine/other", "secret", api, fetch, directory)
        self.assertEqual(result["status"], "not-enrolled")
        self.assertEqual(calls, [".fleet.json"])
        self.assertEqual(api.calls, [])

    def test_feed_failure_does_not_mark_scan_current(self):
        api = GiteaFixture()
        now = datetime(2026, 10, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(maintenance_go, "go_inventory", return_value=self.INVENTORY):
            def failing(url, payload=None):
                raise OSError("feed unavailable")
            with self.assertRaisesRegex(OSError, "feed unavailable"):
                maintenance.scan_repo("mine/watchtower", "secret", api, self.files,
                                      directory, now, fetch_public=failing)
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertEqual(api.issues, [])


if __name__ == "__main__":
    unittest.main()
