"""Real child-process lifecycle through the coordination HTTP protocol."""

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


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.token = self.root / "token"
        self.token.write_text("principal-secret\n")
        self.events = []
        events = self.events

        class Coordinator(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def answer(self, status, body):
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/v1/coordination/sessions":
                    self.assert_auth("principal-secret")
                    events.append(("register", body))
                    self.answer(201, {"sessionId": "cs-123", "sessionToken": "session-secret",
                                      "heartbeatIntervalSeconds": 2})
                elif self.path == "/api/v1/coordination/sessions/cs-123/heartbeat":
                    self.assert_auth("session-secret")
                    events.append(("heartbeat", body))
                    self.answer(200, {"status": body["status"]})
                else:
                    self.answer(404, {"error": "not found"})

            def do_DELETE(self):
                self.assert_auth("session-secret")
                events.append(("disconnect", self.path))
                self.answer(200, {})

            def assert_auth(self, expected):
                if self.headers.get("Authorization") != "Bearer " + expected:
                    raise AssertionError("wrong bearer credential")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Coordinator)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.env = {**os.environ, "VAPULA_URL": f"http://127.0.0.1:{self.server.server_port}",
                    "VAPULA_COORD_TOKEN_FILE": str(self.token),
                    "VAPULA_COORD_STATE_DIR": str(self.state_dir)}

    def until(self, expected, deadline=7):
        stop = time.monotonic() + deadline
        while not expected():
            self.assertLess(time.monotonic(), stop, self.events)
            time.sleep(.05)

    def test_watcher_registers_renews_and_disconnects_on_session_end(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("codex", "thread-one", os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "codex", "instanceId": "codex:test", "repository": "yalt/Vapula",
            "model": "gpt-test",
        })
        child = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        self.until(lambda: len([e for e in self.events if e[0] == "heartbeat"]) >= 1)
        registration = self.events[0][1]
        self.assertEqual((registration["runtime"], registration["repository"],
                          registration["model"]),
                         ("codex", "yalt/Vapula", {"provider": "openai", "id": "gpt-test"}))
        self.assertEqual(registration["capabilities"]["supportsPromptInjection"], False)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(
                os.getpid(), hook.process_record(os.getpid())[1])):
            hook.end("codex", {"session_id": "thread-one"})
        self.until(lambda: any(e[0] == "disconnect" for e in self.events))
        self.assertEqual(child.wait(timeout=4), 0)
        self.assertFalse(path.exists())

    def test_turn_hooks_report_working_then_idle_on_the_next_heartbeat(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "turns", os.getpid())
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        bridge.save_state(path, {
            "ownerPid": owner[0], "ownerBirth": owner[1], "runtime": "claude-code",
            "instanceId": "claude-code:test", "repository": None, "model": "claude-test",
        })
        child = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        statuses = lambda: [e[1]["status"] for e in self.events if e[0] == "heartbeat"]
        self.until(lambda: statuses()[-1:] == ["idle"])
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner):
            hook.mark("claude-code", {"session_id": "turns"}, "working")
            # The interval is 2 s, so a prompt change must not wait for the next renewal.
            self.until(lambda: statuses()[-1:] == ["working"], deadline=1.8)
            self.assertEqual(path.with_suffix(".status").stat().st_mode & 0o777, 0o600)
            hook.mark("claude-code", {"session_id": "turns"}, "idle")
            self.until(lambda: statuses()[-1:] == ["idle"], deadline=1.8)
            hook.end("claude-code", {"session_id": "turns"})
        self.assertEqual(child.wait(timeout=4), 0)
        self.assertFalse(path.with_suffix(".status").exists())

    def claim_event(self, command, session="beads", **response):
        return {"session_id": session, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": command},
                "tool_response": {"stdout": "", "stderr": "", "interrupted": False, **response}}

    def test_claimed_bead_is_reported_until_its_close_clears_it(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "beads", os.getpid())
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        bridge.save_state(path, {
            "ownerPid": owner[0], "ownerBirth": owner[1], "runtime": "claude-code",
            "instanceId": "claude-code:beads", "repository": None, "model": "claude-test",
        })
        child = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        beats = lambda: [e[1] for e in self.events if e[0] == "heartbeat"]
        self.until(lambda: beats())
        self.assertNotIn("beadId", beats()[0])
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner):
            hook.tool("claude-code", self.claim_event("cd /repo && bd update vap-a1 --claim --json"))
            self.until(lambda: beats()[-1].get("beadId") == "vap-a1", deadline=1.8)
            self.assertEqual(path.with_suffix(".bead").stat().st_mode & 0o777, 0o600)
            hook.tool("claude-code", self.claim_event("bd close vap-zz --reason 'other work'"))
            self.assertEqual(hook.current_bead(path.with_suffix(".bead")), "vap-a1")
            hook.tool("claude-code", self.claim_event("bd close vap-q vap-a1 --reason done"))
            # The server keeps the last Bead, so clearing sends an empty one once.
            self.until(lambda: beats()[-1].get("beadId") == "", deadline=1.8)
            self.until(lambda: "beadId" not in beats()[-1])
            hook.end("claude-code", {"session_id": "beads"})
        self.assertEqual(child.wait(timeout=4), 0)
        self.assertFalse(path.with_suffix(".bead").exists())

    def test_claim_detection_is_conservative(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("codex", "beads", 42)
            other = hook.state_path("codex", "peer", 42)
            bridge.save_state(path, {"ownerBirth": "first"})
            bridge.save_state(other, {"ownerBirth": "first"})
            bead = lambda p: hook.current_bead(p.with_suffix(".bead"))
            with patch.object(hook, "harness_process", return_value=(42, "first")):
                for command in ("bd show vap-b1", "bd update vap-b1 --status in_progress",
                                "echo 'bd update vap-b1 --claim'", "bd update vap-b1 vap-b2 --claim",
                                "bd update --title vap-b1 --claim"):
                    hook.tool("codex", self.claim_event(command))
                self.assertEqual(bead(path), "")
                hook.tool("codex", self.claim_event("bd update vap-b1 --claim", exit_code=1))
                hook.tool("codex", self.claim_event("bd update vap-b1 --claim", interrupted=True))
                hook.tool("codex", {**self.claim_event("bd update vap-b1 --claim"),
                                    "hook_event_name": "PostToolUseFailure"})
                self.assertEqual(bead(path), "")
                hook.tool("codex", self.claim_event("git pull; BEADS_DIR=x bd --actor me update --claim vap-b3.1\n"
                                                    "bd show vap-b3.1 | head"))
                self.assertEqual(bead(path), "vap-b3.1")
                hook.tool("codex", self.claim_event("bd update vap-c1 --claim", session="peer"))
                hook.tool("codex", self.claim_event("bd close vap-b3.1", session="peer"))
            with patch.object(hook, "harness_process", return_value=(42, "other")):
                hook.tool("codex", self.claim_event("bd close vap-b3.1"))
        self.assertEqual((bead(path), bead(other)), ("vap-b3.1", "vap-c1"))

    def test_status_ignores_another_process_and_unknown_sessions(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("codex", "shared", 42)
            bridge.save_state(path, {"ownerBirth": "first"})
            with patch.object(hook, "harness_process", return_value=(42, "other")):
                hook.mark("codex", {"session_id": "shared"}, "working")
            with patch.object(hook, "harness_process", return_value=(42, "first")):
                hook.mark("codex", {"session_id": "never-started"}, "working")
        self.assertFalse(path.with_suffix(".status").exists())
        self.assertEqual(list(self.state_dir.glob("*.status")), [])

    def test_start_uses_harness_identity_and_maps_git_origin(self):
        repo = self.root / "project"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                        "git@gitea.example:yalt/Vapula.git"], check=True)
        self.assertEqual(hook.repository(str(repo)), "yalt/Vapula")
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")), \
             patch.object(hook, "repository", return_value="yalt/Vapula"), \
             patch.object(hook.subprocess, "Popen") as spawn:
            hook.begin("antigravity", {"conversationId": "conversation-one", "workspacePaths": [str(repo)],
                                       "modelName": "gemini-test"})
            path = hook.state_path("antigravity", "conversation-one", 42)
        state = json.loads(path.read_text())
        self.assertEqual((state["ownerPid"], state["repository"], state["model"], state["beadsDatabase"]),
                         (42, "yalt/Vapula", "gemini-test", None))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(spawn.call_args.args[0][-2:], ["watch", str(path)])

    def test_beads_database_comes_from_the_checkout_shared_server_settings(self):
        main = self.root / "main"
        subprocess.run(["git", "init", "-q", str(main)], check=True)
        subprocess.run(["git", "-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"], check=True,
                       env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
                            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"})
        (main / ".beads").mkdir()
        metadata = main / ".beads" / "metadata.json"
        metadata.write_text(json.dumps({"backend": "dolt", "dolt_mode": "server", "dolt_database": "vap"}))
        (main / "sub").mkdir()
        self.assertEqual(hook.beads_database(str(main / "sub")), "vap")
        # A linked worktree has no .beads of its own; bd uses the main checkout's.
        worktree = self.root / "linked"
        subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(worktree)], check=True)
        self.assertEqual(hook.beads_database(str(worktree)), "vap")
        for value in ({"dolt_mode": "embedded", "dolt_database": "vap"},
                      {"dolt_mode": "server", "dolt_database": "Bad Name"}, ["vap"]):
            metadata.write_text(json.dumps(value))
            self.assertIsNone(hook.beads_database(str(main)))
        metadata.write_text("{not json")
        self.assertIsNone(hook.beads_database(str(main)))
        self.assertIsNone(hook.beads_database(str(self.root)))
        self.assertIsNone(hook.beads_database(None))

    def test_registration_sends_the_reported_beads_database(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "with-beads", os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "claude-code", "instanceId": "claude-code:db", "repository": "yalt/Vapula",
            "model": "claude-test", "beadsDatabase": "vap"})
        child = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        self.until(lambda: any(e[0] == "register" for e in self.events))
        self.assertEqual(self.events[0][1]["beadsDatabase"], "vap")
        path.with_suffix(".stop").touch()
        self.assertEqual(child.wait(timeout=4), 0)

    def test_missing_model_uses_server_accepted_value(self):
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")), \
             patch.object(hook, "repository", return_value=None), patch.object(hook.subprocess, "Popen"):
            hook.begin("codex", {"session_id": "missing-model", "cwd": str(self.root)})
            path = hook.state_path("codex", "missing-model", 42)
        self.assertEqual(json.loads(path.read_text())["model"], "unknown")

    def test_session_end_only_signals_its_own_process(self):
        with patch.dict(os.environ, self.env):
            first = hook.state_path("codex", "shared-session", 42)
            second = hook.state_path("codex", "shared-session", 43)
            bridge.save_state(first, {"ownerBirth": "first"})
            bridge.save_state(second, {"ownerBirth": "second"})
            with patch.object(hook, "harness_process", return_value=(42, "first")):
                hook.end("codex", {"session_id": "shared-session"})
        self.assertTrue(first.with_suffix(".stop").exists())
        self.assertFalse(second.with_suffix(".stop").exists())

    def test_antigravity_watcher_disconnects_after_process_exit_without_end_hook(self):
        owner = subprocess.Popen(["sleep", "30"])
        self.addCleanup(owner.wait)
        self.addCleanup(owner.terminate)
        with patch.dict(os.environ, self.env):
            path = hook.state_path("antigravity", "conversation-two", owner.pid)
        bridge.save_state(path, {
            "ownerPid": owner.pid, "ownerBirth": hook.process_record(owner.pid)[1],
            "runtime": "antigravity", "instanceId": "antigravity:test",
            "repository": None, "model": "gemini-test",
        })
        watcher = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                   env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(watcher.kill)
        self.addCleanup(watcher.wait)
        self.until(lambda: any(e[0] == "register" for e in self.events))
        owner.terminate()
        owner.wait(timeout=4)
        self.until(lambda: any(e[0] == "disconnect" for e in self.events))
        self.assertEqual(watcher.wait(timeout=4), 0)


if __name__ == "__main__":
    unittest.main()
