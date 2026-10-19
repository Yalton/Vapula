"""Owner enrollment through Vapula's API and a protected-branch PR."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import unquote
from unittest.mock import MagicMock, patch

from fleet import (maintenance, maintenance_go, maintenance_host, maintenance_upkeep,
                   maintenance_view, project)
from vapula import config, server
from vapula.config import Config, Contact
from vapula.gitea import Client, GiteaError
from vapula.store import Store


class GiteaFixture(Client):
    def __init__(self):
        super().__init__("https://gitea.test", "test-token")
        self.protected = True
        self.push = True
        self.files = {"integration_branch": "integration"}
        self.pulls = []
        self.writes = []
        self.issues = []
        self.comments = {}
        self.fail_write = False
        self.fail_pull_once = False
        self.branch_files = {}
        self.root_files = ["go.mod"]
        self.has_actions = True
        self.workflow_branches = {"main"}
        self.uncertain_workflow_branches = set()

    def has_workflows(self, repo, ref, *, assume_on_limit=True):
        if ref in self.uncertain_workflow_branches:
            return True if assume_on_limit else None
        return ref in self.workflow_branches

    def request(self, path, method="GET", payload=None):
        if path == "/repos/o/go":
            return {"full_name": "o/go", "default_branch": "main", "empty": False,
                    "permissions": {"push": self.push}, "has_actions": self.has_actions}
        if path == "/repos/o/go/branches/main":
            return {"protected": self.protected, "commit": {"id": "a" * 40}}
        if path == "/repos/o/go/contents?ref=main":
            return [{"name": name, "type": "file"} for name in self.root_files] + [
                {"name": "cmd", "type": "dir"}]
        if path.startswith("/repos/o/go/contents/.fleet.json?ref=fleet%2F"):
            branch = unquote(path.split("?ref=", 1)[1])
            if branch not in self.branch_files:
                raise GiteaError(404, "missing branch")
            return {"encoding": "base64", "sha": "c" * 40,
                    "content": base64.b64encode(json.dumps(self.branch_files[branch]).encode()).decode()}
        if path == "/repos/o/go/contents/.fleet.json?ref=main":
            if self.files is None:
                raise GiteaError(404, "missing")
            return {"encoding": "base64", "sha": "b" * 40,
                    "content": base64.b64encode(json.dumps(self.files).encode()).decode()}
        if path == "/repos/o/go/contents/.fleet.json" and method == "GET":
            return {"encoding": "base64", "sha": "b" * 40,
                    "content": base64.b64encode(json.dumps(self.files).encode()).decode()}
        if path.startswith("/repos/o/go/issues?state="):
            return self.issues if "state=open&" in path else []
        if "/comments?limit=1000&page=1" in path:
            number = int(path.split("/issues/", 1)[1].split("/", 1)[0])
            return self.comments.get(number, [])
        if path == "/repos/o/go/pulls?state=all&limit=50&page=1":
            return self.pulls
        if path == "/repos/o/go/pulls?state=open&limit=50":
            return [row for row in self.pulls if row["state"] == "open"]
        if path == "/repos/o/go/contents/.fleet.json" and method in {"POST", "PUT"}:
            if self.fail_write:
                raise GiteaError(500, "write failed")
            if payload["new_branch"] in self.branch_files:
                raise GiteaError(422, "branch already exists")
            self.writes.append(payload)
            self.branch_files[payload["new_branch"]] = json.loads(base64.b64decode(payload["content"]))
            return {"commit": {"sha": "c" * 40}}
        if path == "/repos/o/go/pulls" and method == "POST":
            if self.fail_pull_once:
                self.fail_pull_once = False
                raise GiteaError(503, "pull creation unavailable")
            row = {"number": 7, "state": "open", "head": {"ref": payload["head"]},
                   "base": {"ref": payload["base"]}, "body": payload["body"],
                   "html_url": "https://gitea.test/o/go/pulls/7"}
            self.pulls.append(row)
            return row
        raise AssertionError((method, path, payload))


class EnrollmentAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"FLEET_MAINTENANCE_VIEW": str(Path(self.tmp.name) / "maintenance.json")})
        env.start()
        self.addCleanup(env.stop)
        self.git = GiteaFixture()
        engine = MagicMock()
        engine.git = self.git
        cfg = Config((Contact("forge", "Forge", "local", None, ("direct",)),),
                     ("o/go",), config.hash_password("pw"), 2)
        self.store = Store(Path(self.tmp.name) / "messenger.db")
        self.app = server.App(cfg, self.store, engine, wake=threading.Event(),
                              ui_dir=None, gitea_url="https://gitea.test")
        _, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                        b'{"password":"pw"}')
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]

    def call(self, method, path, body=None, *, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Cookie"] = self.cookie
        status, _, data = self.app.handle(method, path, headers,
                                          json.dumps(body).encode() if body is not None else b"")
        return status, json.loads(data)

    def test_preview_enroll_pending_then_scan_visible(self):
        self.assertEqual(self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")[0], 200)
        status, body = self.call("POST", "/api/maintenance/repos", {
            "repo": "o/go", "settings": {"security_scan": "weekly", "upkeep_scan": "monthly",
                                      "max_new_issues": 3}})
        self.assertEqual(status, 201)
        self.assertEqual(body["pr_number"], 7)
        self.assertEqual(len(self.git.writes), 1)
        submitted = json.loads(base64.b64decode(self.git.writes[0]["content"]))
        self.assertEqual(submitted["integration_branch"], "integration")
        self.assertEqual(submitted["maintenance"]["max_new_issues"], 3)
        self.assertEqual(project.maintenance_policy(json.dumps(submitted))["security_scan"], "weekly")
        listed = self.call("GET", "/api/maintenance/repos")[1]["repos"]["o/go"]
        self.assertEqual(listed["status"], "pending")
        self.assertEqual(listed["pr_url"], body["pr_url"])

        # The owner merges the proposed settings, then the real maintenance worker
        # reads that protected-branch policy on its next scan.
        self.git.files = submitted
        def file_at_commit(repo, path, token, ref=None):
            return json.dumps(self.git.files) if path == project.CONFIG_PATH else "module o/go\n\ngo 1.20\n"
        def api(path, token, method="GET", payload=None):
            return self.git.request(path, method, payload)
        with patch.object(maintenance_go, "go_inventory", return_value={"modules": [{"name": "a", "version": "v1"}, {"name": "b", "version": "v1"}]}), \
                patch.object(maintenance, "findings", return_value=[]), \
                patch.object(maintenance_upkeep, "PRODUCERS", [
                    producer for producer in maintenance_upkeep.PRODUCERS
                    if producer not in (maintenance_host.host_end_of_support,
                                        maintenance_upkeep.abandoned_dependencies,
                                        maintenance_upkeep.scenario_enrollment)]):
            result = maintenance.scan_repo("o/go", "secret", api, file_at_commit,
                                           Path(self.tmp.name) / "scan")
        self.assertEqual(result["status"], "scanned")
        maintenance_view.scan("o/go", result)
        listed = self.call("GET", "/api/maintenance/repos")[1]["repos"]["o/go"]
        self.assertEqual(listed["status"], "maintained")
        self.assertEqual(listed["modules"], 2)
        self.assertEqual(listed["events"][-1]["created"], 0)

    def test_upkeep_gaps_are_shown_on_the_scan_event(self):
        maintenance_view.scan("o/go", {"status": "scanned", "inventory": {"modules": []},
                                        "created": 0, "deferred": 0,
                                        "upkeep_gaps": ["eol did not answer: timeout"]})
        event = self.call("GET", "/api/maintenance/repos")[1]["repos"]["o/go"]["events"][-1]
        self.assertIn("Upkeep check incomplete", event["evidence"])
        self.assertIn("eol did not answer: timeout", event["evidence"])
        maintenance_view.scan("o/go", {"status": "scanned", "inventory": {"modules": []},
                                        "created": 0, "deferred": 0, "upkeep_incomplete": False,
                                        "upkeep_gaps": ["host note: scratch"]})
        event = self.call("GET", "/api/maintenance/repos")[1]["repos"]["o/go"]["events"][-1]
        self.assertIn("Upkeep notes:\n- host note: scratch", event["evidence"])
        self.assertNotIn("incomplete", event["evidence"])

    def test_rejects_unprotected_and_unwritable_repos_before_writing(self):
        for field in ("protected", "push"):
            setattr(self.git, field, False)
            status, _ = self.call("POST", "/api/maintenance/repos", {"repo": "o/go", "settings": {}})
            self.assertEqual(status, 400)
            setattr(self.git, field, True)
        self.assertEqual(self.git.writes, [])
        self.assertEqual(self.call("GET", "/api/maintenance/repos", auth=False)[0], 401)

    def test_enrollment_requires_actions_and_ci_on_either_branch(self):
        for manifest in ("go.mod", "requirements.txt"):
            self.git.root_files = [manifest]
            self.git.has_actions = False
            status, body = self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")
            self.assertEqual(status, 400)
            self.assertIn("Enable Gitea Actions", json.dumps(body))
            self.assertEqual(self.enroll({})[0], 400)
            self.git.has_actions = True
            self.git.workflow_branches.clear()
            status, body = self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")
            self.assertEqual(status, 400)
            self.assertIn("Add a CI workflow", json.dumps(body))
            self.assertEqual(self.enroll({})[0], 400)
            self.git.workflow_branches.add("integration")
            self.assertEqual(self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")[0], 200)
            self.git.workflow_branches.clear()
        self.assertEqual(self.git.writes, [])
        self.git.root_files = ["go.mod"]
        self.git.workflow_branches.add("integration")
        self.assertEqual(self.enroll({})[0], 201)
        self.assertEqual(len(self.git.writes), 1)

    def test_existing_enrollment_can_be_removed_without_ci(self):
        self.git.files["maintenance"] = {"enabled": True, "ecosystems": ["go"]}
        self.git.has_actions = False
        self.git.workflow_branches.clear()
        self.assertEqual(self.call("DELETE", "/api/maintenance/repos/o/go")[0], 200)

    def test_enrollment_refuses_an_incomplete_workflow_listing(self):
        self.git.workflow_branches.clear()
        self.git.uncertain_workflow_branches.add("main")
        status, body = self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")
        self.assertEqual(status, 400)
        self.assertIn("too many subdirectories", json.dumps(body))
        self.assertEqual(self.enroll({})[0], 400)
        self.assertEqual(self.git.writes, [])
        self.git.workflow_branches.add("integration")
        self.assertEqual(self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")[0], 200)

    def test_new_repo_without_fleet_file_gets_a_proposed_config(self):
        self.git.files = None
        status, _ = self.call("POST", "/api/maintenance/repos", {"repo": "o/go", "settings": {}})
        self.assertEqual(status, 201)
        self.assertEqual(len(self.git.writes), 1)
        self.assertNotIn("sha", self.git.writes[0])
        proposed = json.loads(base64.b64decode(self.git.writes[0]["content"]))
        self.assertTrue(proposed["maintenance"]["enabled"])

    def test_retry_uses_existing_pr_without_another_settings_commit(self):
        payload = {"repo": "o/go", "settings": {}}
        self.assertEqual(self.call("POST", "/api/maintenance/repos", payload)[0], 201)
        self.assertEqual(self.call("POST", "/api/maintenance/repos", payload)[0], 201)
        self.assertEqual(len(self.git.writes), 1)
        self.assertEqual(len(self.git.pulls), 1)

    def test_partial_enrollment_write_is_recovered_on_retry(self):
        self.git.fail_pull_once = True
        payload = {"repo": "o/go", "settings": {}}
        self.assertEqual(self.call("POST", "/api/maintenance/repos", payload)[0], 502)
        self.assertEqual(self.call("POST", "/api/maintenance/repos", payload)[0], 201)
        self.assertEqual((len(self.git.writes), len(self.git.pulls)), (1, 1))

    def test_existing_open_issues_show_assessment_and_default_promotion_state(self):
        maintenance_view.scan("o/go", {"status": "current", "inventory": {"modules": []},
                                        "last_scan": "2026-10-15T00:00:00Z", "deferred": 0})
        marker = "<!-- maintenance:" + "a" * 64 + " -->"
        self.git.issues = [
            {"number": 2, "title": "Assess x/net", "body": marker, "comments": 1},
            {"number": 11, "title": "Assess protobuf", "body": marker, "comments": 0},
        ]
        self.git.comments[2] = [{"body": "Maintenance assessment: Not applicable proposed\n\nEvidence"}]
        self.git.pulls = [{"state": "closed", "merged": True, "base": {"ref": "integration"},
                           "body": "Refs #11"}]
        status, body = self.call("GET", "/api/maintenance/repos/o/go/issues")
        self.assertEqual(status, 200)
        self.assertEqual({row["number"]: row["state"] for row in body["issues"]},
                         {2: "not-applicable", 11: "pending-default"})

    def enroll(self, settings):
        return self.call("POST", "/api/maintenance/repos", {"repo": "o/go", "settings": settings})

    def proposed(self):
        return json.loads(base64.b64decode(self.git.writes[-1]["content"]))

    def test_preview_detects_python_and_suggests_a_verify_command(self):
        self.git.root_files = ["README.md", "requirements.txt", "main.py"]
        status, body = self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")
        self.assertEqual(status, 200)
        self.assertEqual((body["ecosystem"], body["ecosystems_available"]), ("python", ["python"]))
        self.assertEqual(body["verify_command"], "python -m compileall -q .")
        for manifest in ("pyproject.toml", "Pipfile", "setup.py"):
            self.git.root_files = [manifest]
            self.assertEqual(self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")[1][
                "ecosystem"], "python")

    def test_python_enrollment_writes_ecosystem_and_verify_command(self):
        self.git.root_files = ["pyproject.toml"]
        status, _ = self.enroll({"ecosystem": "python",
                                 "verify_command": "python -m compileall -q main.py modules"})
        self.assertEqual(status, 201)
        proposed = self.proposed()
        self.assertEqual(proposed["maintenance"]["ecosystems"], ["python"])
        self.assertEqual(proposed["verify_command"], "python -m compileall -q main.py modules")
        self.assertEqual(project.maintenance_policy(json.dumps(proposed))["ecosystem"], "python")
        self.assertIn("enables Python dependency", self.git.pulls[0]["body"])

    def test_python_enrollment_defaults_to_the_suggested_verify_command(self):
        self.git.root_files = ["setup.py"]
        self.assertEqual(self.enroll({})[0], 201)
        self.assertEqual(self.proposed()["verify_command"], "python -m compileall -q .")

    def test_existing_verify_command_is_prefilled_and_preserved(self):
        self.git.root_files = ["requirements.txt"]
        self.git.files["verify_command"] = "make check"
        self.assertEqual(self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")[1][
            "verify_command"], "make check")
        self.assertEqual(self.enroll({"verify_command": "make check"})[0], 201)
        self.assertEqual(self.proposed()["verify_command"], "make check")
        self.git.root_files = ["requirements.txt"]
        self.git.files["verify_command"] = "  make check"
        self.git.branch_files.clear()
        self.git.pulls.clear()
        self.assertEqual(self.enroll({"verify_command": "make check"})[0], 201)
        self.assertEqual(self.proposed()["verify_command"], "  make check")
        self.git.branch_files.clear()
        self.git.pulls.clear()
        self.assertEqual(self.enroll({"verify_command": "make test"})[0], 201)
        self.assertEqual(self.proposed()["verify_command"], "make test")

    def test_go_enrollment_keeps_the_fleet_verify_default(self):
        self.enroll({})
        proposed = self.proposed()
        self.assertEqual(proposed["maintenance"]["ecosystems"], ["go"])
        self.assertNotIn("verify_command", proposed)
        self.assertIn("enables Go dependency", self.git.pulls[0]["body"])

    def test_invalid_verify_command_is_rejected(self):
        self.git.root_files = ["requirements.txt"]
        for command in ("", "  ", "make\nrm -rf /", "make\rcheck", "make\tcheck", "make\x00",
                        "make\x7f", "x" * 501, 3):
            status, body = self.enroll({"verify_command": command})
            self.assertEqual(status, 400, command)
            self.assertIn("verify_command", json.dumps(body))
        self.assertEqual(self.git.writes, [])
        self.assertEqual(self.enroll({"verify_command": "x" * 500})[0], 201)

    def test_both_ecosystems_require_the_owner_to_choose(self):
        self.git.root_files = ["go.mod", "requirements.txt"]
        body = self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")[1]
        self.assertIsNone(body["ecosystem"])
        self.assertEqual(body["ecosystems_available"], ["go", "python"])
        status, reply = self.enroll({})
        self.assertEqual(status, 400)
        self.assertIn("Choose Go or Python", json.dumps(reply))
        self.assertEqual(self.git.writes, [])
        self.assertEqual(self.enroll({"ecosystem": "go"})[0], 201)
        self.assertEqual(self.proposed()["maintenance"]["ecosystems"], ["go"])

    def test_undetected_ecosystem_is_rejected(self):
        self.git.root_files = ["README.md"]
        status, body = self.call("GET", "/api/maintenance/repos/preview?repo=o%2Fgo")
        self.assertEqual(status, 400)
        self.assertIn("Only Go or Python repositories are supported.", json.dumps(body))
        self.git.root_files = ["go.mod"]
        for ecosystem in ("python", "rust", ["go"]):
            self.assertEqual(self.enroll({"ecosystem": ecosystem})[0], 400, ecosystem)
        self.assertEqual(self.git.writes, [])

    def test_scan_records_the_policy_ecosystem(self):
        maintenance_view.scan("o/go", {"status": "current", "ecosystem": "python",
                                        "inventory": {"modules": []}})
        self.assertEqual(self.call("GET", "/api/maintenance/repos")[1]["repos"]["o/go"][
            "ecosystem"], "python")

    def test_unenroll_pauses_new_work_and_proposes_protected_branch_change(self):
        self.git.files["maintenance"] = {"enabled": True, "ecosystems": ["go"]}
        maintenance_view.scan("o/go", {"status": "current", "inventory": {"modules": []}})
        status, body = self.call("DELETE", "/api/maintenance/repos/o/go")
        self.assertEqual(status, 200)
        self.assertEqual(body["pr_number"], 7)
        written = json.loads(base64.b64decode(self.git.writes[0]["content"]))
        self.assertEqual(written["maintenance"], {"enabled": False})
        self.assertEqual(self.git.writes[0]["branch"], "main")
        row = self.call("GET", "/api/maintenance/repos")[1]["repos"]["o/go"]
        self.assertEqual(row["status"], "unenroll-pending")
        self.assertIn("o/go", maintenance_view.suppressed_repos())
        self.assertEqual(self.call("DELETE", "/api/maintenance/repos/o/go")[0], 200)
        self.assertEqual(len(self.git.writes), 1)

    def test_partial_unenrollment_write_is_recovered_on_retry(self):
        self.git.files["maintenance"] = {"enabled": True, "ecosystems": ["go"]}
        self.git.fail_pull_once = True
        self.assertEqual(self.call("DELETE", "/api/maintenance/repos/o/go")[0], 502)
        self.assertNotIn("o/go", maintenance_view.suppressed_repos())
        self.assertEqual(self.call("DELETE", "/api/maintenance/repos/o/go")[0], 200)
        self.assertEqual((len(self.git.writes), len(self.git.pulls)), (1, 1))

    def test_disable_merge_keeps_queue_suppressed_until_reenrollment(self):
        self.git.files["maintenance"] = {"enabled": True, "ecosystems": ["go"]}
        self.assertEqual(self.call("DELETE", "/api/maintenance/repos/o/go")[0], 200)
        maintenance_view.scan("o/go", {}, error="transient Gitea failure")
        self.assertEqual(maintenance_view.list_repos()["o/go"]["status"], "unenroll-pending")
        maintenance_view.not_enrolled("o/go")  # disable PR merged on protected main
        self.assertEqual(maintenance_view.list_repos()["o/go"]["status"], "unenrolled")
        self.assertIn("o/go", maintenance_view.suppressed_repos())
        maintenance_view.pending("o/go", {"number": 9, "html_url": "https://gitea.test/pulls/9"})
        self.assertIn("o/go", maintenance_view.suppressed_repos())
        maintenance_view.activated("o/go")  # owner merges a new enrollment PR
        self.assertNotIn("o/go", maintenance_view.suppressed_repos())

    def test_closed_unenrollment_pr_resumes_after_transient_scan_failure(self):
        self.git.files["maintenance"] = {"enabled": True, "ecosystems": ["go"]}
        self.call("DELETE", "/api/maintenance/repos/o/go")
        maintenance_view.scan("o/go", {}, error="temporary Gitea 503")
        maintenance_view.resume_after_closed_unenroll("o/go")
        self.assertEqual(maintenance_view.list_repos()["o/go"]["status"], "maintained")
        self.assertNotIn("o/go", maintenance_view.suppressed_repos())

    def test_failed_unenroll_does_not_pause_maintenance(self):
        self.git.files["maintenance"] = {"enabled": True, "ecosystems": ["go"]}
        self.git.fail_write = True
        self.assertEqual(self.call("DELETE", "/api/maintenance/repos/o/go")[0], 502)
        self.assertNotIn("o/go", maintenance_view.suppressed_repos())


if __name__ == "__main__":
    unittest.main()
