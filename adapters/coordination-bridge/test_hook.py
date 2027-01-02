"""Real child-process lifecycle through the coordination HTTP protocol."""

import datetime
import fcntl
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
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import agy_capture
import bridge
import early_exit
import hook

# Never read the developer's real ~/.config/vapula/client.env.
os.environ["VAPULA_CLIENT_CONFIG"] = "/nonexistent/vapula-tests/client.env"


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.token = self.root / "token"
        self.token.write_text("principal-secret\n")
        settings = patch.dict(os.environ, {"VAPULA_GITEA_HOST": "gitea.example.net", "BEADS_OWNER": "example-owner"})
        settings.start()
        self.addCleanup(settings.stop)
        self.events = []
        events = self.events
        refused = self.refused_repos = set()
        fail_reg = self.fail_registrations = [0]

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
                    if fail_reg[0] > 0:
                        fail_reg[0] -= 1
                        return self.answer(503, {"code": "STORAGE_FULL", "error": "controller storage is full"})
                    if body.get("repository") in refused:
                        return self.answer(403, {"error": "repository not authorized"})
                    self.answer(201, {"sessionId": "cs-123", "sessionToken": "session-secret",
                                      "heartbeatIntervalSeconds": 2})
                elif self.path == "/api/v1/coordination/sessions/cs-123/heartbeat":
                    self.assert_auth("session-secret")
                    events.append(("heartbeat", body))
                    if body.get("repository") in refused:
                        return self.answer(403, {"error": "repository not authorized"})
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
            "runtime": "codex", "instanceId": "codex:test", "repository": "example-owner/Vapula",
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
                         ("codex", "example-owner/Vapula", {"provider": "openai", "id": "gpt-test"}))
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

    def test_a_model_switch_mid_session_is_sent_on_one_heartbeat(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "switch", os.getpid())
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        bridge.save_state(path, {
            "ownerPid": owner[0], "ownerBirth": owner[1], "runtime": "claude-code",
            "instanceId": "claude-code:switch", "repository": None, "model": "claude-old",
        })
        transcript = self.root / "switch.jsonl"
        lines = [{"type": "assistant", "message": {"model": "claude-old"}}]
        write = lambda: transcript.write_text("".join(json.dumps(line) + "\n" for line in lines))
        write()
        stop = {"session_id": "switch", "hook_event_name": "Stop", "transcript_path": str(transcript)}
        child = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        beats = lambda: [e[1] for e in self.events if e[0] == "heartbeat"]
        self.until(lambda: beats())
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner):
            hook.mark("claude-code", stop, "idle")  # Same model: nothing to send.
            self.assertFalse(path.with_suffix(".model").exists())
            # /model, then a reply from the new model (and a subagent's, which does not count).
            lines += [{"type": "assistant", "message": {"model": "claude-new"}},
                      {"type": "assistant", "isSidechain": True, "message": {"model": "claude-haiku"}}]
            write()
            hook.mark("claude-code", stop, "idle")
            self.until(lambda: any("model" in beat for beat in beats()), deadline=1.8)
            sent = len(beats())
            self.until(lambda: len(beats()) >= sent + 2)
            hook.mark("claude-code", stop, "idle")
            hook.end("claude-code", {"session_id": "switch"})
        self.assertEqual(child.wait(timeout=4), 0)
        self.assertEqual([beat["model"] for beat in beats() if "model" in beat],
                         [{"provider": "anthropic", "id": "claude-new"}])

    def test_turn_hooks_record_the_model_codex_names(self):
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")):
            path = hook.state_path("codex", "turns", 42)
            bridge.save_state(path, {"ownerBirth": "birth", "model": "gpt-old"})
            with patch.object(hook, "ensure_watcher"):
                hook.mark("codex", {"session_id": "turns", "model": "gpt-old"}, "working")
                self.assertFalse(path.with_suffix(".model").exists())
                hook.mark("codex", {"session_id": "turns", "model": "bad\nmodel"}, "working")
                self.assertFalse(path.with_suffix(".model").exists())
                hook.mark("codex", {"session_id": "turns", "model": "gpt-new"}, "idle")
        self.assertEqual(hook.current_model(path.with_suffix(".model")), "gpt-new")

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
                        "git@gitea.example.net:example-owner/Vapula.git"], check=True)
        self.assertEqual(hook.repository(str(repo)), "example-owner/Vapula")
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")), \
             patch.object(hook, "repository", return_value="example-owner/Vapula"), \
             patch.object(hook.subprocess, "Popen") as spawn:
            hook.begin("antigravity", {"conversationId": "conversation-one", "workspacePaths": [str(repo)],
                                       "modelName": "gemini-test"})
            path = hook.state_path("antigravity", "conversation-one", 42)
        state = json.loads(path.read_text())
        self.assertEqual((state["ownerPid"], state["repository"], state["model"], state["beadsDatabase"]),
                         (42, "example-owner/Vapula", "gemini-test", None))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(spawn.call_args.args[0][-2:], ["watch", str(path)])

    def test_antigravity_start_keeps_a_conversation_with_its_live_owner(self):
        # vap-ygmw: every agy shares one language server, so a hook it runs for
        # mail pushed into a conversation finds another agy as its harness.
        me = os.getpid()
        birth = hook.process_record(me)[1]
        with patch.dict(os.environ, self.env), patch.object(hook, "repository", return_value=None), \
             patch.object(hook.subprocess, "Popen"):
            held = hook.state_path("antigravity", "conversation-one", me)
            bridge.save_state(held, {"ownerPid": me, "ownerBirth": birth, "runtime": "antigravity"})
            with patch.object(hook, "harness_process", return_value=(42, "birth")):
                hook.begin("antigravity", {"conversationId": "conversation-one", "workspacePaths": []})
            self.assertFalse(hook.state_path("antigravity", "conversation-one", 42).exists())
            self.assertEqual(json.loads(held.read_text())["ownerPid"], me)
            # An owner that has exited does not hold it: the new agy registers.
            bridge.save_state(held, {"ownerPid": me, "ownerBirth": "an-older-process", "runtime": "antigravity"})
            with patch.object(hook, "harness_process", return_value=(42, "birth")):
                hook.begin("antigravity", {"conversationId": "conversation-one", "workspacePaths": []})
            self.assertTrue(hook.state_path("antigravity", "conversation-one", 42).exists())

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
        for name in ("AlephNought", "Example_Suite", "my_repo-2"):  # beads-enroll's names, an older one
            metadata.write_text(json.dumps({"dolt_mode": "server", "dolt_database": name}))
            self.assertEqual(hook.beads_database(str(main)), name)
        for value in ({"dolt_mode": "embedded", "dolt_database": "vap"},
                      {"dolt_mode": "server", "dolt_database": "Bad Name"},
                      {"dolt_mode": "server", "dolt_database": "Example-Suite"}, ["vap"]):
            metadata.write_text(json.dumps(value))
            self.assertIsNone(hook.beads_database(str(main)))
        metadata.write_text("{not json")
        self.assertIsNone(hook.beads_database(str(main)))
        self.assertIsNone(hook.beads_database(str(self.root)))
        self.assertIsNone(hook.beads_database(None))

    def test_owner_repo_with_an_embedded_workspace_warns_at_claude_code_start(self):
        repo = self.root / "owned"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".beads").mkdir()
        metadata = repo / ".beads" / "metadata.json"
        metadata.write_text(json.dumps({"dolt_mode": "embedded", "dolt_database": "lads"}))
        for origin, warns in (("git@gitea.example.net:example-owner/Lads.git", True),
                              ("https://gitea.example.net/someone/Lads.git", False),
                              ("git@github.com:example-owner/Lads.git", False)):
            subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"], capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", origin], check=True)
            with patch.dict(os.environ, {"VAPULA_COORD_REPO": ""}):
                warning = hook.embedded_beads_warning(str(repo))
            self.assertEqual(bool(warning), warns, origin)
        subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin",
                        "git@gitea.example.net:example-owner/Lads.git"], check=True)
        with patch.dict(os.environ, {"VAPULA_COORD_REPO": ""}):
            self.assertIn("beads-enroll lads", hook.embedded_beads_warning(str(repo)))
            metadata.write_text(json.dumps({"dolt_mode": "server", "dolt_database": "lads"}))
            self.assertIsNone(hook.embedded_beads_warning(str(repo)))
            metadata.unlink()
            self.assertIsNone(hook.embedded_beads_warning(str(repo)))
        self.assertIsNone(hook.embedded_beads_warning(None))

    def test_any_of_several_owners_counts_as_the_owners(self):
        repo = self.root / "moved"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".beads").mkdir()
        (repo / ".beads" / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded", "dolt_database": "lads"}))
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@gitea.example.net:agents/Lads.git"],
                       check=True)
        with patch.dict(os.environ, {"VAPULA_COORD_REPO": "", "BEADS_OWNER": "example-owner,Agents"}):
            self.assertIn("beads-enroll lads", hook.embedded_beads_warning(str(repo)))
        with patch.dict(os.environ, {"VAPULA_COORD_REPO": "", "BEADS_OWNER": "example-owner"}):
            self.assertIsNone(hook.embedded_beads_warning(str(repo)))

    def test_start_prints_the_embedded_warning_in_each_harness_format(self):
        # Claude Code and Codex show a top-level systemMessage to the user.
        # Antigravity only takes injected steps, which reach the agent.
        relay = "Before anything else, tell the user this warning: Beads: move it"
        expected = {
            "claude-code": {"systemMessage": "Beads: move it"},
            "codex": {"systemMessage": "Beads: move it"},
            "antigravity": {"injectSteps": [{"systemMessage": {"systemMessage": relay}}]},
        }
        for runtime, output in expected.items():
            event = ({"conversationId": "s", "workspacePaths": [str(self.root)]} if runtime == "antigravity"
                     else {"session_id": "s", "cwd": str(self.root)})
            out = io.StringIO()
            with patch.object(hook, "embedded_beads_warning", return_value="Beads: move it") as warn, \
                 patch.object(hook, "harness_process", return_value=None), redirect_stdout(out):
                hook.begin(runtime, event)
            warn.assert_called_once_with(str(self.root))
            lines = out.getvalue().splitlines()
            self.assertEqual(len(lines), 1, runtime)
            self.assertEqual(json.loads(lines[0]), output, runtime)

    def test_start_prints_nothing_without_a_warning(self):
        for runtime in hook.RUNTIMES:
            out = io.StringIO()
            with patch.object(hook, "embedded_beads_warning", return_value=None), \
                 patch.object(hook, "harness_process", return_value=None), redirect_stdout(out):
                hook.begin(runtime, {"session_id": "s", "cwd": str(self.root)})
            self.assertEqual(out.getvalue(), "", runtime)

    def test_registration_sends_the_reported_beads_database(self):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "with-beads", os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "claude-code", "instanceId": "claude-code:db", "repository": "example-owner/Vapula",
            "model": "claude-test", "beadsDatabase": "vap"})
        child = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        self.until(lambda: any(e[0] == "register" for e in self.events))
        self.assertEqual(self.events[0][1]["beadsDatabase"], "vap")
        path.with_suffix(".stop").touch()
        self.assertEqual(child.wait(timeout=4), 0)

    def test_start_records_the_checkout_directory(self):
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")), \
             patch.object(hook, "repository", return_value=None), patch.object(hook.subprocess, "Popen"):
            hook.begin("claude-code", {"session_id": "with-cwd", "cwd": str(self.root)})
            path = hook.state_path("claude-code", "with-cwd", 42)
        self.assertEqual(json.loads(path.read_text())["cwd"], str(self.root))

    def test_origin_added_after_start_is_reported_unless_the_coordinator_refuses_it(self):
        checkout = self.root / "late-origin"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        git = lambda *args: subprocess.run(["git", "-C", str(checkout), *args], check=True)
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "late", os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "claude-code", "instanceId": "claude-code:late", "repository": None,
            "model": "claude-test", "beadsDatabase": None, "cwd": str(checkout)})
        self.refused_repos.add("example-owner/forbidden")
        beats = lambda: [e[1] for e in self.events if e[0] == "heartbeat"]
        registrations = lambda: [e[1] for e in self.events if e[0] == "register"]
        log = path.with_suffix(".log")
        env = {k: v for k, v in self.env.items() if k != "VAPULA_COORD_REPO"}
        with patch.dict(os.environ, env, clear=True), patch.object(hook, "REPO_CHECK_SECONDS", .2):
            watcher = threading.Thread(target=hook.watch, args=(path,))
            watcher.start()
            try:
                self.until(lambda: beats())
                self.assertNotIn("repository", beats()[0])
                # Not allowed for this principal: the old value stays and one line is logged.
                git("remote", "add", "origin", "git@gitea.example.net:example-owner/forbidden.git")
                self.until(lambda: [b for b in beats() if b.get("repository") == "example-owner/forbidden"])
                refused_at = len(beats())
                self.until(lambda: len(beats()) >= refused_at + 3)
                self.assertNotIn("repository", beats()[-1])
                self.assertEqual(len([b for b in beats() if "repository" in b]), 1)
                self.assertIsNone(json.loads(path.read_text())["repository"])
                self.assertEqual(log.read_text().count("refused repository example-owner/forbidden"), 1)
                self.assertEqual(len(registrations()), 1)
                # An allowed one is taken in place on the heartbeat.
                git("remote", "set-url", "origin", "ssh://git@gitea.example.net/example-owner/arc.git")
                self.until(lambda: json.loads(path.read_text())["repository"] == "example-owner/arc")
                self.assertEqual(len(registrations()), 1)
                self.assertEqual([b["repository"] for b in beats() if "repository" in b],
                                 ["example-owner/forbidden", "example-owner/arc"])
                # A Beads server database is taken only at registration, so it re-registers.
                (checkout / ".beads").mkdir()
                (checkout / ".beads" / "metadata.json").write_text(
                    json.dumps({"dolt_mode": "server", "dolt_database": "arc"}))
                git("remote", "set-url", "origin", "https://gitea.example.net/example-owner/arc2.git")
                self.until(lambda: len(registrations()) == 2)
                self.assertEqual((registrations()[1]["repository"], registrations()[1]["beadsDatabase"]),
                                 ("example-owner/arc2", "arc"))
            finally:
                path.with_suffix(".stop").touch()
                watcher.join(timeout=4)

    def test_watcher_registers_without_repository_when_initial_repo_is_refused(self):
        """vap-yuip: a 403/404 repository on initial registration falls back to repository=''."""
        self.refused_repos.add("Mirrors/ExampleApp")
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "exampleapp-refused", os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "claude-code", "instanceId": "claude-code:exampleapp-refused",
            "repository": "Mirrors/ExampleApp", "model": "claude-opus-5-5",
            "beadsDatabase": "exampleapp",
        })
        log = path.with_suffix(".log")
        with patch.dict(os.environ, self.env):
            watcher = threading.Thread(target=hook.watch, args=(path,), daemon=True)
            watcher.start()
            try:
                self.until(lambda: any(kind == "heartbeat" for kind, _ in self.events))
                state = json.loads(path.read_text())
                self.assertEqual(state["sessionId"], "cs-123")
                self.assertEqual(state["repository"], "")
                regs = [body for kind, body in self.events if kind == "register"]
                self.assertEqual([r["repository"] for r in regs], ["Mirrors/ExampleApp", ""])
                self.assertIn("refused repository Mirrors/ExampleApp (HTTP 403)", log.read_text())
            finally:
                path.with_suffix(".stop").touch()
                watcher.join(timeout=4)

    def test_watcher_retries_with_backoff_and_reconnects_after_coordinator_outage(self):
        """vap-yuip: failed registration sleeps for backoff instead of spinning and reconnects on recovery."""
        self.fail_registrations[0] = 2
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", "outage-reconnect", os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "claude-code", "instanceId": "claude-code:outage-reconnect",
            "repository": "games/ExampleApp", "model": "claude-opus-5-5",
        })
        log = path.with_suffix(".log")
        start = time.monotonic()
        with patch.dict(os.environ, self.env):
            watcher = threading.Thread(target=hook.watch, args=(path,), daemon=True)
            watcher.start()
            try:
                self.until(lambda: any(kind == "heartbeat" for kind, _ in self.events), deadline=15)
                elapsed = time.monotonic() - start
                # Two failures back off 3s + 6s (at least ~7s total, proving no tight spin loop).
                self.assertGreaterEqual(elapsed, 6.0)
                regs = [body for kind, body in self.events if kind == "register"]
                self.assertEqual(len(regs), 3)
                state = json.loads(path.read_text())
                self.assertEqual(state["sessionId"], "cs-123")
                text = log.read_text()
                self.assertIn("coordinator registration/heartbeat failed", text)
                self.assertIn("registered with coordinator after outage", text)
            finally:
                path.with_suffix(".stop").touch()
                watcher.join(timeout=4)
        self.assertFalse(watcher.is_alive())

    def test_repository_lookup_never_blocks_and_a_failed_one_offers_nothing(self):
        release = threading.Event()
        found = iter(["example-owner/arc", None])

        def slow_repository(_directory):
            release.wait(5)
            return next(found, None)

        with patch.object(hook, "REPO_CHECK_SECONDS", 0), patch.object(hook, "repository", slow_repository), \
             patch.object(hook, "beads_database", return_value=None):
            repos = hook.RepoWatch({"cwd": str(self.root)}, lambda _m: None)
            started = time.monotonic()
            self.assertIsNone(repos.candidate(None))
            self.assertIsNone(repos.candidate(None))
            self.assertLess(time.monotonic() - started, .5)
            release.set()
            repos.thread.join(timeout=2)
            self.assertEqual(repos.candidate(None), ("example-owner/arc", None))
            repos.candidate("example-owner/arc")  # starts the next lookup, which fails
            repos.thread.join(timeout=2)
            self.assertIsNone(repos.candidate("example-owner/arc"))

    def test_state_without_cwd_falls_back_to_the_owner_only_when_no_repository_was_found(self):
        with patch.object(hook, "owner_directory", return_value="/owner"):
            self.assertEqual(hook.RepoWatch({"repository": None}, print).directory, "/owner")
            self.assertIsNone(hook.RepoWatch({"repository": "example-owner/Vapula"}, print).directory)
            self.assertEqual(hook.RepoWatch({"repository": "example-owner/Vapula", "cwd": "/c"}, print).directory, "/c")

    def test_missing_model_uses_server_accepted_value(self):
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")), \
             patch.object(hook, "repository", return_value=None), patch.object(hook.subprocess, "Popen"):
            hook.begin("codex", {"session_id": "missing-model", "cwd": str(self.root)})
            path = hook.state_path("codex", "missing-model", 42)
        self.assertEqual(json.loads(path.read_text())["model"], "unknown")

    def test_resumed_claude_code_session_takes_its_model_from_the_transcript(self):
        transcript = self.root / "session.jsonl"
        transcript.write_text("\n".join(json.dumps(entry) for entry in (
            {"type": "assistant", "message": {"model": "claude-old"}},
            {"type": "assistant", "message": {"model": "claude-opus-test"}},
            {"type": "user", "message": {"content": "hi"}},
            {"type": "assistant", "message": {"model": "<synthetic>"}})) + "\n{torn")
        self.assertEqual(hook.transcript_model(str(transcript)), "claude-opus-test")
        self.assertIsNone(hook.transcript_model(str(self.root / "missing.jsonl")))
        self.assertIsNone(hook.transcript_model(None))
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=(42, "birth")), \
             patch.object(hook, "repository", return_value=None), patch.object(hook.subprocess, "Popen"):
            hook.begin("claude-code", {"session_id": "resumed", "cwd": str(self.root), "source": "resume",
                                       "transcript_path": str(transcript)})
            hook.begin("claude-code", {"session_id": "started", "cwd": str(self.root), "source": "startup",
                                       "model": "claude-live", "transcript_path": str(transcript)})
            models = [json.loads(hook.state_path("claude-code", s, 42).read_text())["model"]
                      for s in ("resumed", "started")]
        self.assertEqual(models, ["claude-opus-test", "claude-live"])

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

    def test_antigravity_idle_session_expires_with_live_owner_and_reconnects_on_turn(self):
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        event = {"conversationId": "old-conversation", "workspacePaths": [str(self.root)],
                 "modelName": "gemini-test"}
        with patch.dict(os.environ, self.env):
            path = hook.state_path("antigravity", event["conversationId"], owner[0])
        bridge.save_state(path, {"ownerPid": owner[0], "ownerBirth": owner[1],
                                 "runtime": "antigravity", "instanceId": "antigravity:old",
                                 "repository": None, "model": "gemini-test",
                                 "sessionId": "cs-123", "sessionToken": "session-secret"})
        status = path.with_suffix(".status")
        bridge.save_state(status, {"status": "idle"})
        old = time.time() - 2 * 3600
        os.utime(status, (old, old))
        watcher = subprocess.Popen([sys.executable, str(Path(hook.__file__)), "watch", str(path)],
                                   env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(watcher.wait)
        self.addCleanup(watcher.kill)
        self.until(lambda: any(e[0] == "disconnect" for e in self.events))
        self.assertEqual(watcher.wait(timeout=4), 0)
        self.assertFalse(path.exists())
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner):
            hook.mark("antigravity", event, "working")
        self.until(lambda: len([e for e in self.events if e[0] == "register"]) == 1)
        self.until(lambda: any(e[0] == "heartbeat" and e[1].get("status") == "working"
                               for e in self.events))
        self.assertTrue(path.exists())
        os.utime(status, (old, old))
        time.sleep(1.2)
        self.assertEqual(sum(e[0] == "disconnect" for e in self.events), 1)
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner):
            hook.end("antigravity", event)
        self.until(lambda: len([e for e in self.events if e[0] == "disconnect"]) == 2)

    def installed_copy(self):
        """Copies of the hook and its imports standing in for the installed code."""
        install = self.root / "install"
        install.mkdir()
        for name in ("hook.py", "bridge.py", "mail_signing.py", "agy_capture.py", "early_exit.py", "bead_commands.py"):
            (install / name).write_text(Path(hook.__file__).with_name(name).read_text())
        return install / "hook.py", install / "bridge.py"

    def settle(self, watch, checks=2):
        """Run the change checks a real watcher spreads over CODE_CHECK_SECONDS."""
        results = []
        for _ in range(checks):
            watch.next_check = 0
            results.append(watch.changed())
        return results

    def test_settled_code_change_that_imports_is_reported_once(self):
        files = self.installed_copy()
        log = []
        with patch.object(hook, "code_files", return_value=files):
            watch = hook.CodeWatch(log.append)
            self.assertEqual(self.settle(watch), [False, False])
            files[1].write_text(files[1].read_text() + "\nNEW_FIELD = 1\n")
            # The first sighting waits for the copy to settle; the second execs.
            self.assertEqual(self.settle(watch), [False, True])
            self.assertEqual(self.settle(watch), [False, False])
        self.assertEqual(log, [])

    def test_touched_but_identical_code_does_not_reload(self):
        files = self.installed_copy()
        with patch.object(hook, "code_files", return_value=files), \
             patch.object(hook, "code_loads") as loads:
            watch = hook.CodeWatch(self.fail)
            files[0].write_text(files[0].read_text())
            os.utime(files[0], ns=(1, 1))
            self.assertEqual(self.settle(watch, 3), [False, False, False])
        loads.assert_not_called()

    def test_code_that_fails_to_import_is_skipped_and_logged_once(self):
        files = self.installed_copy()
        log = []
        with patch.object(hook, "code_files", return_value=files):
            watch = hook.CodeWatch(log.append)
            files[0].write_text("def broken(:\n")
            self.assertEqual(self.settle(watch, 4), [False, False, False, False])
            # The same broken file is not retried; touching it changes nothing.
            os.utime(files[0], ns=(2, 2))
            self.assertEqual(self.settle(watch, 3), [False, False, False])
            self.assertEqual(len(log), 1)
            # Code that cannot take over the held lock is refused too.
            source = Path(hook.__file__).read_text().replace('LOCK_FD_ENV = "', 'OLD_LOCK = "')
            files[0].write_text(source)
            self.assertEqual(self.settle(watch), [False, False])
            self.assertEqual(len(log), 2)
            files[0].write_text(Path(hook.__file__).read_text() + "\n# fixed\n")
            self.assertEqual(self.settle(watch), [False, True])

    def owned_state(self, name, **extra):
        with patch.dict(os.environ, self.env):
            path = hook.state_path("claude-code", name, os.getpid())
        bridge.save_state(path, {
            "ownerPid": os.getpid(), "ownerBirth": hook.process_record(os.getpid())[1],
            "runtime": "claude-code", "instanceId": f"claude-code:{name}", "repository": "example-owner/Vapula",
            "model": "claude-test", **extra})
        return path

    def test_watcher_reexecs_with_the_same_argv_and_hands_over_its_lock(self):
        path = self.owned_state("reload", beadsDatabase=None)

        class Exec(BaseException):
            pass

        handed = {}

        def execv(executable, argv):
            handed.update(executable=executable, argv=argv, fd=os.environ.get(hook.LOCK_FD_ENV))
            handed["inheritable"] = os.get_inheritable(int(handed["fd"]))
            handed["state"] = json.loads(path.read_text())
            raise Exec

        changes = iter([False, False, True])
        with patch.dict(os.environ, self.env), patch.object(hook.CodeWatch, "changed",
                                                            lambda _self: next(changes, False)), \
             patch.object(hook.os, "execv", side_effect=execv), self.assertRaises(Exec):
            hook.watch(path)
        self.assertEqual(handed["executable"], sys.executable)
        self.assertEqual(handed["argv"], [sys.executable, str(Path(hook.__file__).resolve()), "watch", str(path)])
        self.assertTrue(handed["inheritable"])
        # Registration is kept for the new code: it heartbeats instead of registering again.
        self.assertEqual(handed["state"]["sessionId"], "cs-123")
        self.assertEqual([e[0] for e in self.events], ["register", "heartbeat"])

    def test_running_watcher_picks_up_installed_code_without_registering_again(self):
        hook_copy, _bridge_copy = self.installed_copy()
        path = self.owned_state("live-reload", beadsDatabase=None)
        child = subprocess.Popen([sys.executable, str(hook_copy), "watch", str(path)],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.kill)
        self.addCleanup(child.wait)
        beats = lambda: [e[1] for e in self.events if e[0] == "heartbeat"]
        self.until(lambda: beats())
        source = hook_copy.read_text()
        marker = 'body = {"status": status, '
        self.assertIn(marker, source)
        hook_copy.write_text(source.replace(marker, marker + '"reloaded": True, '))
        self.until(lambda: beats()[-1].get("reloaded"), deadline=4 * hook.CODE_CHECK_SECONDS)
        self.assertIsNone(child.poll())
        self.assertEqual([e[0] for e in self.events].count("register"), 1)
        with path.with_suffix(".lock").open("a+") as other, self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path.with_suffix(".stop").touch()
        self.assertEqual(child.wait(timeout=4), 0)
        self.assertFalse(path.exists())
        self.assertTrue(any(e[0] == "disconnect" for e in self.events))

    def test_reexecuted_watcher_keeps_the_inherited_lock(self):
        path = self.owned_state("inherit")
        lock_path = path.with_suffix(".lock")
        held = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.dict(os.environ, self.env):
            os.environ.pop(hook.LOCK_FD_ENV, None)
            # A second watcher for the session still finds the lock taken.
            hook.watch(path)
            self.assertEqual(self.events, [])
            os.set_inheritable(held, True)
            os.environ[hook.LOCK_FD_ENV] = str(held)
            reopened = hook.open_lock(lock_path)
            self.addCleanup(reopened.close)
            self.assertNotIn(hook.LOCK_FD_ENV, os.environ)
        self.assertEqual(reopened.fileno(), held)
        self.assertFalse(os.get_inheritable(held))
        fcntl.flock(reopened, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Same open file: no conflict.

    def test_watcher_registered_by_older_code_reregisters_with_its_beads_database(self):
        path = self.owned_state("old", sessionId="cs-123", sessionToken="session-secret", generation=1)
        with patch.dict(os.environ, self.env), \
             patch.object(hook, "owner_directory", return_value=str(self.root)), \
             patch.object(hook, "repository", return_value="example-owner/Vapula"), \
             patch.object(hook, "beads_database", return_value="vap"):
            watcher = threading.Thread(target=hook.watch, args=(path,))
            watcher.start()
            self.until(lambda: any(e[0] == "heartbeat" for e in self.events))
            path.with_suffix(".stop").touch()
            watcher.join(timeout=4)
        self.assertEqual(self.events[0][0], "register")
        self.assertEqual(self.events[0][1]["instanceId"], "claude-code:old")
        self.assertEqual(self.events[0][1]["beadsDatabase"], "vap")
        self.assertEqual([e[0] for e in self.events].count("register"), 1)

    def test_backfill_only_trusts_the_owner_checkout_of_the_registered_repository(self):
        old = {"ownerPid": 1, "repository": "example-owner/Vapula", "sessionId": "cs-1", "sessionToken": "t"}
        with patch.object(hook, "owner_directory", return_value="/elsewhere"), \
             patch.object(hook, "repository", return_value="example-owner/Other"), \
             patch.object(hook, "beads_database", return_value="vap"):
            state = dict(old)
            self.assertTrue(hook.backfill_beads_database(state))
        # No database found: the session is kept and the check is not repeated.
        self.assertEqual(state, {**old, "beadsDatabase": None})
        self.assertFalse(hook.backfill_beads_database(state))
        with patch.object(hook, "owner_directory", return_value=None):
            state = {**old, "repository": None}
            hook.backfill_beads_database(state)
            self.assertEqual(state["sessionToken"], "t")


    # Watchers from before code reload -------------------------------------------

    def fake_watcher(self, path, lock=True, ignore_term=False):
        """A process whose argv is `PYTHON .../hook.py watch PATH`, like a watcher from older code.

        It holds the session lock, as a real one does, and writes .ready once it does.
        """
        script = self.root / "old" / "hook.py"
        script.parent.mkdir(exist_ok=True)
        script.write_text("import fcntl, signal, sys, time\nfrom pathlib import Path\n"
                          "state = Path(sys.argv[2])\n"
                          + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else "")
                          + ("held = state.with_suffix('.lock').open('a+')\nfcntl.flock(held, fcntl.LOCK_EX)\n"
                             if lock else "")
                          + "state.with_suffix('.ready').touch()\ntime.sleep(60)\n")
        child = subprocess.Popen([sys.executable, str(script), "watch", str(path)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.until(lambda: path.with_suffix(".ready").exists())
        path.with_suffix(".ready").unlink()
        return child

    def test_hook_replaces_a_watcher_from_before_reload_and_keeps_its_lease(self):
        path = self.owned_state("old-code", sessionId="cs-123", sessionToken="session-secret", beadsDatabase=None)
        old = self.fake_watcher(path)
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        marker = path.with_suffix(".watcher")
        self.addCleanup(lambda: path.with_suffix(".stop").touch() if path.exists() else None)
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner), \
             patch.object(hook, "OLD_WATCHER_SECONDS", 0):
            hook.mark("claude-code", {"session_id": "old-code"}, "working")
            self.assertEqual(old.wait(timeout=5), -15)  # SIGTERM: no cleanup, so the state stays.
            self.until(lambda: [e[1].get("status") for e in self.events if e[0] == "heartbeat"][-1:] == ["working"])
            # The new watcher heartbeats on the old lease and marks itself.
            self.assertNotIn("register", [e[0] for e in self.events])
            self.until(marker.exists)
            current = json.loads(marker.read_text())["pid"]
            self.assertNotEqual(current, old.pid)
            hook.mark("claude-code", {"session_id": "old-code"}, "idle")
            self.assertFalse(hook.replace_old_watcher(path))
            self.assertEqual(json.loads(marker.read_text())["pid"], current)
            path.with_suffix(".stop").touch()
            self.until(lambda: not path.exists())
        self.assertFalse(marker.exists())

    def test_old_watcher_replacement_never_touches_other_processes(self):
        path = self.owned_state("others", beadsDatabase=None)
        with patch.dict(os.environ, self.env):
            other_path = hook.state_path("claude-code", "someone-else", os.getpid())
        bridge.save_state(other_path, {"ownerPid": 1})
        other = self.fake_watcher(other_path)  # Same command, another state file.
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        with patch.object(hook, "OLD_WATCHER_SECONDS", 0):
            self.assertFalse(hook.replace_old_watcher(path))
        young = self.fake_watcher(path)
        # Too young to be from old code (it may be a watcher that has not marked itself yet).
        with patch.object(hook, "code_settled", return_value=True):
            self.assertFalse(hook.replace_old_watcher(path))
        with patch.object(hook, "OLD_WATCHER_SECONDS", 0):
            # A marked watcher can reload itself, so it is left alone.
            bridge.save_state(path.with_suffix(".watcher"), {"pid": young.pid})
            self.assertFalse(hook.replace_old_watcher(path))
            path.with_suffix(".watcher").unlink()
            # Installed code that just changed: a watcher that can reload is about to.
            with patch.object(hook, "code_settled", return_value=False):
                self.assertFalse(hook.replace_old_watcher(path))
            # A delivery in progress is never cut short.
            with path.with_suffix(".maillock").open("a+") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                self.assertFalse(hook.replace_old_watcher(path))
        self.assertEqual((other.poll(), sleeper.poll(), young.poll()), (None, None, None))
        with patch.object(hook, "OLD_WATCHER_SECONDS", 0):
            self.assertTrue(hook.replace_old_watcher(path))
        self.assertEqual(young.wait(timeout=5), -15)
        self.assertEqual((other.poll(), sleeper.poll()), (None, None))
        self.assertTrue(path.exists())

    def test_session_start_starts_a_watcher_even_when_replacement_fails(self):
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner), \
             patch.object(hook, "replace_old_watcher", side_effect=RuntimeError("boom")), \
             patch.object(hook, "start_watcher") as start:
            hook.begin("claude-code", {"session_id": "start-anyway", "cwd": str(self.root)})
            start.assert_called_once()
            # A status hook survives it too, and starts a watcher since none is marked.
            hook.mark("claude-code", {"session_id": "start-anyway"}, "working")
            self.assertEqual(start.call_count, 2)

    def test_old_watcher_that_outlives_sigterm_is_left_for_a_later_hook(self):
        path = self.owned_state("stubborn", beadsDatabase=None)
        old = self.fake_watcher(path, ignore_term=True)
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        sent = []
        real_send = hook.signal.pidfd_send_signal
        with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner), \
             patch.object(hook, "OLD_WATCHER_SECONDS", 0), patch.object(hook, "OLD_WATCHER_EXIT_WAIT", 0.3), \
             patch.object(hook.signal, "pidfd_send_signal", lambda fd, sig: sent.append(sig) or real_send(fd, sig)), \
             patch.object(hook, "start_watcher") as start:
            hook.mark("claude-code", {"session_id": "stubborn"}, "working")
            # Still running: a new watcher is started anyway (it finds the lock taken and exits).
            self.assertEqual((old.poll(), len(sent), start.call_count), (None, 1, 1))
            self.assertEqual(hook.read_json(path.with_suffix(".stopfail"))["pid"], old.pid)
            hook.mark("claude-code", {"session_id": "stubborn"}, "idle")
            self.assertEqual((len(sent), start.call_count), (1, 2))  # Not signalled again for a while...
            failed = hook.read_json(path.with_suffix(".stopfail"))
            bridge.save_state(path.with_suffix(".stopfail"),
                              {**failed, "at": failed["at"] - hook.OLD_WATCHER_RETRY_SECONDS - 1})
            hook.mark("claude-code", {"session_id": "stubborn"}, "idle")
            self.assertEqual(len(sent), 2)  # ...then tried again.
        # .maillock was released right after the signal, not held through the wait.
        with path.with_suffix(".maillock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_without_pidfds_no_watcher_is_stopped_and_nothing_fails(self):
        path = self.owned_state("no-pidfd", beadsDatabase=None)
        old = self.fake_watcher(path)
        owner = (os.getpid(), hook.process_record(os.getpid())[1])
        saved = os.pidfd_open
        del os.pidfd_open
        try:
            with patch.dict(os.environ, self.env), patch.object(hook, "harness_process", return_value=owner), \
                 patch.object(hook, "OLD_WATCHER_SECONDS", 0), patch.object(hook, "start_watcher") as start:
                self.assertFalse(hook.replace_old_watcher(path))
                hook.mark("claude-code", {"session_id": "no-pidfd"}, "working")
                start.assert_called_once()
        finally:
            os.pidfd_open = saved
        self.assertIsNone(old.poll())

    def test_code_settles_only_after_the_old_watcher_window(self):
        files = self.installed_copy()
        with patch.object(hook, "code_files", return_value=files):
            self.assertFalse(hook.code_settled())
            for file in files:
                os.utime(file, (time.time() - hook.OLD_WATCHER_SECONDS - 1,) * 2)
            self.assertTrue(hook.code_settled())


class ClientSettingTests(unittest.TestCase):
    """bridge.client_setting: environment, then client.env, then the fallback."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "client.env"
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("VAPULA_URL", "VAPULA_GITEA_HOST", "BEADS_OWNER", "VAPULA_COORD_REPO")}
        env = patch.dict(os.environ, {**clean, "VAPULA_CLIENT_CONFIG": str(self.config)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_environment_beats_file_beats_fallback(self):
        self.config.write_text("# comment\n\nVAPULA_URL = http://old:1 \n  VAPULA_URL=  http://file:8800  \n"
                               "OTHER=x\nnot a setting\n")
        self.assertEqual(bridge.client_setting("VAPULA_URL", bridge.DEFAULT_URL), "http://file:8800")
        with patch.dict(os.environ, {"VAPULA_URL": "http://env:1"}):
            self.assertEqual(bridge.client_setting("VAPULA_URL", bridge.DEFAULT_URL), "http://env:1")
        with patch.dict(os.environ, {"VAPULA_URL": ""}):  # An empty variable is unset.
            self.assertEqual(bridge.client_setting("VAPULA_URL", bridge.DEFAULT_URL), "http://file:8800")
        self.assertEqual(bridge.client_setting("BEADS_OWNER"), "")
        self.assertEqual(bridge.parser().parse_args(["--state-file", "s", "inbox"]).url, "http://file:8800")
        self.config.write_text("VAPULA_URL=http://file:8800\nVAPULA_URL=\n")  # Last line wins; empty is unset.
        self.assertEqual(bridge.client_setting("VAPULA_URL", bridge.DEFAULT_URL), "http://127.0.0.1:8800")

    def test_missing_or_unreadable_file_gives_the_fallback(self):
        self.assertEqual(bridge.client_setting("VAPULA_URL", bridge.DEFAULT_URL), "http://127.0.0.1:8800")
        self.config.mkdir()  # Unreadable as a file.
        self.assertEqual(bridge.client_setting("VAPULA_URL", "fallback"), "fallback")

    def test_repository_and_owner_come_from_the_file_and_are_unknown_without_it(self):
        repo = self.root / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                        "git@gitea.example.net:example-owner/Lads.git"], check=True)
        (repo / ".beads").mkdir()
        (repo / ".beads" / "metadata.json").write_text(json.dumps({"dolt_mode": "embedded"}))
        # Without VAPULA_GITEA_HOST, remote still resolves as provider-qualified host/owner/name (vap-x0f5).
        self.assertEqual(hook.repository(str(repo)), "gitea.example.net/example-owner/Lads")
        self.assertIsNone(hook.embedded_beads_warning(str(repo)))
        self.config.write_text("VAPULA_GITEA_HOST=gitea.example.net\n")
        self.assertEqual(hook.repository(str(repo)), "example-owner/Lads")
        self.assertIsNone(hook.embedded_beads_warning(str(repo)))  # No owner: nothing is the owner's.
        self.config.write_text("VAPULA_GITEA_HOST=gitea.example.net\nBEADS_OWNER=example-owner\n")
        self.assertIn("example-owner/Lads", hook.embedded_beads_warning(str(repo)))
        with patch.dict(os.environ, {"BEADS_OWNER": "someone-else"}):
            self.assertIsNone(hook.embedded_beads_warning(str(repo)))

    def test_repository_resolves_external_git_providers_directly(self):
        """vap-x0f5: repos on GitHub, Bitbucket, or custom Git servers resolve as host/owner/name."""
        self.config.write_text("VAPULA_GITEA_HOST=gitea.example.net\n")
        for label, remote_url, expected in (
            ("custom-ssh", "ssh://git@git-ssh.other.example/example-owner/exampleapp.git", "git-ssh.other.example/example-owner/exampleapp"),
            ("github-https", "https://github.com/octocat/hello-world.git", "github.com/octocat/hello-world"),
            ("bitbucket-scp", "git@bitbucket.org:team/service.git", "bitbucket.org/team/service"),
        ):
            with self.subTest(label):
                repo = self.root / f"ext-{label}"
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote_url], check=True)
                self.assertEqual(hook.repository(str(repo)), expected)


class AntigravityIdleLeaseTests(unittest.TestCase):
    """vap-hoos: keep Antigravity presence alive past 1h idle while process and conversation are open."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "antigravity-abc-123.json"
        self.status_path = self.path.with_suffix(".status")
        self.state = {"runtime": "antigravity", "ownerPid": 123, "ownerBirth": 456}
        self.path.write_text(json.dumps(self.state))
        self.status_path.write_text("idle")
        old = time.time() - hook.ANTIGRAVITY_IDLE_SECONDS - 600
        os.utime(self.status_path, (old, old))
        self.path.with_suffix(".push").write_text(json.dumps({"antigravityConversation": "0df6549f-9f7d-4796-a98b-0355df6931b1"}))
        self.path.with_suffix(".agy").write_text(json.dumps({"address": "127.0.0.1:41234", "token": "tok"}))
        hook._AGY_LIVENESS_CACHE.clear()

    def test_open_conversation_keeps_lease_alive_past_idle_timeout(self):
        meta = json.dumps({"response": {"conversationMetadata": {"metadata": {"createdAt": "2026-11-25T00:00:00Z"}}}})
        done = subprocess.CompletedProcess([], 0, stdout=meta, stderr="")
        with patch.object(hook, "live", return_value=True), \
                patch("subprocess.run", return_value=done) as run:
            self.assertFalse(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))
            # Cached within ANTIGRAVITY_LIVENESS_INTERVAL: second call does not re-spawn subprocess.
            self.assertFalse(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))
            self.assertEqual(run.call_count, 1)

    def test_archived_or_missing_conversation_or_unreachable_ls_expires_lease(self):
        archived = subprocess.CompletedProcess([], 0, stdout=json.dumps(
            {"response": {"conversationMetadata": {"archived": True, "metadata": {}}}}), stderr="")
        missing = subprocess.CompletedProcess([], 1, stdout="", stderr="conversation not found")
        unreachable = subprocess.CompletedProcess([], 1, stdout="", stderr="connection refused")
        for label, result in (("archived", archived), ("missing", missing), ("unreachable", unreachable)):
            with self.subTest(label):
                hook._AGY_LIVENESS_CACHE.clear()
                with patch.object(hook, "live", return_value=True), \
                        patch("subprocess.run", return_value=result):
                    self.assertTrue(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))

    def test_dead_owner_pid_expires_lease_without_querying_ls(self):
        with patch.object(hook, "live", return_value=False), \
                patch("subprocess.run") as run:
            self.assertTrue(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))
            run.assert_not_called()

    def test_idle_subagent_conversation_expires_promptly_while_owner_lives(self):
        """vap-aag9: subagent conversations (parentConversationId set) expire after ANTIGRAVITY_SUBAGENT_IDLE_SECONDS."""
        recent = time.time() - hook.ANTIGRAVITY_SUBAGENT_IDLE_SECONDS - 10
        os.utime(self.status_path, (recent, recent))
        subagent = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "response": {"conversationMetadata": {"metadata": {"parentConversationId": "1d182bf4-7328-4467-aabf-ad48bf248014"}}}
        }), stderr="")
        with patch.object(hook, "live", return_value=True), \
                patch("subprocess.run", return_value=subagent):
            self.assertTrue(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))

        # Unreachable LS within ANTIGRAVITY_IDLE_SECONDS still keeps presence alive.
        hook._AGY_LIVENESS_CACHE.clear()
        unreachable = subprocess.CompletedProcess([], 1, stdout="", stderr="connection refused")
        with patch.object(hook, "live", return_value=True), \
                patch("subprocess.run", return_value=unreachable):
            self.assertFalse(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))

    def transcript(self, name, *steps):
        """Write an Antigravity transcript of (source, created_at) steps and return its path."""
        path = self.root / f"{name}.jsonl"
        path.write_text("".join(json.dumps({"step_index": i, "source": source, "type": "USER_INPUT"
                                            if source == "USER_EXPLICIT" else "SYSTEM_MESSAGE",
                                            "created_at": at, "content": "x" * 50}) + "\n"
                                for i, (source, at) in enumerate(steps)))
        return path

    @staticmethod
    def at(stamp):
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()

    def conversation(self, digest, transcript, birth=456):
        path = self.root / f"antigravity-{digest}-123.json"
        path.write_text(json.dumps({**self.state, "ownerBirth": birth}))
        path.with_suffix(".transcript").write_text(json.dumps({"path": str(transcript)}))
        return path

    def test_left_conversation_expires_once_the_owner_types_in_another_one(self):
        """vap-91kw: agy keeps every conversation open, and mail pushed into a left one runs turns there.

        Only turns the owner typed decide which conversation of one agy process is in use.
        """
        recent = time.time() - hook.ANTIGRAVITY_SUBAGENT_IDLE_SECONDS - 10
        os.utime(self.status_path, (recent, recent))
        left = self.transcript("left", ("USER_EXPLICIT", "2026-12-09T01:54:12Z"),
                               ("SYSTEM", "2026-12-11T19:22:05Z"))  # Pushed mail, newer than any typed turn.
        self.path.with_suffix(".transcript").write_text(json.dumps({"path": str(left)}))
        current = self.transcript("current", ("USER_EXPLICIT", "2026-12-10T01:35:05Z"),
                                  ("SYSTEM", "2026-12-11T19:22:06Z"))
        other = self.conversation("def", current)
        other.with_suffix(".push").write_text(self.path.with_suffix(".push").read_text())
        other.with_suffix(".agy").write_text(self.path.with_suffix(".agy").read_text())
        open_meta = subprocess.CompletedProcess([], 0, stdout=json.dumps(
            {"response": {"conversationMetadata": {"metadata": {}}}}), stderr="")
        with patch.object(hook, "live", return_value=True), patch("subprocess.run", return_value=open_meta):
            self.assertTrue(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))
            other.with_suffix(".status").write_text("idle")
            os.utime(other.with_suffix(".status"), (recent, recent))
            self.assertFalse(hook.antigravity_idle_expired(self.state, other, other.with_suffix(".status"), "idle"))

    def test_conversation_stays_when_no_other_one_has_a_newer_typed_turn(self):
        recent = time.time() - hook.ANTIGRAVITY_SUBAGENT_IDLE_SECONDS - 10
        os.utime(self.status_path, (recent, recent))
        mine = self.transcript("mine", ("USER_EXPLICIT", "2026-12-10T01:35:05Z"))
        self.path.with_suffix(".transcript").write_text(json.dumps({"path": str(mine)}))
        cases = {
            "older typed turn": self.transcript("older", ("USER_EXPLICIT", "2026-12-09T01:54:12Z"),
                                                ("SYSTEM", "2026-12-11T19:22:05Z")),
            "transcript missing": self.root / "missing.jsonl",
        }
        open_meta = subprocess.CompletedProcess([], 0, stdout=json.dumps(
            {"response": {"conversationMetadata": {"metadata": {}}}}), stderr="")
        for label, transcript in cases.items():
            with self.subTest(label):
                hook._AGY_LIVENESS_CACHE.clear()
                other = self.conversation("def", transcript)
                with patch.object(hook, "live", return_value=True), patch("subprocess.run", return_value=open_meta):
                    self.assertFalse(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))
        with self.subTest("another agy process with the same pid"):
            hook._AGY_LIVENESS_CACHE.clear()
            self.conversation("def", self.transcript("newer", ("USER_EXPLICIT", "2026-12-11T20:00:00Z")), birth=999)
            with patch.object(hook, "live", return_value=True), patch("subprocess.run", return_value=open_meta):
                self.assertFalse(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))

    def test_copy_made_by_mail_in_another_process_goes_and_the_one_on_screen_stays(self):
        """Seen 2026-12-11: every agy process shares one language server, and mail pushed into
        conversation B (open in another TUI) registered B under this process too. B's transcript has
        newer typed turns than A's, but they were typed in the other TUI, before the copy registered.
        """
        recent = time.time() - hook.ANTIGRAVITY_SUBAGENT_IDLE_SECONDS - 10
        on_screen = self.transcript("a", ("USER_EXPLICIT", "2026-12-08T01:54:12Z"), ("SYSTEM", "2026-12-11T19:22:05Z"))
        elsewhere = self.transcript("b", ("USER_EXPLICIT", "2026-12-10T01:35:05Z"), ("SYSTEM", "2026-12-11T19:22:06Z"))
        self.path.with_suffix(".transcript").write_text(json.dumps({"path": str(on_screen), "since": self.at("2026-12-06T04:49:00Z")}))
        copy = self.conversation("def", elsewhere)
        copy.with_suffix(".transcript").write_text(json.dumps({"path": str(elsewhere), "since": self.at("2026-12-11T15:50:45Z")}))
        for path in (self.path, copy):
            path.with_suffix(".push").write_text(json.dumps({"antigravityConversation": "0df6549f-9f7d-4796-a98b-0355df6931b1"}))
            path.with_suffix(".agy").write_text(json.dumps({"address": "127.0.0.1:41234", "token": "tok"}))
            path.with_suffix(".status").write_text("idle")
            os.utime(path.with_suffix(".status"), (recent, recent))
        open_meta = subprocess.CompletedProcess([], 0, stdout=json.dumps(
            {"response": {"conversationMetadata": {"metadata": {}}}}), stderr="")
        with patch.object(hook, "live", return_value=True), patch("subprocess.run", return_value=open_meta):
            self.assertTrue(hook.antigravity_idle_expired(self.state, copy, copy.with_suffix(".status"), "idle"))
            self.assertFalse(hook.antigravity_idle_expired(self.state, self.path, self.status_path, "idle"))
        # Without a recorded start, the .lock file (made at registration) stands in.
        copy.with_suffix(".transcript").write_text(json.dumps({"path": str(elsewhere)}))
        copy.with_suffix(".lock").write_text("")
        self.assertEqual(agy_capture.typed_here(copy, hook.read_json), 0.0)

    def test_last_typed_at_reads_back_across_chunks_and_ignores_pushed_mail(self):
        steps = [("USER_EXPLICIT", "2026-12-10T01:35:05Z")] + [("SYSTEM", "2026-12-11T19:22:05Z")] * 40
        path = self.transcript("long", *steps)
        expected = datetime.datetime(2026, 12, 10, 1, 35, 5, tzinfo=datetime.timezone.utc).timestamp()
        agy_capture._TYPED_CACHE.clear()
        self.assertEqual(agy_capture.last_typed_at(str(path), chunk=97), expected)
        agy_capture._TYPED_CACHE.clear()
        self.assertEqual(agy_capture.last_typed_at(str(path), chunk=97, limit=500), 0.0)
        self.assertIsNone(agy_capture.last_typed_at(str(self.root / "missing.jsonl")))

    def test_conversation_without_a_noted_transcript_uses_the_cli_one(self):
        """Conversations running before this change have no .transcript until their next turn."""
        transcript = Path(self.tmp.name) / "home/.gemini/antigravity-cli/brain/0df6549f-9f7d-4796-a98b-0355df6931b1"
        with patch.object(Path, "home", return_value=Path(self.tmp.name) / "home"):
            self.assertEqual(agy_capture.transcript_of(self.path, hook.read_json),
                             str(transcript / ".system_generated/logs/transcript.jsonl"))
            self.path.with_suffix(".push").write_text(json.dumps({"antigravityConversation": "../x"}))
            self.assertIsNone(agy_capture.transcript_of(self.path, hook.read_json))

    def test_turn_hooks_remember_the_transcript(self):
        path = self.root / "antigravity-xyz-1.json"
        agy_capture.note_transcript(path, {"transcriptPath": "/t/one.jsonl"}, bridge.save_state)
        agy_capture.note_transcript(path, {"transcriptPath": "/t/two.jsonl"}, bridge.save_state)
        agy_capture.note_transcript(self.root / "antigravity-q-1.json", {}, bridge.save_state)
        self.assertEqual(hook.read_json(path.with_suffix(".transcript"))["path"], "/t/one.jsonl")
        self.assertFalse((self.root / "antigravity-q-1.transcript").exists())

    def test_watch_cleanup_preserves_agy_while_owner_pid_lives_and_removes_when_dead(self):
        """vap-hoos: .agy LS credentials survive watcher exit while ownerPid is still alive."""
        agy = self.path.with_suffix(".agy")
        self.path.with_suffix(".stop").write_text("")
        with patch.object(hook, "live", return_value=True), \
                patch.object(hook, "code_fingerprint", return_value=()):
            hook.watch(self.path)
        self.assertTrue(agy.exists())
        self.assertFalse(self.path.exists())

        # Once ownerPid is gone, .agy is cleaned up too.
        self.path.write_text(json.dumps(self.state))
        with patch.object(hook, "live", return_value=False), \
                patch.object(hook, "code_fingerprint", return_value=()):
            hook.watch(self.path)
        self.assertFalse(agy.exists())


class AgyCapturePacerTest(unittest.TestCase):
    """vap-aphv: a session whose credentials never show up stops scanning /proc 4 times a second."""

    def test_a_new_turn_is_tried_every_loop_then_every_slow_interval(self):
        now = [0.0]
        pace = hook.agy_capture.AgyCapturePacer(clock=lambda: now[0])
        self.assertTrue(pace.due("working", 1))
        now[0] = 1.0
        self.assertTrue(pace.due("working", 1) and pace.fast())
        now[0] = hook.agy_capture.CAPTURE_FAST_SECONDS + 1
        self.assertTrue(pace.due("working", 1))
        self.assertFalse(pace.fast())
        now[0] += 1
        self.assertFalse(pace.due("working", 1))
        now[0] += hook.agy_capture.CAPTURE_SLOW_SECONDS
        self.assertTrue(pace.due("working", 1))

    def test_a_status_change_restarts_the_fast_pace(self):
        now = [0.0]
        pace = hook.agy_capture.AgyCapturePacer(clock=lambda: now[0])
        pace.due("working", 1)
        now[0] = hook.agy_capture.CAPTURE_FAST_SECONDS * 3
        pace.due("working", 1)
        now[0] += 1
        self.assertFalse(pace.due("working", 1))
        self.assertTrue(pace.due("working", 2))  # The status file was written again: a new turn.
        self.assertTrue(pace.fast())

    def test_an_idle_session_is_tried_at_the_slow_pace(self):
        now = [0.0]
        pace = hook.agy_capture.AgyCapturePacer(clock=lambda: now[0])
        self.assertTrue(pace.due("idle", 1))
        self.assertFalse(pace.fast())
        now[0] = 1.0
        self.assertFalse(pace.due("idle", 1))
        now[0] = hook.agy_capture.CAPTURE_SLOW_SECONDS + 1
        self.assertTrue(pace.due("idle", 1))

    def test_recapture_asks_for_the_fast_loop_only_while_the_fast_pace_lasts(self):
        now = [0.0]
        pace = hook.agy_capture.AgyCapturePacer(clock=lambda: now[0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            calls = []
            def api(owner, conv, agy_path):
                calls.append(conv)
                return False
            read = lambda p: {"antigravityConversation": "c1"}
            state = {"ownerPid": 1}
            self.assertTrue(hook.agy_capture.recapture(state, path, "working", pace, read, api, None))
            now[0] = hook.agy_capture.CAPTURE_FAST_SECONDS + 1
            self.assertFalse(hook.agy_capture.recapture(state, path, "working", pace, read, api, None))
            now[0] += 1
            self.assertFalse(hook.agy_capture.recapture(state, path, "working", pace, read, api, None))
            self.assertEqual(calls, ["c1", "c1"])  # The third loop was not due: no /proc scan.


class ChildEntriesTest(unittest.TestCase):
    """vap-aphv: the credential scan reads the session's children, not every process."""

    def test_children_come_from_the_task_children_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            for tid, kids in (("10", "12 11 "), ("13", "14\n")):
                (proc / "10" / "task" / tid).mkdir(parents=True)
                (proc / "10" / "task" / tid / "children").write_text(kids)
            for pid in ("10", "11", "12", "14", "99"):
                (proc / pid).mkdir(exist_ok=True)
            got = hook.agy_capture.child_entries(10, proc)
            self.assertEqual([p.name for p in got], ["11", "12", "14"])

    def test_without_children_files_every_process_is_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "10" / "task" / "10").mkdir(parents=True)
            (proc / "99").mkdir()
            (proc / "self").mkdir()
            got = hook.agy_capture.child_entries(10, proc)
            self.assertEqual(sorted(p.name for p in got), ["10", "99"])

    def test_the_installed_capture_module_is_watched_for_reloads(self):
        self.assertIn(Path(hook.agy_capture.__file__).resolve(), hook.code_files())


class NothingToDoTests(unittest.TestCase):
    """The early exit of the tool and mail hooks, run as the harness runs them."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        patched = patch.dict(os.environ, {"VAPULA_COORD_STATE_DIR": str(self.state)})
        patched.start()
        self.addCleanup(patched.stop)

    def flag(self, text, runtime="claude-code", session="s1", pid="42"):
        path = hook.state_path(runtime, session, pid)
        path.with_suffix(".mail").write_text(text)

    def test_tool_stops_early_only_without_bd(self):
        event = lambda command: json.dumps({"session_id": "s1", "tool_input": {"command": command}})
        self.assertTrue(early_exit.nothing_to_do(["tool", "claude-code"], event("ls -la")))
        for command in ("bd update x-1 --claim", "cd a && bd close x-1", ["bash", "-c", "bd close x-1"], ["ls"], None):
            self.assertFalse(early_exit.nothing_to_do(["tool", "claude-code"], event(command)), command)

    def test_mail_stops_early_only_without_unread_mail(self):
        event = json.dumps({"session_id": "s1"})
        check = lambda runtime="claude-code": early_exit.nothing_to_do(["mail", runtime], event)
        self.assertTrue(check())
        self.flag('{"unread": 0}')
        self.flag('{"unread": 3}', session="other")
        self.assertTrue(check())
        self.flag('{"unread": 1}', pid="43")
        self.assertFalse(check())
        self.assertTrue(check("codex"))
        self.flag('{"unread": 2}', runtime="codex", pid="managed")
        self.assertFalse(check("codex"))

    def test_anything_unusual_runs_the_full_hook(self):
        for raw in ("", "[]", "{", "{}", '{"session_id": 5}'):
            self.assertFalse(early_exit.nothing_to_do(["mail", "claude-code"], raw), raw)
        self.assertFalse(early_exit.nothing_to_do(["status", "claude-code", "idle"], '{"session_id": "s1"}'))
        self.flag("not json")
        self.assertFalse(early_exit.nothing_to_do(["mail", "claude-code"], '{"session_id": "s1"}'))

    def test_both_programs_stop_before_the_heavy_modules(self):
        for name in ("hook.py", "hook_quick.py"):
            program = str(Path(hook.__file__).with_name(name))
            run = lambda command: subprocess.run(
                [sys.executable, "-S", "-E", "-X", "importtime", program, "tool", "claude-code"], text=True,
                capture_output=True, input=json.dumps({"session_id": "s1", "tool_input": {"command": command}}))
            quick, full = run("ls"), run("bd ready")
            self.assertEqual((quick.returncode, quick.stdout, full.returncode, full.stdout), (0, "", 0, ""), name)
            self.assertNotIn("mail_signing", quick.stderr)
            self.assertIn("mail_signing", full.stderr)

    def test_the_quick_program_records_a_claim_like_hook_py(self):
        runtime, owner = "claude-code", subprocess.Popen(["sleep", "30"])
        self.addCleanup(owner.wait)
        self.addCleanup(owner.kill)
        path = hook.state_path(runtime, "s1", owner.pid)
        bridge.save_state(path, {"ownerBirth": hook.process_record(owner.pid)[1]})
        event = json.dumps({"session_id": "s1", "tool_input": {"command": "bd update x-1 --claim"}})
        import runpy
        program = str(Path(hook.__file__).with_name("hook_quick.py"))
        with patch.object(sys, "argv", [program, "tool", runtime]), patch.object(sys, "stdin", io.StringIO(event)), \
             patch.object(hook, "harness_process", return_value=(owner.pid, hook.process_record(owner.pid)[1])):
            runpy.run_path(program, run_name="__main__")
        self.assertEqual(hook.current_bead(path.with_suffix(".bead")), "x-1")


if __name__ == "__main__":
    unittest.main()
