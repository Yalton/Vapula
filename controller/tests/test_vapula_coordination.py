"""Coordination presence through the real HTTP listener and SQLite store."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from io import StringIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from vapula import config, coordtoken, gitea, server
from vapula.config import Config, CoordinationConfig, CoordinationPrincipal
from vapula.store import Store


PRINCIPAL_TOKEN = "principal-credential-for-test"
OTHER_TOKEN = "another-principal-credential"
JOB_TOKEN = "old-job-client-token"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "vapula.db")
        self.addCleanup(self.store.close)
        self.now = [1000.0]
        self.cfg = Config((), (), "x:y", 2, api_clients=(
            config.ApiClient("job", digest(JOB_TOKEN), (), ("yalt/*",)),),
            coordination=CoordinationConfig(True, 10, 30, (
                CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",), ("register", "discover")),
                CoordinationPrincipal("other", digest(OTHER_TOKEN), ("other/*",), ("register", "discover")),
            )))
        self.app = server.App(self.cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None,
                              resolve_coord_repo=lambda repo: repo, coord_clock=lambda: self.now[0])
        self.app.sessions.add("owner-test")

    def call(self, method, path, token=None, body=None, cookie=False):
        headers = {"Content-Type": "application/json", "Host": "127.0.0.1"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if cookie:
            headers["Cookie"] = "fm_session=owner-test"
        raw = json.dumps(body).encode() if body is not None else b""
        status, _, result = self.app.handle(method, path, headers, raw)
        return status, json.loads(result)

    def register(self, instance, token=PRINCIPAL_TOKEN, repo="yalt/watchtower"):
        return self.call("POST", "/api/v1/coordination/sessions", token, {
            "schemaVersion": 1, "instanceId": instance, "runtime": "opencode",
            "model": {"provider": "gemini", "id": "example-model"}, "repository": repo,
            "capabilities": {"supportsSafePause": False}})

    def test_two_instances_reconnect_disconnection_and_expiry(self):
        status, a = self.register("runtime-a")
        self.assertEqual(status, 201)
        status, b = self.register("runtime-b")
        self.assertEqual(status, 201)
        self.assertNotEqual(a["sessionId"], b["sessionId"])
        self.assertEqual(len(self.call("GET", "/api/v1/coordination/agents", a["sessionToken"])[1]), 2)
        status, reconnect = self.register("runtime-a")
        self.assertEqual((status, reconnect["generation"]), (201, 2))
        self.assertNotEqual(a["sessionId"], reconnect["sessionId"])
        self.assertEqual(self.call("POST", f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat',
                                   a["sessionToken"], {"status": "working"})[0], 401)
        self.assertEqual(len(self.call("GET", "/api/v1/coordination/agents", reconnect["sessionToken"])[1]), 2)
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{b["sessionId"]}',
                                   b["sessionToken"])[0], 200)
        self.assertEqual(len(self.call("GET", "/api/v1/coordination/agents", reconnect["sessionToken"])[1]), 1)
        self.now[0] += 31
        self.assertEqual(self.call("GET", "/api/v1/coordination/agents", reconnect["sessionToken"])[0], 401)
        self.assertEqual(self.call("GET", "/api/coordination/agents", cookie=True), (200, []))

    def test_heartbeat_status_and_wrong_session_token(self):
        _, a = self.register("a")
        _, b = self.register("b")
        path = f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat'
        self.assertEqual(self.call("POST", path, b["sessionToken"], {"status": "working"})[0], 404)
        self.now[0] += 9
        self.assertEqual(self.call("POST", path, a["sessionToken"],
                                   {"status": "working", "beadId": "vap-123"})[0], 200)
        self.now[0] += 25
        rows = self.call("GET", "/api/coordination/agents", cookie=True)[1]
        self.assertEqual([(r["status"], r["beadId"], r["currentWorkVerified"]) for r in rows],
                         [("working", "vap-123", False)])
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"status": []})[0], 400)

    def test_old_tokens_revocation_and_repo_scope(self):
        for token in (None, JOB_TOKEN):
            self.assertEqual(self.register("x", token=token)[0], 401)
        self.assertEqual(self.register("x", repo="private/project")[0], 403)
        _, first = self.register("x")
        _, second = self.register("z", token=OTHER_TOKEN, repo="other/project")
        self.assertEqual(len(self.call("GET", "/api/v1/coordination/agents", first["sessionToken"])[1]), 1)
        self.assertEqual(len(self.call("GET", "/api/v1/coordination/agents", second["sessionToken"])[1]), 1)
        self.assertEqual(self.call("GET", "/api/v1/jobs", first["sessionToken"])[0], 401)
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest("rotated"), ("yalt/*",), ("register", "discover")),)))
        self.app.cfg = self.cfg
        self.assertEqual(self.call("GET", "/api/v1/coordination/agents", first["sessionToken"])[0], 401)
        self.assertEqual(self.call("GET", "/api/coordination/agents", cookie=True), (200, []))

    def test_disabled_by_default(self):
        self.app.cfg = Config((), (), "x:y", 2)
        self.assertEqual(self.register("x")[0], 404)
        self.assertEqual(self.call("GET", "/api/coordination/agents", cookie=True)[0], 404)

    def test_heartbeat_cannot_revive_a_lease_expired_while_waiting_for_write_lock(self):
        _, issued = self.register("contended")
        path = f'/api/v1/coordination/sessions/{issued["sessionId"]}/heartbeat'
        blocker = sqlite3.connect(self.store.path)
        blocker.execute("BEGIN IMMEDIATE")
        started, result = threading.Event(), []

        def heartbeat():
            started.set()
            result.append(self.call("POST", path, issued["sessionToken"], {"status": "working"})[0])

        worker = threading.Thread(target=heartbeat)
        worker.start()
        self.assertTrue(started.wait(2))
        time.sleep(.05)
        self.now[0] = 1031
        blocker.rollback()
        blocker.close()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [409])
        self.assertEqual(self.call("GET", "/api/coordination/agents", cookie=True)[1], [])

    def test_disjoint_concurrent_heartbeats_keep_both_updates(self):
        _, issued = self.register("parallel")
        path = f'/api/v1/coordination/sessions/{issued["sessionId"]}/heartbeat'
        blocker = sqlite3.connect(self.store.path)
        blocker.execute("BEGIN IMMEDIATE")
        results = []
        threads = [threading.Thread(target=lambda body=body: results.append(
            self.call("POST", path, issued["sessionToken"], body)[0]))
            for body in ({"status": "working"}, {"beadId": "vap-123"})]
        for thread in threads:
            thread.start()
        time.sleep(.05)
        blocker.rollback()
        blocker.close()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(results), [200, 200])
        row = self.call("GET", "/api/coordination/agents", cookie=True)[1][0]
        self.assertEqual((row["status"], row["beadId"]), ("working", "vap-123"))

    def test_registration_resolves_real_gitea_lookup_and_rejects_bad_identity(self):
        class GiteaFixture(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v1/repos/yalt/watchtower":
                    status, body = 200, {"full_name": "yalt/WatchTower"}
                elif self.path == "/api/v1/repos/yalt/wrong":
                    status, body = 200, {"full_name": "other/private"}
                else:
                    status, body = 404, {"message": "not found"}
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_):
                pass

        fixture = ThreadingHTTPServer(("127.0.0.1", 0), GiteaFixture)
        thread = threading.Thread(target=fixture.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(fixture.server_close)
        self.addCleanup(fixture.shutdown)
        self.app.resolve_coord_repo = gitea.Client(f"http://127.0.0.1:{fixture.server_port}", "fixture").canonical_repo
        status, issued = self.register("canonical")
        self.assertEqual(status, 201)
        self.assertEqual(issued["repository"], "yalt/WatchTower")
        self.assertEqual(self.call("GET", "/api/coordination/agents", cookie=True)[1][0]["repository"],
                         "yalt/WatchTower")
        self.assertEqual(self.register("wrong", repo="yalt/wrong")[0], 503)
        self.assertEqual(self.register("missing", repo="yalt/missing")[0], 404)

    def test_real_http_route_and_restart(self):
        ready = []
        thread = threading.Thread(target=server.serve,
                                  args=(self.app, "127.0.0.1", 0),
                                  kwargs={"on_ready": ready.append}, daemon=True)
        thread.start()
        self.addCleanup(lambda: ready[0].server_close())
        self.addCleanup(lambda: ready[0].shutdown())
        for _ in range(1000):
            if ready:
                break
            threading.Event().wait(.001)
        self.assertTrue(ready)
        base = f"http://127.0.0.1:{ready[0].server_port}"
        payload = json.dumps({"schemaVersion": 1, "instanceId": "actual-http", "runtime": "opencode",
                              "repository": "yalt/watchtower"}).encode()
        request = urllib.request.Request(base + "/api/v1/coordination/sessions", data=payload,
                                         headers={"Authorization": f"Bearer {PRINCIPAL_TOKEN}",
                                                  "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 201)
            issued = json.load(response)
        restarted = server.App(self.cfg, Store(Path(self.tmp.name) / "vapula.db"), MagicMock(),
                               wake=threading.Event(), ui_dir=None, resolve_coord_repo=lambda repo: repo,
                               coord_clock=lambda: self.now[0])
        self.addCleanup(restarted.store.close)
        restarted.sessions.add("owner-test")
        status, _, raw = restarted.handle("GET", "/api/v1/coordination/agents",
                                           {"Authorization": f'Bearer {issued["sessionToken"]}'}, b"")
        self.assertEqual((status, len(json.loads(raw))), (200, 1))


class CredentialTests(unittest.TestCase):
    def test_cli_mints_hash_only_and_revokes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"password_scrypt": "x:y"}))
            out = StringIO()
            with patch.object(coordtoken.apitoken, "_agent_ids", return_value=set()), redirect_stdout(out):
                coordtoken.main(["laptop", "--repo", "yalt/*", "--enable"], path=path)
            token = out.getvalue().splitlines()[-1]
            self.assertNotIn(token, path.read_text())
            self.assertTrue(config.load(path, agent_ids=set()).coordination.bearer(token))
            with patch.object(coordtoken.apitoken, "_agent_ids", return_value=set()):
                coordtoken.main(["laptop", "--revoke"], path=path)
            self.assertIsNone(config.load(path, agent_ids=set()).coordination.bearer(token))


if __name__ == "__main__":
    unittest.main()
