"""Small Gitea client used by Vapula."""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from vapula import gitea
from fleet import evidence


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def reply(obj):
    return Resp(json.dumps(obj).encode())


class GiteaTests(unittest.TestCase):
    def setUp(self):
        self.client = gitea.Client("https://git.example", "SECRET")

    def test_sends_token_header(self):
        with patch("urllib.request.urlopen", return_value=reply({"login": "bot"})) as opened:
            self.assertEqual(self.client.bot_login(), "bot")
        req = opened.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "token SECRET")
        self.assertEqual(req.full_url, "https://git.example/api/v1/user")

    def test_commit_archive_refuses_redirects_before_requesting_another_repository(self):
        commit = "a" * 40
        starts = []

        def redirect(_handler, request):
            starts.append((request.full_url, request.get_header("Authorization")))
            response = urllib.response.addinfourl(io.BytesIO(b""), {"location": "/api/v1/repos/o/private/archive"},
                                                 request.full_url, 302)
            response.msg = "Found"
            return response

        with patch.object(urllib.request.HTTPSHandler, "https_open", autospec=True, side_effect=redirect):
            with self.assertRaises(gitea.GiteaError) as caught:
                self.client.open_commit_archive("o/allowed", commit)

        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(starts, [(f"https://git.example/api/v1/repos/o/allowed/archive/{commit}.tar.gz",
                                   "token SECRET")])
        self.assertNotIn("SECRET", str(caught.exception))

    def test_worker_artifact_upload_uses_bounded_multipart_and_token_header(self):
        with patch("urllib.request.urlopen", return_value=reply({"browser_download_url":
                                                                   "https://git.example/a"})) as opened:
            self.client.upload_issue_attachment("o/r", 4, "screen.png", b"png")
        req = opened.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "token SECRET")
        self.assertIn("/repos/o/r/issues/4/assets?name=screen.png", req.full_url)
        self.assertIn(b'filename="screen.png"', req.data)
        self.assertIn(b"png", req.data)

    def test_worker_proof_attaches_once_and_updates_pr_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / "worker"
            proof = worker / evidence.ROOT
            proof.mkdir(parents=True)
            (proof / "evidence.md").write_text("pytest: 12 passed\n")
            (proof / "screen.png").write_bytes(b"png")
            archive = Path(tmp) / "archive"
            evidence.capture_worker(worker, archive)
            assets = []
            pull = {"body": "Original task"}
            def request(path, method="GET", payload=None):
                if path.endswith("/assets"):
                    return assets
                if method == "PATCH":
                    pull.update(payload)
                    return pull
                return pull
            def upload(repo, number, name, data):
                asset = {"name": name, "browser_download_url": "https://git.example/assets/one"}
                assets.append(asset)
                return asset
            with patch.object(self.client, "request", side_effect=request) as sent, \
                    patch.object(self.client, "upload_issue_attachment", side_effect=upload) as uploaded:
                self.client.attach_worker_evidence("o/r", 4, archive)
                self.client.attach_worker_evidence("o/r", 4, archive)
            self.assertEqual(uploaded.call_count, 1)
            self.assertIn("pytest: 12 passed", pull["body"])
            self.assertIn("[screen.png](https://git.example/assets/one)", pull["body"])
            self.assertEqual(pull["body"].count(gitea.WORKER_EVIDENCE_START), 1)
            self.assertEqual(sum(len(call.args) > 1 and call.args[1] == "PATCH"
                                 for call in sent.call_args_list), 1)

    def test_long_worker_artifact_name_stays_within_upload_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / "worker"
            proof = worker / evidence.ROOT
            proof.mkdir(parents=True)
            name = "a" * 96 + ".png"
            (proof / name).write_bytes(b"png")
            archive = Path(tmp) / "archive"
            evidence.capture_worker(worker, archive)
            with patch.object(self.client, "request", side_effect=lambda path, *a, **kw: (
                    [] if path.endswith("/assets") else {"body": ""})), \
                    patch.object(self.client, "upload_issue_attachment", return_value={
                        "browser_download_url": "https://git.example/assets/one"}) as upload:
                self.client.attach_worker_evidence("o/r", 4, archive)
            self.assertLessEqual(len(upload.call_args.args[2]), 100)

    def test_successful_attachment_clears_pending_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / "worker"
            proof = worker / evidence.ROOT
            proof.mkdir(parents=True)
            (proof / "evidence.md").write_text("Ran test")
            archive = Path(tmp) / "archive"
            evidence.capture_worker(worker, archive)
            pull = {"body": "Task\n\n" + gitea.WORKER_EVIDENCE_PENDING}
            def request(path, method="GET", payload=None):
                if path.endswith("/assets"):
                    return []
                if method == "PATCH":
                    pull.update(payload)
                return pull
            with patch.object(self.client, "request", side_effect=request):
                self.client.attach_worker_evidence("o/r", 4, archive)
            self.assertNotIn(gitea.WORKER_EVIDENCE_PENDING, pull["body"])
            self.assertIn("Ran test", pull["body"])

    def _ci_problem(self, *, has_actions=True, branches=("agent",), workflow=True, ref="agent"):
        """ci_workflow_problem over a fake repository; also returns the paths read."""
        valid = "name: CI\non: [push, pull_request]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        calls = []
        def request(path, method="GET", payload=None):
            calls.append(path)
            if path == "/repos/o/r":
                return {"default_branch": "main", "has_actions": has_actions}
            if path.startswith("/repos/o/r/branches/"):
                if path.rsplit("/", 1)[1] not in branches:
                    raise gitea.GiteaError(404, "missing branch")
                return {}
            if workflow and "/contents/.gitea/workflows?" in path:
                return [{"path": ".gitea/workflows/ci.yml"}]
            if workflow and "/contents/.gitea/workflows/ci.yml?" in path:
                return {"encoding": "base64", "content": base64.b64encode(valid.encode()).decode()}
            raise gitea.GiteaError(404, "not found")
        with patch.object(self.client, "request", side_effect=request):
            return self.client.ci_workflow_problem("o/r", ref), calls

    def test_ci_workflow_problem_names_a_missing_workflow_and_actions_turned_off(self):
        self.assertEqual(self._ci_problem()[0], None)
        self.assertIn("no CI workflow", self._ci_problem(workflow=False)[0])
        self.assertIn("Actions turned off", self._ci_problem(has_actions=False)[0])

    def test_ci_workflow_problem_checks_the_default_branch_for_a_branch_not_made_yet(self):
        problem, calls = self._ci_problem(branches=())
        self.assertIsNone(problem)
        self.assertIn("/repos/o/r/contents/.gitea/workflows?ref=main", calls)

    def test_risk_label_replaces_only_prior_risk_and_is_idempotent(self):
        repository = [{"id": 1, "name": "risk:low"}]
        current = [{"id": 1, "name": "risk:low"}, {"id": 2, "name": "owner-note"}]
        pull = {"body": "**Risk: high**\n\nTask\n\n" + gitea.RISK_PENDING}
        calls = []
        def request(path, method="GET", payload=None):
            calls.append((path, method, payload))
            if path.startswith("/repos/o/r/labels?limit="):
                return repository
            if path == "/repos/o/r/labels" and method == "POST":
                repository.append({"id": 3, "name": payload["name"]})
                return repository[-1]
            if path == "/repos/o/r/issues/4/labels" and method == "GET":
                return current
            if path == "/repos/o/r/issues/4/labels/1" and method == "DELETE":
                current[:] = [item for item in current if item["id"] != 1]
                return None
            if path == "/repos/o/r/issues/4/labels" and method == "POST":
                current.append({"id": 3, "name": payload["labels"][0]})
                return current
            if path == "/repos/o/r/pulls/4":
                if method == "PATCH":
                    pull.update(payload)
                return pull
            self.fail((path, method))
        with patch.object(self.client, "request", side_effect=request):
            self.client.set_risk_label("o/r", 4, "high")
            self.client.set_risk_label("o/r", 4, "high")
        self.assertEqual({item["name"] for item in current}, {"risk:high", "owner-note"})
        self.assertNotIn(gitea.RISK_PENDING, pull["body"])
        self.assertEqual(sum(method == "POST" and path == "/repos/o/r/issues/4/labels"
                             for path, method, _ in calls), 1)

    def test_errors_never_carry_the_token(self):
        err = urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"boom SECRET"))
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(gitea.GiteaError) as caught:
                self.client.request("/user")
        self.assertEqual(caught.exception.status, 500)
        self.assertNotIn("SECRET", str(caught.exception))

    def test_a_token_straddling_the_detail_limit_is_still_redacted(self):
        body = ("x" * 297 + "SECRET").encode()  # the token crosses byte 300
        err = urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(body))
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(gitea.GiteaError) as caught:
                self.client.request("/user")
        self.assertNotIn("SEC", str(caught.exception))

    def test_an_empty_token_does_not_mangle_error_detail(self):
        client = gitea.Client("https://git.example", "")
        err = urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"boom"))
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(gitea.GiteaError) as caught:
                client.request("/user")
        self.assertIn(": boom", str(caught.exception))
        self.assertNotIn("[redacted]", str(caught.exception))

    def test_fetch_file_decodes_and_tolerates_absence(self):
        content = base64.b64encode(b'{"tier": "local"}').decode()
        with patch("urllib.request.urlopen", return_value=reply({"encoding": "base64", "content": content})):
            self.assertEqual(self.client.fetch_file("o/r", ".fleet.json"), '{"tier": "local"}')
        err = urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=err):
            self.assertIsNone(self.client.fetch_file("o/r", ".fleet.json"))

    def test_repo_exists_is_false_only_for_a_404(self):
        with patch("urllib.request.urlopen", return_value=reply({"name": "r"})):
            self.assertTrue(self.client.repo_exists("o/r"))
        gone = urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=gone):
            self.assertFalse(self.client.repo_exists("o/r"))
        down = urllib.error.HTTPError("u", 502, "x", {}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=down), self.assertRaises(gitea.GiteaError):
            self.client.repo_exists("o/r")

    def test_open_pull_reuses_an_open_one(self):
        existing = [{"number": 7, "head": {"ref": "direct/d-1"}, "base": {"ref": "integration"}}]
        with patch.object(self.client, "request", return_value=existing) as req:
            got = self.client.open_pull("o/r", head="direct/d-1", base="integration", title="t", body="b")
        self.assertEqual(got["number"], 7)
        self.assertEqual(req.call_count, 1)  # no POST

    def test_origin_pull_ignores_fork_with_matching_branch_and_sha(self):
        fork = {"number": 7, "head": {"ref": "delegation/d-1", "sha": "abc",
                                      "repo": {"full_name": "elsewhere/r"}},
                "base": {"ref": "integration", "repo": {"full_name": "o/r"}}}
        origin = {"number": 8, "head": {"ref": "delegation/d-1", "sha": "abc",
                                        "repo": {"full_name": "o/r"}},
                  "base": {"ref": "integration", "repo": {"full_name": "o/r"}}}
        with patch.object(self.client, "request", return_value=[fork, origin]) as req:
            got = self.client.open_pull("o/r", head="delegation/d-1", base="integration",
                                        title="t", body="b", origin_only=True)
        self.assertEqual(got["number"], 8)
        self.assertEqual(req.call_count, 1)
        with patch.object(self.client, "request", side_effect=[[fork], origin]) as req:
            got = self.client.open_pull("o/r", head="delegation/d-1", base="integration",
                                        title="t", body="b", origin_only=True)
        self.assertEqual(got["number"], 8)
        self.assertEqual(req.call_args.args[1], "POST")

    def test_find_pull_by_branch_includes_closed_and_later_pages(self):
        first = [{"head": {"ref": "other"}} for _ in range(50)]
        wanted = {"number": 9, "head": {"ref": "team/j-1-p1"}, "state": "open"}
        with patch.object(self.client, "request", side_effect=[first, [wanted]]) as req:
            self.assertEqual(self.client.pull_for_branch("o/r", "team/j-1-p1"), wanted)
        self.assertIn("state=all", req.call_args_list[0].args[0])
        self.assertIn("page=2", req.call_args_list[1].args[0])

    def test_check_state_uses_fail_closed_merge_gate(self):
        with patch.object(self.client, "request", return_value={"statuses": []}):
            self.assertEqual(self.client.check_state("o/r", "abc"), "none")
        with patch.object(self.client, "request", return_value={"statuses": [{"status": "success"}]}):
            self.assertEqual(self.client.check_state("o/r", "abc"), "green")

    def test_close_pull_comments_then_closes(self):
        with patch.object(self.client, "request") as req:
            self.client.close_pull("o/r", 9, "superseded")
        self.assertEqual(req.call_args_list[0].args,
                         ("/repos/o/r/issues/9/comments", "POST", {"body": "superseded"}))
        self.assertEqual(req.call_args_list[1].args,
                         ("/repos/o/r/pulls/9", "PATCH", {"state": "closed"}))

    def test_can_write_reads_push_permission(self):
        with patch.object(self.client, "request", return_value={"permissions": {"push": True}}):
            self.assertTrue(self.client.can_write("o/r"))
        with patch.object(self.client, "request", side_effect=gitea.GiteaError(404, "nope")):
            self.assertFalse(self.client.can_write("o/r"))

    def test_find_writable_repos_uses_exact_names_and_push_permission(self):
        found = {"ok": True, "data": [
            {"name": "team-lab-docs", "full_name": "acme/team-lab-docs", "permissions": {"push": True}},
            {"name": "team-lab-docs", "full_name": "fleet/team-lab-docs", "permissions": {"push": True}},
            {"name": "team-lab-docs-old", "full_name": "fleet/team-lab-docs-old", "permissions": {"push": True}},
            {"name": "team-lab-docs", "full_name": "other/team-lab-docs", "permissions": {"push": False}},
        ]}
        with patch.object(self.client, "request", return_value=found) as req:
            self.assertEqual(self.client.find_writable_repos("team-lab-docs"),
                             ["acme/team-lab-docs", "fleet/team-lab-docs"])
        self.assertIn("q=team-lab-docs", req.call_args.args[0])
        with patch.object(self.client, "request", return_value={"ok": True, "data": []}):
            self.assertEqual(self.client.find_writable_repos("missing"), [])

    def test_full_repo_name_resolves_directly_and_missing_is_empty(self):
        repo = {"full_name": "acme/team-lab-docs", "permissions": {"push": True}}
        landed = f"{self.client.base}/api/v1/repos/acme/team-lab-docs"
        with patch.object(self.client, "_request", return_value=(repo, landed)) as req:
            self.assertEqual(self.client.find_writable_repos("acme/team-lab-docs"), [repo["full_name"]])
        self.assertEqual(req.call_args.args[0], "/repos/acme/team-lab-docs")
        with patch.object(self.client, "_request", side_effect=gitea.GiteaError(404, "missing")):
            self.assertEqual(self.client.find_writable_repos("acme/missing"), [])
        with patch.object(self.client, "_request", side_effect=gitea.GiteaError(502, "down")):
            with self.assertRaises(gitea.GiteaError):
                self.client.find_writable_repos("acme/missing")

    def test_create_org_repo_is_private_and_initialised(self):
        with patch.object(self.client, "request", return_value={"full_name": "fleet/calc-ab12"}) as req:
            got = self.client.create_org_repo("fleet", "calc-ab12", "A calculator")
        self.assertEqual(got["full_name"], "fleet/calc-ab12")
        path, method, body = req.call_args.args
        self.assertEqual((path, method), ("/orgs/fleet/repos", "POST"))
        self.assertEqual(body, {"name": "calc-ab12", "description": "A calculator", "private": True,
                                "auto_init": True, "default_branch": "main", "gitignores": "Python"})

    def test_rename_and_describe(self):
        with patch.object(self.client, "request", return_value={"full_name": "fleet/py-calculator"}) as req:
            self.assertEqual(self.client.rename_repo("fleet/calc-ab12", "py-calculator")["full_name"],
                             "fleet/py-calculator")
            self.client.set_description("fleet/py-calculator", "A calculator")
        self.assertEqual(req.call_args_list[0].args, ("/repos/fleet/calc-ab12", "PATCH", {"name": "py-calculator"}))
        self.assertEqual(req.call_args_list[1].args,
                         ("/repos/fleet/py-calculator", "PATCH", {"description": "A calculator"}))


class MovedRepositoryTests(unittest.TestCase):
    """vap-bhwi: after a transfer, the old name's API path redirects to the new one."""

    def setUp(self):
        import json as _json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = self.seen = []
        test = self

        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/api/v1/repos/acme/away":  # a redirect off this Gitea
                    self.send_response(301)
                    self.send_header("Location", test.target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/api/v1/repos/acme/watchtower":  # moved: Gitea redirects
                    self.send_response(301)
                    self.send_header("Location", "/api/v1/repos/acmeorg/watchtower")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = {"/api/v1/repos/acmeorg/watchtower": {"full_name": "acmeorg/watchtower",
                                                             "permissions": {"push": True}},
                        "/api/v1/repos/acme/liar": {"full_name": "other/private",
                                                    "permissions": {"push": True}}}.get(self.path)
                raw = _json.dumps(body or {"message": "not found"}).encode()
                self.send_response(200 if body else 404)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.client = gitea.Client(f"http://127.0.0.1:{server.server_port}", "tok")

    def test_a_moved_repository_resolves_to_its_new_name(self):
        self.assertEqual(self.client.canonical_repo("acme/watchtower"), "acmeorg/watchtower")
        self.assertEqual(self.client.find_writable_repos("acme/watchtower"), ["acmeorg/watchtower"])
        # urllib follows the redirect without the token; the client then asks again with it.
        self.assertEqual(self.seen[:3], [("/api/v1/repos/acme/watchtower", "token tok"),
                                         ("/api/v1/repos/acmeorg/watchtower", None),
                                         ("/api/v1/repos/acmeorg/watchtower", "token tok")])

    def test_a_redirect_to_another_host_never_gets_the_token(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        elsewhere = []

        class Other(BaseHTTPRequestHandler):
            def do_GET(self):
                elsewhere.append(self.headers.get("Authorization"))
                raw = b'{"full_name": "acmeorg/watchtower", "permissions": {"push": true}}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_):
                pass

        other = ThreadingHTTPServer(("127.0.0.1", 0), Other)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.target = f"http://127.0.0.1:{other.server_port}/api/v1/repos/acmeorg/watchtower"
        with self.assertRaisesRegex(gitea.GiteaError, "another host"):
            self.client.canonical_repo("acme/away")
        self.assertEqual(elsewhere, [None])

    def test_another_identity_without_a_redirect_is_still_refused(self):
        with self.assertRaises(gitea.GiteaError):
            self.client.canonical_repo("acme/liar")
        self.assertEqual(self.client.find_writable_repos("acme/liar"), [])
