"""Owner approvals: the asking session is mailed once its batch is answered, and only told to look."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from vapula import approvals, config, server
from vapula.config import Config, CoordinationConfig, CoordinationPrincipal
from vapula.store import Store

CLAUDE, CODEX = "claude-token", "codex-token"
ROOT = "/api/v1/coordination/approvals"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class NoticeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "vapula.db")
        self.addCleanup(self.store.close)
        self.now = [1000.0]
        scopes = ("register", "discover", "message")
        cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 10 ** 6, (
            CoordinationPrincipal("claude-code", digest(CLAUDE), ("yalt/*",), scopes),
            CoordinationPrincipal("codex", digest(CODEX), ("yalt/*",), scopes))))
        self.app = server.App(cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None,
                              resolve_coord_repo=lambda repo: repo, coord_clock=lambda: self.now[0])

    def call(self, method, path, token, body=None):
        headers = {"Content-Type": "application/json", "Host": "127.0.0.1", "Authorization": f"Bearer {token}"}
        status, _, result = self.app.handle(method, path, headers, json.dumps(body).encode() if body is not None else b"")
        return status, json.loads(result)

    def session(self, token=CLAUDE, instance="one", repo="yalt/sundering"):
        status, body = self.call("POST", "/api/v1/coordination/sessions", token, {
            "schemaVersion": 1, "instanceId": instance, "runtime": "claude-code", "repository": repo,
            "model": {"provider": "anthropic", "id": "example"}, "capabilities": {}})
        self.assertEqual(status, 201, body)
        return body

    def ask(self, me, count=2, ref="a"):
        items = [{"title": f"Q{n}", "options": [{"key": "y", "label": "Yes"}, {"key": "n", "label": "No"}]}
                 for n in range(count)]
        return self.call("POST", ROOT, me["sessionToken"], {"clientRef": ref, "items": items})[1]

    def inbox(self, me):
        return self.call("GET", "/api/v1/coordination/inbox", me["sessionToken"])[1]["messages"]

    def test_one_mail_after_the_whole_batch_and_it_holds_no_answer(self):
        me, bystander = self.session(), self.session(instance="two")
        made = self.ask(me)
        self.store.approval_answer(made["items"][0], answer="y", at=1010.0)
        self.assertEqual(self.store.approval_send_notices(5000.0), [])
        self.store.approval_answer(made["items"][1], answer="n", note="secret reason", at=1020.0)
        self.assertEqual(self.store.approval_send_notices(1079.0), [])
        ((batch_id, message_id),) = self.store.approval_send_notices(1080.0)
        self.assertEqual(batch_id, made["id"])
        (mail,) = self.inbox(me)
        self.assertEqual((mail["messageId"], mail["from"]), (message_id, {"agentId": "vapula:owner", "sessionId": None}))
        self.assertIn(f"answered all 2 questions in your approval batch {made['id']}", mail["body"])
        self.assertIn("check_answers", mail["body"])
        self.assertNotIn("secret reason", mail["body"])
        self.assertEqual(self.inbox(bystander), [])
        self.assertEqual(self.store.approval_send_notices(9000.0), [])

    def test_a_changed_answer_sends_one_more_until_the_agent_has_acted(self):
        me = self.session()
        made = self.ask(me, count=1)
        self.store.approval_answer(made["items"][0], answer="y", at=1010.0)
        self.store.approval_send_notices(1070.0)
        self.store.approval_answer(made["items"][0], answer="n", at=1100.0)
        self.assertEqual(len(self.store.approval_send_notices(1160.0)), 1)
        bodies = [mail["body"] for mail in self.inbox(me)]
        self.assertEqual(len(bodies), 2)
        self.assertIn("answered your approval batch", bodies[0])
        self.assertIn("changed an answer in your approval batch", bodies[1])

    def test_the_notice_follows_the_harness_to_its_new_session_id(self):
        old = self.session()
        made = self.ask(old, count=1)
        new = self.session()  # the same instance registers again and gets a new session id
        self.assertNotEqual(old["sessionId"], new["sessionId"])
        self.store.approval_answer(made["items"][0], answer="y", at=1010.0)
        self.assertEqual(len(self.store.approval_send_notices(1070.0)), 1)
        self.assertEqual(len(self.inbox(new)), 1)

    def test_no_live_session_means_no_mail_and_the_answers_still_wait(self):
        me = self.session()
        made = self.ask(me, count=1)
        other_agent, other_instance = self.session(CODEX, "one"), self.session(instance="two")
        self.call("DELETE", f"/api/v1/coordination/sessions/{me['sessionId']}", me["sessionToken"])
        self.store.approval_answer(made["items"][0], answer="y", at=1010.0)
        self.assertEqual(self.store.approval_send_notices(1070.0), [(made["id"], None)])
        self.assertEqual(self.inbox(other_agent) + self.inbox(other_instance), [])
        self.assertEqual(self.store.approval_send_notices(9000.0), [])
        status, batch = self.call("GET", f"{ROOT}/{made['id']}", other_instance["sessionToken"])
        self.assertEqual((status, batch["items"][0]["answer"]), (200, "y"))

    def test_withdrawn_batches_send_nothing(self):
        me = self.session()
        made = self.ask(me, count=1)
        self.store.approval_answer(made["items"][0], answer="y", at=1010.0)
        self.call("POST", f"{ROOT}/{made['id']}/withdraw", me["sessionToken"], {})
        self.assertEqual(self.store.approval_send_notices(9000.0), [])
        self.assertEqual(self.inbox(me), [])

    def test_no_configured_agent_can_be_the_notice_sender(self):
        self.assertIsNone(config.CLIENT_NAME.fullmatch(approvals.NOTICE_SENDER))


if __name__ == "__main__":
    unittest.main()
