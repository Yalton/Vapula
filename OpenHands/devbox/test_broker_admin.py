"""Admin protocol tests for the fleet credential broker."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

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
            "requests": 0, "denied": 0, "budget": 100, "active": 0}}})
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


if __name__ == "__main__":
    unittest.main()
