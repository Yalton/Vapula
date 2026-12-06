"""Antigravity workers: launch, status and activity from agy's stream-json (vap-ysdr).

No test starts Docker or agy: the docker calls are patched. The stream-json logs
in fixtures/antigravity are real agy 1.4.12 worker runs from 2026-11-07
(vap-oq1a), launched with launch_args on gemini-3.8-flash-low:
- write.log: a writing worker creates hello.txt and runs cat;
- ro.log: a read-only worker reads README.md, and its write_file is auto-denied;
- cmd.log: a read-only worker's run_command is refused by the deny rule;
- fail.log: an unknown --model, so agy exits 1 with an ERROR result.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import antigravity, antigravity_worker, isolation, launch, usage
from fleet.opencode_config import TEAM_MCP_NAME
from fleet.settings import ResolvedEngine
from vapula import worker_events

NAME = "fleet-direct-0123456789abcdef"
ENGINE = ResolvedEngine("antigravity", "antigravity", "gemini-4-argon-high")
WORKER = isolation.Worker(NAME, antigravity_worker.ENDPOINT, antigravity_worker.KEY, "sess", isolation.ANTIGRAVITY)


FIXTURES = Path(__file__).parent / "fixtures" / "antigravity"


def lines(*messages):
    return [(f"2026-11-03T12:00:{i:02d}Z", m if isinstance(m, str) else json.dumps(m)) for i, m in enumerate(messages)]


def fixture(name):
    return lines(*FIXTURES.joinpath(name).read_text().splitlines())


def step(index, state, **fields):
    return {"event": "step_update", "step_update": {"conversation_id": "c", "step_index": index, "state": state,
                                                   **fields}}


def result(**fields):
    return {"event": "result", "result": {"conversation_id": "c", "num_turns": 1, **fields}}


class LaunchArgsTests(unittest.TestCase):
    def test_agy_runs_headless_with_credits_off_and_no_token_on_argv(self):
        args, env = antigravity_worker.launch_args(NAME, Path("/w"), "do it", "sess", Path("/copies/x"))
        flat = " ".join(args)
        self.assertIn("type=bind,src=/copies/x,dst=/fleet-agy,readonly", args)
        self.assertIn(antigravity_worker.LABEL, args)
        command = args[-1]
        self.assertIn('agy -p "$FLEET_PROMPT" --output-format stream-json', command)
        self.assertIn("--dangerously-skip-permissions", command)
        self.assertIn('--print-timeout "$FLEET_AGY_TIMEOUT"', command)
        # A file on the read-only mount, not inline JSON: nothing the agent runs can change it.
        self.assertEqual(env["FLEET_AGY_SETTINGS"], f"/fleet-agy/{antigravity.SESSION_SETTINGS}")
        self.assertIn('cp -R /fleet-agy/.gemini/. "$HOME/.gemini/"', command)
        self.assertEqual(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
        self.assertEqual(env["FLEET_AGY_MODEL"], antigravity_worker.MODEL)
        self.assertNotIn("do it", flat)  # the prompt travels in the environment
        # The master home is never mounted; only the worker's copy.
        self.assertNotIn(str(antigravity.HOME), flat)
        self.assertIn("--user", args)

    def test_a_read_only_worker_gets_no_auto_approval(self):
        args, env = antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), read_only=True,
                                                   model="gemini-4-argon-low")
        self.assertNotIn("--dangerously-skip-permissions", args[-1])
        self.assertEqual(env["FLEET_AGY_MODEL"], "gemini-4-argon-low")


class ResumeTests(unittest.TestCase):
    def test_a_resumable_worker_links_its_conversation_into_the_state_mount(self):
        args, env = antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), state=Path("/w.agy-state"))
        self.assertIn(f"type=bind,src=/w.agy-state,dst={antigravity_worker.STATE_MOUNT}", args)
        command = args[-1]
        self.assertLess(command.index("cp -R"), command.index("ln -s"))
        self.assertLess(command.index("ln -s"), command.index("exec agy"))
        self.assertNotIn("--conversation", command)
        self.assertNotIn("FLEET_AGY_CONVERSATION", env)

    def test_a_resumed_turn_names_the_conversation_from_the_environment(self):
        args, env = antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), state=Path("/st"),
                                                   resume="c0nv-1")
        self.assertIn('--conversation "$FLEET_AGY_CONVERSATION" 2>&1', args[-1])
        self.assertEqual(env["FLEET_AGY_CONVERSATION"], "c0nv-1")
        with self.assertRaises(ValueError):
            antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), resume="c0nv-1")

    def test_the_links_survive_the_container_in_a_real_shell(self):
        # The link step against a fake home and state mount: agy's writes land in the state.
        with tempfile.TemporaryDirectory() as root:
            home, state = Path(root) / "home", Path(root) / "state"
            (home / ".gemini/antigravity-cli/conversations").mkdir(parents=True)
            (home / ".gemini/antigravity-cli/conversations/master.db").write_text("owner's")
            step = antigravity_worker.STATE_LINKS.replace(antigravity_worker.STATE_MOUNT, str(state))
            subprocess.run(["sh", "-c", step + 'echo x > "$HOME/.gemini/antigravity-cli/conversations/c.db"'],
                           env={"HOME": str(home), "PATH": os.environ["PATH"]}, check=True)
            self.assertEqual(sorted(p.name for p in (state / "conversations").iterdir()), ["c.db"])
            self.assertTrue((state / "brain").is_dir())

    def test_the_conversation_id_comes_from_the_log(self):
        with patch("fleet.claude_worker._log_lines", return_value=list(fixture("write.log"))):
            conversation = antigravity_worker.conversation_id(NAME)
        self.assertEqual(conversation, "af507920-0454-4d9c-94a9-29e610575a58")  # the fixture's init event
        with patch("fleet.claude_worker._log_lines", return_value=lines(step(0, "DONE"))):
            self.assertEqual(antigravity_worker.conversation_id(NAME), "c")
        with patch("fleet.claude_worker._log_lines", return_value=lines("jetski: no output produced")):
            self.assertEqual(antigravity_worker.conversation_id(NAME), "")


class McpTests(unittest.TestCase):
    ENV = {"FLEET_TEAM_MCP_URL": "http://172.20.0.1:8790/team-mcp",
           "FLEET_FETCH_MCP_URL": "http://172.20.0.1:8793/mcp", "FLEET_FETCH_GEMINI_TOKEN": "fetch-secret-1",
           "FLEET_MEDIA_MCP_URL": "", "FLEET_MEDIA_MCP_TOKEN": ""}

    def setUp(self):
        # These cases are about the team and remote servers; LocalMcpTests covers the stdio ones.
        no_local = patch("fleet.claude_worker.MCP", ())
        no_local.start()
        self.addCleanup(no_local.stop)

    def launch(self, **kwargs):
        with patch.dict(os.environ, self.ENV):
            return antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), **kwargs)

    def test_a_team_worker_gets_the_team_and_its_remote_servers_in_agys_format(self):
        args, env = self.launch(team_token="team-secret-1", agent_id="gemini")
        servers = json.loads(env["FLEET_MCP_CONFIG"])["mcpServers"]
        # The shape `agy mcp add --header` writes; agy sends the header text as written.
        self.assertEqual(servers[TEAM_MCP_NAME], {"serverUrl": self.ENV["FLEET_TEAM_MCP_URL"],
                                                  "headers": {"Authorization": "Bearer team-secret-1"},
                                                  "disabled": False})
        self.assertEqual(servers["fetch"]["headers"], {"Authorization": "Bearer fetch-secret-1"})
        command = args[-1]
        # Written into the private home after the master's copy, then unset before agy runs.
        self.assertLess(command.index("cp -R"), command.index("FLEET_MCP_CONFIG"))
        self.assertLess(command.index("unset FLEET_MCP_CONFIG"), command.index("exec agy"))
        self.assertIn('> "$HOME/.gemini/config/mcp_config.json"', command)
        flat = " ".join(args)
        self.assertNotIn("team-secret-1", flat)
        self.assertNotIn("fetch-secret-1", flat)
        detail = isolation.launch_diagnostic("Bearer team-secret-1 and Bearer fetch-secret-1 rejected", env)
        self.assertNotIn("secret-1", detail)

    def test_the_written_file_is_what_agy_reads(self):
        # Run the command's MCP step in a real shell, agy replaced by a reader.
        args, env = self.launch(team_token="team-secret-1", agent_id="gemini")
        with tempfile.TemporaryDirectory() as home:
            step = args[-1].split("umask 0007; ", 1)[1].split("git config", 1)[0]
            result = subprocess.run(["sh", "-c", step + 'stat -c %a "$HOME/.gemini/config/mcp_config.json"; '
                                     'echo "${FLEET_MCP_CONFIG-unset}"'],
                                    env={"HOME": home, "PATH": os.environ["PATH"], **env},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.split(), ["600", "unset"])
            written = json.loads((Path(home) / ".gemini/config/mcp_config.json").read_text())
        self.assertEqual(written, json.loads(env["FLEET_MCP_CONFIG"]))

    def test_no_servers_leaves_the_command_as_before(self):
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": "", "FLEET_FETCH_MCP_URL": "",
                                     "FLEET_MEDIA_MCP_URL": ""}):
            args, env = antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), agent_id="gemini")
        self.assertNotIn("FLEET_MCP_CONFIG", env)
        self.assertEqual(args[-1], antigravity_worker.COMMAND)

    def test_a_read_only_worker_gets_the_team_endpoint_only(self):
        # A read-only lead or reviewer talks to its team, as on Claude Code; no remote servers.
        args, env = self.launch(read_only=True, team_token="team-secret-1", agent_id="gemini")
        self.assertEqual(set(json.loads(env["FLEET_MCP_CONFIG"])["mcpServers"]), {TEAM_MCP_NAME})
        _, env = self.launch(read_only=True, agent_id="gemini")
        self.assertNotIn("FLEET_MCP_CONFIG", env)

    def test_a_missing_agent_token_never_borrows_another(self):
        _, env = self.launch(agent_id="claude")
        self.assertNotIn("FLEET_MCP_CONFIG", env)



class LocalMcpTests(unittest.TestCase):
    """The image's stdio MCP servers, as a Claude Code worker gets them (vap-ukd4)."""

    def launch(self, **kwargs):
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": "", "FLEET_FETCH_MCP_URL": "",
                                     "FLEET_MEDIA_MCP_URL": ""}):
            return antigravity_worker.launch_args(NAME, Path("/w"), "p", "s", Path("/c"), **kwargs)

    def test_a_writing_worker_gets_the_images_stdio_servers_in_agys_format(self):
        from fleet import claude_worker
        with patch("fleet.claude_worker.MCP", ("serena", "playwright", "eyesol8")):
            args, env = self.launch(agent_id="gemini")
        servers = json.loads(env["FLEET_MCP_CONFIG"])["mcpServers"]
        self.assertEqual(set(servers), {"serena", "playwright", "eyesol8"})
        for name, entry in servers.items():
            # The shape `agy mcp add` writes for a command; the same programs Claude Code starts.
            self.assertEqual(set(entry), {"command", "args", "disabled"})
            self.assertFalse(entry["disabled"])
            self.assertEqual(entry["command"], claude_worker.MCP_SERVERS[name]["command"])
        self.assertEqual(servers["playwright"]["args"], claude_worker.MCP_SERVERS["playwright"]["args"])
        serena = servers["serena"]["args"]
        self.assertEqual(serena[serena.index("--context") + 1], "antigravity")
        self.assertIn("/workspace", serena)
        # Claude Code's own entry is left as it was.
        self.assertIn("claude-code", claude_worker.MCP_SERVERS["serena"]["args"])
        self.assertIn("mcp_config.json", args[-1])

    def test_fleet_claude_mcp_chooses_the_servers(self):
        with patch("fleet.claude_worker.MCP", ("eyesol8",)):
            _, env = self.launch()
        self.assertEqual(set(json.loads(env["FLEET_MCP_CONFIG"])["mcpServers"]), {"eyesol8"})
        with patch("fleet.claude_worker.MCP", ("nope",)), self.assertRaises(ValueError):
            self.launch()

    def test_a_read_only_worker_gets_no_stdio_server(self):
        # Its deny rules allow only the team tools; Serena's tools can edit.
        with patch("fleet.claude_worker.MCP", ("serena", "playwright", "eyesol8")):
            args, env = self.launch(read_only=True)
        self.assertNotIn("FLEET_MCP_CONFIG", env)
        self.assertNotIn("mcp_config", args[-1])

class StartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        home = self.root / "antigravity" / ".gemini"
        home.mkdir(parents=True)
        (home / "oauth_creds.json").write_text("{}")
        patcher = patch.multiple(antigravity, HOME=self.root / "antigravity", COPIES=self.root / "copies")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_start_copies_the_home_and_runs_the_container(self):
        with patch("fleet.isolation._run") as run:
            worker = antigravity_worker.start(str(self.root), "p", name=NAME, model="gemini-4-argon")
        self.assertEqual((worker.container, worker.runtime), (NAME, isolation.ANTIGRAVITY))
        self.assertTrue((self.root / "copies" / NAME / ".gemini" / "oauth_creds.json").exists())
        self.assertEqual(run.call_args.kwargs["env"]["FLEET_PROMPT"], "p")

    def test_a_failed_docker_run_removes_the_copy(self):
        failure = subprocess.CalledProcessError(125, ["docker"], stderr="boom")
        with patch("fleet.isolation._run", side_effect=failure), \
                patch("fleet.isolation.stop_worker", side_effect=lambda name: antigravity.remove_home(None, name)):
            with self.assertRaisesRegex(RuntimeError, "failed to start"):
                antigravity_worker.start(str(self.root), "p", name=NAME)
        self.assertFalse((self.root / "copies" / NAME).exists())

    def test_without_a_sign_in_nothing_starts(self):
        (self.root / "antigravity" / ".gemini" / "oauth_creds.json").unlink()
        (self.root / "antigravity" / ".gemini").rmdir()
        with patch("fleet.isolation._run") as run, self.assertRaises(antigravity.NotConfigured):
            antigravity_worker.start(str(self.root), "p", name=NAME)
        run.assert_not_called()


class StatusTests(unittest.TestCase):
    def status(self, state, code, log=(), started=None):
        import time
        started = time.time() if started is None else started
        with patch("fleet.claude_worker._inspect", return_value=(state, code, started)), \
                patch("fleet.claude_worker._log_lines", return_value=list(log)):
            return isolation.terminal_status(WORKER)

    def test_exit_zero_with_a_clean_result_is_finished(self):
        self.assertEqual(self.status("exited", 0, fixture("write.log")), "FINISHED")
        # A read-only worker whose write was refused still finished its turn.
        self.assertEqual(self.status("exited", 0, fixture("ro.log")), "FINISHED")

    def test_an_error_result_or_cut_short_turn_is_an_error(self):
        self.assertEqual(self.status("exited", 1, fixture("fail.log")), "ERROR")
        # The ERROR result decides even if agy had exited 0.
        self.assertEqual(self.status("exited", 0, fixture("fail.log")), "ERROR")
        self.assertEqual(self.status("exited", 0, lines(result(status="SUCCESS", finished_reason="print_timeout"))),
                         "ERROR")
        self.assertEqual(self.status("exited", 3, lines('AGY_ERROR: {"code": "RESOURCE_EXHAUSTED"}')), "ERROR")

    def test_running_is_none_until_quiet_past_its_agents_idle_limit(self):
        from fleet import worker_limits
        with patch.object(worker_limits, "limits", return_value=(5400, None)), \
             patch.object(worker_limits, "last_log_activity", return_value=None):
            self.assertIsNone(self.status("running", None))
            self.assertEqual(self.status("running", None, started=0.0), "ERROR")  # silent since its start


class EventTests(unittest.TestCase):
    def events(self, *messages, log=None):
        with patch("fleet.claude_worker._log_lines", return_value=log or lines(*messages)):
            return worker_events.fetch_events(WORKER, None)

    def test_a_real_run_becomes_activity(self):
        got = self.events(log=fixture("write.log"))
        self.assertEqual([event["type"] for event in got],
                         ["tool_call", "tool_call", "tool_call", "tool_call", "token", "step_finish"])
        write, done, cat = got[0], got[1], got[3]
        self.assertEqual((write["tool"], write["args"], write["status"], write["callId"]),
                         ("write_file", {"Path": "/workspace/hello.txt"}, "running", "2"))
        self.assertEqual((done["status"], done["callId"]), ("completed", "2"))
        self.assertEqual((cat["tool"], cat["args"], cat["status"]), ("run_command", {"CommandLine": "cat hello.txt"},
                                                                     "completed"))
        self.assertIn("hi", cat["output"])
        self.assertEqual((got[4]["content"], got[4]["partId"]), ("done.", "5"))
        self.assertEqual(got[5]["tokens"]["total_tokens"], 20746)
        self.assertEqual(got[5]["cost"], 0)
        self.assertEqual(len({event["id"] for event in got}), len(got))
        self.assertEqual(got, self.events(log=fixture("write.log")))  # stable ids

    def test_refusals_and_failures_show_as_errors(self):
        refused = [event for event in self.events(log=fixture("cmd.log")) if event["type"] == "tool_call"]
        self.assertEqual(refused[-1]["status"], "error")
        self.assertIn("Permission denied", refused[-1]["output"])
        denied = [event for event in self.events(log=fixture("ro.log")) if event["type"] == "error"]
        self.assertEqual(len(denied), 1)
        self.assertIn("auto-denied", denied[0]["error"])
        failed = [event for event in self.events(log=fixture("fail.log")) if event["type"] == "error"]
        self.assertTrue(failed)
        self.assertIn("invalid model selection", failed[-1]["error"])

    def test_a_token_in_the_stream_is_redacted_everywhere(self):
        secret = "ya29." + "B" * 40
        got = self.events(step(1, "ACTIVE", step_type="agent_response", text_delta=f"found {secret}"),
                          step(2, "DONE", step_type="tool", tool_name="run_command",
                               tool_info={"name": "run_command", "parameters": {"CommandLine": f"cat x # {secret}"},
                                          "output": secret}),
                          f"AGY_ERROR: bad token {secret}")
        self.assertTrue(got)
        self.assertNotIn(secret, json.dumps(got))
        self.assertIn("[redacted]", json.dumps(got))
    def test_limit_and_sign_in_lines_are_errors_the_engine_can_read(self):
        got = self.events("AGY_ERROR: individual quota reached for gemini-4-argon",
                          "error: Authentication expired. Please log back in.", "plain progress line")
        self.assertEqual([event["type"] for event in got], ["error", "error"])
        self.assertTrue(usage.limit_error(got[0]["error"]))
        self.assertTrue(usage.auth_expired(got))

    def test_an_antigravity_worker_takes_no_message_mid_turn(self):
        with self.assertRaisesRegex(RuntimeError, "mid-turn"):
            worker_events.send_message(WORKER, "hi", provider="antigravity")


class IsolationHookTests(unittest.TestCase):
    def test_stop_worker_removes_the_home_copy_once_the_container_is_gone(self):
        gone = subprocess.CompletedProcess([], 1, "", "Error: No such object: x")
        with patch("subprocess.run", return_value=gone), patch("fleet.antigravity.remove_home") as remove:
            isolation.stop_worker(NAME)
        remove.assert_called_once_with(None, NAME)

    def test_stop_worker_keeps_the_copy_while_the_container_remains(self):
        there = subprocess.CompletedProcess([], 0, "[]", "")
        with patch("subprocess.run", return_value=there), patch("fleet.antigravity.remove_home") as remove, \
                patch("time.monotonic", side_effect=[0, 100]), self.assertRaises(RuntimeError):
            isolation.stop_worker(NAME)
        remove.assert_not_called()


class LaunchStartTests(unittest.TestCase):
    def test_antigravity_mints_no_grant_and_runs_agy(self):
        with patch("fleet.broker_client.register") as register, \
                patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start", return_value=WORKER) as start:
            got = launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE)
        register.assert_not_called()
        self.assertEqual(got, (WORKER, ""))
        start.assert_called_once_with("/w", "p", name=NAME, model="gemini-4-argon-high")


    def test_a_read_only_role_starts_on_antigravity(self):
        # vap-cfs7: any provider plans, reviews and leads; agy's settings keep the rules.
        with patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start", return_value=WORKER) as start:
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE,
                         read_only=True, writable=("PLAN.md",), team_token="team-secret-1")
        kwargs = start.call_args.kwargs
        self.assertEqual((kwargs["read_only"], kwargs["writable"], kwargs["team_token"]),
                         (True, ("PLAN.md",), "team-secret-1"))
    def test_the_provider_cap_refuses_a_second_worker(self):
        with patch("fleet.antigravity.running", return_value=antigravity.MAX_WORKERS), \
                patch("fleet.antigravity_worker.start") as start, \
                self.assertRaises(launch.ProviderBusy):
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE)
        start.assert_not_called()

    def test_the_team_token_and_agent_reach_the_worker(self):
        with patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start", return_value=WORKER) as start:
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE, team_token="team-secret-1",
                         agent_id="gemini")
        self.assertEqual(start.call_args.kwargs["team_token"], "team-secret-1")
        self.assertEqual(start.call_args.kwargs["agent_id"], "gemini")

    def test_a_failed_start_never_shows_the_team_token(self):
        with patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start", side_effect=RuntimeError("bad Bearer team-secret-1")), \
                self.assertRaises(RuntimeError) as caught:
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE, team_token="team-secret-1")
        self.assertNotIn("team-secret-1", str(caught.exception))

    def test_auto_frontier_agent_resolves_and_launches_antigravity_worker(self):
        from fleet import settings as fleet_settings
        from test_fleet_settings import sample
        raw = sample()
        raw["agents"][3]["engine"]["models"]["antigravity"] = "gemini-3.8-flash-medium"
        doc = fleet_settings.validate(raw)
        resolved = doc.engine_for(doc.agent("frontier"), "antigravity")
        self.assertEqual(resolved, ResolvedEngine("antigravity", "antigravity", "gemini-3.8-flash-medium"))
        with patch("fleet.broker_client.register") as register, \
                patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start", return_value=WORKER) as start:
            got = launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=resolved)
        register.assert_not_called()
        self.assertEqual(got, (WORKER, ""))
        start.assert_called_once_with("/w", "p", name=NAME, model="gemini-3.8-flash-medium")


if __name__ == "__main__":
    unittest.main()
