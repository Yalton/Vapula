"""Messenger HTTP API, tested through App.handle without sockets."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent))
from messenger import config, server
from messenger.config import Config, Contact
from messenger.store import Store


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                           Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                          ("o/r",), config.hash_password("pw"), 2)
        self.engine = MagicMock()
        self.engine.post_message.return_value = "delivered"
        self.wake = threading.Event()
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None)
        status, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def tearDown(self):
        self.dir.cleanup()

    def call(self, method, path, body=None, auth=True):
        headers = {"Cookie": self.cookie} if auth else {}
        raw = json.dumps(body).encode() if body is not None else b""
        status, out_headers, payload = self.app.handle(method, path, headers, raw)
        return status, out_headers, payload

    def json(self, method, path, body=None):
        status, _, payload = self.call(method, path, body)
        return status, json.loads(payload or b"null")

    def test_login_required_and_cookie_is_strict(self):
        status, _, _ = self.call("GET", "/api/contacts", auth=False)
        self.assertEqual(status, 401)
        bad, _, _ = self.call("POST", "/login", {"password": "nope"}, auth=False)
        self.assertEqual(bad, 401)
        _, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_contacts_listing(self):
        status, body = self.json("GET", "/api/contacts")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in body], ["local", "frontier"])

    def test_create_direct_thread_wakes_engine(self):
        status, body = self.json("POST", "/api/contacts/local/threads", {"repo": "o/r", "instruction": "do X"})
        self.assertEqual(status, 201)
        self.assertEqual(body["state"], "queued")
        self.assertTrue(self.wake.is_set())

    def test_create_rejects_bad_requests(self):
        cases = [("/api/contacts/frontier/threads", {"repo": "o/r", "instruction": "x"}, 403),
                 ("/api/contacts/local/threads", {"repo": "evil/repo", "instruction": "x"}, 403),
                 ("/api/contacts/local/threads", {"repo": "o/r", "instruction": ""}, 400),
                 ("/api/contacts/nobody/threads", {"repo": "o/r", "instruction": "x"}, 404)]
        for path, body, expected in cases:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.json("POST", path, body)[0], expected)

    def test_repo_without_write_access_is_rejected(self):
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         can_write=lambda repo: False)
        app.sessions = self.app.sessions
        status, _, _ = app.handle("POST", "/api/contacts/local/threads", {"Cookie": self.cookie},
                                  json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual(status, 403)

    def test_thread_json_never_leaks_worker_secrets(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, container="fleet-direct-a", endpoint="http://127.0.0.1:5", key="SECRETKEY")
        _, body = self.json("GET", f"/api/threads/{tid}")
        _, listing = self.json("GET", "/api/contacts/local/threads")
        for text in (json.dumps(body), json.dumps(listing)):
            self.assertNotIn("SECRETKEY", text)
            self.assertNotIn("127.0.0.1:5", text)
            self.assertNotIn("fleet-direct-a", text)

    def test_ticket_threads_are_readonly(self):
        self.store.upsert_ticket("t-w", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-worker-w", started_at="s", stopped_at=None)
        self.engine.post_message.side_effect = PermissionError("read-only")
        status, body = self.json("GET", "/api/threads/t-w")
        self.assertTrue(body["readonly"])
        self.assertEqual(self.json("POST", "/api/threads/t-w/messages", {"text": "hi"})[0], 403)

    def test_events_paging(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_events(tid, [{"id": "a"}, {"id": "b"}])
        _, body = self.json("GET", f"/api/threads/{tid}/events")
        self.assertEqual([i["event"]["id"] for i in body["items"]], ["a", "b"])
        _, more = self.json("GET", f"/api/threads/{tid}/events?after={body['next']}")
        self.assertEqual(more["items"], [])

    def test_message_and_retry_route_to_engine(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})[0], 202)
        self.engine.post_message.assert_called_once_with(tid, "hi")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/retry")[0], 202)
        self.engine.retry.assert_called_once_with(tid)

    def test_message_returns_engine_result(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.return_value = "queued"
        status, body = self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})
        self.assertEqual((status, body), (202, {"ok": True, "result": "queued"}))

    def test_message_validation_error_is_400(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.engine.post_message.side_effect = ValueError("empty")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": ""})[0], 400)

    def test_unknown_thread_is_404_for_messages_and_retry(self):
        self.assertEqual(self.json("POST", "/api/threads/nope/messages", {"text": "hi"})[0], 404)
        self.assertEqual(self.json("POST", "/api/threads/nope/retry")[0], 404)
        self.engine.post_message.assert_not_called()
        self.engine.retry.assert_not_called()

    def test_static_path_traversal_does_not_escape(self):
        ui = Path(self.dir.name) / "ui"
        ui.mkdir()
        (ui / "index.html").write_bytes(b"<html>INDEX</html>")
        (Path(self.dir.name) / "secret.txt").write_bytes(b"TOPSECRET")
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=ui)
        for path in ("/../../etc/passwd", "/../secret.txt", "/%2e%2e/secret.txt"):
            with self.subTest(path=path):
                status, _, payload = app.handle("GET", path, {}, b"")
                self.assertIn(status, (200, 404))
                self.assertNotIn(b"TOPSECRET", payload)
                self.assertNotIn(b"root:", payload)
                if status == 200:
                    self.assertEqual(payload, b"<html>INDEX</html>")


if __name__ == "__main__":
    unittest.main()
