"""Admin protocol tests for the fleet credential broker."""

from __future__ import annotations

import json
import os
import http.server
import socket
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from broker import admin, grants

WORKER = "fleet-worker-0123456789abcdef"


class FakeCredentials:
    def __init__(self, state="ok"):
        self._state = state

    def state(self, provider):
        return self._state

    def status(self):
        return {"claude": {"state": self._state, "window": None, "detail": ""}}


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.table = grants.GrantTable(Path(self.tempdir.name))

    def test_register_revoke_status(self):
        creds = FakeCredentials()
        registered = admin.handle({"op": "register", "worker": WORKER, "provider": "claude",
                                   "token_budget": 10, "deadline_seconds": 60}, self.table, creds)
        self.assertTrue(registered["ok"])
        self.assertEqual(self.table.check(registered["token"]).worker, WORKER)
        self.assertEqual(admin.handle({"op": "revoke", "worker": WORKER}, self.table, creds)["usage"]["worker"], WORKER)
        self.assertEqual(admin.handle({"op": "status"}, self.table, creds)["providers"]["claude"]["state"], "ok")

    def test_usage_reports_live_grants_without_their_tokens(self):
        creds = FakeCredentials()
        token = admin.handle({"op": "register", "worker": WORKER, "provider": "claude",
                              "token_budget": 100, "deadline_seconds": 60}, self.table, creds)["token"]
        self.table.charge(self.table.check(token), 7, 3)
        reply = admin.handle({"op": "usage"}, self.table, creds)
        self.assertEqual(reply, {"ok": True, "grants": {WORKER: {
            "worker": WORKER, "provider": "claude", "input_tokens": 7, "output_tokens": 3,
            "requests": 0, "denied": 0, "budget": 100, "active": 0, "soft_warned": False}}})
        self.assertNotIn(token, json.dumps(reply))
        admin.handle({"op": "revoke", "worker": WORKER}, self.table, creds)
        self.assertEqual(admin.handle({"op": "usage"}, self.table, creds)["grants"], {})

    def test_register_is_refused_when_the_provider_needs_login(self):
        reply = admin.handle({"op": "register", "worker": WORKER, "provider": "claude",
                              "token_budget": 10, "deadline_seconds": 60}, self.table, FakeCredentials("needs-login"))
        self.assertEqual(reply, {"ok": False, "error": "claude needs login"})

    def test_bad_requests_are_errors_not_crashes(self):
        creds = FakeCredentials()
        self.assertFalse(admin.handle({"op": "register", "worker": "../x", "provider": "claude",
                                       "token_budget": 1, "deadline_seconds": 1}, self.table, creds)["ok"])
        self.assertFalse(admin.handle({"op": "explode"}, self.table, creds)["ok"])
        self.assertFalse(admin.handle(["not", "a", "dict"], self.table, creds)["ok"])

    def test_an_unexpected_failure_is_a_redacted_error_reply(self):
        class Broken(FakeCredentials):
            def status(self):
                raise OSError("network down near Bearer sk-ant-oat01-SECRET")
        reply = admin.handle({"op": "status"}, self.table, Broken())
        self.assertFalse(reply["ok"])
        self.assertIn("OSError", reply["error"])
        self.assertNotIn("sk-ant-oat01-SECRET", reply["error"])

    def test_socket_is_private_and_speaks_json_lines(self):
        path = Path(self.tempdir.name) / "admin.sock"
        server = admin.serve(path, self.table, FakeCredentials())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
            client.sendall(b'{"op": "status"}\n')
            reply = json.loads(client.makefile().readline())
        self.assertTrue(reply["ok"])


TOKEN = "sk-ant-oat01-SECRETTOKEN"
LISTING = {"data": [
    {"id": "claude-fable-5-1", "display_name": "Claude Fable 5.1", "type": "model"},
    {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "created_at": "x"},
    {"id": "claude-sonnet-5-5", "display_name": "Claude Sonnet 5.5"},
    {"id": "claude-haiku-4-5-20251001"},
    {"id": "gpt-5.6-terra", "display_name": "GPT"},
]}
# The ChatGPT backend's codex listing (vap-a677): only "list" models are offered.
CODEX_LISTING = {"models": [
    {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1-Sol", "visibility": "list"},
    {"slug": "gpt-reserve", "display_name": "GPT-Reserve", "visibility": "hide"},
    {"slug": "gpt-5.6-terra", "display_name": "GPT-5.6-Terra", "visibility": "list"},
    {"slug": "codex-auto-review", "display_name": "Codex Auto Review", "visibility": "list"},
    {"slug": "gpt-5.6-luna", "visibility": "list"},
]}


class ModelsCredentials(FakeCredentials):
    def __init__(self):
        super().__init__()
        self.refreshed = []

    def headers(self, provider):
        return {"Authorization": f"Bearer {TOKEN if not self.refreshed else 'fresh'}"}

    def refresh(self, provider, stale_token=None):
        self.refreshed.append(stale_token)


class ModelsOpTests(unittest.TestCase):
    def setUp(self):
        test = self
        self.seen, self.statuses, self.reply = [], [200], LISTING

        class Upstream(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.seen.append((self.path, dict(self.headers)))
                status = test.statuses.pop(0) if len(test.statuses) > 1 else test.statuses[0]
                reply = CODEX_LISTING if self.path.startswith("/backend-api/codex/") else test.reply
                payload = json.dumps(reply if status == 200 else
                                     {"error": f"bad Bearer {TOKEN}"}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        self.url = f"http://127.0.0.1:{upstream.server_address[1]}"
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.table = grants.GrantTable(Path(self.tempdir.name))
        self.creds = ModelsCredentials()

    def models(self, provider="claude", upstream=None, creds=None):
        with patch.object(admin, "CODEX_MODELS_URL", f"{self.url}/backend-api/codex/models?client_version=1.0.0"):
            return admin.handle({"op": "models", "provider": provider}, self.table, creds or self.creds,
                                upstream or self.url)

    def test_lists_allowed_claude_models_in_order_with_injected_credentials(self):
        reply = self.models()
        self.assertEqual(reply, {"ok": True, "models": [
            {"id": "claude-fable-5-1", "name": "Claude Fable 5.1"},
            {"id": "claude-opus-5-5", "name": "Claude Opus 5.5"},
            {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5"},
            {"id": "claude-haiku-4-5-20251001", "name": "claude-haiku-4-5-20251001"}]})
        path, headers = self.seen[0]
        self.assertEqual(path, "/v1/models?limit=100")
        self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual(headers["anthropic-beta"], "oauth-2025-04-20")
        self.assertNotIn(TOKEN, json.dumps(reply))

    def test_only_claude_and_codex_are_listed(self):
        for provider in ("frontier", "local", None):
            self.assertEqual(self.models(provider)["ok"], False)
        self.assertEqual(self.seen, [])

    def test_lists_visible_codex_models_from_the_chatgpt_backend(self):
        reply = self.models("codex")
        self.assertEqual(reply, {"ok": True, "models": [
            {"id": "gpt-6.1-sol", "name": "GPT-6.1-Sol"},
            {"id": "gpt-5.6-terra", "name": "GPT-5.6-Terra"},
            {"id": "gpt-5.6-luna", "name": "gpt-5.6-luna"}]})
        path, headers = self.seen[0]
        self.assertEqual(path, "/backend-api/codex/models?client_version=1.0.0")
        self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn(TOKEN, json.dumps(reply))

    def test_a_codex_401_refreshes_once_and_retries(self):
        self.statuses = [401, 200]
        self.assertTrue(self.models("codex")["ok"])
        self.assertEqual(self.creds.refreshed, [TOKEN])

    def test_a_401_refreshes_once_and_retries(self):
        self.statuses = [401, 200]
        self.assertTrue(self.models()["ok"])
        self.assertEqual(self.creds.refreshed, [TOKEN])
        self.assertEqual(self.seen[1][1]["Authorization"], "Bearer fresh")

    def test_an_upstream_error_never_carries_the_token(self):
        self.statuses = [500]
        reply = self.models()
        self.assertEqual(reply, {"ok": False, "error": "upstream returned 500"})
        self.statuses = [401]
        self.assertEqual(self.models(creds=ModelsCredentials())["ok"], False)
        self.assertNotIn(TOKEN, json.dumps(reply))

    def test_an_unreachable_upstream_is_a_redacted_error(self):
        reply = self.models(upstream="http://127.0.0.1:1")
        self.assertFalse(reply["ok"])
        self.assertNotIn(TOKEN, json.dumps(reply))

    def test_a_malformed_listing_is_an_error(self):
        self.reply = {"nope": 1}
        self.assertEqual(self.models(), {"ok": False, "error": "no model list in the reply"})

    def test_a_missing_upstream_is_an_error(self):
        self.assertEqual(admin.handle({"op": "models", "provider": "claude"}, self.table, self.creds),
                         {"ok": False, "error": "no upstream configured"})


if __name__ == "__main__":
    unittest.main()
