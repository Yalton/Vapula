"""Owner approvals, agent side: a session queues questions with pictures and reads the answers."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image

from vapula import server
from vapula.config import Config, CoordinationConfig, CoordinationPrincipal
from vapula.store import Store

CLAUDE, CODEX, MUTE = "claude-token", "codex-token", "mute-token"
ROOT = "/api/v1/coordination/approvals"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def png(size=(320, 200)):
    output = BytesIO()
    Image.new("RGB", size, "blue").save(output, format="PNG")
    return output.getvalue()


def question(title="Keep the flash?", **extra):
    return {"title": title, "body": ["Look at the hit."],
            "options": [{"key": "keep", "label": "Keep", "rec": True},
                        {"key": "tone", "label": "Tone down"}], **extra}


class ApprovalApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "vapula.db")
        self.addCleanup(self.store.close)
        self.now = [1000.0]
        scopes = ("register", "discover", "message")
        cfg = Config((), (), "x:y", 2, coordination=CoordinationConfig(True, 10, 30, (
            CoordinationPrincipal("claude-code", digest(CLAUDE), ("yalt/*",), scopes + ("message:any-repo",)),
            CoordinationPrincipal("codex", digest(CODEX), ("yalt/*",), scopes),
            CoordinationPrincipal("mute", digest(MUTE), ("yalt/*",), ("register",)),
        )))
        self.app = server.App(cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None,
                              resolve_coord_repo=lambda repo: repo, coord_clock=lambda: self.now[0])

    def raw(self, method, path, token=None, body=b"", content_type="application/json"):
        headers = {"Content-Type": content_type, "Host": "127.0.0.1"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        refused = self.app.precheck(method, path, headers)  # serve() asks this before reading a body
        status, _, result = refused or self.app.handle(method, path, headers, body)
        return status, json.loads(result)

    def call(self, method, path, token=None, body=None):
        return self.raw(method, path, token, json.dumps(body).encode() if body is not None else b"")

    def session(self, token=CLAUDE, instance="one", repo="yalt/sundering"):
        payload = {"schemaVersion": 1, "instanceId": instance, "runtime": "claude-code",
                   "model": {"provider": "anthropic", "id": "example"}, "capabilities": {}}
        if repo:
            payload["repository"] = repo
        status, body = self.call("POST", "/api/v1/coordination/sessions", token, payload)
        self.assertEqual(status, 201, body)
        return body

    def test_submit_with_a_picture_then_read_act_and_withdraw(self):
        me = self.session()
        token = me["sessionToken"]
        status, image = self.raw("POST", f"{ROOT}/images?alt=the%20hit%20flash", token, png(), "image/png")
        self.assertEqual(status, 201, image)
        status, made = self.call("POST", ROOT, token, {
            "clientRef": "combat-1", "label": "combat-pass",
            "items": [question(images=[image["id"]], hands=True), question("Second?")]})
        self.assertEqual(status, 201, made)
        self.assertEqual(len(made["items"]), 2)
        self.assertEqual(self.call("POST", ROOT, token, {
            "clientRef": "combat-1", "items": [question()]}), (200, made))

        first = made["items"][0]
        self.store.approval_answer(first, answer="keep", note="obviously", at=1001.0)
        status, batch = self.call("GET", f"{ROOT}/{made['id']}", token)
        self.assertEqual(status, 200)
        self.assertEqual((batch["id"], batch["repository"], batch["label"], batch["answered"]),
                         (made["id"], "yalt/sundering", "combat-pass", False))
        item = batch["items"][0]
        self.assertEqual((item["id"], item["title"], item["answer"], item["answerLabel"], item["note"],
                          item["hands"], item["acted"]),
                         (first, "Keep the flash?", "keep", "Keep", "obviously", True, None))
        self.assertEqual(item["images"], [{"id": image["id"], "alt": "the hit flash"}])
        self.assertEqual(batch["items"][1]["answer"], None)

        self.assertEqual(self.call("POST", f"{ROOT}/items/{first}/acted", token, {"text": "kept it"})[0], 200)
        self.assertEqual(self.call("POST", f"{ROOT}/items/{first}/acted", token, {"text": ""})[0], 400)
        self.assertEqual(self.call("GET", f"{ROOT}/{made['id']}", token)[1]["items"][0]["acted"], "kept it")
        status, listed = self.call("GET", ROOT, token)
        self.assertEqual((status, [b["id"] for b in listed["batches"]]), (200, [made["id"]]))
        self.assertEqual(self.call("POST", f"{ROOT}/{made['id']}/withdraw", token, {})[0], 200)
        self.assertEqual(self.call("GET", ROOT, token)[1]["batches"], [])
        self.assertEqual(self.call("POST", f"{ROOT}/{made['id']}/withdraw", token, {})[0], 404)

    def test_default_label_is_runtime_and_short_session_hex(self):
        me = self.session()
        _, made = self.call("POST", ROOT, me["sessionToken"], {"clientRef": "a", "items": [question()]})
        label = self.call("GET", f"{ROOT}/{made['id']}", me["sessionToken"])[1]["label"]
        self.assertEqual(label, f"claude-code-{me['sessionId'][3:7]}")

    def test_a_later_session_of_the_same_agent_and_repository_reads_it_and_others_do_not(self):
        first = self.session()
        _, made = self.call("POST", ROOT, first["sessionToken"], {"clientRef": "a", "items": [question()]})
        later = self.session(instance="two")
        self.assertEqual(self.call("GET", f"{ROOT}/{made['id']}", later["sessionToken"])[0], 200)
        elsewhere = self.session(instance="three", repo="yalt/other")
        nowhere = self.session(instance="four", repo=None)
        codex = self.session(CODEX, "five")
        for other in (elsewhere, nowhere, codex):
            token = other["sessionToken"]
            self.assertEqual(self.call("GET", f"{ROOT}/{made['id']}", token)[0], 404)
            self.assertEqual(self.call("GET", ROOT, token)[1]["batches"], [])
            self.assertEqual(self.call("POST", f"{ROOT}/items/{made['items'][0]}/acted", token,
                                       {"text": "x"})[0], 404)
            self.assertEqual(self.call("POST", f"{ROOT}/{made['id']}/withdraw", token, {})[0], 404)

    def test_a_session_with_no_repository_may_ask(self):
        nowhere = self.session(repo=None)
        status, made = self.call("POST", ROOT, nowhere["sessionToken"], {"clientRef": "a", "items": [question()]})
        self.assertEqual(status, 201, made)
        self.assertIsNone(self.call("GET", f"{ROOT}/{made['id']}", nowhere["sessionToken"])[1]["repository"])

    def test_refusals(self):
        token = self.session()["sessionToken"]
        mute = self.session(MUTE, "m")["sessionToken"]
        image_path = f"{ROOT}/images"
        self.assertEqual(self.raw("POST", image_path, None, png(), "image/png")[0], 401)
        self.assertEqual(self.raw("POST", image_path, "vcs_wrong", png(), "image/png")[0], 401)
        self.assertEqual(self.raw("POST", image_path, mute, png(), "image/png")[0], 403)
        self.assertEqual(self.raw("POST", image_path, token, png(), "application/json")[0], 415)
        self.assertEqual(self.raw("POST", image_path, token, b"not a png", "image/png")[0], 400)
        jpeg = BytesIO()
        Image.new("RGB", (10, 10)).save(jpeg, format="JPEG")
        self.assertEqual(self.raw("POST", image_path, token, jpeg.getvalue(), "image/png")[0], 400)
        self.assertEqual(self.raw("POST", f"{image_path}?alt={'a' * 301}", token, png(), "image/png")[0], 400)
        self.assertEqual(self.call("POST", ROOT, mute, {"clientRef": "a", "items": [question()]})[0], 403)
        self.assertEqual(self.call("POST", ROOT, None, {"clientRef": "a", "items": [question()]})[0], 401)
        for body in ({"items": [question()]}, {"clientRef": "a", "items": []}, {"clientRef": "a"}, [],
                     {"clientRef": "a", "items": [question(images=["am-nope"])]},
                     {"clientRef": "a", "items": [question()], "extra": 1}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", ROOT, token, body)[0], 400)
        self.assertEqual(self.raw("POST", ROOT, token, b"{", "application/json")[0], 400)
        self.assertEqual(self.call("GET", f"{ROOT}/ab-000000", token)[0], 404)

    def test_upload_route_alone_gets_the_larger_body_limit(self):
        self.assertEqual(server.request_limit("POST", f"{ROOT}/images?alt=x"), 4 * 1024 * 1024)
        self.assertEqual(server.request_limit("POST", ROOT), server.MAX_BODY)
        self.assertEqual(server.request_limit("GET", f"{ROOT}/images"), server.MAX_BODY)


if __name__ == "__main__":
    unittest.main()
