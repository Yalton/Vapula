"""Owner approvals, owner side: the Inbox lists queued questions and takes the answers."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet import broker_client
from vapula import config, server
from vapula.config import Config, Contact
from vapula.store import Store

SESSION = {"id": "cs-a", "instance_id": "inst-a", "principal_id": "claude", "repo": "o/r"}


def question(title="Keep the flash?", **extra):
    return {"title": title, "body": ["Look at the hit."],
            "options": [{"key": "keep", "label": "Keep", "rec": True},
                        {"key": "tone", "label": "Tone down"}], **extra}


class OwnerApprovalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(temp.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(temp.name) / "m.db")
        cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",),
                     config.hash_password("pw"), 2)
        self.now = [500.0]
        self.app = server.App(cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None,
                              coord_clock=lambda: self.now[0])
        status, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def call(self, method, path, body=None, auth=True):
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Cookie"] = self.cookie
        return self.app.handle(method, path, headers, json.dumps(body).encode() if body is not None else b"")

    def json(self, method, path, body=None, auth=True):
        status, _, payload = self.call(method, path, body, auth)
        return status, json.loads(payload or b"null")

    def ask(self, items, ref):
        return self.store.approval_create(SESSION, items, client_ref=ref, label="combat-pass", at=100.0)[1]

    def test_inbox_lists_open_batches_and_recent_answers(self):
        image = self.store.approval_add_image("claude", b"png", "the hit", at=90.0)
        batch = self.ask([question(images=[image], hands=True), question("Second?")], "a")
        done = self.ask([question("Done?")], "b")
        self.store.approval_answer(done["items"][0]["id"], answer="keep", at=200.0)
        self.store.approval_acted(done["items"][0]["id"], "claude", "o/r", "kept it", at=210.0)
        status, body = self.json("GET", "/api/inbox")
        self.assertEqual((status, body["items"]), (200, []))
        (shown,) = body["approvals"]["open"]
        self.assertEqual((shown["id"], shown["repo"], shown["session_label"]), (batch["id"], "o/r", "combat-pass"))
        first = shown["items"][0]
        self.assertEqual((first["title"], first["hands"], first["answer"], first["note"], first["acted"]),
                         ("Keep the flash?", True, "", "", None))
        self.assertEqual(first["options"][0], {"key": "keep", "label": "Keep", "rec": True})
        self.assertEqual(first["images"], [{"id": image, "alt": "the hit"}])
        (answered,) = body["approvals"]["answered"]
        self.assertEqual((answered["title"], answered["answer"], answered["acted"], answered["repo"],
                          answered["session_label"]), ("Done?", "keep", "kept it", "o/r", "combat-pass"))

    def test_owner_answers_changes_clears_and_is_refused_after_the_agent_acted(self):
        batch = self.ask([question()], "a")
        item = batch["items"][0]["id"]
        path = f"/api/approvals/items/{item}/answer"
        self.assertEqual(self.json("POST", path, {"answer": "keep"}, auth=False)[0], 401)
        self.assertEqual(self.json("POST", path, {"answer": "keep"}), (200, {"ok": True}))
        self.assertEqual(self.json("POST", path, {"note": " but softer "})[0], 200)
        read = self.store.approval_batch(batch["id"])
        self.assertEqual((read["items"][0]["answer"], read["items"][0]["note"], read["notify_due_at"]),
                         ("keep", "but softer", 560.0))
        self.assertEqual(self.json("POST", path, {"answer": ""})[0], 200)
        self.assertEqual(self.store.approval_batch(batch["id"])["items"][0]["answer"], "")
        self.assertEqual(self.json("POST", path, {"dismissed": True})[0], 200)
        dismissed = self.json("GET", "/api/inbox")[1]["approvals"]["answered"][0]
        self.assertEqual((dismissed["dismissed"], dismissed["note"]), (True, ""))
        self.assertEqual(self.json("POST", path, {"dismissed": False})[0], 200)
        self.assertFalse(self.store.approval_batch(batch["id"])["items"][0]["dismissed"])
        for bad in ({}, {"answer": 3}, {"answer": "nope"}, {"other": "x"}, {"note": "n" * 4001}, [],
                    {"dismissed": "yes"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.json("POST", path, bad)[0], 400)
        self.assertEqual(self.json("POST", "/api/approvals/items/ai-00/answer", {"answer": "keep"})[0], 404)
        self.store.approval_acted(item, "claude", "o/r", "done", at=600.0)
        self.assertEqual(self.json("POST", path, {"answer": "tone"})[0], 409)

    def test_images_are_served_to_the_owner_only(self):
        image = self.store.approval_add_image("claude", b"png-bytes", "", at=90.0)
        loose = self.store.approval_add_image("claude", b"other", "", at=90.0)
        self.ask([question(images=[image])], "a")
        self.assertEqual(self.call("GET", f"/api/approvals/images/{image}", auth=False)[0], 401)
        status, headers, payload = self.call("GET", f"/api/approvals/images/{image}")
        self.assertEqual((status, headers["Content-Type"], payload), (200, "image/png", b"png-bytes"))
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(self.call("GET", f"/api/approvals/images/{loose}")[0], 404)


if __name__ == "__main__":
    unittest.main()
