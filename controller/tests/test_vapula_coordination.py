"""Coordination presence through the real HTTP listener and SQLite store."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing, redirect_stdout
from io import StringIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from vapula import config, coordmetrics, coordtoken, gitea, handoff_service, server
from vapula.config import Config, CoordinationConfig, CoordinationPrincipal
from vapula.store import Store


PRINCIPAL_TOKEN = "principal-credential-for-test"
OTHER_TOKEN = "another-principal-credential"
PEER_TOKEN = "peer-principal-credential"
JOB_TOKEN = "old-job-client-token"
# Hang guard for one OpenCode server boot, which a loaded host stretches to tens of seconds.
OPENCODE_STEP_GUARD = 60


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
                CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                      ("register", "discover", "message")),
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

    def test_heartbeat_updates_the_model_and_rejects_a_bad_one(self):
        _, a = self.register("a")
        _, peer = self.register("peer-view")
        path = f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat'

        def models():
            owner = {r["sessionId"]: r["model"] for r in self.call("GET", "/api/coordination/agents", cookie=True)[1]}
            agents = {r["sessionId"]: r["model"]
                      for r in self.call("GET", "/api/v1/coordination/agents", peer["sessionToken"])[1]}
            self.assertEqual(owner, agents)
            return owner[a["sessionId"]]

        self.assertEqual(self.call("POST", path, a["sessionToken"], {"status": "idle"})[0], 200)
        self.assertEqual(models(), {"provider": "gemini", "id": "example-model"})
        self.assertEqual(self.call("POST", path, a["sessionToken"],
                                   {"model": {"provider": "anthropic", "id": "claude-new"}})[0], 200)
        self.assertEqual(models(), {"provider": "anthropic", "id": "claude-new"})
        for bad in (None, "claude", {"provider": "anthropic", "id": "x" * 129},
                    {"provider": 1, "id": "claude"}, {"provider": "anthropic", "id": "bad\nid"}):
            self.assertEqual(self.call("POST", path, a["sessionToken"], {"status": "working", "model": bad}),
                             (400, {"error": "invalid model"}), bad)
        # A refused heartbeat changes nothing; a later one without model keeps the new model.
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"status": "idle"})[0], 200)
        rows = self.call("GET", "/api/coordination/agents", cookie=True)[1]
        self.assertEqual([r["status"] for r in rows], ["idle", "idle"])
        self.assertEqual(models(), {"provider": "anthropic", "id": "claude-new"})

    def test_old_tokens_revocation_and_repo_scope(self):
        for token in (None, JOB_TOKEN):
            self.assertEqual(self.register("x", token=token)[0], 401)
        self.assertEqual(self.register("x", repo="private/project")[0], 403)

    def test_revoked_principal_loses_active_session_after_config_reload(self):
        _, old = self.register("revoked")
        _, peer = self.register("kept", token=PEER_TOKEN)
        self.assertEqual(len(self.call("GET", "/api/coordination/agents", cookie=True)[1]), 2)
        self.app.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
        )))
        self.assertEqual(self.call("GET", "/api/v1/coordination/agents", old["sessionToken"])[0], 401)
        self.assertEqual(self.call("POST", f'/api/v1/coordination/sessions/{old["sessionId"]}/heartbeat',
                                   old["sessionToken"], {"status": "idle"})[0], 401)
        visible = self.call("GET", "/api/coordination/agents", cookie=True)[1]
        self.assertEqual([row["sessionId"] for row in visible], [peer["sessionId"]])

    def test_coordination_metrics_are_read_only(self):
        self.register("observed")
        before = self.store._rows("SELECT COUNT(*) AS n FROM coordination_sessions")[0]["n"]
        first = coordmetrics.snapshot(self.store.path, at=self.now[0])
        self.assertEqual(first["sessions"], {"active": 1, "stale": 0})
        self.assertEqual(first["mailRecipients"]["queued"], 0)
        self.now[0] += 31
        second = coordmetrics.snapshot(self.store.path, at=self.now[0])
        self.assertEqual(second["sessions"], {"active": 0, "stale": 1})
        self.assertEqual(self.store._rows("SELECT COUNT(*) AS n FROM coordination_sessions")[0]["n"], before)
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

    def test_heartbeat_repository_change_shows_in_agents_and_owner_view(self):
        lookups = []
        self.app.resolve_coord_repo = lambda repo: lookups.append(repo) or repo
        _, a = self.register("a")
        _, peer = self.register("peer-view")
        path = f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat'
        lookups.clear()
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"repository": "yalt/other"})[0], 200)
        self.assertEqual(lookups, ["yalt/other"])
        agents = self.call("GET", "/api/v1/coordination/agents", peer["sessionToken"])[1]
        owner = self.call("GET", "/api/coordination/agents", cookie=True)[1]
        self.assertEqual({r["sessionId"]: r["repository"] for r in agents}[a["sessionId"]], "yalt/other")
        self.assertEqual({r["sessionId"]: r["repository"] for r in owner}[a["sessionId"]], "yalt/other")

    def test_heartbeat_repository_refusals_keep_the_old_repository(self):
        lookups = []

        def resolve(repo):
            lookups.append(repo)
            if repo == "yalt/gone":
                raise gitea.GiteaError(404, "not found")
            return repo
        self.app.resolve_coord_repo = resolve
        _, a = self.register("a")
        path = f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat'
        lookups.clear()

        def repository():
            return self.call("GET", "/api/coordination/agents", cookie=True)[1][0]["repository"]
        status, body = self.call("POST", path, a["sessionToken"], {"repository": "other/private"})
        self.assertEqual((status, body["error"]), (403, "repository not authorized"))
        self.assertEqual(lookups, [])
        self.assertEqual(repository(), "yalt/watchtower")
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"repository": "yalt/gone"})[0], 404)
        self.assertEqual(lookups, ["yalt/gone"])
        self.assertEqual(repository(), "yalt/watchtower")
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"repository": "not a repo"})[0], 400)
        self.assertEqual(repository(), "yalt/watchtower")

    def test_heartbeat_same_repository_makes_no_gitea_lookup(self):
        _, a = self.register("a")

        def fail(repo):
            raise AssertionError("no lookup expected")
        self.app.resolve_coord_repo = fail
        path = f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat'
        self.assertEqual(self.call("POST", path, a["sessionToken"],
                                   {"repository": "yalt/watchtower", "status": "working"})[0], 200)
        row = self.call("GET", "/api/coordination/agents", cookie=True)[1][0]
        self.assertEqual((row["repository"], row["status"]), ("yalt/watchtower", "working"))

    def test_heartbeat_empty_repository_clears_it_and_omitting_keeps_it(self):
        _, a = self.register("a")
        path = f'/api/v1/coordination/sessions/{a["sessionId"]}/heartbeat'

        def repository():
            return self.call("GET", "/api/coordination/agents", cookie=True)[1][0]["repository"]
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"status": "idle"})[0], 200)
        self.assertEqual(repository(), "yalt/watchtower")
        self.assertEqual(self.call("POST", path, a["sessionToken"], {"repository": ""})[0], 200)
        self.assertIsNone(repository())  # stored as "", the view shows no repository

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

    def test_generic_bridge_through_real_http_listener(self):
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
        )))
        self.app.cfg = self.cfg
        ready = []
        thread = threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
                                  kwargs={"on_ready": ready.append}, daemon=True)
        thread.start()
        for _ in range(1000):
            if ready:
                break
            threading.Event().wait(.001)
        self.assertTrue(ready)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        bridge = Path(__file__).resolve().parents[2] / "adapters/coordination-bridge/bridge.py"
        base = f"http://127.0.0.1:{ready[0].server_port}"

        def bridge_call(state, command, *extra):
            result = subprocess.run([sys.executable, str(bridge), "--url", base,
                                     "--token-file", str(Path(self.tmp.name) / ("peer.token" if state == "peer" else "sender.token")),
                                     "--state-file", str(Path(self.tmp.name) / (state + ".json")),
                                     command, *extra], text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        (Path(self.tmp.name) / "sender.token").write_text(PRINCIPAL_TOKEN)
        (Path(self.tmp.name) / "peer.token").write_text(PEER_TOKEN)
        for name in ("sender", "peer"):
            bridge_call(name, "start", "--instance-id", "bridge:" + name, "--runtime", "generic",
                        "--provider", "test", "--model", "test-model", "--repository", "yalt/watchtower")
        self.assertEqual((Path(self.tmp.name) / "sender.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(bridge_call("sender", "agents")), 2)
        self.assertTrue(bridge_call("peer", "heartbeat", "--status", "working")["ok"])
        self.assertEqual(next(row for row in bridge_call("sender", "agents")
                              if row["agentId"] == "peer")["status"], "working")
        sent = bridge_call("sender", "send", "--to-agent", "peer", "--body", "Please inspect parser",
                           "--client-ref", "bridge-1")
        replay = bridge_call("peer", "inbox", "--after", "0")
        self.assertEqual(replay["messages"][0]["messageId"], sent["messageId"])
        self.assertEqual(bridge_call("peer", "ack", sent["messageId"])["state"], "surfaced")
        self.assertEqual(bridge_call("peer", "inbox")["messages"], [])
        self.assertEqual(bridge_call("peer", "inbox", "--after", "0")["messages"][0]["messageId"],
                         sent["messageId"])
        self.assertEqual(bridge_call("sender", "disconnect"), {"ok": True})
        self.assertFalse((Path(self.tmp.name) / "sender.json").exists())

    def test_generic_bridge_does_not_forward_credential_on_redirect(self):
        seen = []

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass

        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        threading.Thread(target=target.serve_forever, daemon=True).start()
        self.addCleanup(target.server_close)
        self.addCleanup(target.shutdown)

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/capture")
                self.end_headers()

            def log_message(self, *_):
                pass

        source = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=source.serve_forever, daemon=True).start()
        self.addCleanup(source.server_close)
        self.addCleanup(source.shutdown)
        bridge = Path(__file__).resolve().parents[2] / "adapters/coordination-bridge/bridge.py"
        credential = Path(self.tmp.name) / "principal.token"
        credential.write_text(PRINCIPAL_TOKEN)
        state = Path(self.tmp.name) / "bridge.json"
        result = subprocess.run([sys.executable, str(bridge), "--url",
                                 f"http://127.0.0.1:{source.server_port}",
                                 "--token-file", str(credential), "--state-file", str(state),
                                 "start", "--instance-id", "bridge:test", "--runtime", "generic",
                                 "--provider", "test", "--model", "test"],
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("HTTP 302", result.stderr)
        self.assertEqual(seen, [])
        self.assertFalse(state.exists())

    def test_mailbox_preserves_signature_metadata_and_original_envelope_on_retry(self):
        _, sender = self.register("signed-sender", token=PEER_TOKEN)
        _, reader = self.register("signed-reader", token=PEER_TOKEN)
        endpoint = "/api/v1/coordination/messages"
        metadata = {"keyId": "desk", "signature": "A" * 86 + "==", "nonce": "a" * 32, "sentAt": 1000}
        payload = {"to": {"sessionId": reader["sessionId"]}, "body": "Approved work",
                   "clientRef": "signed-order", "metadata": metadata}

        for invalid in ({**metadata, "extra": True}, {**metadata, "sentAt": True},
                        {**metadata, "signature": "A" * 89}, None):
            self.assertEqual(self.call("POST", endpoint, sender["sessionToken"],
                                       {**payload, "metadata": invalid})[0], 400)
        status, initial = self.call("POST", endpoint, sender["sessionToken"], payload)
        self.assertEqual(status, 201)
        retry = {**payload, "metadata": {**metadata, "nonce": "b" * 32}}
        self.assertEqual(self.call("POST", endpoint, sender["sessionToken"], retry),
                         (200, {"messageId": initial["messageId"], "created": False}))
        unsigned = {key: value for key, value in payload.items() if key != "metadata"}
        self.assertEqual(self.call("POST", endpoint, sender["sessionToken"], unsigned)[0], 409)
        self.assertEqual(self.call("POST", endpoint, sender["sessionToken"],
                                   {**unsigned, "clientRef": "unsigned-peer-mail"})[0], 201)
        status, inbox = self.call("GET", "/api/v1/coordination/inbox", reader["sessionToken"])
        self.assertEqual(status, 200)
        signed, peer = inbox["messages"]
        self.assertEqual(signed["metadata"], metadata)
        self.assertEqual(signed["from"]["sessionId"], sender["sessionId"])
        self.assertNotIn("metadata", peer)

    def test_mailbox_replay_scopes_idempotency_and_retention(self):
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
            CoordinationPrincipal("other", digest(OTHER_TOKEN), ("other/*",),
                                  ("register", "discover", "message")),
        )))
        self.app.cfg = self.cfg
        _, sender = self.register("writer")
        _, target = self.register("reader", token=PEER_TOKEN)
        _, outsider = self.register("outsider", token=OTHER_TOKEN, repo="other/private")
        payload = {"to": {"sessionId": target["sessionId"]}, "body": "Can you inspect the parser?",
                   "priority": "urgent", "clientRef": "request-1"}
        path = "/api/v1/coordination/messages"
        self.assertEqual(self.call("POST", path, outsider["sessionToken"], payload)[0], 404)
        self.assertEqual(self.call("POST", path, sender["sessionToken"],
                                   {**payload, "to": {"sessionId": outsider["sessionId"]}})[0], 404)
        status, first = self.call("POST", path, sender["sessionToken"], payload)
        self.assertEqual(status, 201)
        self.assertEqual(self.call("POST", path, sender["sessionToken"], payload),
                         (200, {"messageId": first["messageId"], "created": False}))
        self.assertEqual(self.call("POST", path, sender["sessionToken"],
                                   {**payload, "body": "different"})[0], 409)
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox", outsider["sessionToken"])[1],
                         {"messages": [], "nextCursor": 0})
        inbox = self.call("GET", "/api/v1/coordination/inbox", target["sessionToken"])[1]["messages"]
        self.assertEqual([(m["messageId"], m["body"]) for m in inbox],
                         [(first["messageId"], payload["body"])])
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "read_peer_inbox", "arguments": {}}}
        status, _, raw = self.app.handle("POST", "/coordination-mcp",
                                          {"Authorization": f'Bearer {target["sessionToken"]}',
                                           "Content-Type": "application/json"}, json.dumps(rpc).encode())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["result"]["structuredContent"]["messages"][0]["messageId"],
                         first["messageId"])
        self.assertEqual(self.app.handle("POST", "/mcp",
                                         {"Authorization": f'Bearer {target["sessionToken"]}',
                                          "Content-Type": "application/json"}, json.dumps(rpc).encode())[0], 401)
        restarted = server.App(self.cfg, Store(Path(self.tmp.name) / "vapula.db"), MagicMock(),
                               wake=threading.Event(), ui_dir=None, resolve_coord_repo=lambda repo: repo,
                               coord_clock=lambda: self.now[0])
        self.addCleanup(restarted.store.close)
        status, _, raw = restarted.handle("GET", "/api/v1/coordination/inbox",
                                          {"Authorization": f'Bearer {target["sessionToken"]}'}, b"")
        self.assertEqual((status, len(json.loads(raw)["messages"])), (200, 1))
        ack = f'/api/v1/coordination/messages/{first["messageId"]}/ack'
        self.assertEqual(self.call("POST", ack, sender["sessionToken"], {"state": "surfaced"})[0], 404)
        self.assertEqual(self.call("POST", ack, target["sessionToken"], {"state": "surfaced"})[0], 200)
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox", target["sessionToken"])[1],
                         {"messages": [], "nextCursor": 0})
        replay = self.call("GET", "/api/v1/coordination/inbox?after=0", target["sessionToken"])[1]
        self.assertEqual(replay["messages"][0]["state"], "surfaced")
        self.assertGreater(replay["nextCursor"], 0)
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{target["sessionId"]}',
                                   target["sessionToken"])[0], 200)
        self.assertEqual(self.call("POST", path, sender["sessionToken"], payload),
                         (200, {"messageId": first["messageId"], "created": False}))
        # vap-z4yi: new mail to the disconnected session waits for its agent's next session here.
        status, held = self.call("POST", path, sender["sessionToken"], {**payload, "clientRef": "new-after-disconnect"})
        self.assertEqual((status, held["held"]), (201, True))
        self.now[0] += 30 * 86400 + 1
        self.store.coordination_mail_prune(clock=self.app.coord_clock)
        with sqlite3.connect(self.store.path) as db:
            self.assertIsNone(db.execute("SELECT body FROM coordination_mail WHERE id = ?",
                                         (first["messageId"],)).fetchone()[0])

    def test_mail_to_an_offline_session_waits_for_that_agent_in_that_repository(self):
        """vap-z4yi: an offline session's mail goes to its agent's mailbox in that repository."""
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),
        )))
        self.app.cfg = self.cfg
        _, sender = self.register("writer")
        _, target = self.register("reader", token=PEER_TOKEN)
        _, elsewhere = self.register("reader-2", token=PEER_TOKEN, repo="yalt/other")
        path = "/api/v1/coordination/messages"
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{target["sessionId"]}',
                                   target["sessionToken"])[0], 200)
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{elsewhere["sessionId"]}',
                                   elsewhere["sessionToken"])[0], 200)
        roster = self.call("GET", "/api/v1/coordination/agents?recent=1", sender["sessionToken"])[1]
        self.assertEqual([(a["sessionId"], a.get("online", True)) for a in roster],
                         [(sender["sessionId"], True), (target["sessionId"], False)])
        self.assertEqual(len(self.call("GET", "/api/v1/coordination/agents", sender["sessionToken"])[1]), 1)
        payload = {"to": {"sessionId": target["sessionId"]}, "body": "for when you are back", "clientRef": "r1"}
        status, held = self.call("POST", path, sender["sessionToken"], payload)
        self.assertEqual((status, held["held"]), (201, True))
        self.assertEqual(self.call("POST", path, sender["sessionToken"], payload)[1],
                         {"messageId": held["messageId"], "created": False, "held": True})
        # Another repository's session is not held for, and an old one has aged out.
        self.assertEqual(self.call("POST", path, sender["sessionToken"],
                                   {**payload, "to": {"sessionId": elsewhere["sessionId"]}, "clientRef": "r2"})[0], 404)
        _, back = self.register("reader-3", token=PEER_TOKEN)
        inbox = self.call("GET", "/api/v1/coordination/inbox", back["sessionToken"])[1]["messages"]
        self.assertEqual([m["body"] for m in inbox], ["for when you are back"])
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{back["sessionId"]}',
                                   back["sessionToken"])[0], 200)
        self.now[0] += server.COORD_OFFLINE_SECONDS + 1
        self.call("POST", f'/api/v1/coordination/sessions/{sender["sessionId"]}/heartbeat',
                  sender["sessionToken"], {"status": "idle"})
        old_sender = sender["sessionId"]
        _, sender = self.register("writer")
        self.assertEqual(self.call("POST", path, sender["sessionToken"],
                                   {**payload, "to": {"sessionId": back["sessionId"]}, "clientRef": "r3"})[0], 404)
        roster = self.call("GET", "/api/v1/coordination/agents?recent=1", sender["sessionToken"])[1]
        # Only the writer's own previous session, which its reconnect just ended, is recent enough.
        self.assertEqual([a["sessionId"] for a in roster], [sender["sessionId"], old_sender])

    def test_mail_to_offline_session_without_repository_is_refused_and_never_leaks(self):
        """vap-y1xv: offline session with repository=null must not hold mail in a shared empty-repo bucket."""
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message", "message:any-repo")),
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message", "message:any-repo")),
        )))
        self.app.cfg = self.cfg
        _, sender = self.register("desk", repo="example-owner/example-repo")
        _, gone = self.register("repoless-1", token=PEER_TOKEN, repo=None)
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{gone["sessionId"]}',
                                   gone["sessionToken"])[0], 200)
        status, body = self.call("POST", "/api/v1/coordination/messages", sender["sessionToken"],
                                 {"to": {"sessionId": gone["sessionId"]}, "body": "only for repoless-1",
                                  "clientRef": "no-repo-hold"})
        self.assertEqual(status, 404)
        self.assertIn("no repository", body["error"])
        _, unrelated = self.register("repoless-2", token=PEER_TOKEN, repo=None)
        inbox = self.call("GET", "/api/v1/coordination/inbox", unrelated["sessionToken"])[1]["messages"]
        self.assertEqual(inbox, [])
        # Even if a stale p:<principal>: row exists in SQLite, heartbeat summary must not count it.
        sender_row = self.store.coordination_session_by_id(sender["sessionId"])
        outcome, _ = self.store.coordination_mail_send(
            sender_row, "p:peer:", "stale", "normal", "stale-ref", "", clock=self.app.coord_clock)
        self.assertEqual(outcome, "created")
        hb_status, hb = self.call("POST", f'/api/v1/coordination/sessions/{unrelated["sessionId"]}/heartbeat',
                                  unrelated["sessionToken"], {"status": "idle"})
        self.assertEqual(hb_status, 200)
        self.assertEqual(hb["mail"]["unread"], 0)

    def test_mailbox_repository_switch_revocation_and_cursor_bound(self):
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),)))
        self.app.cfg = self.cfg
        _, sender = self.register("switch-sender")
        _, target = self.register("switch-target")
        payload = {"to": {"sessionId": target["sessionId"]}, "body": "Private project A",
                   "clientRef": "switch-1"}
        status, sent = self.call("POST", "/api/v1/coordination/messages", sender["sessionToken"], payload)
        self.assertEqual(status, 201)
        heartbeat = f'/api/v1/coordination/sessions/{target["sessionId"]}/heartbeat'
        self.assertEqual(self.call("POST", heartbeat, target["sessionToken"],
                                   {"repository": "yalt/project-b"})[0], 200)
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox", target["sessionToken"])[1]["messages"], [])
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox?after=0",
                                   target["sessionToken"])[1]["messages"], [])
        ack = f'/api/v1/coordination/messages/{sent["messageId"]}/ack'
        self.assertEqual(self.call("POST", ack, target["sessionToken"], {"state": "surfaced"})[0], 404)
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox?after=9223372036854775808",
                                   sender["sessionToken"])[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox?after=9223372036854775807",
                                   sender["sessionToken"])[0], 200)
        narrowed = CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/project-b",),
                                         ("register", "discover", "message"))
        self.app.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (narrowed,)))
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox", sender["sessionToken"])[0], 401)
        self.assertEqual(self.call("POST", "/api/v1/coordination/messages",
                                   sender["sessionToken"], payload)[0], 401)
        self.assertEqual(self.call("POST", ack, sender["sessionToken"], {"state": "read"})[0], 401)

    def test_heartbeat_reports_queued_mail_and_the_inbox_reads_without_the_write_lock(self):
        _, sender = self.register("signal-sender", token=PEER_TOKEN)
        _, target = self.register("signal-target", token=PEER_TOKEN)
        _, mute = self.register("signal-mute")  # No `message` permission: no mail field.
        beat = lambda issued, body=None: self.call(
            "POST", f'/api/v1/coordination/sessions/{issued["sessionId"]}/heartbeat',
            issued["sessionToken"], body or {"status": "idle"})
        self.assertEqual(beat(mute), (200, {"ok": True}))
        self.assertEqual(beat(target), (200, {"ok": True, "mail": {"unread": 0, "latestSeq": 0}}))
        sent = [self.call("POST", "/api/v1/coordination/messages", sender["sessionToken"], {
            "to": {"sessionId": target["sessionId"]}, "body": f"note {n}", "clientRef": f"signal-{n}"})[1]
            for n in (1, 2)]
        inbox = self.call("GET", "/api/v1/coordination/inbox", target["sessionToken"])[1]
        self.assertEqual(beat(target)[1]["mail"], {"unread": 2, "latestSeq": inbox["nextCursor"]})
        self.assertEqual(self.call("POST", f'/api/v1/coordination/messages/{sent[1]["messageId"]}/ack',
                                   target["sessionToken"], {"state": "surfaced"})[0], 200)
        self.assertEqual(beat(target)[1]["mail"], {"unread": 1, "latestSeq": inbox["messages"][0]["eventSeq"]})
        # Moving to a repository the mail was not sent from hides it, as GET /inbox does.
        self.assertEqual(beat(target, {"repository": "yalt/elsewhere"})[1]["mail"], {"unread": 0, "latestSeq": 0})
        beat(target, {"repository": "yalt/watchtower"})

        blocker = sqlite3.connect(self.store.path)
        blocker.execute("BEGIN IMMEDIATE")  # Another writer holds the lock.
        result = []
        reader = threading.Thread(target=lambda: result.append(
            self.call("GET", "/api/v1/coordination/inbox", target["sessionToken"])))
        reader.start()
        reader.join(5)
        answered_while_locked = list(result)
        blocker.rollback()
        reader.join(5)
        blocker.close()
        self.assertEqual([(s, [m["body"] for m in r["messages"]]) for s, r in answered_while_locked],
                         [(200, ["note 1"])])

        self.now[0] += 30 * 86400 + 1  # Expired mail still gets pruned on read.
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE coordination_sessions SET expires_at = ?", (self.now[0] + 30,))
        self.assertEqual(self.call("GET", "/api/v1/coordination/inbox", target["sessionToken"])[1]["messages"], [])
        self.assertEqual(self.store._rows("SELECT COUNT(*) AS n FROM coordination_mail WHERE body IS NOT NULL"),
                         [{"n": 0}])

    def test_owner_sessions_mail_across_repositories_and_without_one(self):
        codex, claude, handoff = "codex-principal-credential", "claude-principal-credential", "handoff-credential"
        owner = ("register", "discover", "message", "message:any-repo")
        self.cfg = Config((), (), "x:y", 2, api_clients=(
            config.ApiClient("job", digest(JOB_TOKEN), (), ("yalt/*",)),),
            coordination=CoordinationConfig(True, 10, 30, (
                CoordinationPrincipal("codex", digest(codex), ("yalt/*",), owner),
                CoordinationPrincipal("claude-code", digest(claude), ("yalt/*",), owner),
                CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",), ("register", "discover", "message")),
                CoordinationPrincipal("opencode", digest(handoff), ("yalt/*",), owner),
            )))
        self.app.cfg = self.cfg
        _, a = self.register("a", token=codex, repo="yalt/watchtower")
        _, b = self.register("b", token=claude, repo="yalt/vapula")
        _, c = self.register("c", token=claude, repo=None)
        _, peer = self.register("p", token=PEER_TOKEN, repo="yalt/vapula")
        _, h = self.register("h", token=handoff, repo="yalt/vapula")
        live = {row["id"]: row for row in self.store.coordination_live(at=self.now[0])}
        self.store.coordination_handoff_bind(live[h["sessionId"]], bead_id="vap-1", database="vapula",
                                             gate_id="sender-x", opencode_session="ses_x", workspace="/w",
                                             clock=lambda: self.now[0])
        path, refs = "/api/v1/coordination/messages", iter(range(100))

        def send(sender, to, body="hello"):
            return self.call("POST", path, sender["sessionToken"],
                             {"to": to, "body": body, "clientRef": f"ref-{next(refs)}"})[0]

        def inbox(session):
            return [(m["body"], m["repository"], m["from"]["sessionId"]) for m in
                    self.call("GET", "/api/v1/coordination/inbox", session["sessionToken"])[1]["messages"]]

        # Direct mail between the owner's sessions crosses repositories and reaches a session with none.
        self.assertEqual(send(a, {"sessionId": b["sessionId"]}, "a to b"), 201)
        self.assertEqual(send(c, {"sessionId": a["sessionId"]}, "c to a"), 201)
        self.assertEqual(send(a, {"sessionId": c["sessionId"]}, "a to c"), 201)
        self.assertEqual(inbox(b), [("a to b", "yalt/watchtower", a["sessionId"])])
        self.assertEqual(inbox(a), [("c to a", None, c["sessionId"])])
        self.assertEqual(inbox(c), [("a to c", "yalt/watchtower", a["sessionId"])])
        for session in (a, b, c):
            message_id = self.call("GET", "/api/v1/coordination/inbox", session["sessionToken"])[1][
                "messages"][0]["messageId"]
            self.assertEqual(self.call("POST", f"{path}/{message_id}/ack", session["sessionToken"],
                                       {"state": "read"})[1]["state"], "read")
            self.assertEqual(inbox(session), [])
        # Repository-wide mail stays in the sender's repository; a session with none cannot send it.
        self.assertEqual(send(c, {"agentId": "codex"}), 403)
        self.assertEqual(send(a, {"agentId": "claude-code"}, "watchtower only"), 201)
        self.assertEqual((inbox(b), inbox(c)), ([], []))
        # A principal without message:any-repo, and an OpenCode handoff container session, stay repo-scoped.
        for outsider in (peer, h):
            self.assertEqual(send(outsider, {"sessionId": a["sessionId"]}), 404)
            self.assertEqual(send(outsider, {"sessionId": c["sessionId"]}), 404)
            self.assertEqual(send(a, {"sessionId": outsider["sessionId"]}), 404)
            self.assertEqual(send(c, {"sessionId": outsider["sessionId"]}), 404)
            self.assertEqual(send(outsider, {"sessionId": b["sessionId"]}, "same repo"), 201)
        self.assertEqual(send(b, {"sessionId": peer["sessionId"]}, "b to peer"), 201)
        self.assertEqual(inbox(peer), [("b to peer", "yalt/vapula", b["sessionId"])])
        self.assertEqual(self.call("POST", path, JOB_TOKEN, {"to": {"sessionId": a["sessionId"]}, "body": "x",
                                                             "clientRef": "job"})[0], 401)

        def roster(session):
            return {row["sessionId"]: row["repository"] for row in
                    self.call("GET", "/api/v1/coordination/agents", session["sessionToken"])[1]}

        everyone = {a["sessionId"]: "yalt/watchtower", b["sessionId"]: "yalt/vapula", c["sessionId"]: None,
                    peer["sessionId"]: "yalt/vapula", h["sessionId"]: "yalt/vapula"}
        self.assertEqual(roster(a), everyone)
        self.assertEqual(roster(c), everyone)
        self.assertEqual(roster(peer), {k: v for k, v in everyone.items() if v})
        self.assertNotIn(c["sessionId"], roster(h))

        def mailable(session):
            return {row["sessionId"] for row in self.call("GET", "/api/v1/coordination/agents",
                                                          session["sessionToken"])[1] if row["mailable"]}

        self.assertEqual(mailable(a), {a["sessionId"], b["sessionId"], c["sessionId"]})
        self.assertEqual(mailable(c), {a["sessionId"], b["sessionId"], c["sessionId"]})
        self.assertEqual(mailable(peer), {b["sessionId"], peer["sessionId"], h["sessionId"]})
        self.assertEqual(mailable(h), {b["sessionId"], peer["sessionId"], h["sessionId"]})

    def test_message_any_repo_scope_needs_message(self):
        with self.assertRaisesRegex(config.ConfigError, "needs the message scope"):
            config._coordination({"principals": [{"id": "codex", "token_sha256": "a" * 64, "repos": ["yalt/*"],
                                                  "scopes": ["register", "message:any-repo"]}]})

    def test_mailbox_through_http_listener(self):
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),)))
        self.app.cfg = self.cfg
        ready = []
        thread = threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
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

        def request(method, path, token, payload=None):
            raw = json.dumps(payload).encode() if payload is not None else None
            req = urllib.request.Request(base + path, data=raw, method=method,
                                         headers={"Authorization": f"Bearer {token}",
                                                  "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.load(response)

        def register(instance):
            return request("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN, {
                "schemaVersion": 1, "instanceId": instance, "runtime": "opencode",
                "repository": "yalt/watchtower"})[1]

        sender, target = register("http-sender"), register("http-target")
        status, sent = request("POST", "/api/v1/coordination/messages", sender["sessionToken"], {
            "to": {"sessionId": target["sessionId"]}, "body": "Check parser",
            "clientRef": "http-check"})
        self.assertEqual(status, 201)
        _, inbox = request("GET", "/api/v1/coordination/inbox", target["sessionToken"])
        self.assertEqual(inbox["messages"][0]["messageId"], sent["messageId"])
        status, ack = request("POST", f'/api/v1/coordination/messages/{sent["messageId"]}/ack',
                              target["sessionToken"], {"state": "surfaced"})
        self.assertEqual((status, ack["state"]), (200, "surfaced"))

    @unittest.skipUnless(shutil.which("opencode") and shutil.which("node"),
                         "OpenCode v2 and Node required for the adapter integration")
    def test_real_adapter_opencode_queue_and_lost_ack_replay(self):
        version = subprocess.run(["opencode", "--version"], capture_output=True, text=True, check=True).stdout
        if "v2." not in version:
            self.skipTest("OpenCode v2 required")
        self.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "discover", "message")),)))
        self.app.cfg = self.cfg
        ready = []
        thread = threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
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
        env = {**os.environ, **{
            f"XDG_{kind}_HOME": str(Path(self.tmp.name) / kind.lower())
            for kind in ("DATA", "CONFIG", "STATE", "CACHE")}}
        # Each `opencode api --standalone` boots a private OpenCode server: about 2 s idle,
        # 5-20 s on a loaded host. The timeouts below are only hang guards per boot.
        created = subprocess.run(["opencode", "api", "--standalone", "session.create", "--data",
                                  '{"title":"Vapula adapter integration"}'],
                                 cwd=Path(__file__).resolve().parents[2], env=env,
                                 capture_output=True, text=True, check=True, timeout=OPENCODE_STEP_GUARD)
        open_code_id = json.loads(created.stdout)["data"]["id"]
        _, sender = self.register("integration-sender")
        _, target = self.register("integration-target")
        payload = json.dumps({"to": {"sessionId": target["sessionId"]},
                              "body": "Inspect parser through the real adapter",
                              "clientRef": "adapter-integration"}).encode()
        req = urllib.request.Request(base + "/api/v1/coordination/messages", data=payload,
                                     headers={"Authorization": f'Bearer {sender["sessionToken"]}',
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            self.assertEqual(response.status, 201)
            sent = json.load(response)
        driver = Path(__file__).resolve().parents[2] / "adapters/opencode-vapula/mailbox.integration.mjs"
        self.run_with_progress_guard(["node", str(driver), base, target["sessionToken"], open_code_id,
                                      sent["messageId"]], cwd=driver.parent, env=env)

    def run_with_progress_guard(self, args, **kwargs):
        """Run the driver, giving each step it reports on stdout its own hang guard.

        The driver boots OpenCode three times in a row, so one budget for the whole run
        grows with host load; a step that stops making progress still fails.
        """
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              start_new_session=True, **kwargs) as process:
            stderr, lines = [], queue.Queue()
            drain = threading.Thread(target=lambda: stderr.extend(process.stderr), daemon=True)
            drain.start()

            def read():
                for line in process.stdout:
                    lines.put(line.strip())
                lines.put(None)

            threading.Thread(target=read, daemon=True).start()
            steps = ["node start"]
            while True:
                try:
                    line = lines.get(timeout=OPENCODE_STEP_GUARD)
                except queue.Empty:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    drain.join(5)
                    self.fail(f"driver made no progress for {OPENCODE_STEP_GUARD} s after "
                              f"{steps[-1]!r}:\n" + "".join(stderr))
                if line is None:
                    break
                steps.append(line)
            process.wait(OPENCODE_STEP_GUARD)
            drain.join(OPENCODE_STEP_GUARD)
        self.assertEqual(process.returncode, 0, "".join(stderr))
        self.assertEqual(steps[-1], "progress done", "".join(stderr))


NO_COUNTS = {"inProgress": 0, "ready": 0, "readyByPriority": {}}


class SharedBeadsApiTests(unittest.TestCase):
    call = PresenceTests.call
    register = PresenceTests.register

    def setUp(self):
        PresenceTests.setUp(self)
        self.app.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "beads:claim"), beads_actor="alice"),
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",), ("register",)),
        )))
        self.app.engine.git.settings.return_value = {"beads": {"database": "watchtower"}}

    def test_owner_lists_remaining_beads_for_each_connected_repository(self):
        self.register("owner")
        self.register("peer", token=PEER_TOKEN)
        self.register("elsewhere", repo="yalt/other")
        ready = [{"id": "watchtower-1", "title": "Parser", "status": "open", "priority": 1}]
        working = [{"id": "watchtower-2", "title": "Lexer", "status": "in_progress", "priority": 2,
                    "assignee": "alice"}]

        def bd(database, args):
            self.assertEqual(database, "watchtower")
            return ready if args[0] == "ready" else working

        self.app.engine.git.settings.side_effect = lambda repo: (
            {"beads": {"database": "watchtower"}} if repo == "yalt/watchtower" else {})
        self.assertEqual(self.call("GET", "/api/coordination/beads")[0], 401)
        with patch("vapula.server.server_beads.run_existing_json", side_effect=bd) as read:
            status, body = self.call("GET", "/api/coordination/beads", cookie=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["repositories"], [
            {"repository": "yalt/other", "state": "not-enrolled", "counts": NO_COUNTS, "ready": [], "inProgress": []},
            {"repository": "yalt/watchtower", "state": "ok",
             "counts": {"inProgress": 1, "ready": 1, "readyByPriority": {"P1": 1}},
             "ready": [{"beadId": "watchtower-1", "title": "Parser", "status": "open",
                        "assignee": None, "priority": 1}],
             "inProgress": [{"beadId": "watchtower-2", "title": "Lexer", "status": "in_progress",
                             "assignee": "alice", "priority": 2}]}])
        self.assertEqual(read.call_count, 2)
        self.assertEqual(read.call_args_list[1].args[1], ["list", "--status", "in_progress"])

    def test_owner_beads_report_a_read_failure_not_an_empty_list(self):
        self.register("owner")
        for failure, state in ((server.server_beads.Unreachable, "unavailable"),
                               (TimeoutError, "unavailable"),
                               (server.server_beads.NotEnrolled, "not-enrolled")):
            with patch("vapula.server.server_beads.run_existing_json", side_effect=failure):
                self.assertEqual(self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"],
                                 [{"repository": "yalt/watchtower", "state": state, "counts": NO_COUNTS,
                                   "ready": [], "inProgress": []}])
        with patch("vapula.server.server_beads.run_existing_json", return_value=[{"title": "no id"}]):
            self.assertEqual(self.call("GET", "/api/coordination/beads", cookie=True)[1]
                             ["repositories"][0]["state"], "unavailable")

    def test_owner_beads_fall_back_to_the_database_sessions_report(self):
        # yalt/Vapula keeps its Beads on the shared server without fleet intake (vap-fywr).
        self.app.engine.git.settings.side_effect = lambda repo: {}
        body = lambda instance, database: {
            "schemaVersion": 1, "instanceId": instance, "runtime": "claude-code", "repository": "yalt/watchtower",
            **({"beadsDatabase": database} if database is not None else {})}
        for instance, database in (("a", "watchtower"), ("b", None), ("c", "watchtower")):
            self.assertEqual(self.call("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN,
                                       body(instance, database))[0], 201)
        with patch("vapula.server.server_beads.run_existing_json", return_value=[]) as read:
            repos = self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"]
        self.assertEqual(repos, [{"repository": "yalt/watchtower", "state": "ok", "counts": NO_COUNTS,
                                  "ready": [], "inProgress": []}])
        self.assertEqual({call.args[0] for call in read.call_args_list}, {"watchtower"})
        # A reported database that does not exist on the shared server is not trusted.
        with patch("vapula.server.server_beads.run_existing_json", side_effect=server.server_beads.NotEnrolled):
            self.assertEqual(self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"][0]
                             ["state"], "not-enrolled")
        # Sessions that disagree are shown as such: the page never picks one.
        self.call("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN, body("d", "other"))
        with patch("vapula.server.server_beads.run_existing_json") as read:
            repos = self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"]
        read.assert_not_called()
        self.assertEqual(repos, [{"repository": "yalt/watchtower", "state": "conflict", "counts": NO_COUNTS, "ready": [],
                                  "inProgress": [], "databases": ["other", "watchtower"]}])

    def test_owner_beads_send_counts_and_top_ready_and_one_repository_in_full(self):
        _, owner = self.register("owner")
        self.call("POST", f'/api/v1/coordination/sessions/{owner["sessionId"]}/heartbeat', owner["sessionToken"],
                  {"status": "idle", "beadId": "w-claimed"})
        ready = [{"id": f"w-{n}", "title": f"Task {n}", "status": "open", "priority": n % 4} for n in range(12)]
        ready += [{"id": "w-claimed", "title": "Taken", "status": "open", "priority": 0},
                  {"id": "w-none", "title": "Unranked", "status": "open"}]
        working = [{"id": f"w-ip{n}", "title": "Busy", "status": "in_progress", "priority": 2} for n in range(7)]
        bd = lambda database, args: ready if args[0] == "ready" else working
        with patch("vapula.server.server_beads.run_existing_json", side_effect=bd):
            repo = self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"][0]
            self.assertEqual(repo["counts"], {"inProgress": 7, "ready": 13,
                                              "readyByPriority": {"P0": 3, "P1": 3, "P2": 3, "P3": 3, "none": 1}})
            self.assertEqual([b["beadId"] for b in repo["ready"]], ["w-0", "w-4", "w-8", "w-1", "w-5"])
            self.assertEqual(len(repo["inProgress"]), 7)
            self.assertEqual(len(self.call("GET", "/api/coordination/beads?ready=2", cookie=True)[1]
                                 ["repositories"][0]["ready"]), 2)
            # all=1 needs a repository: the page asks for one list in full, never every list.
            self.assertEqual(len(self.call("GET", "/api/coordination/beads?all=1", cookie=True)[1]
                                 ["repositories"][0]["ready"]), 5)
            status, body = self.call("GET", "/api/coordination/beads?repo=yalt/watchtower&all=1", cookie=True)
            self.assertEqual(status, 200)
            self.assertEqual([b["beadId"] for b in body["repositories"][0]["ready"]][-1], "w-none")
            self.assertEqual(len(body["repositories"]), 1)
            self.assertEqual(len(body["repositories"][0]["ready"]), 13)
            self.assertEqual(self.call("GET", "/api/coordination/beads?repo=yalt/other&all=1", cookie=True)[0], 404)
            for bad in ("x", "-1", "101"):
                self.assertEqual(self.call("GET", f"/api/coordination/beads?ready={bad}", cookie=True)[0], 400)

    def test_fleet_enrollment_wins_over_a_reported_database(self):
        self.call("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN, {
            "schemaVersion": 1, "instanceId": "a", "runtime": "claude-code", "repository": "yalt/watchtower",
            "beadsDatabase": "other"})
        with patch("vapula.server.server_beads.run_existing_json", return_value=[]) as read:
            self.assertEqual(self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"][0]
                             ["state"], "ok")
        self.assertEqual({call.args[0] for call in read.call_args_list}, {"watchtower"})

    def test_a_mixed_case_reported_database_is_read_by_its_exact_name(self):
        # beads-enroll names databases such as AlephNought and Ancilla_Suite (vap-fz9t).
        self.app.engine.git.settings.side_effect = lambda repo: {}
        self.assertEqual(self.call("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN, {
            "schemaVersion": 1, "instanceId": "a", "runtime": "claude-code", "repository": "yalt/watchtower",
            "beadsDatabase": "Ancilla_Suite"})[0], 201)
        with patch("vapula.server.server_beads.run_existing_json", return_value=[]) as read:
            self.assertEqual(self.call("GET", "/api/coordination/beads", cookie=True)[1]["repositories"][0]
                             ["state"], "ok")
        self.assertEqual({call.args[0] for call in read.call_args_list}, {"Ancilla_Suite"})

    def test_a_malformed_reported_database_is_refused(self):
        for value in ("has space", "x" * 200, "x" * 65, 7, "../vap", None, "Ancilla-Suite", "vap\n"):
            with self.subTest(value=value):
                status, _ = self.call("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN, {
                    "schemaVersion": 1, "instanceId": "a", "runtime": "claude-code",
                    "repository": "yalt/watchtower", "beadsDatabase": value})
                self.assertEqual(status, 400)

    def test_owner_beads_hidden_when_coordination_is_disabled(self):
        self.app.cfg = Config((), (), "x:y", 2)
        self.assertEqual(self.call("GET", "/api/coordination/beads", cookie=True)[0], 404)

    def test_claim_requires_scope_matching_session_repository_and_enrollment(self):
        _, owner = self.register("owner")
        _, peer = self.register("peer", token=PEER_TOKEN)
        claim = {"repository": "yalt/watchtower", "clientRef": "first-claim"}
        path = "/api/v1/coordination/beads/claim"
        self.assertEqual(self.call("POST", path, peer["sessionToken"], claim)[1]["code"],
                         "BEADS_NOT_ALLOWED")
        _, elsewhere = self.register("elsewhere", repo="yalt/other")
        self.assertEqual(self.call("POST", path, elsewhere["sessionToken"], claim)[1]["code"],
                         "REPOSITORY_UNAVAILABLE")
        self.assertEqual(self.call("POST", path, owner["sessionToken"],
                                   {"repository": "other/project", "clientRef": "first-claim"})[0], 403)
        self.app.engine.git.settings.return_value = {}
        self.assertEqual(self.call("POST", path, owner["sessionToken"], claim)[1]["code"],
                         "BEADS_NOT_ENROLLED")
        self.assertEqual(self.call("GET", "/api/v1/coordination/beads/ready?repository=yalt/watchtower",
                                   owner["sessionToken"])[1]["code"], "BEADS_NOT_ENROLLED")
        self.app.engine.git.settings.return_value = {"beads": {"database": "missing"}}
        with patch("vapula.server.server_beads.existing_stub", side_effect=server.server_beads.NotEnrolled):
            self.assertEqual(self.call("POST", path, owner["sessionToken"], claim)[1]["code"],
                             "BEADS_NOT_ENROLLED")
        self.assertIsNone(self.store.coordination_claim("workstation", "first-claim"))

    def test_uncertain_external_claim_is_not_retried(self):
        _, owner = self.register("owner")
        claim = {"repository": "yalt/watchtower", "clientRef": "lost-reply"}
        with patch("vapula.server.server_beads.existing_stub"), patch(
                "vapula.server.server_beads.run_existing", side_effect=TimeoutError):
            self.assertEqual(self.call("POST", "/api/v1/coordination/beads/claim",
                                       owner["sessionToken"], claim)[1]["code"], "CLAIM_UNCERTAIN")
        self.assertEqual(self.store.coordination_claim("workstation", "lost-reply")["state"], "pending")
        reservation = self.store.coordination_claim("workstation", "lost-reply")
        with patch("vapula.server.server_beads.claim_receipt", return_value={
                "request_id": reservation["request_token"], "actor": "unrelated",
                "issue_id": "watchtower-123"}):
            status, body = self.call("POST", "/api/v1/coordination/beads/claim",
                                     owner["sessionToken"], claim)
            self.assertEqual((status, body["code"]), (409, "CLAIM_UNCERTAIN"))
        self.assertEqual(self.store.coordination_claim("workstation", "lost-reply")["state"], "pending")
        for failure in (server.server_beads.NotEnrolled, server.server_beads.Unreachable):
            with (patch("vapula.server.server_beads.existing_stub", side_effect=failure) as probe,
                  patch("vapula.server.server_beads.claim_receipt", side_effect=failure) as receipt_lookup,
                  patch("vapula.server.server_beads.run_existing") as claim_command):
                for ref in ("lost-reply", "new-request"):
                    status, body = self.call("POST", "/api/v1/coordination/beads/claim",
                                             owner["sessionToken"], {**claim, "clientRef": ref})
                    self.assertEqual((status, body["code"]), (409, "CLAIM_UNCERTAIN"))
                probe.assert_not_called()
                receipt_lookup.assert_called_once()
                claim_command.assert_not_called()

    def test_claim_replay_rejects_changed_database_binding(self):
        _, owner = self.register("owner")
        path = "/api/v1/coordination/beads/claim"
        claim = {"repository": "yalt/watchtower", "clientRef": "bound-claim"}
        with patch("vapula.server.server_beads.existing_stub"), patch(
                "vapula.server.server_beads.run_existing", return_value="[]"):
            self.assertEqual(self.call("POST", path, owner["sessionToken"], claim)[0], 200)
        self.assertEqual(self.store.coordination_claim("workstation", "bound-claim")["database_name"],
                         "watchtower")
        self.app.engine.git.settings.return_value = {"beads": {"database": "other-database"}}
        with patch("vapula.server.server_beads.run_existing_json") as read_other:
            status, body = self.call("POST", path, owner["sessionToken"], claim)
            self.assertEqual((status, body["code"]), (409, "CLIENT_REF_CONFLICT"))
            read_other.assert_not_called()

    def test_blank_claim_reply_is_uncertain_but_explicit_empty_list_is_final(self):
        _, owner = self.register("owner")
        path = "/api/v1/coordination/beads/claim"
        with patch("vapula.server.server_beads.claim_receipt", return_value=None), patch(
                "vapula.server.server_beads.existing_stub"), patch(
                "vapula.server.server_beads.run_existing", return_value="") as claim_command:
            first = {"repository": "yalt/watchtower", "clientRef": "blank-reply"}
            self.assertEqual(self.call("POST", path, owner["sessionToken"], first)[1]["code"],
                             "CLAIM_UNCERTAIN")
            self.assertEqual(self.call("POST", path, owner["sessionToken"], first)[1]["code"],
                             "CLAIM_UNCERTAIN")
            self.assertEqual(self.call("POST", path, owner["sessionToken"],
                                       {**first, "clientRef": "another"})[1]["code"], "CLAIM_UNCERTAIN")
            self.assertEqual(claim_command.call_count, 1)
        self.assertEqual(self.store.coordination_claim("workstation", "blank-reply")["state"], "pending")

        # A different principal can still get an explicitly empty ready queue.
        self.app.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            *self.app.cfg.coordination.principals,
            CoordinationPrincipal("second", digest(OTHER_TOKEN), ("yalt/*",),
                                  ("register", "beads:claim"), beads_actor="bob"),
        )))
        _, second = self.register("second", token=OTHER_TOKEN)
        with patch("vapula.server.server_beads.existing_stub"), patch(
                "vapula.server.server_beads.run_existing", return_value="[]"):
            response = self.call("POST", path, second["sessionToken"],
                                 {"repository": "yalt/watchtower", "clientRef": "nothing-ready"})
        self.assertEqual(response, (200, {"bead": None, "created": True}))
        self.assertEqual(self.store.coordination_claim("second", "nothing-ready")["state"], "empty")

    def test_nonempty_malformed_claim_reply_stays_uncertain(self):
        _, owner = self.register("owner")
        path = "/api/v1/coordination/beads/claim"
        body = {"repository": "yalt/watchtower", "clientRef": "null-row"}
        with patch("vapula.server.server_beads.claim_receipt", return_value=None), patch(
                "vapula.server.server_beads.existing_stub"), patch(
                "vapula.server.server_beads.run_existing", return_value="[null]") as claim_command:
            self.assertEqual(self.call("POST", path, owner["sessionToken"], body)[1]["code"],
                             "CLAIM_UNCERTAIN")
            self.assertEqual(self.call("POST", path, owner["sessionToken"], body)[1]["code"],
                             "CLAIM_UNCERTAIN")
            self.assertEqual(self.call("POST", path, owner["sessionToken"],
                                       {**body, "clientRef": "later"})[1]["code"], "CLAIM_UNCERTAIN")
            self.assertEqual(claim_command.call_count, 1)
        self.assertEqual(self.store.coordination_claim("workstation", "null-row")["state"], "pending")


class DelegationOfferTests(unittest.TestCase):
    call = PresenceTests.call
    register = PresenceTests.register
    def setUp(self):
        PresenceTests.setUp(self)
        self.app.cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("workstation", digest(PRINCIPAL_TOKEN), ("yalt/*",),
                                  ("register", "delegate:offer"), beads_actor="alice"),
            CoordinationPrincipal("peer", digest(PEER_TOKEN), ("yalt/*",),
                                  ("register", "delegate:accept"), beads_actor="bob"),
            CoordinationPrincipal("other", digest(OTHER_TOKEN), ("other/*",),
                                  ("register", "delegate:accept"), beads_actor="charlie"),
        )))
        self.app.engine.git.settings.return_value = {"beads": {"database": "watchtower"}}
        self.bead = {"id": "watchtower-1", "status": "in_progress", "assignee": "alice"}
        self.read = patch("vapula.server.server_beads.run_existing_json", side_effect=lambda *_: [self.bead])
        self.read.start()
        self.addCleanup(self.read.stop)

    def offer(self, sender, receiver, ref="handoff-1", repo="yalt/watchtower"):
        return self.call("POST", "/api/v1/coordination/delegations", sender["sessionToken"], {
            "repository": repo, "beadId": "watchtower-1", "toSessionId": receiver["sessionId"],
            "reason": "Implement the parser", "clientRef": ref})

    def released_prompt(self, *, opencode_session="ses_recipient", endpoint="http://127.0.0.1:4096",
                        password="x" * 32):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        delegation_id = offered["delegationId"]
        self.store.coordination_delegation_transition(
            delegation_id, receiver["sessionId"], "accepted", clock=lambda: self.now[0])
        for before, after in (("accepted", "preparing"), ("preparing", "committed"),
                              ("committed", "released")):
            self.store.coordination_delegation_stage(
                delegation_id, before, after, clock=lambda: self.now[0])
        self.store.coordination_handoff_receiver_reserve(
            delegation_id, gate_id="recipient-" + delegation_id,
            container_name="fleet-opencode-prompt", password=password,
            clock=lambda: self.now[0])
        self.store.coordination_handoff_receiver_started(
            delegation_id, opencode_session, endpoint)
        service = handoff_service.LocalHandoff(
            self.store, MagicMock(), Path(self.tmp.name) / "state", image="unused",
            writer_image="unused", plugin_dir=Path(__file__).resolve().parents[2] /
            "adapters/opencode-vapula", model_config={}, clock=lambda: self.now[0])
        return service, self.store.coordination_delegation(delegation_id), sender

    def inspected(self, *, running):
        return json.dumps([{"State": {"Running": running}, "Image": "sha256:old", "Mounts": [],
                            "HostConfig": {"RestartPolicy": {"Name": "no"}}, "Config": {"Env": []}}])

    def test_a_recipient_that_crashed_before_its_task_is_replaced(self):
        # vap-7hkk: the pilot's recipient crashed at start (broken image) and blocked its handoff.
        service, row, _ = self.released_prompt(opencode_session="", endpoint="")
        service.runner.session.return_value = None
        receipt = self.store.coordination_handoff_receiver(row["id"])
        calls = []

        def docker(*args, check=True):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout=self.inspected(running=False) if args[0] == "inspect" else "",
                                   stderr="")

        with patch.object(handoff_service, "_docker", side_effect=docker):
            self.assertIsNone(service._existing_worker(receipt, Path("/w"), Path("/b")))
        self.assertIn(("rm", "-f", "fleet-opencode-prompt"), calls)

    def test_a_stopped_recipient_that_may_have_had_its_task_is_not_replaced(self):
        service, row, _ = self.released_prompt(opencode_session="", endpoint="")
        cases = {"running": dict(running=True), "session bound in the ledger": dict(ledger="ses_old"),
                 "prompt recorded": dict(prompt="submitting", input_id="msg_x"),
                 "session recorded": dict(session="ses_old")}
        for name, case in cases.items():
            with self.subTest(name):
                service.runner.session.return_value = case.get("ledger")
                with sqlite3.connect(self.store.path) as db:
                    db.execute("UPDATE coordination_handoff_receivers SET opencode_session = ?, "
                               "prompt_state = ?, prompt_input_id = ? WHERE delegation_id = ?",
                               (case.get("session", ""), case.get("prompt", "pending"),
                                case.get("input_id", ""), row["id"]))
                receipt = self.store.coordination_handoff_receiver(row["id"])
                calls = []

                def docker(*args, check=True):
                    calls.append(args)
                    out = self.inspected(running=case.get("running", False)) if args[0] == "inspect" else "sha256:new"
                    return SimpleNamespace(returncode=0, stdout=out, stderr="")

                with patch.object(handoff_service, "_docker", side_effect=docker), \
                        self.assertRaises(handoff_service.HandoffFailure):
                    service._existing_worker(receipt, Path("/w"), Path("/b"))
                self.assertFalse([c for c in calls if c[0] == "rm"])

    def test_a_recipient_is_removed_once_its_publication_finishes(self):
        # vap-pgfn: finished recipients used to run idle for good.
        service, row, _ = self.released_prompt()
        for before, after in (("pending", "submitting"), ("submitting", "submitted")):
            self.assertTrue(self.store.coordination_handoff_prompt_transition(
                row["id"], before, after, prompt_id=service._prompt_id(row)))
        self.store.coordination_handoff_publication_request(
            row["id"], source_branch="integration", starting_sha="a" * 40, clock=lambda: self.now[0])
        self.assertEqual(self.store.coordination_handoff_receivers_finished(), [])
        broker = MagicMock()
        broker.poll.return_value = None
        service._brokers["recipient-" + row["id"]] = broker
        self.store.coordination_handoff_publication_stage(
            row["id"], "requested", "failed", error_code="CI_FAILED", clock=lambda: self.now[0])
        finished, = self.store.coordination_handoff_receivers_finished()
        removed = SimpleNamespace(returncode=1, stdout="", stderr="Error: No such container: x")
        with patch.object(handoff_service, "_docker", return_value=removed) as docker:
            service._retire_recipient(finished)
        docker.assert_called_once_with("rm", "-f", "fleet-opencode-prompt", check=False)
        broker.terminate.assert_called_once()
        self.assertEqual(self.store.coordination_handoff_receivers_finished(), [])
        self.assertIsNotNone(self.store.coordination_handoff_receiver(row["id"])["retired_at"])

    def test_a_recipient_docker_cannot_remove_stays_due(self):
        service, row, _ = self.released_prompt()
        for before, after in (("pending", "submitting"), ("submitting", "submitted")):
            self.store.coordination_handoff_prompt_transition(
                row["id"], before, after, prompt_id=service._prompt_id(row))
        self.store.coordination_handoff_publication_request(
            row["id"], source_branch="integration", starting_sha="a" * 40, clock=lambda: self.now[0])
        self.store.coordination_handoff_publication_stage(
            row["id"], "requested", "passed", clock=lambda: self.now[0])
        finished, = self.store.coordination_handoff_receivers_finished()
        refused = SimpleNamespace(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon")
        with patch.object(handoff_service, "_docker", return_value=refused), \
                self.assertRaises(handoff_service.HandoffFailure):
            service._retire_recipient(finished)
        self.assertEqual(len(self.store.coordination_handoff_receivers_finished()), 1)

    def mark_legacy_submitting(self, delegation_id):
        # Simulate a row written by the pre-ID release before Store migrated it.
        with sqlite3.connect(self.store.path) as db:
            self.assertEqual(db.execute(
                "UPDATE coordination_handoff_receivers SET prompt_state = 'submitting' "
                "WHERE delegation_id = ? AND prompt_state = 'pending' AND prompt_input_id = ''",
                (delegation_id,)).rowcount, 1)

    def test_recipient_prompt_crash_before_post_recovers_with_one_stable_id(self):
        service, row, _ = self.released_prompt()
        self.assertTrue(self.store.coordination_handoff_prompt_transition(
            row["id"], "pending", "submitting", prompt_id=service._prompt_id(row)))
        service._prompt_uncertain(row)
        posts = []
        prompt_id, prompt = service._prompt_id(row), service._prompt_text(row)

        def answer(request):
            if request.method == "GET" and request.url.path.endswith("/inbox"):
                return httpx.Response(200, json={"data": []})
            if request.method == "GET" and request.url.path.endswith("/message/" + prompt_id):
                return httpx.Response(404)
            if request.method == "POST":
                posts.append(request)
                return httpx.Response(200, json={"data": {
                    "id": prompt_id, "sessionID": "ses_recipient", "type": "user",
                    "payload": {"text": prompt}}})
            raise AssertionError(request)

        client = httpx.Client
        with patch("vapula.handoff_service.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(answer), **kw)):
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(row["id"]))
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(row["id"]))
        self.assertEqual(len(posts), 1)
        self.assertEqual(json.loads(posts[0].content), {"id": prompt_id, "text": prompt})
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_state"],
                         "submitted")
        self.assertEqual(self.store.coordination_delegation(row["id"])["error_code"], "")

    def test_recipient_prompt_crash_after_accept_reconciles_without_post(self):
        service, row, _ = self.released_prompt()
        self.assertTrue(self.store.coordination_handoff_prompt_transition(
            row["id"], "pending", "submitting", prompt_id=service._prompt_id(row)))
        service._prompt_uncertain(row)
        prompt_id, prompt = service._prompt_id(row), service._prompt_text(row)
        def answer(request):
            if request.method == "GET" and request.url.path.endswith("/inbox"):
                return httpx.Response(200, json={"data": [{
                    "id": prompt_id, "sessionID": "ses_recipient", "type": "user",
                    "payload": {"text": prompt}}]})
            raise AssertionError("accepted recipient prompt was sent again")

        client = httpx.Client
        with patch("vapula.handoff_service.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(answer), **kw)):
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(row["id"]))
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_state"],
                         "submitted")
        self.assertEqual(self.store.coordination_delegation(row["id"])["error_code"], "")

    def test_recipient_prompt_says_vapula_publishes(self):
        service, row, _ = self.released_prompt()
        prompt = service._prompt_text(row)
        self.assertTrue(prompt.startswith(service._legacy_prompt_text(row)))
        self.assertIn("do not look for git", prompt)
        self.assertIn("Vapula commits your changes and publishes them", prompt)

    def test_prompt_sent_by_older_version_is_adopted_not_resent(self):
        service, row, _ = self.released_prompt()
        self.assertTrue(self.store.coordination_handoff_prompt_transition(
            row["id"], "pending", "submitting", prompt_id=service._prompt_id(row)))
        service._prompt_uncertain(row)
        prompt_id, old = service._prompt_id(row), service._legacy_prompt_text(row)

        def answer(request):
            if request.method == "GET" and request.url.path.endswith("/inbox"):
                return httpx.Response(200, json={"data": [{
                    "id": prompt_id, "sessionID": "ses_recipient", "type": "user",
                    "payload": {"text": old}}]})
            raise AssertionError("prompt sent by the older version was sent again")

        client = httpx.Client
        with patch("vapula.handoff_service.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(answer), **kw)):
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(row["id"]))
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_state"],
                         "submitted")
        self.assertEqual(self.store.coordination_delegation(row["id"])["error_code"], "")

    def test_legacy_uncertain_prompt_migrates_and_adopts_existing_input(self):
        service, row, _ = self.released_prompt()
        self.mark_legacy_submitting(row["id"])
        service._prompt_uncertain(row)
        self.store.close()
        with sqlite3.connect(self.store.path) as db:
            db.execute("ALTER TABLE coordination_handoff_receivers DROP COLUMN prompt_input_id")
        self.store = Store(self.store.path)
        self.addCleanup(self.store.close)
        service.store = self.store
        receipt = self.store.coordination_handoff_receiver(row["id"])
        self.assertEqual(receipt["prompt_input_id"], "")
        prompt = service._prompt_text(row)
        legacy_id = "msg_opencode_assigned_legacy"
        posts = []

        def answer(request):
            if request.method == "POST":
                posts.append(request)
                raise AssertionError("legacy prompt must not be resubmitted")
            if request.url.path.endswith("/inbox"):
                return httpx.Response(200, json={"data": []})
            if request.url.path.endswith("/message"):
                return httpx.Response(200, json={"data": [{
                    "id": legacy_id, "type": "user", "text": prompt}],
                    "cursor": {"previous": None, "next": None}})
            raise AssertionError(request)

        client = httpx.Client
        with patch("vapula.handoff_service.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(answer), **kw)):
            service._deliver_prompt(row, receipt)
        self.assertFalse(posts)
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_input_id"], legacy_id)
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_state"], "submitted")
        self.assertEqual(self.store.coordination_delegation(row["id"])["error_code"], "")

    def test_legacy_uncertain_prompt_without_session_proof_stays_fenced(self):
        service, row, _ = self.released_prompt()
        self.mark_legacy_submitting(row["id"])
        service._prompt_uncertain(row)

        def answer(request):
            if request.method == "POST":
                raise AssertionError("legacy prompt must not be resubmitted")
            if request.url.path.endswith("/inbox"):
                return httpx.Response(200, json={"data": []})
            if request.url.path.endswith("/message"):
                return httpx.Response(200, json={"data": [],
                                                  "cursor": {"previous": None, "next": None}})
            raise AssertionError(request)

        client = httpx.Client
        with patch("vapula.handoff_service.httpx.Client",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(answer), **kw)):
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(row["id"]))
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_state"],
                         "uncertain")
        self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_input_id"], "")
        self.assertEqual(self.store.coordination_delegation(row["id"])["error_code"],
                         "RECIPIENT_PROMPT_UNCERTAIN")

    def test_legacy_text_only_open_code_admission_survives_store_upgrade(self):
        # Fake OpenCode worker: in-memory API behind a MockTransport, so no Docker
        # container is started and the test does not depend on the host.
        workspace = Path(self.tmp.name) / "legacy-worker"
        workspace.mkdir()
        workspace.chmod(0o755)
        Path(self.tmp.name).chmod(0o755)
        worker = SimpleNamespace(endpoint="http://opencode.invalid", password="worker-pass",
                                 stop=AsyncMock())
        inbox_items = []

        def opencode(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_legacy"}})
            if request.method == "POST" and path.endswith("/prompt"):
                body = json.loads(request.content)
                if "id" in body:
                    raise AssertionError("legacy prompt must not be resubmitted")
                item = {"id": "msg_opencode_assigned_legacy", "type": "user",
                        "sessionID": "ses_legacy", "payload": {"text": body["text"]}}
                inbox_items.append(item)
                return httpx.Response(200, json={"data": item})
            if request.method == "GET" and path.endswith("/inbox"):
                return httpx.Response(200, json={"data": list(inbox_items)})
            if request.method == "GET" and path.endswith("/message"):
                return httpx.Response(200, json={"data": [],
                                                  "cursor": {"previous": None, "next": None}})
            raise AssertionError(request)

        client = httpx.Client
        fake_client = patch("vapula.handoff_service.httpx.Client",
                            side_effect=lambda **kw: client(transport=httpx.MockTransport(opencode), **kw))
        fake_client.start()
        self.addCleanup(fake_client.stop)
        with client(auth=("opencode", worker.password), timeout=15,
                    transport=httpx.MockTransport(opencode)) as http:
            created = http.post(worker.endpoint + "/api/session", json={})
            created.raise_for_status()
            session = created.json()["data"]["id"]
            service, row, sender = self.released_prompt(
                opencode_session=session, endpoint=worker.endpoint, password=worker.password)
            prompt = service._prompt_text(row)
            legacy = http.post(worker.endpoint + "/api/session/" + session + "/prompt",
                               json={"text": prompt, "resume": False})
            legacy.raise_for_status()
            legacy_id = legacy.json()["data"]["id"]
            self.assertNotEqual(legacy_id, service._prompt_id(row))
            self.mark_legacy_submitting(row["id"])
            service._prompt_uncertain(row)
            self.store.close()
            with sqlite3.connect(self.store.path) as db:
                db.execute("ALTER TABLE coordination_handoff_receivers DROP COLUMN prompt_input_id")
            self.store = Store(self.store.path)
            self.addCleanup(self.store.close)
            service.store = self.store
            self.app.store = self.store
            self.assertEqual(self.store.coordination_handoff_receiver(row["id"])["prompt_input_id"], "")
            self.assertEqual(service._inspect_legacy_prompt(
                http, self.store.coordination_handoff_receiver(row["id"]), prompt), legacy_id)
            broker_dir = service.root / row["id"] / "broker"
            broker_dir.mkdir(parents=True)
            (broker_dir / "token").write_text("t" * 48)
            service.runner.gate.return_value = {"state": "open", "workspace": row["workspace"]}
            bead = {"assignee": "bob", "status": "in_progress", "dependencies": []}
            with (patch.object(service, "_source", return_value=("watchtower", bead, {})),
                  patch.object(service, "_recipient_live", return_value=True),
                  patch.object(service, "_recipient_session_live", return_value=True),
                  patch.object(service, "_existing_worker", return_value=worker),
                  patch.object(service, "_ensure_broker")):
                service.tick()
                service.tick()
            receipt = self.store.coordination_handoff_receiver(row["id"])
            self.assertEqual((receipt["prompt_state"], receipt["prompt_input_id"]),
                             ("submitted", legacy_id))
            inbox = http.get(worker.endpoint + "/api/session/" + session + "/inbox")
            inbox.raise_for_status()
            self.assertEqual(sum(item.get("payload", {}).get("text") == prompt
                                 for item in inbox.json()["data"]), 1)
            status, view = self.call("GET", "/api/v1/coordination/delegations/" + row["id"],
                                     sender["sessionToken"])
            self.assertEqual((status, view["errorCode"]), (200, None))

    def test_offer_is_fenced_idempotent_and_acceptance_fails_closed(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        status, offered = self.offer(sender, receiver)
        self.assertEqual((status, offered["state"], offered["created"]), (201, "proposed", True))
        self.assertEqual(self.offer(sender, receiver)[0], 200)
        self.assertEqual(self.offer(sender, receiver, ref="another")[1]["code"], "BEAD_DELEGATION_BUSY")
        path = f'/api/v1/coordination/delegations/{offered["delegationId"]}'
        self.assertEqual(self.call("POST", path + "/accept", receiver["sessionToken"])[1]["code"],
                         "UNSUPPORTED_RUNTIME")
        self.assertEqual(self.call("GET", path, sender["sessionToken"])[1]["state"], "proposed")
        self.assertEqual(self.call("POST", path + "/decline", sender["sessionToken"])[0], 403)
        self.assertEqual(self.call("POST", path + "/decline", receiver["sessionToken"])[1]["state"],
                         "declined")
        self.assertEqual(self.offer(sender, receiver, ref="another")[0], 201)

    def test_self_reported_pause_capability_cannot_authorize_handoff(self):
        _, sender = self.call("POST", "/api/v1/coordination/sessions", PRINCIPAL_TOKEN, {
            "schemaVersion": 1, "instanceId": "opencode:sender", "runtime": "opencode",
            "model": {"provider": "openai", "id": "example-model"},
            "repository": "yalt/watchtower",
            "capabilities": {"runtimeVersion": "2.0.32", "supportsSafePause": True}})
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        path = f'/api/v1/coordination/delegations/{offered["delegationId"]}'
        status, response = self.call("POST", path + "/accept", receiver["sessionToken"])
        self.assertEqual((status, response["code"]), (409, "UNSUPPORTED_RUNTIME"))
        self.assertEqual(self.store.coordination_delegation(offered["delegationId"])["state"], "proposed")
        self.assertEqual(self.bead["assignee"], "alice")

    def test_recipient_disconnect_during_worker_start_never_opens_held_gate(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        delegation_id = offered["delegationId"]
        self.store.coordination_delegation_transition(
            delegation_id, receiver["sessionId"], "accepted", clock=lambda: self.now[0])
        self.store.coordination_delegation_stage(
            delegation_id, "accepted", "preparing", workspace=self.tmp.name,
            clock=lambda: self.now[0])
        self.store.coordination_delegation_stage(
            delegation_id, "preparing", "committed", clock=lambda: self.now[0])
        self.store.coordination_handoff_receiver_reserve(
            delegation_id, gate_id="recipient-" + delegation_id,
            container_name="fleet-opencode-race", password="x" * 32,
            clock=lambda: self.now[0])
        row = self.store.coordination_delegation(delegation_id)
        runner = MagicMock()
        service = handoff_service.LocalHandoff(
            self.store, runner, Path(self.tmp.name) / "state", image="unused",
            writer_image="unused", plugin_dir=Path(__file__).resolve().parents[2] /
            "adapters/opencode-vapula", model_config={}, clock=lambda: self.now[0])
        service.app = self.app
        bead = {"id": row["bead_id"], "status": "in_progress", "assignee": "bob",
                "dependencies": []}

        def disconnect_during_start(*_):
            self.store.coordination_disconnect(receiver["sessionId"], digest(receiver["sessionToken"]),
                                               clock=lambda: self.now[0])

        with (patch.object(service, "_source", return_value=("watchtower", bead, {})),
              patch.object(service, "_launch_recipient", side_effect=disconnect_during_start)):
            with self.assertRaisesRegex(handoff_service.HandoffFailure, "changed during worker startup"):
                service._advance(row)
        runner.checkpoint.assert_called_once_with("recipient-" + delegation_id)
        runner.activate.assert_not_called()
        self.assertEqual(self.store.coordination_delegation(delegation_id)["state"], "committed")

    def test_interrupted_recipient_prompt_is_visible_and_never_resubmitted(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        delegation_id = offered["delegationId"]
        self.store.coordination_delegation_transition(
            delegation_id, receiver["sessionId"], "accepted", clock=lambda: self.now[0])
        for before, after in (("accepted", "preparing"), ("preparing", "committed"),
                              ("committed", "released")):
            self.store.coordination_delegation_stage(
                delegation_id, before, after, clock=lambda: self.now[0])
        self.store.coordination_handoff_receiver_reserve(
            delegation_id, gate_id="recipient-" + delegation_id,
            container_name="fleet-opencode-prompt", password="x" * 32,
            clock=lambda: self.now[0])
        self.mark_legacy_submitting(delegation_id)
        service = handoff_service.LocalHandoff(
            self.store, MagicMock(), Path(self.tmp.name) / "state", image="unused",
            writer_image="unused", plugin_dir=Path(__file__).resolve().parents[2] /
            "adapters/opencode-vapula", model_config={}, clock=lambda: self.now[0])
        row = self.store.coordination_delegation(delegation_id)
        with sqlite3.connect(self.store.path) as db:
            db.execute("CREATE TRIGGER fail_prompt_error BEFORE UPDATE OF error_code "
                       "ON coordination_delegations BEGIN SELECT RAISE(ABORT, 'simulated crash'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated crash"):
            service._prompt_uncertain(row)
        self.assertEqual(self.store.coordination_handoff_receiver(delegation_id)["prompt_state"],
                         "submitting")
        self.assertEqual(self.store.coordination_delegation(delegation_id)["error_code"], "")
        with sqlite3.connect(self.store.path) as db:
            db.execute("DROP TRIGGER fail_prompt_error")
        with patch("vapula.handoff_service.httpx.Client") as client:
            # No endpoint/worker exists: recovery still publishes the uncertainty.
            service._recover_released_broker(row)
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(delegation_id))
            service._deliver_prompt(row, self.store.coordination_handoff_receiver(delegation_id))
        client.assert_not_called()
        self.assertEqual(self.store.coordination_handoff_receiver(delegation_id)["prompt_state"],
                         "uncertain")
        self.assertEqual(self.store.coordination_delegation(delegation_id)["error_code"],
                         "RECIPIENT_PROMPT_UNCERTAIN")

    def test_existing_origin_checkout_syncs_renamed_directory_entry(self):
        source = Path(self.tmp.name) / "source"
        (source / ".git").mkdir(parents=True)
        state = Path(self.tmp.name) / "state"
        target = state / "cd-restart" / "origin"
        (target / ".git").mkdir(parents=True)
        service = handoff_service.LocalHandoff(
            self.store, MagicMock(), state, image="unused", writer_image="unused",
            plugin_dir=Path(__file__).resolve().parents[2] / "adapters/opencode-vapula",
            model_config={})
        with patch.object(service, "_sync_dir", wraps=service._sync_dir) as sync:
            self.assertEqual(service._workspace({"id": "cd-restart"},
                                                {"workspace": str(source)}), target)
        sync.assert_called_once_with(target.parent)

    def test_existing_broker_token_is_synced_before_recipient_reuse(self):
        state = Path(self.tmp.name) / "state"
        workspace = Path(self.tmp.name) / "recipient-workspace"
        workspace.mkdir()
        broker_dir = state / "cd-restart" / "broker"
        broker_dir.mkdir(parents=True)
        (broker_dir / "token").write_text("t" * 48)
        store, runner = MagicMock(), MagicMock()
        store.coordination_handoff_receiver_reserve.return_value = {
            "container_name": "fleet-existing", "password": "p" * 32}
        runner.gate.return_value = {"database_name": "itest", "bead_id": "itest-1",
                                    "sender": "receiver", "receiver": "sender",
                                    "workspace": str(workspace), "state": "held"}
        service = handoff_service.LocalHandoff(
            store, runner, state, image="unused", writer_image="unused",
            plugin_dir=Path(__file__).resolve().parents[2] / "adapters/opencode-vapula",
            model_config={})
        worker = MagicMock(endpoint="http://127.0.0.1:4096")
        with (patch.object(service, "_sync_dir", wraps=service._sync_dir) as sync,
              patch.object(service, "_ensure_broker"),
              patch.object(service, "_existing_worker", return_value=worker),
              patch("vapula.handoff_service.handoff_opencode.bind_worker",
                    new_callable=AsyncMock, return_value="ses_existing")):
            service._launch_recipient({"id": "cd-restart", "workspace": str(workspace),
                                       "bead_id": "itest-1", "receiver_actor": "receiver",
                                       "sender_actor": "sender"}, "itest")
        self.assertIn(broker_dir, [call.args[0] for call in sync.call_args_list])
        store.coordination_handoff_receiver_started.assert_called_once()

    def test_offer_rejects_untrusted_owner_and_cross_repo_recipient(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        self.bead["assignee"] = "fleet"
        self.assertEqual(self.offer(sender, receiver)[1]["code"], "NOT_BEAD_OWNER")
        self.bead["assignee"] = "alice"
        _, outsider = self.register("outsider", token=OTHER_TOKEN, repo="other/project")
        self.assertEqual(self.offer(sender, outsider)[1]["code"], "RECIPIENT_UNAVAILABLE")

    def test_concurrent_offers_reserve_one_bead_and_survive_store_reopen(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        results = []
        workers = [threading.Thread(target=lambda ref=ref: results.append(self.offer(sender, receiver, ref)))
                   for ref in ("race-1", "race-2")]
        for worker in workers:
            worker.start()
        # Only a guard against a hang: the offers are serialised by BEGIN IMMEDIATE,
        # and each commits with synchronous=FULL, an fsync that a loaded CI disk can
        # stretch to seconds. The budget outlasts the Store's 30 s busy timeout, so a
        # stuck lock fails as the Store's own error, not as a slow thread.
        deadline = time.monotonic() + 60
        for worker in workers:
            worker.join(max(0, deadline - time.monotonic()))
            self.assertFalse(worker.is_alive())
        self.assertEqual(sorted(status for status, _ in results), [201, 409])
        created = next(body for status, body in results if status == 201)
        reopened = Store(self.store.path)
        try:
            self.assertEqual(reopened.coordination_delegation(created["delegationId"])["state"], "proposed")
        finally:
            reopened.close()

    def test_disconnected_recipient_and_expired_offer_never_transfer_owner(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        path = f'/api/v1/coordination/delegations/{offered["delegationId"]}'
        self.assertEqual(self.call("DELETE", f'/api/v1/coordination/sessions/{receiver["sessionId"]}',
                                   receiver["sessionToken"])[0], 200)
        self.assertEqual(self.call("POST", path + "/accept", receiver["sessionToken"])[0], 401)
        self.now[0] += 901
        _, fresh = self.register("fresh")
        self.assertEqual(self.call("GET", path, fresh["sessionToken"])[0], 404)
        self.assertEqual(self.store.coordination_delegation(offered["delegationId"],
                                                            clock=lambda: self.now[0])["state"], "expired")
        self.assertEqual(self.bead["assignee"], "alice")

    def test_expired_offer_retry_returns_expired_state(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        self.now[0] += 901
        _, reconnected = self.register("sender")
        status, replay = self.offer(reconnected, receiver)
        self.assertEqual((status, replay["delegationId"], replay["state"]),
                         (200, offered["delegationId"], "expired"))

    def test_recipient_retired_between_authentication_and_decline_cannot_change_offer(self):
        _, sender = self.register("sender")
        _, receiver = self.register("receiver", token=PEER_TOKEN)
        _, offered = self.offer(sender, receiver)
        path = f'/api/v1/coordination/delegations/{offered["delegationId"]}'
        original = self.store.coordination_delegation

        def retire_after_lookup(delegation_id, **kwargs):
            row = original(delegation_id, **kwargs)
            self.store.coordination_disconnect(receiver["sessionId"], digest(receiver["sessionToken"]),
                                               clock=lambda: self.now[0])
            return row

        with patch.object(self.store, "coordination_delegation", side_effect=retire_after_lookup):
            self.assertEqual(self.call("POST", path + "/decline", receiver["sessionToken"])[0], 409)
        self.assertEqual(original(offered["delegationId"])["state"], "proposed")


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

    def test_delegation_principal_needs_a_unique_trusted_beads_actor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"password_scrypt": "x:y"}))
            with patch.object(coordtoken.apitoken, "_agent_ids", return_value=set()), redirect_stdout(StringIO()):
                with self.assertRaisesRegex(SystemExit, "trusted beads_actor"):
                    coordtoken.main(["sender", "--repo", "owner/*", "--scope", "register",
                                     "--scope", "delegate:offer"], path=path)
                coordtoken.main(["sender", "--repo", "owner/*", "--scope", "register",
                                 "--scope", "delegate:offer", "--beads-actor", "agent-sender"], path=path)
                with self.assertRaisesRegex(SystemExit, "trusted beads_actor"):
                    coordtoken.main(["claimer", "--repo", "owner/*", "--scope", "register",
                                     "--scope", "beads:claim"], path=path)
                coordtoken.main(["claimer", "--repo", "owner/*", "--scope", "register",
                                 "--scope", "beads:claim", "--beads-actor", "agent-claimer"], path=path)
            loaded = config.load(path, agent_ids=set())
            self.assertEqual({p.beads_actor for p in loaded.coordination.principals},
                             {"agent-sender", "agent-claimer"})
            raw = json.loads(path.read_text())
            raw["coordination"]["principals"].append({**raw["coordination"]["principals"][0],
                                                           "id": "other", "token_sha256": digest(OTHER_TOKEN)})
            path.write_text(json.dumps(raw))
            with self.assertRaisesRegex(config.ConfigError, "duplicate coordination beads_actor"):
                config.load(path, agent_ids=set())


if __name__ == "__main__":
    unittest.main()
