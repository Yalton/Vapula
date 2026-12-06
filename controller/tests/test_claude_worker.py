"""Claude-tier workers running the Claude Code CLI headless."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from settings_fixture import tier_engine, tier_models
from fleet import claude_worker, isolation, launch
from vapula import worker_events

WORKER = isolation.Worker("fleet-worker-0123456789abcdef", claude_worker.ENDPOINT, claude_worker.KEY,
                          "3f1c2c55-0000-4000-8000-000000000000", isolation.CLAUDE_CODE)
STAMP = "2026-10-04T16:00:00.123456789Z"
TEAM_URL = "http://172.17.0.1:8801/team-mcp"
TEAM_TOKEN = "team-token-0123456789"


def logs(*messages):
    return [(STAMP, json.dumps(message)) for message in messages]


RESULT_OK = {"type": "result", "subtype": "success", "is_error": False, "result": "done",
             "usage": {"input_tokens": 10}, "total_cost_usd": 0.01}


class StatusTests(unittest.TestCase):
    def status(self, state, code=0, age=60, lines=()):
        started = None if age is None else time.time() - age
        with patch.object(claude_worker, "_inspect", return_value=(state, code, started)), \
             patch.object(claude_worker, "_log_lines", return_value=list(lines)):
            return claude_worker.terminal_status(WORKER)

    def quiet_status(self, age, quiet, limits=(5400, None)):
        """A running worker *age* seconds old whose last output was *quiet* seconds ago (None: none)."""
        last = None if quiet is None else time.time() - quiet
        with patch.object(claude_worker.worker_limits, "limits", return_value=limits), \
             patch.object(claude_worker.worker_limits, "last_log_activity", return_value=last) as read:
            return self.status("running", age=age), read

    def test_a_long_running_worker_that_keeps_printing_is_never_stopped(self):
        """vap-4vqk.7: no wall-clock cap; only quiet, or the agent's own time limit, stops a worker."""
        status, read = self.quiet_status(age=60, quiet=None)
        self.assertIsNone(status)
        read.assert_not_called()  # too young to stop: Docker's log is not read
        self.assertIsNone(self.quiet_status(age=5 * 3600, quiet=60)[0])

    def test_a_worker_quiet_past_its_agents_idle_limit_is_stopped_with_the_reason(self):
        self.assertEqual(self.quiet_status(age=5 * 3600, quiet=5500)[0], "ERROR")
        self.assertIn("no output or tool activity for 91 minutes (the limit is 90 minutes)",
                      claude_worker.worker_limits.reason(WORKER.container))
        self.assertEqual(self.quiet_status(age=5500, quiet=None)[0], "ERROR")  # silent since its start

    def test_the_agents_time_limit_stops_a_busy_worker_and_idle_zero_never_does(self):
        self.assertEqual(self.quiet_status(age=7300, quiet=5, limits=(5400, 7200))[0], "ERROR")
        self.assertIn("time limit of 120 minutes", claude_worker.worker_limits.reason(WORKER.container))
        self.assertIsNone(self.quiet_status(age=30 * 3600, quiet=20 * 3600, limits=(0, None))[0])

    def test_an_unreadable_docker_log_is_not_quiet_but_the_time_limit_still_applies(self):
        unreadable = OSError("docker logs timed out")
        for limits, expected in (((5400, None), None), ((5400, 7200), "ERROR")):
            with patch.object(claude_worker.worker_limits, "limits", return_value=limits), \
                 patch.object(claude_worker.worker_limits, "last_log_activity", side_effect=unreadable):
                self.assertEqual(self.status("running", age=5 * 3600), expected)

    def test_running_with_an_unknown_start_time_fails_closed(self):
        with patch.object(claude_worker.worker_limits, "limits", return_value=(5400, None)), \
             patch.object(claude_worker.worker_limits, "last_log_activity", return_value=None):
            self.assertEqual(self.status("running", age=None), "ERROR")

    def test_clean_exit_with_a_successful_result_finished(self):
        self.assertEqual(self.status("exited", lines=logs({"type": "system"}, RESULT_OK)), "FINISHED")

    def test_failed_result_nonzero_exit_or_no_result_is_an_error(self):
        failed = {**RESULT_OK, "subtype": "error_max_turns", "is_error": True}
        self.assertEqual(self.status("exited", lines=logs(failed)), "ERROR")
        self.assertEqual(self.status("exited", code=1, lines=logs(RESULT_OK)), "ERROR")
        self.assertEqual(self.status("exited", lines=logs({"type": "assistant"})), "ERROR")

    def test_a_missing_container_is_an_error_and_unanswered_docker_is_running(self):
        self.assertEqual(self.status(""), "ERROR")
        with patch.object(claude_worker, "_inspect", side_effect=RuntimeError("daemon")):
            self.assertIsNone(claude_worker.terminal_status(WORKER))

    def test_isolation_dispatches_by_runtime(self):
        with patch.object(claude_worker, "terminal_status", return_value="FINISHED") as status:
            self.assertEqual(isolation.terminal_status(WORKER), "FINISHED")
        status.assert_called_once_with(WORKER)

    def test_inspect_parses_state_exit_code_and_start(self):
        result = MagicMock(returncode=0, stdout="exited 0 2026-10-04T15:11:11.612761504Z\n")
        with patch("subprocess.run", return_value=result):
            state, code, started = claude_worker._inspect(WORKER.container)
        self.assertEqual((state, code), ("exited", 0))
        self.assertAlmostEqual(started, 1791126671.612761, places=3)


class LaunchTests(unittest.TestCase):
    def test_launch_args_carry_the_grant_and_prompt_only_in_the_environment(self):
        args, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "fix it", "tok", "sess")
        self.assertNotIn("tok", args)
        self.assertNotIn("fix it", args)
        named = {args[i + 1] for i, arg in enumerate(args) if arg == "--env"}
        self.assertEqual(named, set(envs))
        self.assertEqual(envs["ANTHROPIC_AUTH_TOKEN"], "tok")
        self.assertEqual(envs["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(envs["ANTHROPIC_BASE_URL"], "http://172.17.0.1:8790")
        self.assertEqual((envs["FLEET_PROMPT"], envs["FLEET_SESSION"]), ("fix it", "sess"))
        self.assertIn("--cap-drop", args)
        self.assertEqual(args[args.index("--ulimit") + 1], "core=0")
        self.assertIn("claude -p \"$FLEET_PROMPT\"", args[-1])
        self.assertIn("--output-format stream-json", args[-1])

    def test_the_gitea_catalog_url_reaches_the_worker_only_when_deployed(self):
        with patch.dict(os.environ, {"FLEET_CATALOG_URL": "http://172.17.0.1:8792"}):
            args, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "fix it", "tok", "sess")
        self.assertEqual(envs["FLEET_CATALOG_URL"], "http://172.17.0.1:8792")
        self.assertEqual(args[args.index("FLEET_CATALOG_URL") - 1], "--env")
        with patch.dict(os.environ, {"FLEET_CATALOG_URL": ""}):
            _, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "fix it", "tok", "sess")
        self.assertNotIn("FLEET_CATALOG_URL", envs)

    def test_a_state_directory_is_mounted_as_the_config_dir_and_resume_reuses_the_session(self):
        args, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "more", "tok", "sess",
                                               state=Path("/w.claude-state"), resume=True)
        self.assertIn(f"type=bind,src=/w.claude-state,dst={claude_worker.STATE_MOUNT}", args)
        self.assertEqual(envs["CLAUDE_CONFIG_DIR"], claude_worker.STATE_MOUNT)
        self.assertIn("CLAUDE_CONFIG_DIR", args)
        self.assertIn('--resume "$FLEET_SESSION"', args[-1])
        self.assertNotIn("--session-id", args[-1])
        plain, plain_envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess")
        self.assertNotIn("CLAUDE_CONFIG_DIR", plain_envs)
        self.assertFalse([arg for arg in plain if "CLAUDE_CONFIG_DIR" in arg or "claude-state" in arg])
        self.assertIn("--session-id", plain[-1])
        # The boundary is otherwise unchanged: home stays a tmpfs, capabilities dropped.
        self.assertIn("--tmpfs", args)
        self.assertIn("--cap-drop", args)

    def test_read_only_launch_has_only_reading_tools_and_the_named_file(self):
        args, _ = claude_worker.launch_args(WORKER.container, Path("/w"), "plan", "tok", "sess",
                                            read_only=True, writable=(".fleet-plan.json",))
        command = args[-1]
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertIn("--permission-mode dontAsk --tools Read,Glob,Grep,Write "
                      "--allowedTools 'Read' 'Glob' 'Grep' 'Edit(//workspace/.fleet-plan.json)'", command)
        for tool in ("Bash", "Edit,", "WebFetch", "Task"):
            self.assertNotIn(tool, command.split("--tools ")[1].split(" ")[0])
        self.assertIn('--session-id "$FLEET_SESSION"', command)
        # Nothing writable: no Write tool at all.
        bare, _ = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess", read_only=True)
        self.assertIn("--tools Read,Glob,Grep --allowedTools 'Read' 'Glob' 'Grep' --model", bare[-1])
        resumed, _ = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess",
                                               state=Path("/s"), resume=True, read_only=True)
        self.assertIn("--resume", resumed[-1])
        self.assertIn("dontAsk", resumed[-1])

    def test_worker_launch_keeps_skipping_permissions(self):
        args, _ = claude_worker.launch_args(WORKER.container, Path("/w"), "fix it", "tok", "sess")
        self.assertEqual(args[-1], claude_worker.with_mcp(claude_worker.COMMAND))
        self.assertIn("--dangerously-skip-permissions", args[-1])
        self.assertNotIn("dontAsk", args[-1])

    def test_a_worker_gets_serena_playwright_and_eyesol8_as_mcp_servers(self):
        for resume in (False, True):
            args, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "fix it", "tok", "sess",
                                                   state=Path("/s"), resume=resume)
            self.assertIn(claude_worker.MCP_FLAG, args[-1])
            self.assertIn("FLEET_MCP_CONFIG", args)
            servers = json.loads(envs["FLEET_MCP_CONFIG"])["mcpServers"]
            self.assertEqual(set(servers), {"serena", "playwright", "eyesol8"})
        serena, playwright = servers["serena"], servers["playwright"]
        self.assertEqual(serena["command"], "serena")
        self.assertEqual(serena["args"][0], "start-mcp-server")
        joined = " ".join(serena["args"])
        # One fixed project, the checkout; the context made for Claude Code.
        self.assertIn("--context claude-code", joined)
        self.assertIn("--project /workspace", joined)
        self.assertIn("--open-web-dashboard False", joined)
        self.assertEqual(playwright["command"], "playwright-mcp")
        joined = " ".join(playwright["args"])
        for flag in ("--headless", "--browser chromium", "--no-sandbox", "--isolated"):
            self.assertIn(flag, joined)
        # Screenshots and traces stay out of the checkout.
        self.assertIn("--output-dir /tmp/", joined)
        self.assertEqual(servers["eyesol8"]["command"], "eyesol8")
        self.assertTrue(all(server["type"] == "stdio" for server in servers.values()))

    def test_the_mcp_servers_follow_the_setting(self):
        with patch.object(claude_worker, "MCP", ("playwright",)):
            _, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess")
        self.assertEqual(set(json.loads(envs["FLEET_MCP_CONFIG"])["mcpServers"]), {"playwright"})
        with patch.object(claude_worker, "MCP", ()):
            args, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess")
        self.assertNotIn("FLEET_MCP_CONFIG", envs)
        self.assertEqual(args[-1], claude_worker.COMMAND)
        with patch.object(claude_worker, "MCP", ("serena", "nope")):
            with self.assertRaisesRegex(ValueError, "nope"):
                claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess")

    def test_the_setting_is_a_comma_separated_list(self):
        self.assertEqual(claude_worker.mcp_names("serena, playwright"), ("serena", "playwright"))
        self.assertEqual(claude_worker.mcp_names(""), ())
        self.assertEqual(claude_worker.mcp_names(" , "), ())

    def test_a_read_only_worker_gets_no_mcp_servers(self):
        args, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "plan", "tok", "sess",
                                               read_only=True, writable=(".fleet-plan.json",))
        self.assertNotIn("--mcp-config", args[-1])
        self.assertNotIn("FLEET_MCP_CONFIG", envs)

    def team_launch(self, url=TEAM_URL, team_token=TEAM_TOKEN, **kwargs):
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": url}):
            return claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess",
                                             team_token=team_token, **kwargs)

    def test_a_team_worker_gets_the_team_endpoint_beside_its_servers(self):
        args, envs = self.team_launch()
        servers = json.loads(envs["FLEET_MCP_CONFIG"])["mcpServers"]
        self.assertEqual(set(servers), {"serena", "playwright", "eyesol8", "team"})
        self.assertEqual(servers["team"], {"type": "http", "url": TEAM_URL,
                                           "headers": {"Authorization": f"Bearer {TEAM_TOKEN}"}})
        self.assertEqual(args[-1], claude_worker.with_mcp(claude_worker.COMMAND))
        # Without the image servers the team entry still brings --mcp-config.
        with patch.object(claude_worker, "MCP", ()):
            args, envs = self.team_launch()
        self.assertEqual(set(json.loads(envs["FLEET_MCP_CONFIG"])["mcpServers"]), {"team"})
        self.assertEqual(args[-1], claude_worker.with_mcp(claude_worker.COMMAND))

    def test_the_team_token_is_never_on_the_docker_argv(self):
        for read_only in (False, True):
            args, envs = self.team_launch(read_only=read_only)
            self.assertIn(TEAM_TOKEN, envs["FLEET_MCP_CONFIG"])
            self.assertFalse([arg for arg in args if TEAM_TOKEN in arg])
        with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": TEAM_URL}), patch.object(isolation, "_run") as run:
            claude_worker.start(".", "p", name=WORKER.container, token="tok", team_token=TEAM_TOKEN)
        self.assertFalse([arg for arg in run.call_args.args[0] if TEAM_TOKEN in arg])
        self.assertIn(TEAM_TOKEN, run.call_args.kwargs["env"]["FLEET_MCP_CONFIG"])

    def test_the_shell_writes_the_mcp_config_to_a_private_file_and_keeps_it_off_claudes_argv(self):
        import stat
        import tempfile
        for read_only in (False, True):
            args, envs = self.team_launch(read_only=read_only)
            self.assertNotIn(TEAM_TOKEN, args[-1])
            self.assertNotIn("$FLEET_MCP_CONFIG\" --", args[-1])  # never expanded as an argument
            with tempfile.TemporaryDirectory() as root:
                root = Path(root)
                (root / "bin").mkdir()
                for tool, body in (("git", "exit 0"),
                                   ("claude", f'printf "%s\\n" "$@" > {root}/argv; env > {root}/env')):
                    (root / "bin" / tool).write_text(f"#!/bin/sh\n{body}\n")
                    (root / "bin" / tool).chmod(0o755)
                config = root / "mcp.json"
                command = args[-1].replace(claude_worker.MCP_FILE, str(config))
                subprocess.run(["/bin/sh", "-c", command], check=True, timeout=20, cwd=root,
                               env={**envs, "PATH": f"{root}/bin:/usr/bin:/bin", "HOME": str(root)})
                argv = (root / "argv").read_text()
                self.assertNotIn(TEAM_TOKEN, argv)
                self.assertIn(f"--mcp-config\n{config}\n", argv)
                self.assertEqual(config.read_text(), envs["FLEET_MCP_CONFIG"])
                self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
                # Claude Code and the tools it starts do not inherit the variable.
                self.assertNotIn("FLEET_MCP_CONFIG=", (root / "env").read_text())

    def test_a_read_only_team_worker_gets_only_the_team_endpoint_and_its_tools(self):
        args, envs = self.team_launch(read_only=True, writable=(".fleet-plan.json",))
        self.assertEqual(set(json.loads(envs["FLEET_MCP_CONFIG"])["mcpServers"]), {"team"})
        command = args[-1]
        self.assertTrue(command.endswith(claude_worker.MCP_FLAG))
        # --tools lists built-in tools only; MCP tools stay visible and need approval.
        self.assertIn("--tools Read,Glob,Grep,Write --allowedTools 'Read' 'Glob' 'Grep' "
                      "'Edit(//workspace/.fleet-plan.json)' 'mcp__team__send_to_agent' "
                      "'mcp__team__read_inbox' 'mcp__team__list_team' --model", command)
        self.assertNotIn("--dangerously-skip-permissions", command)

    def test_no_team_url_or_no_team_token_changes_nothing(self):
        for read_only in (False, True):
            with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": ""}):
                plain = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess",
                                                  read_only=read_only)
            for url, team_token in (("", TEAM_TOKEN), (TEAM_URL, None), (TEAM_URL, ""),
                                    ("172.17.0.1:8801/team-mcp", TEAM_TOKEN)):
                self.assertEqual(self.team_launch(url, team_token, read_only=read_only), plain)

    def test_read_only_start_passes_the_limits_to_docker(self):
        with patch.object(isolation, "_run") as run:
            claude_worker.start(".", "plan", name=WORKER.container, token="tok", read_only=True,
                                writable=(".fleet-plan.json",))
        self.assertIn("Edit(//workspace/.fleet-plan.json)", run.call_args.args[0][-1])

    def test_resume_keeps_the_session_and_needs_a_state_directory(self):
        with patch.object(isolation, "_run") as run:
            worker = claude_worker.start(".", "more", name=WORKER.container, token="tok",
                                         state=Path("/s"), resume="sess-1")
        self.assertEqual(worker.conversation, "sess-1")
        self.assertIn("--resume", run.call_args.args[0][-1])
        with self.assertRaises(ValueError):
            claude_worker.start(".", "more", name=WORKER.container, token="tok", resume="sess-1")

    def test_state_dir_sits_beside_the_checkout_and_is_group_writable(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            state = claude_worker.state_dir(Path(root) / "repo-1")
            self.assertEqual(state, Path(root) / "repo-1.claude-state")
            claude_worker.ensure_state_dir(state)
            self.assertEqual(state.stat().st_mode & 0o777, 0o770)
            claude_worker.ensure_state_dir(state)  # idempotent

    def test_start_returns_a_claude_code_worker(self):
        with patch.object(isolation, "_run") as run:
            worker = claude_worker.start(".", "fix it", name=WORKER.container, token="tok")
        self.assertEqual((worker.container, worker.runtime), (WORKER.container, isolation.CLAUDE_CODE))
        self.assertTrue(worker.endpoint and worker.key and worker.conversation)
        self.assertEqual(isolation.from_metadata(isolation.metadata(worker, "conversation_id"),
                                                 "conversation_id"), worker)
        run.assert_called_once()

    def test_a_failed_docker_run_removes_the_container_and_hides_the_grant(self):
        error = subprocess.CalledProcessError(125, ["docker", "run", "--env", "ANTHROPIC_AUTH_TOKEN=tok"],
                                              stderr="port busy")
        with patch.object(isolation, "_run", side_effect=error), \
             patch.object(isolation, "stop_worker") as stop:
            with self.assertRaises(RuntimeError) as caught:
                claude_worker.start(".", "p", name=WORKER.container, token="tok")
        stop.assert_called_once_with(WORKER.container)
        self.assertNotIn("tok", str(caught.exception))

    def test_a_failed_docker_run_keeps_the_exit_code_and_redacted_reason(self):
        # The attempt detail is the only record of why a launch failed (exit 125:
        # name clash, missing image, containerd shim). Keep Docker's reason, with
        # the exit code, but never a value the worker's environment carried.
        error = subprocess.CalledProcessError(
            125, ["docker", "run"],
            stderr="docker: Error response from daemon: failed to create task for container c0ffee1: "
                   "invalid env ANTHROPIC_AUTH_TOKEN=grant-secret-123\n\n"
                   "Run 'docker run --help' for more information\n")
        with patch.object(isolation, "_run", side_effect=error), \
             patch.object(isolation, "stop_worker"):
            with self.assertRaises(RuntimeError) as caught:
                claude_worker.start(".", "p", name=WORKER.container, token="grant-secret-123")
        text = str(caught.exception)
        self.assertIn("docker run exited 125", text)
        # Short forwarded values (CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1) must not mangle the reason.
        self.assertIn("failed to create task for container c0ffee1", text)
        self.assertNotIn("grant-secret-123", text)
        self.assertNotIn("docker run --help", text)

    def test_launch_runs_claude_on_claude_code(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch.object(claude_worker, "start", return_value=WORKER) as start:
            got, token = launch.start("/w", "p", "claude", settings=settings, name=WORKER.container, engine=tier_engine("claude"))
        register.assert_called_once_with(WORKER.container, "claude", 10, 60)
        start.assert_called_once_with("/w", "p", name=WORKER.container, token="tok", **tier_models("claude"))
        self.assertEqual((got, token), (WORKER, "tok"))

    def test_launch_passes_a_claude_state_directory_through(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch.object(claude_worker, "start", return_value=WORKER) as start:
            launch.start("/w", "p", "claude", settings=settings,
                         name=WORKER.container, claude_state=Path("/s"), engine=tier_engine("claude"))
        start.assert_called_once_with("/w", "p", name=WORKER.container, token="tok", state=Path("/s"),
                                      **tier_models("claude"))

    def test_vapula_refuses_to_steer_claude_code_mid_turn(self):
        with self.assertRaises(RuntimeError):
            worker_events.send_message(WORKER, "more")


    def test_the_model_rides_in_the_environment(self):
        _, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess", model="sonnet")
        self.assertEqual(envs["FLEET_CLAUDE_MODEL"], "sonnet")
        _, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess")
        self.assertEqual(envs["FLEET_CLAUDE_MODEL"], claude_worker.MODEL)
        with patch.object(isolation, "_run") as run:
            claude_worker.start(".", "p", name=WORKER.container, token="tok", model="haiku")
        self.assertEqual(run.call_args.kwargs["env"]["FLEET_CLAUDE_MODEL"], "haiku")


class EventTests(unittest.TestCase):
    STREAM = logs(
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"id": "msg_1", "content": [
            {"type": "text", "text": "Fixing add."},
            {"type": "tool_use", "id": "toolu_1", "name": "Edit", "input": {"file_path": "calc.py"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "ok"}]}]}},
        RESULT_OK,
    )

    def test_stream_json_becomes_activity_events_with_stable_ids(self):
        with patch.object(claude_worker, "_log_lines", return_value=self.STREAM):
            first = claude_worker.fetch_events(WORKER)
            second = claude_worker.fetch_events(WORKER)
        self.assertEqual([(e["type"], e.get("status")) for e in first],
                         [("token", None), ("tool_call", "running"), ("tool_call", "completed"),
                          ("step_finish", None)])
        self.assertEqual(first[2]["output"], "ok")
        self.assertEqual([e["id"] for e in first], [e["id"] for e in second])
        self.assertEqual(len({e["id"] for e in first}), 4)
        self.assertTrue(all(e["timestamp"] == STAMP and e["messageId"] == WORKER.conversation for e in first))

    def test_a_failed_result_adds_an_error_event(self):
        failed = {**RESULT_OK, "subtype": "error_max_turns", "is_error": True, "result": None}
        with patch.object(claude_worker, "_log_lines", return_value=logs(failed)):
            events = claude_worker.fetch_events(WORKER)
        self.assertEqual([e["type"] for e in events], ["error", "step_finish"])
        self.assertIn("error_max_turns", events[0]["error"])

    def test_log_lines_split_docker_timestamps_and_pass_since(self):
        result = MagicMock(returncode=0, stdout=f"{STAMP} {{\"type\": \"system\"}}\n{STAMP} \n")
        with patch("subprocess.run", return_value=result) as run:
            lines = claude_worker._log_lines(WORKER.container, since="2026-10-04T16:00:00Z")
        self.assertEqual(lines, [(STAMP, '{"type": "system"}')])
        self.assertIn("--since", run.call_args.args[0])

    def test_vapula_reads_claude_code_ticket_workers_from_docker(self):
        with patch.object(claude_worker, "fetch_events", return_value=[{"id": "e"}]) as fetch:
            self.assertEqual(worker_events.fetch_events(WORKER, "since"), [{"id": "e"}])
        self.assertEqual(fetch.call_args.args, (WORKER, "since"))


if __name__ == "__main__":
    unittest.main()
