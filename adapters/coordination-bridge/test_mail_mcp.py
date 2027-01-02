"""vapula-mail MCP server against a fake coordinator that scopes mail like the real one."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import bridge
import hook
import mail_mcp

# Never read the developer's real ~/.config/vapula/client.env.
os.environ["VAPULA_CLIENT_CONFIG"] = "/nonexistent/vapula-tests/client.env"

ME = "cs-aaaa1111aaaa1111aaaa1111"
PEER = "cs-bbbb2222bbbb2222bbbb2222"
PEER2 = "cs-cccc3333cccc3333cccc3333"
FAR = "cs-dddd4444dddd4444dddd4444"
NOWHERE = "cs-eeee5555eeee5555eeee5555"
STRANGER = "cs-ffff6666ffff6666ffff6666"
OWNER = {"claude-code-local", "codex-local"}  # principals with message:any-repo


class Coordinator:
    """Sessions keyed by token, with controller/vapula/server.py's mail rules: the owner's sessions
    (OWNER principals) mail each other in any repository or none; others only within one repository."""

    def __init__(self):
        self.sessions = {
            "tok-me": {"sessionId": ME, "agentId": "claude-code-local", "runtime": "claude-code",
                       "repository": "example-owner/Vapula", "status": "working", "beadId": "vap-1"},
            "tok-peer": {"sessionId": PEER, "agentId": "codex-local", "runtime": "codex",
                         "repository": "example-owner/Vapula", "status": "idle", "beadId": None},
            "tok-peer2": {"sessionId": PEER2, "agentId": "opencode", "runtime": "opencode",
                          "repository": "example-owner/Vapula", "status": "idle", "beadId": None},
            "tok-far": {"sessionId": FAR, "agentId": "codex-local", "runtime": "codex",
                        "repository": "example-owner/watchtower", "status": "idle", "beadId": None},
            "tok-nowhere": {"sessionId": NOWHERE, "agentId": "codex-local", "runtime": "codex",
                            "repository": None, "status": "idle", "beadId": None},
            "tok-stranger": {"sessionId": STRANGER, "agentId": "laptop", "runtime": "opencode",
                             "repository": "example-owner/watchtower", "status": "idle", "beadId": None},
        }
        self.mail, self.refs, self.calls = [], {}, []
        self.images, self.batches = {}, {}  # owner approvals (vap-zm2c)
        self.gone = []  # sessions gone offline lately, newest first; mail to them is held (vap-z4yi)
        self.boxes = ["paperclip-supervisor"]  # standing mailboxes (vap-9z5x)

    def session(self, token):
        return self.sessions.get(token)

    def route(self, method, path, token, body):
        self.calls.append((method, path, token, body))
        me = self.session(token)
        if me is None:
            return 401, {"error": "a valid bearer token is required"}
        if path.split("?")[0] == "/api/v1/coordination/agents":
            live = [dict(s, model={"id": "m"}, mailable=self.mailable(me, s)) for s in self.sessions.values()
                    if s["repository"] or (me["agentId"] in OWNER and s["agentId"] in OWNER)]
            if path.endswith("?recent=1"):
                live += [dict(s, model={"id": "m"}, mailable=True, online=False) for s in self.gone
                         if self.mailable(me, s)]
            return 200, live
        if path == "/api/v1/coordination/mailboxes":
            return 200, {"mailboxes": [{"name": b, "mailable": True} for b in self.boxes]
                         if me["agentId"] in OWNER else []}
        if path == "/api/v1/coordination/messages" and method == "POST" and "mailbox" in body["to"]:
            # A standing mailbox (vap-9z5x): only the owner's sessions mail it.
            if body["to"]["mailbox"] not in self.boxes:
                return 404, {"error": "no standing mailbox"}
            if me["agentId"] not in OWNER:
                return 403, {"error": "it needs message:any-repo"}
            message_id = f"cm-{len(self.mail) + 1:024x}"
            self.mail.append({"messageId": message_id, "to": "box:" + body["to"]["mailbox"], "state": "queued",
                              "from": {"agentId": me["agentId"], "sessionId": me["sessionId"]},
                              "repository": me["repository"], "body": body["body"],
                              "priority": body["priority"], "createdAt": 1793000000.0})
            return 201, {"messageId": message_id, "created": True, "held": False}
        if path == "/api/v1/coordination/messages" and method == "POST":
            if not me["repository"] and me["agentId"] not in OWNER:
                return 403, {"error": "messaging not allowed"}
            if "agentId" in body["to"] and not me["repository"]:
                return 403, {"error": "a session with no repository cannot send repository-wide mail"}
            target = next((s for s in self.sessions.values() if s["sessionId"] == body["to"].get("sessionId")
                           and self.mailable(me, s)), None)
            held = next((s for s in self.gone if s["sessionId"] == body["to"].get("sessionId")
                         and self.mailable(me, s)), None) if target is None else None
            if target is None and held is None:
                return 404, {"error": "recipient unavailable"}
            key = (me["agentId"], body["clientRef"])
            if key in self.refs:
                return 200, {"messageId": self.refs[key], "created": False}
            message_id = f"cm-{len(self.mail) + 1:024x}"
            self.refs[key] = message_id
            to = target["sessionId"] if target else f"p:{held['agentId']}:{held['repository']}"
            self.mail.append({"messageId": message_id, "to": to, "state": "queued",
                              "from": {"agentId": me["agentId"], "sessionId": me["sessionId"]},
                              "repository": me["repository"], "body": body["body"],
                              "priority": body["priority"], "createdAt": 1793000000.0})
            return 201, {"messageId": message_id, "created": True, **({"held": True} if held else {})}
        if path == "/api/v1/coordination/inbox":
            mine = (me["sessionId"], f"p:{me['agentId']}:{me['repository']}")
            return 200, {"messages": [m for m in self.mail if m["to"] in mine and m["state"] == "queued"
                                      and (me["agentId"] in OWNER or m["repository"] == me["repository"])]}
        if path.endswith("/ack") and method == "POST":
            message_id = path.split("/")[-2]
            for m in self.mail:
                if m["messageId"] == message_id and m["to"] in (me["sessionId"], f"p:{me['agentId']}:{me['repository']}"):
                    m["state"] = body["state"]
                    return 200, {"messageId": message_id, "state": body["state"]}
            return 404, {"error": "message unavailable"}
        root = "/api/v1/coordination/approvals"
        if path.split("?")[0] == root + "/images" and method == "POST":
            if not isinstance(body, bytes) or not body.startswith(b"\x89PNG"):
                return 400, {"error": "image is not a valid PNG"}
            image_id = f"am-{len(self.images) + 1:024x}"
            self.images[image_id] = (body, path.partition("?alt=")[2])
            return 201, {"id": image_id}
        if path == root and method == "POST":
            if not all(isinstance(item.get("title"), str) and item["title"] for item in body["items"]):
                return 400, {"error": "title must be non-empty text of at most 200 characters"}
            for batch in self.batches.values():
                if batch["clientRef"] == body["clientRef"]:
                    return 200, {"id": batch["id"], "items": [item["id"] for item in batch["items"]]}
            batch_id = f"ab-{len(self.batches) + 1:024x}"
            items = [dict(item, id=f"ai-{len(self.batches) + 1:012x}{n:012x}", answer=None, answerLabel=None,
                          note="", acted=None) for n, item in enumerate(body["items"])]
            self.batches[batch_id] = {"id": batch_id, "clientRef": body["clientRef"], "label": body.get("label"),
                                      "repository": me["repository"], "withdrawn": False, "answered": False,
                                      "items": items}
            return 201, {"id": batch_id, "items": [item["id"] for item in items]}
        if path == root:
            return 200, {"batches": list(self.batches.values())}
        if path.startswith(root + "/items/") and path.endswith("/acted"):
            for batch in self.batches.values():
                for item in batch["items"]:
                    if item["id"] == path.split("/")[-2]:
                        item["acted"] = body["text"]
                        return 200, {"ok": True}
            return 404, {"error": "not found"}
        if path.startswith(root + "/") and path.endswith("/withdraw") and method == "POST":
            batch = self.batches.get(path.split("/")[-2])
            if batch is None or batch["withdrawn"]:
                return 404, {"error": "not found"}
            batch["withdrawn"] = True
            return 200, {"ok": True}
        if path.startswith(root + "/") and method == "GET":
            batch = self.batches.get(path.rsplit("/", 1)[1])
            return (200, batch) if batch else (404, {"error": "not found"})
        return 404, {"error": "not found"}

    @staticmethod
    def mailable(me, other):
        if me["agentId"] in OWNER and other["agentId"] in OWNER:
            return True
        return bool(me["repository"]) and other["repository"] == me["repository"]


class MailTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_dir = Path(self.temp.name) / "presence"
        self.state_dir.mkdir()
        self.coordinator = coordinator = Coordinator()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def serve(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                if body is not None and self.headers.get("Content-Type") == "application/json":
                    body = json.loads(body)
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                status, reply = coordinator.route(method, self.path, token, body)
                payload = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self.serve("GET")

            def do_POST(self):
                self.serve("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        env = patch.dict(os.environ, {"VAPULA_COORD_STATE_DIR": str(self.state_dir)})
        env.start()
        self.addCleanup(env.stop)
        self.pid = os.getpid()
        self.birth = hook.process_record(self.pid)[1]
        self.mail = self.make_mail()

    def make_mail(self, wait=0.5):
        mail = mail_mcp.Mail(url=f"http://127.0.0.1:{self.server.server_port}", wait=wait)
        mail.harness = ("claude-code", self.pid, self.birth)
        return mail

    def write_state(self, token="tok-me", session=ME, digest="0" * 24, repository="example-owner/Vapula", **extra):
        path = self.state_dir / f"claude-code-{digest}-{self.pid}.json"
        state = {"ownerPid": self.pid, "ownerBirth": self.birth, "runtime": "claude-code",
                 "repository": repository, **extra}
        if token:
            state.update(sessionId=session, sessionToken=token)
        bridge.save_state(path, state)
        return path

    def call(self, name, **arguments):
        result = self.mail.call(name, arguments)
        return result["isError"], result["content"][0]["text"], result.get("structuredContent")

    # Identity ---------------------------------------------------------------

    def test_nearest_harness_ancestor_wins(self):
        table = {500: (400, "b5", "python3"), 400: (300, "b4", "codex"), 300: (1, "b3", "claude")}
        with patch.object(os, "getppid", return_value=500), \
                patch.object(hook, "process_record", side_effect=table.get):
            self.assertEqual(mail_mcp.find_harness(), ("codex", 400, "b4"))
            self.assertEqual(mail_mcp.find_harness("claude-code"), ("claude-code", 300, "b3"))
        with patch.object(os, "getppid", return_value=500), \
                patch.object(hook, "process_record", side_effect={500: (1, "b5", "bash")}.get):
            self.assertIsNone(mail_mcp.find_harness())

    def test_identity_is_the_newest_live_state_of_this_process(self):
        old = self.write_state(token="tok-peer", session=PEER, digest="1" * 24)
        os.utime(old, (time.time() - 60, time.time() - 60))
        self.write_state(digest="2" * 24)
        stopped = self.write_state(token="tok-far", session=FAR, digest="3" * 24)
        stopped.with_suffix(".stop").touch()
        reused = self.state_dir / f"claude-code-{'4' * 24}-{self.pid}.json"
        bridge.save_state(reused, {"ownerPid": self.pid, "ownerBirth": "other", "sessionId": FAR,
                                   "sessionToken": "tok-far"})
        bridge.save_state(self.state_dir / f"codex-{'5' * 24}-{self.pid}.json",
                          {"ownerPid": self.pid, "ownerBirth": self.birth, "sessionId": FAR, "sessionToken": "x"})
        self.assertEqual(self.mail.identity()["sessionId"], ME)

    def test_on_a_claude_code_session_the_newest_state_still_wins_whatever_its_cwd(self):
        old = self.write_state(token="tok-peer", session=PEER, digest="1" * 24, cwd=os.getcwd())
        os.utime(old, (time.time() - 60, time.time() - 60))
        self.write_state(digest="2" * 24, cwd="/somewhere/else")
        with patch.object(hook, "codex_daemon", return_value=False):
            self.assertEqual(self.mail.identity()["sessionId"], ME)

    def test_on_the_codex_daemon_the_thread_in_this_directory_is_used_not_the_newest(self):
        """vap-dz7w: every daemon thread writes state under the daemon's pid."""
        with tempfile.TemporaryDirectory() as mine, tempfile.TemporaryDirectory() as theirs:
            old = self.write_state(digest="1" * 24, cwd=mine)
            os.utime(old, (time.time() - 60, time.time() - 60))
            self.write_state(token="tok-peer", session=PEER, digest="2" * 24, cwd=theirs)
            with patch.object(hook, "codex_daemon", return_value=True), \
                    patch.object(os, "getcwd", return_value=mine):
                self.assertEqual(self.mail.identity()["sessionId"], ME)

    def test_on_the_codex_daemon_an_unmatched_directory_is_refused_not_guessed(self):
        with tempfile.TemporaryDirectory() as here, tempfile.TemporaryDirectory() as shared:
            self.write_state(digest="1" * 24, cwd=shared)
            self.write_state(token="tok-peer", session=PEER, digest="2" * 24, cwd=shared)
            for cwd in (here, shared):  # no thread there; two threads there
                with patch.object(hook, "codex_daemon", return_value=True), \
                        patch.object(os, "getcwd", return_value=cwd):
                    error, text, _ = self.call("inbox")
                self.assertTrue(error)
                self.assertIn("cannot tell which thread", text)

    def test_on_the_codex_daemon_a_single_thread_needs_no_directory_match(self):
        self.write_state(cwd="/somewhere/else")
        with patch.object(hook, "codex_daemon", return_value=True):
            self.assertEqual(self.mail.identity()["sessionId"], ME)

    def test_missing_state_file_is_a_clear_tool_error(self):
        started = time.monotonic()
        error, text, _ = self.call("list_agents")
        self.assertTrue(error)
        self.assertIn("no Vapula presence state", text)
        self.assertIn("SessionStart", text)
        self.assertGreaterEqual(time.monotonic() - started, 0.4)  # it waited for the watcher first

    def test_state_without_a_credential_yet_says_not_connected(self):
        self.write_state(token=None)
        error, text, _ = self.call("inbox")
        self.assertTrue(error)
        self.assertIn("not connected to Vapula yet", text)

    def test_state_written_while_waiting_is_used(self):
        self.mail = self.make_mail(wait=3)
        timer = threading.Timer(0.3, self.write_state)
        timer.start()
        self.addCleanup(timer.cancel)
        error, text, _ = self.call("list_agents")
        self.assertFalse(error, text)

    def test_no_harness_ancestor_is_a_tool_error(self):
        self.mail.harness = None
        with patch.object(mail_mcp, "find_harness", return_value=None):
            error, text, _ = self.call("inbox")
        self.assertTrue(error)
        self.assertIn("not started by Codex, Claude Code or Antigravity", text)

    def test_a_renewed_credential_is_picked_up_and_the_call_retried(self):
        path = self.write_state(token="tok-gone")

        def renew():
            time.sleep(0.2)
            self.write_state(token="tok-me")
        self.mail = self.make_mail(wait=3)
        thread = threading.Thread(target=renew)
        thread.start()
        error, text, _ = self.call("inbox")
        thread.join()
        self.assertFalse(error, text)
        self.assertEqual([c[2] for c in self.coordinator.calls][-2:], ["tok-me", "tok-me"])
        self.assertTrue(path.exists())

    # Tools ------------------------------------------------------------------

    def test_list_agents_gives_short_names_and_marks_this_session(self):
        self.write_state()
        error, text, data = self.call("list_agents")
        self.assertFalse(error, text)
        names = {a["sessionId"]: a["name"] for a in data["agents"]}
        self.assertEqual(names, {ME: "claude-aaaa", PEER: "codex-bbbb", PEER2: "opencode-cccc", FAR: "codex-dddd",
                                 NOWHERE: "codex-eeee"})  # not STRANGER: another repository, not the owner's
        self.assertIn("claude-aaaa (you): claude-code in example-owner/Vapula, working, on vap-1", text)
        self.assertIn("codex-dddd: codex in example-owner/watchtower, idle", text)
        self.assertIn("codex-eeee: codex in no repository, idle", text)
        self.assertEqual([a["you"] for a in data["agents"]], [True, False, False, False, False])

    def test_names_grow_until_unique(self):
        agents = [{"sessionId": "cs-abcd1200", "runtime": "codex"}, {"sessionId": "cs-abcd3400", "runtime": "codex"}]
        self.assertEqual(sorted(mail_mcp.name_agents(agents).values()), ["codex-abcd12", "codex-abcd34"])

    def test_send_by_name_or_session_id_with_an_automatic_client_ref(self):
        self.write_state()
        error, text, data = self.call("send", to="codex-bbbb", body="Can you review?", priority="urgent")
        self.assertFalse(error, text)
        self.assertIn("Sent to codex-bbbb", text)
        error, _, again = self.call("send", to=PEER, body="Second")
        self.assertFalse(error)
        posts = [c[3] for c in self.coordinator.calls if c[1].endswith("/messages")]
        self.assertEqual([p["to"] for p in posts], [{"sessionId": PEER}] * 2)
        self.assertEqual(posts[0]["priority"], "urgent")
        self.assertNotEqual(posts[0]["clientRef"], posts[1]["clientRef"])
        self.assertTrue(posts[0]["clientRef"].startswith("mail-"))
        self.assertEqual(data["clientRef"], posts[0]["clientRef"])

    def test_resending_a_client_ref_does_not_send_twice(self):
        self.write_state()
        self.call("send", to="codex-bbbb", body="Once", client_ref="ref-1")
        error, text, _ = self.call("send", to="codex-bbbb", body="Once", client_ref="ref-1")
        self.assertFalse(error)
        self.assertIn("already sent", text)
        self.assertEqual(len(self.coordinator.mail), 1)

    def test_send_all_reaches_every_other_session_in_this_repository(self):
        self.write_state()
        error, text, data = self.call("send", to="all", body="Heads up", client_ref="b1")
        self.assertFalse(error, text)
        self.assertEqual(sorted(s["sessionId"] for s in data["sent"]), [PEER, PEER2])
        refs = [c[3]["clientRef"] for c in self.coordinator.calls if c[1].endswith("/messages")]
        self.assertEqual(sorted(refs), [f"b1:{PEER}", f"b1:{PEER2}"])
        error, _, _ = self.call("send", to="example-owner/Vapula", body="Heads up", client_ref="b1")
        self.assertEqual(len(self.coordinator.mail), 2)  # the retry matched both earlier sends

    def test_send_to_another_repository_or_to_a_session_without_one(self):
        self.write_state()
        for name, session in (("codex-dddd", FAR), ("codex-eeee", NOWHERE)):
            error, text, data = self.call("send", to=name, body="hi")
            self.assertFalse(error, text)
            self.assertEqual(data["sent"][0]["sessionId"], session)
        self.assertEqual([(m["to"], m["repository"]) for m in self.coordinator.mail],
                         [(FAR, "example-owner/Vapula"), (NOWHERE, "example-owner/Vapula")])

    def test_a_session_without_a_repository_mails_by_name_but_not_all(self):
        self.write_state(token="tok-nowhere", session=NOWHERE, repository=None)
        error, text, data = self.call("list_agents")
        self.assertFalse(error, text)
        self.assertIn("codex-eeee (you): codex in no repository", text)
        self.assertIn("send to all is not available", text)
        self.assertNotIn(STRANGER, [a["sessionId"] for a in data["agents"]])
        error, text, _ = self.call("send", to="claude-aaaa", body="from nowhere")
        self.assertFalse(error, text)
        error, text, _ = self.call("send", to="all", body="everyone")
        self.assertTrue(error)
        self.assertIn("no repository", text)
        self.assertEqual(len(self.coordinator.mail), 1)
        for path in self.state_dir.glob("*.json"):
            path.unlink()
        self.write_state()
        error, text, data = self.call("inbox")
        self.assertEqual([(m["from"], m["body"]) for m in data["messages"]], [("codex-eeee", "from nowhere")])
        self.assertFalse(self.call("ack", message_ids=[data["messages"][0]["messageId"]])[0])

    def test_a_refused_cross_repository_send_explains_who_can_be_reached(self):
        self.write_state()
        # As an older coordinator would list it, without the mailable flag.
        self.mail.agents = lambda: (self.mail.identity(), [
            {"name": "opencode-ffff", "sessionId": STRANGER, "runtime": "opencode",
             "repository": "example-owner/watchtower", "you": False}])
        error, text, _ = self.call("send", to="opencode-ffff", body="hi")
        self.assertTrue(error)
        self.assertIn("message:any-repo", text)

    def test_mail_to_an_offline_agent_waits_for_its_next_session_in_that_repository(self):
        # vap-z4yi: codex-bbbb went offline; its next session (a new id) in the same repository reads it.
        gone = self.coordinator.sessions.pop("tok-peer")
        self.coordinator.gone.append(gone)
        self.write_state()
        error, text, data = self.call("send", to="codex-bbbb", body="read me when you are back")
        self.assertFalse(error, text)
        self.assertIn("Held for codex-bbbb", text)
        self.assertIn("next session of that agent in example-owner/Vapula", text)
        self.assertTrue(data["sent"][0]["held"])
        self.coordinator.sessions["tok-back"] = dict(gone, sessionId="cs-9999aaaa9999aaaa9999aaaa")
        for path in self.state_dir.glob("*.json"):
            path.unlink()
        self.write_state(token="tok-back", session="cs-9999aaaa9999aaaa9999aaaa", digest="8" * 24)
        error, text, data = self.call("inbox")
        self.assertFalse(error, text)
        self.assertEqual([m["body"] for m in data["messages"]], ["read me when you are back"])

    def test_an_offline_agent_in_another_repository_is_not_held_for(self):
        self.coordinator.gone.append(dict(self.coordinator.sessions.pop("tok-stranger")))
        self.write_state()
        error, text, _ = self.call("send", to="opencode-ffff", body="hi")
        self.assertTrue(error)
        self.assertIn("went offline in the last week", text)
        self.assertEqual(self.coordinator.mail, [])

    def test_a_standing_mailbox_is_listed_and_mailed_by_name(self):
        # vap-9z5x: paperclip-supervisor has no session; the owner's sessions mail it by name.
        self.write_state()
        error, text, data = self.call("list_agents")
        self.assertFalse(error, text)
        self.assertIn("paperclip-supervisor: standing mailbox", text)
        self.assertEqual(data["mailboxes"], ["paperclip-supervisor"])
        error, text, data = self.call("send", to="Paperclip-Supervisor", body="desk check: PR 860")
        self.assertFalse(error, text)
        self.assertIn("Sent to paperclip-supervisor", text)
        self.assertEqual(self.coordinator.mail[-1]["to"], "box:paperclip-supervisor")
        sends = [c for c in self.coordinator.calls if c[1] == "/api/v1/coordination/messages"]
        self.assertEqual(sends[-1][3]["to"], {"mailbox": "paperclip-supervisor"})

    def test_a_coordinator_without_standing_mailboxes_still_lists_agents(self):
        self.coordinator.boxes = []
        self.write_state()
        error, text, data = self.call("list_agents")
        self.assertFalse(error, text)
        self.assertNotIn("standing mailbox", text)
        error, text, _ = self.call("send", to="paperclip-supervisor", body="hi")
        self.assertTrue(error)
        self.assertIn("list_agents", text)

    def test_send_to_an_unknown_name_is_refused(self):
        self.write_state()
        error, text, _ = self.call("send", to="nobody", body="hi")
        self.assertTrue(error)
        self.assertIn("list_agents", text)
        error, text, _ = self.call("send", to="codex-bbbb", body="  ")
        self.assertTrue(error)

    def test_inbox_names_the_sender_and_ack_marks_read(self):
        self.write_state(token="tok-peer", session=PEER, digest="9" * 24)
        self.call("send", to="claude-aaaa", body="Ping from codex")
        for path in self.state_dir.glob("*.json"):
            path.unlink()
        self.write_state()
        error, text, data = self.call("inbox")
        self.assertFalse(error, text)
        [message] = data["messages"]
        self.assertEqual((message["from"], message["body"]), ("codex-bbbb", "Ping from codex"))
        self.assertIn(f"[{message['messageId']}] from codex-bbbb at ", text)
        error, text, data = self.call("ack", message_ids=[message["messageId"]])
        self.assertFalse(error, text)
        self.assertEqual(data["acked"], [message["messageId"]])
        self.assertEqual(self.call("inbox")[1], "No unread messages.")
        error, text, _ = self.call("ack", message_ids=["cm-ffff"])
        self.assertTrue(error)
        self.assertIn("message unavailable", text)
        self.assertTrue(self.call("ack", message_ids=["not-an-id"])[0])

    def test_inbox_from_a_disconnected_sender(self):
        self.write_state()
        self.coordinator.mail.append({"messageId": "cm-" + "e" * 24, "to": ME, "state": "queued",
                                      "from": {"agentId": "codex-local", "sessionId": "cs-gone"},
                                      "repository": "example-owner/Vapula", "body": "bye", "priority": "normal",
                                      "createdAt": 1793000000.0})
        self.assertIn("codex-local cs-gone (disconnected)", self.call("inbox")[1])

    def test_inbox_names_vapulas_own_notice_by_its_sender_alone(self):
        self.write_state()
        self.coordinator.mail.append({"messageId": "cm-" + "d" * 24, "to": ME, "state": "queued",
                                      "from": {"agentId": "vapula:owner", "sessionId": None},
                                      "repository": "example-owner/Vapula", "body": "answered", "priority": "normal",
                                      "createdAt": 1793000000.0})
        text = self.call("inbox")[1]
        self.assertIn("] from vapula:owner at ", text)
        self.assertNotIn("disconnected", text)

    # Asking the owner -------------------------------------------------------

    def test_ask_owner_uploads_pictures_then_queues_one_batch(self):
        self.write_state()
        shot = Path(self.temp.name) / "hit.png"
        shot.write_bytes(b"\x89PNG fake")
        error, text, data = self.call("ask_owner", label="combat-pass", questions=[
            {"title": "Keep the red hit flash?", "body": "It reads well.\n\nBut it is loud.",
             "options": [{"key": "keep", "label": "Keep"}, {"key": "tone", "label": "Tone down"}],
             "recommended": "keep", "images": [{"path": str(shot), "alt": "hit flash & sparks"}], "hands": True},
            {"title": "Anything else to change?"}])
        self.assertFalse(error, text)
        (image_id, (png, alt)), = self.coordinator.images.items()
        self.assertEqual((png, alt), (b"\x89PNG fake", "hit+flash+%26+sparks"))
        batch = self.coordinator.batches[data["batchId"]]
        self.assertEqual(batch["label"], "combat-pass")
        first, second = batch["items"]
        self.assertEqual((first["title"], first["body"], first["hands"], first["images"]),
                         ("Keep the red hit flash?", ["It reads well.", "But it is loud."], True, [image_id]))
        self.assertEqual(first["options"], [{"key": "keep", "label": "Keep", "rec": True},
                                            {"key": "tone", "label": "Tone down", "rec": False}])
        self.assertEqual((second["body"], second["options"], second["hands"], second["images"]), ([], [], False, []))
        self.assertEqual(data["itemIds"], [first["id"], second["id"]])
        self.assertIn(f"Queued 2 questions for the owner as batch {data['batchId']}", text)
        self.assertIn("a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.", text)
        self.assertIn("check_answers", text); self.assertNotIn("Vapula Inbox", text)
        again = self.call("ask_owner", client_ref=data["clientRef"], questions=[{"title": "Anything else?"}])
        self.assertEqual((again[0], again[2]["batchId"], len(self.coordinator.batches)), (False, data["batchId"], 1))

    def test_ask_owner_refuses_before_sending_anything(self):
        self.write_state()
        good = Path(self.temp.name) / "ok.png"
        good.write_bytes(b"\x89PNG fake")
        big = Path(self.temp.name) / "big.png"
        big.write_bytes(b"\x89PNG" + b"0" * mail_mcp.MAX_IMAGE)
        for questions, reason in (
                ([], "at least one question"),
                ([{"title": "t", "options": [{"key": "a", "label": "A"}], "recommended": "b"}], "recommended"),
                ([{"title": "t", "images": [{"path": "relative.png"}]}], "absolute"),
                ([{"title": "t", "images": [{"path": str(good)}, {"path": str(good) + ".missing"}]}], "cannot read"),
                ([{"title": "t", "images": [{"path": str(big)}]}], "larger than 4 MiB")):
            with self.subTest(reason=reason):
                error, text, _ = self.call("ask_owner", questions=questions)
                self.assertTrue(error)
                self.assertIn(reason, text)
        self.assertEqual((self.coordinator.images, self.coordinator.batches), ({}, {}))
        error, text, _ = self.call("ask_owner", questions=[{"title": ""}])
        self.assertTrue(error)
        self.assertIn("title must be non-empty", text)

    def test_ask_owner_takes_an_empty_recommended_as_none(self):
        self.write_state()
        error, text, data = self.call("ask_owner", questions=[{"title": "Pilot check?", "recommended": ""}])
        self.assertFalse(error, text)
        self.assertEqual(self.coordinator.batches[data["batchId"]]["items"][0]["options"], [])

    def test_check_answers_and_mark_acted(self):
        self.write_state()
        self.assertEqual(self.call("check_answers")[1], "No questions of yours are waiting on the owner or on you.")
        _, _, data = self.call("ask_owner", questions=[
            {"title": "Keep the flash?", "options": [{"key": "keep", "label": "Keep"}]}, {"title": "Else?"}])
        batch = self.coordinator.batches[data["batchId"]]
        text = self.call("check_answers", batch_id=data["batchId"])[1]
        self.assertIn("0 of 2 answered; the owner has not finished", text)
        self.assertIn("Not answered yet.", text)
        batch["items"][0].update(answer="keep", answerLabel="Keep")
        batch["items"][1].update(note="ship it")
        batch["answered"] = True
        error, text, got = self.call("check_answers")
        self.assertFalse(error, text)
        self.assertIn("under the owner's own login", text)
        self.assertIn(f"Batch {data['batchId']} (all answered):", text)
        self.assertIn(f"1. [{data['itemIds'][0]}] Keep the flash?\n   Answer: Keep (key keep)", text)
        self.assertIn("   Owner's note: ship it", text)
        self.assertEqual(got["batches"][0]["id"], data["batchId"])
        error, text, _ = self.call("mark_acted", item_id=data["itemIds"][0], text=" kept the flash ")
        self.assertFalse(error, text)
        self.assertEqual(batch["items"][0]["acted"], "kept the flash")
        self.assertIn("You already acted on this: kept the flash", self.call("check_answers")[1])
        self.assertTrue(self.call("mark_acted", item_id="ai-" + "f" * 24, text="x")[0])
        self.assertTrue(self.call("mark_acted", item_id="nope", text="x")[0])
        self.assertTrue(self.call("mark_acted", item_id=data["itemIds"][0], text=" ")[0])
        self.assertTrue(self.call("check_answers", batch_id="nope")[0])
        self.assertTrue(self.call("check_answers", batch_id="ab-" + "f" * 24)[0])

    def test_mark_acted_takes_ids_from_before_vap_fc8t(self):
        # The Go coordinator gave question ids as ai-<hex>-<digit> until vap-fc8t; batches asked
        # then still carry them, and mark_acted must take what check_answers shows.
        self.write_state()
        _, _, data = self.call("ask_owner", questions=[{"title": "Old?"}])
        item = self.coordinator.batches[data["batchId"]]["items"][0]
        item.update(id="ai-3c950010763d-0", answer="yes")
        self.assertIn("[ai-3c950010763d-0] Old?", self.call("check_answers")[1])
        error, text, _ = self.call("mark_acted", item_id="ai-3c950010763d-0", text="done")
        self.assertFalse(error, text)
        self.assertEqual(item["acted"], "done")
        self.assertTrue(self.call("mark_acted", item_id="ai-3c950010763d-12", text="x")[0])

    def test_expired_and_dismissed_questions_read_plainly(self):
        self.write_state()
        _, _, data = self.call("ask_owner", questions=[{"title": "One?"}, {"title": "Two?"}, {"title": "Three?"}])
        batch = self.coordinator.batches[data["batchId"]]
        batch["items"][0].update(note="yes")
        batch["items"][1].update(dismissed=True)
        batch["expired"] = True
        text = self.call("check_answers", batch_id=data["batchId"])[1]
        self.assertIn("expired with 2 of 3 answered; ask again if you still need the rest", text)
        self.assertIn("2. [", text)
        self.assertIn("   The owner dismissed this without answering; nothing to act on.", text)
        self.assertIn("3. [" + data["itemIds"][2] + "] Three?\n   Not answered.", text)

    def test_withdraw_questions(self):
        self.write_state()
        _, _, data = self.call("ask_owner", questions=[{"title": "Answered in chat?"}])
        error, text, got = self.call("withdraw_questions", batch_id=data["batchId"])
        self.assertFalse(error, text)
        self.assertIn(f"Withdrew batch {data['batchId']}", text)
        self.assertEqual(got, {"batchId": data["batchId"]})
        self.assertTrue(self.coordinator.batches[data["batchId"]]["withdrawn"])
        self.assertTrue(self.call("withdraw_questions", batch_id=data["batchId"])[0])  # already gone
        error, text, _ = self.call("withdraw_questions", batch_id="nope")
        self.assertTrue(error)
        self.assertIn("batch_id must be", text)

    # MCP framing ------------------------------------------------------------

    def exchange(self, *messages):
        stdin = io.StringIO("".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages))
        stdout = io.StringIO()
        mail_mcp.serve(self.mail, stdin, stdout)
        return [json.loads(line) for line in stdout.getvalue().splitlines()]

    def test_initialize_list_and_call_over_stdio(self):
        self.write_state()
        replies = self.exchange(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": "c", "method": "tools/call",
             "params": {"name": "list_agents", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope"}},
            {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 6, "method": "ping"},
            "{not json")
        self.assertEqual([r["id"] for r in replies], [1, 2, "c", 4, 5, 6, None])
        init = replies[0]["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["serverInfo"]["name"], "vapula-mail")
        self.assertIn("tools", init["capabilities"])
        rule, tools = "a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.", {t["name"]: t for t in replies[1]["result"]["tools"]}
        self.assertEqual(list(tools), ["list_agents", "send", "inbox", "ack", "ask_owner", "check_answers", "withdraw_questions", "mark_acted"])
        self.assertTrue(rule in init["instructions"] and "ask_owner" not in init["instructions"] and rule in tools["ask_owner"]["description"] and "Vapula Inbox" not in tools["ask_owner"]["description"] and "ask those again with ask_owner" not in tools["withdraw_questions"]["description"])
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertEqual(len(replies[2]["result"]["structuredContent"]["agents"]), 5)
        self.assertEqual(replies[3]["error"]["code"], mail_mcp.INVALID_PARAMS)
        self.assertEqual(replies[4]["error"]["code"], mail_mcp.METHOD_NOT_FOUND)
        self.assertEqual(replies[5]["result"], {})
        self.assertEqual(replies[6]["error"]["code"], mail_mcp.PARSE_ERROR)

    def test_unknown_protocol_version_gets_the_newest(self):
        [reply] = self.exchange({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "1999-01-01"}})
        self.assertEqual(reply["result"]["protocolVersion"], mail_mcp.PROTOCOL_VERSIONS[0])

    def test_a_failing_tool_is_an_internal_error_not_a_dead_server(self):
        with patch.object(mail_mcp.Mail, "inbox", side_effect=RuntimeError("boom")):
            replies = self.exchange({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": "inbox", "arguments": {}}},
                                    {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(replies[0]["error"]["code"], mail_mcp.INTERNAL_ERROR)
        self.assertEqual(replies[1]["result"], {})

    def test_the_script_speaks_mcp_on_stdio(self):
        """Run as a harness would. The test's state directory is empty, so a call is a tool error
        whether or not a codex process happens to be an ancestor of the test run."""
        child = subprocess.run(
            [sys.executable, str(Path(mail_mcp.__file__)), "--runtime", "codex"], text=True, timeout=30,
            capture_output=True, env={**os.environ, "VAPULA_URL": "http://127.0.0.1:9"},
            input="\n".join(json.dumps(m) for m in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "inbox"}})) + "\n")
        replies = [json.loads(line) for line in child.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2], child.stderr)
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertRegex(replies[1]["result"]["content"][0]["text"],
                         "not started by Codex|no Vapula presence state")


class AntigravityIdentityTests(unittest.TestCase):
    """vap-mkha: disambiguate multiple Antigravity conversations sharing one daemon PID."""

    def test_matches_antigravity_conversation_id_via_push_file_or_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_home = root / "state"
            state_home.mkdir()
            dir_a, dir_b = root / "repo-a", root / "repo-b"
            dir_a.mkdir()
            dir_b.mkdir()
            pid, birth = 4242, 99999
            s1 = state_home / f"antigravity-aaa-{pid}.json"
            s2 = state_home / f"antigravity-bbb-{pid}.json"
            s1.write_text(json.dumps({"ownerPid": pid, "ownerBirth": birth, "sessionId": "cs-1111",
                                      "sessionToken": "tok-1", "cwd": str(dir_a)}))
            s1.with_suffix(".push").write_text(json.dumps({"antigravityConversation": "conv-aaa"}))
            s2.write_text(json.dumps({"ownerPid": pid, "ownerBirth": birth, "sessionId": "cs-2222",
                                      "sessionToken": "tok-2", "cwd": str(dir_b)}))
            s2.with_suffix(".push").write_text(json.dumps({"antigravityConversation": "conv-bbb"}))
            # Make s2 newer than s1 so picking live[0] would return the wrong sibling.
            os.utime(s1, (1000, 1000))
            os.utime(s2, (2000, 2000))

            with patch.object(mail_mcp, "state_dir", return_value=state_home):
                # 1. Exact ANTIGRAVITY_CONVERSATION_ID picks s1 even though s2 is newer.
                with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-aaa"}):
                    state, err = mail_mcp.load_identity(("antigravity", pid, birth))
                self.assertIsNone(err)
                self.assertEqual(state["sessionId"], "cs-1111")

                # 2. Unknown ANTIGRAVITY_CONVERSATION_ID refuses instead of acting as a sibling.
                with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-missing"}):
                    state, err = mail_mcp.load_identity(("antigravity", pid, birth))
                self.assertIsNone(state)
                self.assertIn("conv-missing", err)

                # 3. Without ANTIGRAVITY_CONVERSATION_ID, unique cwd disambiguates.
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
                    with patch("os.getcwd", return_value=str(dir_a)):
                        state, err = mail_mcp.load_identity(("antigravity", pid, birth))
                self.assertIsNone(err)
                self.assertEqual(state["sessionId"], "cs-1111")

                # 4. Ambiguous cwd without ANTIGRAVITY_CONVERSATION_ID refuses rather than acting as sibling.
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
                    with patch("os.getcwd", return_value=str(root)):
                        state, err = mail_mcp.load_identity(("antigravity", pid, birth))
                self.assertIsNone(state)
                self.assertIn("Antigravity conversations share process", err)


if __name__ == "__main__":
    unittest.main()
