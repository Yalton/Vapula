"""Job API: client config, the token CLI, bearer auth and the /api/v1/jobs routes."""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client, isolation, project, recovery
from vapula import apitoken, config, engine, gitea, jobs, server
from vapula.config import ApiClient, Config, Contact
from vapula.store import JobLimit, Store
from settings_fixture import EngineConfig, SAMPLE, write_settings

TOKEN, OTHER_TOKEN = "vap_test-token-one", "vap_test-token-two"


def sha(token):
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


def client(name="ancilla", token=TOKEN, **scope):
    return ApiClient(name, sha(token), tuple(scope.get("contacts", ("local",))),
                     tuple(scope.get("repos", ("yalt/*",))), scope.get("may_create_repo", False),
                     tuple(scope.get("callback_hosts", ())), scope.get("callback_secret", "s" * 40),
                     scope.get("max_open_jobs", config.MAX_OPEN_JOBS), scope.get("may_merge_review", False),
                     scope.get("may_pass_usage_gate", False), scope.get("may_report_outcomes", False),
                     scope.get("may_submit_goal_jobs", False), scope.get("may_hand_off_projects", False),
                     scope.get("may_run_compute", False),
                     may_submit_jobs=scope.get("may_submit_jobs", True))


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"
        self.data = {
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]},
                         {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude",
                          "modes": ["direct"]}],
            "password_scrypt": config.hash_password("pw"),
            "api_clients": [{"name": "ancilla", "token_sha256": sha(TOKEN), "contacts": ["local"],
                             "repos": ["yalt/*"], "callback_hosts": ["ancilla.lan"]}],
            "public_url": "http://devhost:8800/",
        }

    def load(self):
        self.path.write_text(json.dumps(self.data))
        return config.load(self.path)

    def test_loads_clients_and_finds_them_by_token(self):
        cfg = self.load()
        self.assertEqual(cfg.public_url, "http://devhost:8800")
        found = cfg.api_client(TOKEN)
        self.assertEqual((found.name, found.contacts, found.may_create_repo), ("ancilla", ("local",), False))
        self.assertEqual(found.max_open_jobs, config.MAX_OPEN_JOBS)
        self.assertFalse(found.may_merge_review)
        self.data["api_clients"][0]["may_merge_review"] = True
        self.assertTrue(self.load().api_client(TOKEN).may_merge_review)
        self.assertFalse(found.may_report_outcomes)
        self.data["api_clients"][0]["may_report_outcomes"] = True
        self.assertTrue(self.load().api_client(TOKEN).may_report_outcomes)
        self.data["api_clients"][0]["max_open_jobs"] = 3
        self.assertEqual(self.load().api_client(TOKEN).max_open_jobs, 3)
        for bad in ("", None, OTHER_TOKEN, TOKEN + "x", sha(TOKEN)):
            self.assertIsNone(cfg.api_client(bad))

    def test_clients_are_optional(self):
        del self.data["api_clients"], self.data["public_url"]
        cfg = self.load()
        self.assertEqual((cfg.api_clients, cfg.public_url), ((), ""))

    def test_invalid_clients_refuse_startup(self):
        good = self.data["api_clients"][0]
        for bad in ({**good, "name": "Bad Name"}, {**good, "token_sha256": "abc"},
                    {**good, "contacts": ["nobody"]}, {**good, "repos": ["noslash"]},
                    {**good, "may_create_repo": "yes"}, {**good, "may_merge_review": 1},
                    {**good, "may_pass_usage_gate": "yes"}, {**good, "may_report_outcomes": "yes"},
                    {**good, "callback_hosts": ["http://x"]},
                    {**good, "max_open_jobs": 0}, {**good, "max_open_jobs": True}, {**good, "max_open_jobs": "5"},
                    "not-an-object"):
            with self.subTest(bad=bad):
                self.data["api_clients"] = [bad]
                with self.assertRaises(config.ConfigError):
                    self.load()
        self.data["api_clients"] = [good, {**good}]
        with self.assertRaises(config.ConfigError):
            self.load()  # duplicate name
        self.data["api_clients"] = [good, {**good, "name": "other"}]
        with self.assertRaises(config.ConfigError):
            self.load()  # shared token
        self.data["api_clients"] = [good]
        self.data["public_url"] = "ftp://x"
        with self.assertRaises(config.ConfigError):
            self.load()

    def test_repo_globs_and_callback_hosts(self):
        c = client(repos=("yalt/agent-*", "fleet/exact"), callback_hosts=("ancilla.lan", "hooks.lan:9000"))
        self.assertTrue(c.may_use_repo("yalt/agent-lab"))
        self.assertTrue(c.may_use_repo("fleet/exact"))
        self.assertFalse(c.may_use_repo("yalt/other"))
        self.assertFalse(c.may_use_repo("Fleet/exact"))
        self.assertTrue(c.may_call_back("https://ancilla.lan/hook"))
        self.assertTrue(c.may_call_back("http://ANCILLA.lan:8443/hook"))
        self.assertTrue(c.may_call_back("http://hooks.lan:9000/x"))
        for bad in ("http://hooks.lan:9001/x", "http://evil.lan/x", "file:///etc/passwd", "gopher://ancilla.lan/",
                    "http://user:pw@ancilla.lan/", "http:///nohost", "http://ancilla.lan:99999/", "ancilla.lan/x",
                    "https://ancilla.lan/a b", "https://ancilla.lan/\r\nX-Injected: 1"):
            self.assertFalse(c.may_call_back(bad), bad)
        nowhere = client()  # no callback_hosts: no callbacks at all
        self.assertFalse(nowhere.may_call_back("http://10.0.0.5:8080/hook"))
        self.assertFalse(nowhere.may_call_back("http://172.17.0.1:8790/"))


class ApiTokenCliTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(Path(tempfile.gettempdir()) / "no-such-fleet-settings.json")})
        env.start()
        self.addCleanup(env.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"
        self.path.write_text(json.dumps({
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
            "password_scrypt": config.hash_password("pw")}))

    def run_cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            apitoken.main(list(argv), path=self.path)
        return out.getvalue()

    def test_mints_a_token_stores_only_its_hash_and_rotates(self):
        out = self.run_cli("ancilla", "--contact", "local", "--repo", "yalt/*", "--callback-host", "Ancilla.lan")
        token = out.strip().splitlines()[-1]
        self.assertTrue(token.startswith("vap_"))
        raw = self.path.read_text()
        self.assertNotIn(token, raw)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        cfg = config.load(self.path)
        self.assertEqual(cfg.api_client(token).callback_hosts, ("ancilla.lan",))
        rotated = self.run_cli("ancilla").strip().splitlines()[-1]
        cfg = config.load(self.path)
        self.assertIsNone(cfg.api_client(token))
        self.assertEqual(cfg.api_client(rotated).repos, ("yalt/*",))  # scopes kept

    def test_max_open_jobs_is_set_kept_and_validated(self):
        token = self.run_cli("ancilla", "--contact", "local", "--repo", "yalt/*").strip().splitlines()[-1]
        self.assertEqual(config.load(self.path).api_client(token).max_open_jobs, config.MAX_OPEN_JOBS)
        token = self.run_cli("ancilla", "--max-open-jobs", "3").strip().splitlines()[-1]
        self.assertEqual(config.load(self.path).api_client(token).max_open_jobs, 3)
        token = self.run_cli("ancilla").strip().splitlines()[-1]
        self.assertEqual(config.load(self.path).api_client(token).max_open_jobs, 3)  # kept on rotation
        before = self.path.read_text()
        with self.assertRaises(SystemExit):
            self.run_cli("ancilla", "--max-open-jobs", "0")
        self.assertEqual(self.path.read_text(), before)

    def test_may_merge_review_defaults_false_is_set_and_kept(self):
        token = self.run_cli("ancilla", "--contact", "local", "--repo", "yalt/*").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_merge_review)
        self.assertFalse(json.loads(self.path.read_text())["api_clients"][0]["may_merge_review"])
        token = self.run_cli("ancilla", "--may-merge-review").strip().splitlines()[-1]
        self.assertTrue(config.load(self.path).api_client(token).may_merge_review)
        token = self.run_cli("ancilla").strip().splitlines()[-1]
        self.assertTrue(config.load(self.path).api_client(token).may_merge_review)  # kept on rotation
        token = self.run_cli("ancilla", "--no-may-merge-review").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_merge_review)

    def test_may_pass_usage_gate_defaults_false_is_set_and_kept(self):
        token = self.run_cli("ancilla", "--contact", "local", "--repo", "yalt/*").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_pass_usage_gate)
        self.assertFalse(json.loads(self.path.read_text())["api_clients"][0]["may_pass_usage_gate"])
        token = self.run_cli("ancilla", "--may-pass-usage-gate").strip().splitlines()[-1]
        self.assertTrue(config.load(self.path).api_client(token).may_pass_usage_gate)
        token = self.run_cli("ancilla").strip().splitlines()[-1]
        self.assertTrue(config.load(self.path).api_client(token).may_pass_usage_gate)  # kept on rotation
        token = self.run_cli("ancilla", "--no-may-pass-usage-gate").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_pass_usage_gate)

    def test_may_submit_goal_jobs_defaults_false_and_is_granted(self):
        token = self.run_cli("ancilla", "--contact", "local", "--repo", "yalt/*").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_submit_goal_jobs)
        self.assertFalse(json.loads(self.path.read_text())["api_clients"][0]["may_submit_goal_jobs"])
        token = self.run_cli("ancilla", "--may-submit-goal-jobs").strip().splitlines()[-1]
        self.assertTrue(config.load(self.path).api_client(token).may_submit_goal_jobs)

    def test_may_submit_jobs_defaults_true_and_can_be_revoked_for_peer_tokens(self):
        token = self.run_cli("desk", "--contact", "local", "--repo", "yalt/*").strip().splitlines()[-1]
        self.assertTrue(config.load(self.path).api_client(token).may_submit_jobs)
        peer = self.run_cli("peer-ro", "--no-may-submit-jobs").strip().splitlines()[-1]
        loaded = config.load(self.path).api_client(peer)
        self.assertFalse(loaded.may_submit_jobs)
        self.assertEqual(loaded.contacts, ())
        self.assertEqual(loaded.repos, ())

    def test_project_handoff_defaults_off_and_is_granted_without_rotating_the_token(self):
        # vap-uxa7: the owner grants an existing MCP client project handoff; its token keeps working.
        token = self.run_cli("ancilla", "--contact", "local", "--repo", "yalt/*").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_hand_off_projects)
        self.assertIn("granted may_hand_off_projects", self.run_cli("--grant-project-handoff", "ancilla"))
        self.assertTrue(config.load(self.path).api_client(token).may_hand_off_projects)
        self.assertIn("already has", self.run_cli("--grant-project-handoff", "ancilla"))
        with self.assertRaises(SystemExit):
            self.run_cli("--grant-project-handoff", "nobody")
        token = self.run_cli("ancilla", "--no-may-hand-off-projects").strip().splitlines()[-1]
        self.assertFalse(config.load(self.path).api_client(token).may_hand_off_projects)

    def test_new_client_needs_scopes_and_bad_scopes_change_nothing(self):
        before = self.path.read_text()
        with self.assertRaises(SystemExit):
            self.run_cli("ancilla")
        with self.assertRaises(SystemExit):
            self.run_cli("ancilla", "--contact", "nobody", "--repo", "yalt/*")
        with self.assertRaises(SystemExit):
            self.run_cli("Bad Name", "--contact", "local", "--repo", "yalt/*")
        self.assertEqual(self.path.read_text(), before)

    def test_revoke(self):
        self.run_cli("ancilla", "--contact", "local", "--may-create-repo")
        self.run_cli("ancilla", "--revoke")
        self.assertEqual(config.load(self.path).api_clients, ())
        with self.assertRaises(SystemExit):
            self.run_cli("ancilla", "--revoke")


class JobApiTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                           Contact("claude", "Claude", "frontier", "claude", ("direct",)),
                           Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                          (), config.hash_password("pw"), 2,
                          api_clients=(client(contacts=("local", "claude", "frontier"),
                                              callback_hosts=("ancilla.lan",)),
                                       client("other", OTHER_TOKEN, may_create_repo=True)),
                          public_url="http://devhost:8800")
        self.engine = MagicMock()
        self.engine.post_message.return_value = "delivered"
        self.wake = threading.Event()
        self.writable = []
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                              can_write=lambda repo: self.writable.append(repo) or True,
                              gitea_url="https://repo.example/")

    def call(self, method, path, body=None, token=TOKEN, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        raw = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
        status, out_headers, payload = self.app.handle(method, path, h, raw)
        return status, json.loads(payload or b"null"), out_headers

    def submit(self, token=TOKEN, **body):
        body = {"contact": "local", "repo": "yalt/lab", "instruction": "add a test", **body}
        return self.call("POST", "/api/v1/jobs", body, token=token)

    def test_bearer_token_is_required_and_checked(self):
        for token in (None, "", "vap_wrong", TOKEN.upper()):
            with self.subTest(token=token):
                status, body, headers = self.call("GET", "/api/v1/jobs/d-1", token=token)
                self.assertEqual(status, 401)
                self.assertIn("Bearer", headers["WWW-Authenticate"])
        status, _, _ = self.call("GET", "/api/v1/jobs/d-1", headers={"Authorization": f"Basic {TOKEN}"}, token=None)
        self.assertEqual(status, 401)

    def test_a_session_cookie_does_not_open_the_job_api(self):
        status, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                             json.dumps({"password": "pw"}).encode())
        cookie = headers["Set-Cookie"].split(";")[0]
        status, _, _ = self.app.handle("GET", "/api/v1/jobs/d-1", {"Cookie": cookie}, b"")
        self.assertEqual(status, 401)

    def test_a_bearer_token_opens_no_browser_route(self):
        for method, path in (("GET", "/api/contacts"), ("GET", "/api/alerts"),
                             ("POST", "/api/contacts/local/threads"), ("GET", "/api/threads/d-1")):
            with self.subTest(path=path):
                status, _, _ = self.call(method, path, {"repo": "yalt/lab", "instruction": "x"})
                self.assertEqual(status, 401)
        self.assertEqual(self.store.open_direct(), [])

    def test_cross_site_rules_do_not_apply_to_bearer_requests(self):
        status, _, _ = self.call("POST", "/api/v1/jobs", {"contact": "local", "repo": "yalt/lab", "instruction": "x"},
                                 headers={"Origin": "https://elsewhere.example"})
        self.assertEqual(status, 201)
        status, _, _ = self.call("POST", "/api/v1/jobs", b"{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_submit_creates_a_direct_thread_and_wakes_the_engine(self):
        status, job, _ = self.submit(client_ref="ticket-7", callback_url="https://ancilla.lan/hook")
        self.assertEqual(status, 201)
        self.assertTrue(self.wake.is_set())
        row = self.store.thread(job["id"])
        self.assertEqual((row["kind"], row["contact"], row["repo"], row["instruction"]),
                         ("direct", "local", "yalt/lab", "add a test"))
        self.assertEqual((row["api_client"], row["client_ref"], row["callback_url"]),
                         ("ancilla", "ticket-7", "https://ancilla.lan/hook"))
        self.assertEqual(job, {
            "id": row["id"], "state": "queued", "reason": "", "held": False, "contact": "local",
            "repo": "yalt/lab", "repo_url": "https://repo.example/yalt/lab", "pr_number": None, "pr_url": None,
            "pr_state": None, "prs": [], "branch": None, "released_branch": None, "summary": None, "client_ref": "ticket-7", "created_at": row["created_at"], "updated_at": row["updated_at"],
            "done": False, "outcome": None, "resume_at": None, "past_usage_gate": "inherit",
            "url": f"http://devhost:8800/?contact=local&thread={row['id']}"})
        self.assertNotIn("callback_url", job)
        self.engine.git.branch_exists.assert_not_called()

    def test_submit_rejects_unknown_base_before_creating_a_job(self):
        client = gitea.Client("https://repo.example", "bot")
        self.engine.git = client
        with patch.object(client, "request", side_effect=gitea.GiteaError(404, "missing")) as request:
            status, body, _ = self.submit(base_branch="release/missing")
        self.assertEqual(status, 400)
        self.assertEqual(body["field"], "base_branch")
        self.assertIn("Unknown base branch 'release/missing' in yalt/lab", body["error"])
        request.assert_called_once_with("/repos/yalt/lab/branches/release%2Fmissing")
        self.assertEqual(self.store.open_direct(), [])
        self.assertFalse(self.wake.is_set())

    def test_branch_lookup_failure_does_not_claim_that_the_branch_is_unknown(self):
        self.engine.git.branch_exists.side_effect = gitea.GiteaError(503, "offline")
        status, body, _ = self.submit(base_branch="opmodel")
        self.assertEqual((status, body["field"]), (503, "base_branch"))
        self.assertEqual(self.store.open_direct(), [])

    def test_base_branch_retry_returns_the_existing_job_even_if_branch_validation_fails(self):
        for ref, failure in (("deleted", None), ("offline", gitea.GiteaError(503, "offline"))):
            with self.subTest(ref=ref):
                branch_exists = self.engine.git.branch_exists
                branch_exists.reset_mock()

                def check_branch(repo, base):
                    # Another submission finishes while this one checks the branch.
                    self.store.create_job("ancilla", ref, "local", repo, "original task", base_branch=base)
                    if failure is not None:
                        raise failure
                    return False

                branch_exists.side_effect = check_branch
                status, job, _ = self.submit(client_ref=ref, base_branch="opmodel")
                self.assertEqual(status, 200)
                original = self.store.job_for("ancilla", ref)
                self.assertEqual(job["id"], original["id"])
                self.assertEqual(original["instruction"], "original task")
                self.assertEqual(self.submit(client_ref=ref, base_branch="opmodel")[:2], (200, job))
                branch_exists.assert_called_once_with("yalt/lab", "opmodel")
                self.assertFalse(self.wake.is_set())

    def test_selected_base_flows_from_submission_through_verification_pr_and_merge(self):
        root = Path(self.dir.name)
        remote = root / "origin"
        remote.mkdir()

        def git(*args, cwd=remote):
            return subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", *args],
                cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

        git("init", "-q", "-b", "main")
        policy = remote / ".fleet.json"
        policy.write_text(json.dumps({"verify_command": "false",
                                      "publication_review": True,
                                      "git_authority": {"merge": "owner"}}))
        git("add", ".")
        git("commit", "-qm", "default")
        # Give the default commit a tag Git could mistake for the remote branch.
        git("tag", "origin/release/opmodel")
        git("checkout", "-qb", "release/opmodel")
        (remote / "alternate").write_text("Only on the selected base\n")
        policy.write_text(json.dumps({"verify_command": "test -f alternate && test -f result",
                                      "publication_review": False,
                                      "git_authority": {"merge": "agent"}}))
        git("add", ".")
        git("commit", "-qm", "alternate")
        base_sha = git("rev-parse", "HEAD")
        git("checkout", "-q", "main")

        forge = gitea.Client("https://repo.example", "bot")
        cfg = EngineConfig(self.cfg.contacts, self.cfg.repos, self.cfg.password_scrypt, 2)
        capacity = MagicMock()
        capacity.decide.return_value = ("local", "")
        eng = engine.Engine(self.store, cfg, forge, capacity, workspace_root=root / "workers", token="")
        self.app.engine = eng
        pull = {}

        def request(path, method="GET", payload=None):
            prefix = "/repos/yalt/lab"
            if path == prefix + "/branches/release%2Fopmodel":
                return {"name": "release/opmodel"}
            if path == prefix + "/contents/.fleet.json":
                content = git("show", "main:.fleet.json")
                return {"encoding": "base64", "content": base64.b64encode(content.encode()).decode()}
            if path == prefix + "/contents/.fleet.json?ref=refs%2Fheads%2Frelease%2Fopmodel":
                content = git("show", "refs/heads/release/opmodel:.fleet.json")
                return {"encoding": "base64", "content": base64.b64encode(content.encode()).decode()}
            if path == prefix + "/pulls?state=open&limit=50":
                return []
            if path == prefix + "/pulls" and method == "POST":
                head = payload["head"]
                pull.update(number=4, state="open", base={"ref": payload["base"]},
                            head={"ref": head, "sha": git("rev-parse", f"refs/heads/{head}")})
                return pull
            if path == prefix + "/pulls/4":
                return pull
            if pull and path == prefix + f"/commits/{pull['head']['sha']}/status":
                return {"statuses": [{"status": "success"}]}
            if path == prefix + "/pulls/4/merge" and method == "POST":
                self.assertEqual(payload["head_commit_id"], pull["head"]["sha"])
                return None
            self.fail(f"Unexpected Forgejo request {method} {path}")

        def start(workspace, *_args, **_kwargs):
            self.assertEqual(git("rev-parse", "HEAD", cwd=workspace), base_sha)
            (Path(workspace) / "result").write_text("Worker change\n")
            return isolation.Worker("fleet-direct-fixture", "http://unused", "key", "conversation"), ""

        def verify(candidate, command, **_kwargs):
            self.assertEqual(git("rev-parse", "HEAD", cwd=candidate.workspace), base_sha)
            result = subprocess.run(["sh", "-c", command], cwd=candidate.workspace, check=False)
            return recovery.Verification(result.returncode == 0, "local fixture verification")

        with patch.object(forge, "clone_url", return_value=str(remote)), \
                patch.object(forge, "request", side_effect=request) as api, \
                patch("fleet.isolation.new_direct_name", return_value="fleet-direct-fixture"), \
                patch("fleet.launch.start", side_effect=start) as worker, \
                patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
                patch("fleet.isolation.reclaim_candidate"), patch("fleet.launch.stop_and_revoke"), \
                patch("vapula.worker_events.fetch_events", return_value=[]), \
                patch("fleet.recovery.verify", side_effect=verify) as verifier:
            status, job, _ = self.submit(base_branch="release/opmodel")
            self.assertEqual((status, job["base_branch"]), (201, "release/opmodel"))
            self.assertEqual(Store(self.store.path).thread(job["id"])["base_branch"], job["base_branch"])
            tid = job["id"]
            for expected in ("running", "publishing", "awaiting-ci"):
                eng.step(self.store.thread(tid))
                self.assertEqual(self.store.thread(tid)["state"], expected, self.store.thread(tid)["reason"])
            pull["base"]["ref"] = "main"
            eng.step(self.store.thread(tid))
            self.assertEqual(self.store.thread(tid)["state"], "awaiting-ci")
            self.assertIn("must target base branch", self.store.thread(tid)["reason"])
            pull["base"]["ref"] = "release/opmodel"
            eng.step(self.store.thread(tid))
            self.assertEqual(self.store.thread(tid)["state"], "merged")

        worker.assert_called_once()
        verifier.assert_called_once()
        self.assertFalse(any(call.args[0] == "/repos/yalt/lab/contents/.fleet.json"
                             for call in api.call_args_list))
        self.assertEqual(pull["base"]["ref"], "release/opmodel")
        self.assertEqual(git("rev-parse", f"{pull['head']['sha']}^"), base_sha)
        api.assert_any_call("/repos/yalt/lab/contents/.fleet.json?ref=refs%2Fheads%2Frelease%2Fopmodel")
        api.assert_any_call("/repos/yalt/lab/pulls/4/merge", "POST",
                            {"Do": "merge", "head_commit_id": pull["head"]["sha"]})
        self.assertEqual(sum(call.args[0].endswith("/merge") for call in api.call_args_list), 1)

    def test_base_settings_fall_back_to_default_only_for_a_missing_file(self):
        forge = gitea.Client("https://repo.example", "bot")
        eng = engine.Engine(self.store, self.cfg, forge, MagicMock(), workspace_root=Path(self.dir.name), token="")
        thread = {"repo": "yalt/lab", "base_branch": "opmodel", "repo_created": False}
        default_raw = base64.b64encode(b'{"verify_command": "make default-check"}').decode()
        default = {"encoding": "base64", "content": default_raw}
        with patch.object(forge, "request", side_effect=[gitea.GiteaError(404, "missing"), default]) as request:
            settings = eng._settings(thread)
        self.assertEqual(settings["verify_command"], "make default-check")
        self.assertEqual(settings["integration_branch"], "opmodel")
        self.assertEqual([call.args[0] for call in request.call_args_list],
                         ["/repos/yalt/lab/contents/.fleet.json?ref=refs%2Fheads%2Fopmodel",
                          "/repos/yalt/lab/contents/.fleet.json"])

        with patch.object(forge, "request", return_value={"encoding": "base64", "content": ""}) as request:
            settings = eng._settings(thread)
        self.assertEqual(settings["verify_command"], project.DEFAULTS["verify_command"])
        request.assert_called_once()

        for response, error in ((gitea.GiteaError(503, "offline"), gitea.GiteaError), ({}, ValueError)):
            with self.subTest(response=response), \
                    patch.object(forge, "request", side_effect=[response]) as request, self.assertRaises(error):
                eng._settings(thread)
            request.assert_called_once()

    def test_a_job_may_override_its_agents_usage_gate(self):
        status, body, _ = self.submit(contact="claude", past_usage_gate="on")
        self.assertEqual(status, 403)
        self.assertIn("may_pass_usage_gate", body["error"])
        self.assertEqual(self.store.open_direct(), [])
        for value in ("off", "inherit"):  # keeping the gate needs no grant
            with self.subTest(value=value):
                status, job, _ = self.submit(contact="claude", past_usage_gate=value)
                self.assertEqual((status, job["past_usage_gate"]), (201, value))
        self.cfg = dataclasses.replace(self.cfg, api_clients=(
            client(contacts=("local", "claude", "frontier"), may_pass_usage_gate=True),))
        self.app.cfg = self.cfg
        status, job, _ = self.submit(contact="claude", past_usage_gate="on")
        self.assertEqual((status, job["past_usage_gate"]), (201, "on"))
        self.assertEqual(self.store.thread(job["id"])["past_gate"], "on")
        for bad in ("yes", True, None, 1):
            with self.subTest(bad=bad):
                status, body, _ = self.submit(past_usage_gate=bad)
                self.assertEqual((status, body.get("field")), (400, "past_usage_gate"))
        status, body, _ = self.call("POST", "/api/v1/jobs", {"kind": "team", "instruction": "x",
                                                             "repos": ["yalt/lab"], "past_usage_gate": "on"})
        self.assertEqual(status, 400)
        self.assertIn("past_usage_gate", body["error"])

    def test_goal_jobs_need_the_grant_and_keep_the_usage_gate(self):
        goal = {"metric_command": "./bench", "target": 2, "direction": "min", "max_iterations": 4}
        status, body, _ = self.submit(kind="goal", goal=goal)
        self.assertEqual(status, 403)
        self.assertIn("may_submit_goal_jobs", body["error"])
        self.assertEqual(self.store.open_direct(), [])
        self.cfg = dataclasses.replace(self.cfg, api_clients=(
            client(contacts=("local", "claude", "frontier"), may_submit_goal_jobs=True, may_pass_usage_gate=True,
                   may_create_repo=True),))
        self.app.cfg = self.cfg
        for extra, field in (({"goal": None}, "goal"), ({"goal": {"stop_command": ""}}, "stop_command"),
                             ({"goal": {**goal, "keep": "worst"}}, "keep"),
                             ({"past_usage_gate": "on"}, "past_usage_gate")):
            with self.subTest(extra=extra):
                status, answer, _ = self.submit(**{"kind": "goal", "goal": goal, **extra})
                self.assertEqual((status, answer.get("field")), (400, field), answer)
        status, answer, _ = self.call("POST", "/api/v1/jobs", {"contact": "local", "instruction": "x",
                                                               "kind": "goal", "goal": goal, "new_repo": True})
        self.assertEqual((status, answer.get("field")), (400, "repo"), answer)
        status, answer, _ = self.submit(goal=goal)  # goal without kind goal
        self.assertEqual((status, answer.get("field")), (400, "goal"))
        status, job, _ = self.submit(kind="goal", goal=goal)
        self.assertEqual(status, 201, job)
        self.assertEqual((job["kind"], job["past_usage_gate"], job["goal_outcome"], job["iterations"]),
                         ("goal", "off", None, []))
        self.assertEqual(job["goal"]["target"], 2.0)
        row = self.store.thread(job["id"])
        self.assertEqual((row["kind"], row["past_gate"]), ("direct", "off"))
        self.store.goal_iteration_start(job["id"], 0, 1, 0)
        self.store.goal_iteration_finish(job["id"], 0, 1, "committed", commit_sha="abc", check_result="failed",
                                         metric=3.5)
        _, job, _ = self.call("GET", f"/api/v1/jobs/{job['id']}")
        self.assertEqual(job["iterations"], [{"seq": 1, "outcome": "committed", "commit_sha": "abc",
                                              "check": "failed", "metric": 3.5}])

    def test_the_ui_sees_which_client_made_a_thread(self):
        _, job, _ = self.submit()
        self.assertEqual(server.public_thread(self.store.thread(job["id"]))["api_client"], "ancilla")
        tid = self.store.create_direct("local", "yalt/lab", "by hand")
        self.assertIsNone(server.public_thread(self.store.thread(tid))["api_client"])

    def test_same_client_ref_returns_the_existing_job(self):
        _, first, _ = self.submit(client_ref="r1")
        self.wake.clear()
        status, again, _ = self.submit(client_ref="r1", instruction="different text")
        self.assertEqual((status, again["id"]), (200, first["id"]))
        self.assertFalse(self.wake.is_set())
        status, other, _ = self.submit(token=OTHER_TOKEN, client_ref="r1")
        self.assertEqual(status, 201)  # refs are per client
        self.assertNotEqual(other["id"], first["id"])
        status, third, _ = self.submit()
        status2, fourth, _ = self.submit()
        self.assertNotEqual(third["id"], fourth["id"])  # no ref: no deduplication

    def race(self, n, **kwargs):
        """*n* concurrent create_job calls; returns their results (or JobLimit)."""
        barrier, results = threading.Barrier(n), []

        def submit():
            barrier.wait()
            try:
                results.append(self.store.create_job("ancilla", kwargs.get("ref", ""), "local", "yalt/lab", "x",
                                                     max_open=kwargs.get("max_open")))
            except JobLimit as exc:
                results.append(exc)
        workers = [threading.Thread(target=submit) for _ in range(n)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        return results

    def test_store_dedupes_a_racing_duplicate(self):
        results = self.race(8, ref="r")
        self.assertEqual(sorted(created for _, created in results), [False] * 7 + [True])
        self.assertEqual(len({tid for tid, _ in results}), 1)

    def test_the_open_job_cap_holds_under_concurrent_submissions(self):
        results = self.race(8, max_open=3)
        made = [r for r in results if not isinstance(r, JobLimit)]
        self.assertEqual(len(made), 3)
        self.assertTrue(all(r.limit == 3 and r.open_jobs == 3 for r in results if isinstance(r, JobLimit)))

    def test_a_client_past_max_open_jobs_gets_429(self):
        self.cfg = Config(self.cfg.contacts, (), "x:y", 2,
                          api_clients=(client(max_open_jobs=2), client("other", OTHER_TOKEN)))
        self.app.cfg = self.cfg
        self.store.create_direct("local", "yalt/lab", "the owner's own")  # not a client job: not counted
        _, first, _ = self.submit(client_ref="a")
        _, second, _ = self.submit(client_ref="b")
        self.wake.clear()
        status, body, headers = self.submit(client_ref="c")
        self.assertEqual(status, 429)
        self.assertIn("max_open_jobs 2", body["error"])
        self.assertEqual(headers["Retry-After"], "60")
        self.assertFalse(self.wake.is_set())
        self.assertIsNone(self.store.job_for("ancilla", "c"))
        status, again, _ = self.submit(client_ref="a")  # a resend is not a new job
        self.assertEqual((status, again["id"]), (200, first["id"]))
        status, _, _ = self.submit(token=OTHER_TOKEN)  # caps are per client
        self.assertEqual(status, 201)
        for done in ("merged", "stalled", "failed"):
            with self.subTest(done=done):
                self.store.set_state(first["id"], done)
                status, third, _ = self.submit()
                self.assertEqual(status, 201)
                self.store.set_state(third["id"], "merged")
        self.store.set_state(first["id"], "queued", "follow-up requested")  # a follow-up reopens it
        self.assertEqual(self.submit()[0], 429)

    def team_settings(self):
        """Team jobs read the default team and its agents from fleet settings."""
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)

    def submit_team(self, token=TOKEN, **body):
        body = {"kind": "team", "instruction": "add co-op", "repos": ["yalt/lab", "yalt/kit"], **body}
        return self.call("POST", "/api/v1/jobs", body, token=token)

    def test_a_client_submits_a_team_job(self):
        self.team_settings()
        status, job, _ = self.submit_team(client_ref="t-1", callback_url="https://ancilla.lan/hook")
        self.assertEqual(status, 201)
        self.assertTrue(self.wake.is_set())
        row = self.store.thread(job["id"])
        self.assertEqual((row["kind"], row["repo"], row["api_client"], row["client_ref"], row["callback_url"]),
                         ("team", "yalt/lab", "ancilla", "t-1", "https://ancilla.lan/hook"))
        self.assertEqual((job["repos"], job["team"]), (["yalt/lab", "yalt/kit"], SAMPLE["team"]))
        self.assertEqual((job["state"], job["done"]), ("queued", False))
        self.assertEqual(job["url"], f"http://devhost:8800/?pane=team&thread={job['id']}")
        self.assertEqual(self.call("GET", f"/api/v1/jobs/{job['id']}")[:2], (200, job))
        self.assertEqual(self.submit_team(client_ref="t-1")[:2], (200, job))  # a resend is not a new job
        status, _, _ = self.call("POST", f"/api/v1/jobs/{job['id']}/messages", {"text": "also docs"})
        self.assertEqual(status, 202)
        self.engine.post_message.assert_called_once_with(job["id"], "also docs")
        self.assertEqual(self.call("GET", f"/api/v1/jobs/{job['id']}", token=OTHER_TOKEN)[0], 404)
        self.assertNotIn("repos", self.submit()[1])  # a direct job's body is unchanged

    def test_team_job_view_lists_piece_branches_and_pull_requests(self):
        self.team_settings()
        _, job, _ = self.submit_team()
        tid = job["id"]
        self.store.add_pieces(tid, [{"id": "p1", "repo": "yalt/lab", "title": "API", "description": "",
                                    "acceptance": "", "builder": "local", "depends_on": []},
                                   {"id": "p2", "repo": "yalt/kit", "title": "Docs", "description": "",
                                    "acceptance": "", "builder": "local", "depends_on": []}])
        self.store.update_piece(tid, "p1", state="awaiting-ci", branch="team/p1",
                                pr_url="https://repo.example/yalt/lab/pulls/4")
        expected = [{"name": "p1", "branch": "team/p1", "pr_url": "https://repo.example/yalt/lab/pulls/4",
                     "state": "awaiting-ci"},
                    {"name": "p2", "branch": None, "pr_url": None, "state": "pending"}]
        status, rest, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((status, rest["branches"]), (200, expected))
        _, second, _ = self.submit_team(instruction="another")
        self.submit()  # a direct job reads no pieces
        # A list reads every team job's pieces in one query, not one per row.
        with patch.object(self.store, "pieces", side_effect=AssertionError("per-row pieces query")), \
                patch.object(self.store, "pieces_of", wraps=self.store.pieces_of) as batched:
            status, body, _ = self.call("GET", "/api/v1/jobs")
        self.assertEqual(status, 200)
        batched.assert_called_once()
        self.assertEqual(sorted(batched.call_args.args[0]), sorted([tid, second["id"]]))
        self.assertEqual({j["id"]: j.get("branches") for j in body["jobs"] if "repos" in j},
                         {tid: expected, second["id"]: []})

    def test_a_racing_team_resend_returns_the_existing_job(self):
        first, created = self.store.create_team_job("yalt/lab", "x", SAMPLE["team"], ["yalt/lab"],
                                                    api_client="ancilla", client_ref="t-race")
        again, created_again = self.store.create_team_job("yalt/lab", "y", SAMPLE["team"], ["yalt/lab"],
                                                          api_client="ancilla", client_ref="t-race")
        self.assertEqual((created, again, created_again), (True, first, False))
        self.team_settings()
        self.wake.clear()
        # The resend slips past the early job_for check, as the second of two racing requests can.
        with patch.object(self.store, "job_for", return_value=None):
            status, job, _ = self.submit_team(client_ref="t-race")
        self.assertEqual((status, job["id"]), (200, first))
        self.assertFalse(self.wake.is_set())

    def test_an_empty_team_is_refused_not_replaced_by_the_default(self):
        self.team_settings()
        for chosen in ({}, []):
            with self.subTest(team=chosen):
                status, got, _ = self.submit_team(team=chosen)
                self.assertEqual((status, got.get("field")), (400, "team"))
        self.assertEqual(self.store.team_threads(), [])
        status, job, _ = self.submit_team(team=None)
        self.assertEqual((status, job["team"]), (201, SAMPLE["team"]))

    def test_client_can_stop_only_its_own_team_job(self):
        self.team_settings()
        _, job, _ = self.submit_team(epic_mode=True, team=SAMPLE["team"], standing_team_id="docs")
        self.assertEqual(self.call("POST", f"/api/v1/jobs/{job['id']}/stop", {}, token=OTHER_TOKEN)[0], 404)
        self.engine.stop.side_effect = lambda tid: self.store.set_state(tid, "stopped", "Stopped by owner")
        status, stopped, _ = self.call("POST", f"/api/v1/jobs/{job['id']}/stop", {})
        self.assertEqual((status, stopped["state"], stopped["done"]), (200, "stopped", True))
        self.engine.stop.assert_called_once_with(job["id"])

    def test_standing_team_names_do_not_cross_owner_or_client_boundaries(self):
        self.team_settings()
        owner = self.store.create_team("yalt/lab", "private plan", SAMPLE["team"], ["yalt/lab"],
                                       standing_team_id="main")
        self.store.set_state(owner, "merged", "")
        self.store.record_team_outcome(owner, "private owner summary")
        local = {"lead": "local", "builders": ["local"], "piece_reviewer": "local",
                 "final_reviewer": "local", "max_parallel": 1}
        status, other, _ = self.submit_team(token=OTHER_TOKEN, team=local, standing_team_id="main")
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(self.store.thread(other["id"])["context_json"]), [])
        self.assertEqual(json.loads(self.store.standing_teams()[0]["team_json"]), SAMPLE["team"])
        # This client has no "main" of its own: neither the owner's nor the other client's is used,
        # and an unknown name is refused rather than run with the default team.
        status, refused, _ = self.submit_team(standing_team_id="main")
        self.assertEqual((status, refused.get("field")), (400, "standing_team_id"))
        status, first, _ = self.submit_team(team=SAMPLE["team"], standing_team_id="main")
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(self.store.thread(first["id"])["context_json"]), [])
        status, again, _ = self.submit_team(standing_team_id="main")  # now saved: its roster is reused
        self.assertEqual((status, again["team"]), (201, SAMPLE["team"]))
        self.assertEqual(len(self.store.standing_teams("ancilla")), 1)
        self.assertEqual(len(self.store.standing_teams("other")), 1)

    def test_a_team_job_is_checked_and_scoped(self):
        self.team_settings()
        cases = [({"repos": ["elsewhere/x"]}, "repos"), ({"repos": []}, "repos"), ({"instruction": ""}, "instruction"),
                 ({"team": dict(SAMPLE["team"], lead="ghost")}, "team.lead")]
        for body, field in cases:
            with self.subTest(field=field, body=body):
                status, got, _ = self.submit_team(**body)
                self.assertEqual((status, got.get("field")), (400, field))
        self.assertNotIn("elsewhere/x", self.writable)  # the client's scope is checked before Gitea
        status, _, _ = self.submit_team(client_ref=7)
        self.assertEqual(status, 400)
        self.assertEqual(self.store.team_threads(), [])

    def test_a_team_job_uses_only_the_clients_agents(self):
        self.team_settings()
        local = {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local",
                 "max_parallel": 1}
        cases = [(dict(local, lead="frontier"), "team.lead"), (dict(local, builders=["local", "codex"]), "team.builders"),
                 (dict(local, piece_reviewer="claude"), "team.piece_reviewer"),
                 (dict(local, final_reviewer="frontier"), "team.final_reviewer"),
                 (None, "team.lead")]  # the default team's lead is frontier
        for chosen, field in cases:
            with self.subTest(field=field, team=chosen):
                status, got, _ = self.submit_team(token=OTHER_TOKEN, team=chosen)
                self.assertEqual((status, got.get("field")), (400, field))
        self.assertEqual(self.store.team_threads(), [])
        status, job, _ = self.submit_team(token=OTHER_TOKEN, team=local)
        self.assertEqual((status, job["team"]), (201, local))

    def test_a_team_job_waiting_on_its_owner_is_done_for_now(self):
        self.team_settings()
        _, job, _ = self.submit_team()
        self.store.set_state(job["id"], "needs-you", "the lead is archived")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{job['id']}")
        self.assertEqual((got["done"], got["outcome"]), (True, "needs-you"))

    def test_team_jobs_count_against_max_open_jobs(self):
        self.team_settings()
        self.cfg = Config(self.cfg.contacts, (), "x:y", 2,
                          api_clients=(client(max_open_jobs=2, contacts=("local", "frontier")),
                                       client("other", OTHER_TOKEN)))
        self.app.cfg = self.cfg
        _, first, _ = self.submit_team(client_ref="a")
        self.assertEqual(self.submit(client_ref="b")[0], 201)
        self.wake.clear()
        for submit in (self.submit_team, self.submit):
            status, body, headers = submit(client_ref="c")
            self.assertEqual(status, 429)
            self.assertIn("max_open_jobs 2", body["error"])
            self.assertEqual(headers["Retry-After"], "60")
        self.assertFalse(self.wake.is_set())
        self.store.set_state(first["id"], "needs-you", "waiting")
        self.assertEqual(self.submit_team(client_ref="c")[0], 201)

    def test_scopes_are_enforced_before_the_gitea_write_check(self):
        cases = [({"contact": "codex"}, 404), ({"contact": "claude", "repo": "elsewhere/x"}, 403),
                 ({"repo": None, "new_repo": True}, 403), ({"contact": "frontier"}, 403)]
        for body, code in cases:
            with self.subTest(body=body):
                status, _, _ = self.submit(**body)
                self.assertEqual(status, code)
        self.assertEqual(self.writable, [])
        status, _, _ = self.submit(token=OTHER_TOKEN, contact="claude")
        self.assertEqual(status, 404)  # "other" is scoped to local only

    def test_new_repo_needs_the_scope_and_excludes_repo(self):
        status, job, _ = self.call("POST", "/api/v1/jobs", {"contact": "local", "new_repo": True,
                                                            "instruction": "make a calculator"}, token=OTHER_TOKEN)
        self.assertEqual(status, 201)
        self.assertEqual((job["repo"], job["repo_url"]), (None, None))
        for body in ({"contact": "local", "instruction": "x"},
                     {"contact": "local", "repo": "", "instruction": "x"},
                     {"contact": "local", "repo": "yalt/a", "new_repo": True, "instruction": "x"},
                     {"contact": "local", "new_repo": "yes", "instruction": "x"}):
            with self.subTest(body=body):
                status, _, _ = self.call("POST", "/api/v1/jobs", body, token=OTHER_TOKEN)
                self.assertEqual(status, 400)

    def test_validation_matches_the_owner_form(self):
        self.app.can_write = lambda repo: False
        status, body, _ = self.submit()
        self.assertEqual(status, 403)
        self.assertIn("cannot write", body["error"])
        self.app.can_write = lambda repo: True
        for body in ({"instruction": ""}, {"instruction": "x" * 8001}, {"instruction": 5},
                     {"repo": "not a repo"}, {"contact": 3}, {"client_ref": 7}, {"client_ref": "x" * 201},
                     {"client_ref": "line\nbreak"}, {"callback_url": "ftp://ancilla.lan/"},
                     {"callback_url": "https://evil.lan/hook"}, {"callback_url": ["x"]}):
            with self.subTest(body=body):
                status, _, _ = self.submit(**body)
                self.assertEqual(status, 400)
        for raw in (b"[1]", b"not json"):
            status, _, _ = self.call("POST", "/api/v1/jobs", raw)
            self.assertEqual(status, 400)
        self.assertEqual(self.store.open_direct(), [])

    def test_a_client_reads_only_its_own_jobs(self):
        _, job, _ = self.submit()
        status, got, _ = self.call("GET", f"/api/v1/jobs/{job['id']}")
        self.assertEqual((status, got), (200, job))
        status, _, _ = self.call("GET", f"/api/v1/jobs/{job['id']}", token=OTHER_TOKEN)
        self.assertEqual(status, 404)
        owner = self.store.create_direct("local", "yalt/lab", "by hand")
        status, _, _ = self.call("GET", f"/api/v1/jobs/{owner}")
        self.assertEqual(status, 404)
        status, _, _ = self.call("GET", "/api/v1/jobs/d-missing")
        self.assertEqual(status, 404)
        status, _, _ = self.call("DELETE", f"/api/v1/jobs/{job['id']}")
        self.assertEqual(status, 404)

    def test_a_client_steers_only_its_own_jobs(self):
        _, job, _ = self.submit()
        self.wake.clear()
        status, body, _ = self.call("POST", f"/api/v1/jobs/{job['id']}/messages", {"text": "also update the docs"})
        self.assertEqual((status, body), (202, {"ok": True, "result": "delivered"}))
        self.engine.post_message.assert_called_once_with(job["id"], "also update the docs")
        self.assertTrue(self.wake.is_set())
        self.engine.post_message.side_effect = ValueError("message must be 1-8000 characters")
        status, _, _ = self.call("POST", f"/api/v1/jobs/{job['id']}/messages", {"text": ""})
        self.assertEqual(status, 400)
        self.engine.post_message.reset_mock(side_effect=True)
        owner = self.store.create_direct("local", "yalt/lab", "by hand")
        for token, target in ((OTHER_TOKEN, job["id"]), (TOKEN, owner), (TOKEN, "d-missing"), (None, job["id"])):
            with self.subTest(target=target, token=token):
                status, _, _ = self.call("POST", f"/api/v1/jobs/{target}/messages", {"text": "hi"}, token=token)
                self.assertEqual(status, 401 if token is None else 404)
        self.engine.post_message.assert_not_called()

    def test_states_held_done_and_outcome(self):
        _, job, _ = self.submit(contact="claude")
        tid = job["id"]
        self.store.set_state(tid, "queued", "claude at 5h 95% / 7d 40% (gate 90%)", held=True)
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["state"], got["held"], got["done"]), ("queued", True, False))
        self.assertIn("gate", got["reason"])
        self.store.set_state(tid, "running")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["held"], got["done"], got["outcome"]), (False, False, None))
        for state in ("merged", "failed", "stalled"):
            self.store.set_state(tid, state, pr_number=4, pr_url="https://repo.example/yalt/lab/pulls/4")
            _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
            self.assertEqual((got["done"], got["outcome"], got["pr_number"]), (True, state, 4))

    def test_a_follow_up_keeps_the_earlier_prs(self):
        """The live case: series 0 merged PR #51, the follow-up stalled without one."""
        _, job, _ = self.submit(callback_url="https://ancilla.lan/hook")
        tid = job["id"]
        url = "https://repo.example/yalt/lab/pulls/"
        self.store.set_state(tid, "awaiting-ci", pr_number=51, pr_url=url + "51")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual(got["prs"], [{"series": 0, "pr_number": 51, "pr_url": url + "51", "state": "open"}])
        self.store.set_state(tid, "merged")
        # Engine._start_follow_ups: a message on a merged job starts series 1.
        self.store.set_state(tid, "queued", "follow-up requested", followups=1, pr_number=None, pr_url=None)
        self.store.set_state(tid, "stalled", "the agent made no changes")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["pr_number"], got["pr_url"]), (None, None))  # the current series has none
        self.assertEqual(got["prs"], [{"series": 0, "pr_number": 51, "pr_url": url + "51", "state": "merged"}])
        stalled = json.loads(self.store.callbacks(tid)[-1]["snapshot"])
        self.assertEqual(jobs.view(stalled)["prs"], got["prs"])  # the callback carries the history too
        # A retry opens PR #52, which is closed unmerged; the next retry supersedes nothing more.
        self.store.set_state(tid, "queued", "retry", followups=2)
        self.store.set_state(tid, "awaiting-ci", pr_number=52, pr_url=url + "52")
        self.store.set_state(tid, "stalled", "pull request #52 was closed unmerged", pr_closed=True)
        self.store.set_state(tid, "queued", "retry", followups=3, pr_number=None, pr_url=None)
        self.store.set_state(tid, "awaiting-ci", pr_number=53, pr_url="")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual(got["pr_number"], 53)
        self.assertEqual([(p["series"], p["pr_number"], p["pr_url"], p["state"]) for p in got["prs"]],
                         [(0, 51, url + "51", "merged"), (2, 52, url + "52", "closed"), (3, 53, None, "open")])

    def test_the_job_says_which_branch_and_pr_state_its_code_is_in(self):
        _, job, _ = self.submit(callback_url="https://ancilla.lan/hook")
        tid = job["id"]
        self.store.new_attempt(tid, f"direct/{tid}", "/w", "local")
        self.store.set_state(tid, "awaiting-ci", pr_number=5, pr_url="https://repo.example/yalt/lab/pulls/5")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["branch"], got["pr_state"]), (f"direct/{tid}", "open"))
        self.store.set_state(tid, "merged")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["branch"], got["pr_state"], got["outcome"]), (f"direct/{tid}", "merged", "merged"))
        snapshot = jobs.view(json.loads(self.store.callbacks(tid)[-1]["snapshot"]))
        self.assertEqual((snapshot["branch"], snapshot["pr_state"]), (f"direct/{tid}", "merged"))
        # A follow-up is a new series: no branch until its own attempt launches.
        self.store.set_state(tid, "queued", "follow-up requested", followups=1, pr_number=None, pr_url=None)
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["branch"], got["pr_state"]), (None, None))

    def test_a_released_job_names_its_released_branch(self):
        _, job, _ = self.submit()
        tid = job["id"]
        self.store.set_state(tid, "stopped", "Released to branch vapula/released/x",
                             released_branch="vapula/released/x")
        _, got, _ = self.call("GET", f"/api/v1/jobs/{tid}")
        self.assertEqual((got["state"], got["released_branch"]), ("stopped", "vapula/released/x"))

    def test_list_shows_only_the_clients_own_jobs(self):
        _, first, _ = self.submit()
        _, second, _ = self.submit()
        self.submit(token=OTHER_TOKEN)
        self.store.create_direct("local", "yalt/lab", "the owner's own")
        self.store.set_state(first["id"], "merged")
        status, body, _ = self.call("GET", "/api/v1/jobs")
        self.assertEqual((status, [j["id"] for j in body["jobs"]]), (200, [second["id"], first["id"]]))
        _, body, _ = self.call("GET", "/api/v1/jobs?done=true")
        self.assertEqual([j["id"] for j in body["jobs"]], [first["id"]])
        _, body, _ = self.call("GET", "/api/v1/jobs?done=false&limit=1")
        self.assertEqual([j["id"] for j in body["jobs"]], [second["id"]])
        for bad in ("?done=yes", "?limit=0", "?limit=101", "?limit=x"):
            self.assertEqual(self.call("GET", f"/api/v1/jobs{bad}")[0], 400, bad)

    def test_superseding_a_stalled_pr_marks_it_closed(self):
        tid, _ = self.store.create_job("ancilla", "", "local", "yalt/lab", "x")
        self.store.set_state(tid, "awaiting-ci", pr_number=7, pr_url="u7")
        self.store.set_state(tid, "stalled", "CI failed on pull request #7")
        self.store.set_state(tid, "queued", "retry", followups=1, pr_number=None, pr_url=None)
        self.assertEqual(self.store.pulls(tid), [{"series": 0, "pr_number": 7, "pr_url": "u7", "state": "closed"}])

    def test_an_old_callback_snapshot_shows_its_own_pr(self):
        row = {"id": "d-1", "contact": "local", "state": "merged", "followups": 1, "pr_number": 9, "pr_url": "u"}
        self.assertEqual(jobs.view(row)["prs"], [{"series": 1, "pr_number": 9, "pr_url": "u", "state": "merged"}])
        self.assertEqual(jobs.view({"id": "d-1", "state": "queued"})["prs"], [])

    def test_usage_wait_job_is_not_done_and_shows_its_reset_time(self):
        _, job, _ = self.submit()
        self.store.set_state(job["id"], "usage-wait", "usage limit", resume_at="2026-11-02T20:00:00+00:00")
        row = self.store.thread(job["id"])
        body = jobs.view(row)
        self.assertEqual((body["state"], body["done"], body["outcome"]), ("usage-wait", False, None))
        self.assertEqual(body["resume_at"], "2026-11-02T20:00:00+00:00")
        self.assertEqual(server.public_thread(row)["resume_at"], "2026-11-02T20:00:00+00:00")

    def test_leaving_usage_wait_drops_the_reset_time(self):
        _, job, _ = self.submit()
        self.store.set_state(job["id"], "usage-wait", "usage limit", resume_at="2026-11-02T20:00:00+00:00")
        self.store.set_state(job["id"], "stopped", "Stopped by owner")
        row = self.store.thread(job["id"])
        self.assertEqual(row["resume_at"], "")
        self.assertIsNone(jobs.view(row)["resume_at"])
        self.assertIsNone(jobs.view({"id": "d-1", "state": "stopped", "resume_at": "stale"})["resume_at"])

    def test_usage_wait_with_unknown_reset_reports_null(self):
        _, job, _ = self.submit()
        self.store.set_state(job["id"], "usage-wait", "usage limit", resume_at="")
        self.assertIsNone(jobs.view(self.store.thread(job["id"]))["resume_at"])

    def test_link_is_relative_without_public_url(self):
        row = {"id": "d-1", "contact": "local", "state": "queued"}
        self.assertEqual(jobs.view(row)["url"], "/?contact=local&thread=d-1")
        team = {"id": "t-1", "kind": "team", "state": "queued"}
        self.assertEqual(jobs.view(team)["url"], "/?pane=team&thread=t-1")


class TrackRecordApiTests(unittest.TestCase):
    """vap-ec0r.6: the scanner reports closed pull requests; any client reads the summary."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),), (),
                          config.hash_password("pw"), 2,
                          api_clients=(client("scanner", TOKEN, may_report_outcomes=True),
                                       client("other", OTHER_TOKEN)))
        self.app = server.App(self.cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None,
                              can_write=lambda repo: True, gitea_url="https://repo.example/")

    def call(self, method, path, body=None, token=TOKEN):
        h = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        status, _, payload = self.app.handle(method, path, h, json.dumps(body).encode() if body is not None else b"")
        return status, json.loads(payload or b"null")

    def report(self, number, **fields):
        return {"repo": "yalt/lab", "number": number, "merged": True, "opened_at": "2026-10-01T10:00:00Z",
                "closed_at": "2026-10-01T10:30:00Z", "risk": "low", **fields}

    def test_the_scanner_learns_what_to_report_and_reports_it(self):
        self.store.note_fleet_pull("yalt/lab", 3, source="vapula-direct", fleet_sha="abc")
        status, body = self.call("GET", "/api/v1/track-record/pulls?repo=yalt/lab")
        self.assertEqual((status, body), (200, {"settled": [], "open": {"3": {"fleet_sha": "abc",
                                                                            "fleet_shas": ["abc"], "source": "vapula-direct"}}}))
        self.assertEqual(self.call("GET", "/api/v1/track-record/pulls"), (200, {"repos": ["yalt/lab"]}))
        status, body = self.call("POST", "/api/v1/track-record/pulls", {"reports": [
            self.report(3), self.report(4), self.report(5, source="fleet-bead", fleet_sha="c5")]})
        self.assertEqual((status, body), (200, {"results": ["recorded", "unknown", "recorded"]}))
        status, body = self.call("GET", "/api/v1/track-record/pulls?repo=yalt/lab")
        self.assertEqual(body["settled"], [3, 5])
        self.assertEqual(self.call("GET", "/api/v1/track-record/pulls"), (200, {"repos": []}))

    def test_only_a_client_allowed_to_report_may_read_or_write_reports(self):
        for method, path, body in (("GET", "/api/v1/track-record/pulls?repo=yalt/lab", None),
                                   ("POST", "/api/v1/track-record/pulls", {"reports": [self.report(3)]})):
            status, answer = self.call(method, path, body, token=OTHER_TOKEN)
            self.assertEqual(status, 403, path)
        self.assertEqual(self.store.track_record()["settled"], 0)

    def test_a_bad_report_is_rejected_alone(self):
        # vap-ec0r.6 review: one bad report must not hold back the others, scan after scan.
        for body in ({"reports": "x"},
                     {"reports": [self.report(n, source="fleet-bead", fleet_sha="s") for n in range(1, 102)]}):
            status, _ = self.call("POST", "/api/v1/track-record/pulls", body)
            self.assertEqual(status, 400)
        status, body = self.call("POST", "/api/v1/track-record/pulls", {"reports": [
            self.report(1, source="fleet-bead", fleet_sha="s"), self.report(2, merged=1), "x",
            self.report(3, risk="huge", source="fleet-bead", fleet_sha="s")]})
        self.assertEqual(status, 200)
        self.assertEqual(body["results"][0], "recorded")
        self.assertTrue(all(result.startswith("rejected: ") for result in body["results"][1:]), body)
        self.assertIn("merged", body["results"][1])
        self.assertEqual(self.store.track_record()["settled"], 1)
        self.assertEqual(self.call("GET", "/api/v1/track-record/pulls?repo=bad")[0], 400)

    def test_any_client_reads_the_summary(self):
        self.store.note_fleet_pull("yalt/lab", 3, source="vapula-direct", risk="low", tier="local",
                                   model="qwen", fleet_sha="abc")
        self.store.settle_fleet_pull(self.report(3))
        status, body = self.call("GET", "/api/v1/track-record", token=OTHER_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual((body["settled"], body["by_risk"][0]["key"], body["by_risk"][0]["merged_unchanged"],
                          body["by_tier"][0]["key"], body["by_model"][0]["median_merge_seconds"]),
                         (1, "low", 1, "local", 1800))


class StoreMigrationTests(unittest.TestCase):
    def test_an_old_database_gains_the_job_columns(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "m.db"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, tier TEXT,"
                       " repo TEXT NOT NULL, instruction TEXT, title TEXT, issue INTEGER, container TEXT,"
                       " state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', retries_used INTEGER NOT NULL"
                       " DEFAULT 0, followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,"
                       " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL)")
            db.execute("INSERT INTO threads (id, kind, contact, repo, state, created_at, updated_at, version)"
                       " VALUES ('d-old', 'direct', 'local', 'o/r', 'merged', 't', 't', 1)")
            db.execute("INSERT INTO threads (id, kind, contact, repo, state, followups, pr_number, pr_url,"
                       " created_at, updated_at, version)"
                       " VALUES ('d-pr', 'direct', 'local', 'o/r', 'awaiting-ci', 2, 5, 'u5', 't', 't', 2)")
            db.commit()
            db.close()
            store = Store(path)
            row = store.thread("d-old")
            self.assertEqual((row["api_client"], row["client_ref"], row["callback_url"], row["held"]), ("", "", "", 0))
            self.assertEqual(row["base_branch"], "")
            tid, _ = store.create_job("ancilla", "r", "local", "o/r", "x")
            with self.assertRaises(sqlite3.IntegrityError):
                store.create_direct("local", "o/r", "y", api_client="ancilla", client_ref="r")
            self.assertEqual(store.pulls("d-pr"), [{"series": 2, "pr_number": 5, "pr_url": "u5", "state": "open"}])
            self.assertEqual(store.pulls("d-old"), [])
            store.set_state("d-pr", "merged")
            Store(path)  # reopening is a no-op
            self.assertEqual(store.pulls("d-pr")[0]["state"], "merged")


class EngineHeldTests(unittest.TestCase):
    def test_wait_marks_the_thread_held_once(self):
        from vapula import engine
        eng = engine.Engine.__new__(engine.Engine)
        eng.store = MagicMock()
        eng._wait({"id": "d-1", "state": "queued", "reason": "", "held": 0}, "no frontier provider under the usage gate")
        eng.store.set_state.assert_called_once_with("d-1", "queued", "no frontier provider under the usage gate",
                                                    held=True)
        eng.store.reset_mock()
        eng._wait({"id": "d-1", "state": "queued", "reason": "same", "held": 1}, "same")
        eng.store.set_state.assert_not_called()
        eng._wait({"id": "d-1", "state": "queued", "reason": "same", "held": 0}, "same")
        eng.store.set_state.assert_called_once()


if __name__ == "__main__":
    unittest.main()
