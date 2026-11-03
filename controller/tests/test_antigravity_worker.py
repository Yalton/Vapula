"""Antigravity workers: launch, status and activity from agy's stream-json (vap-ysdr).

No test starts Docker or agy: the docker calls are patched and the stream-json
lines are written from agy 1.4.x's documented event types (init, step_update,
result), not from a real run.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import antigravity, antigravity_worker, isolation, launch, usage
from fleet.settings import ResolvedEngine
from vapula import worker_events

NAME = "fleet-direct-0123456789abcdef"
ENGINE = ResolvedEngine("antigravity", "antigravity", "gemini-4-argon-high")
WORKER = isolation.Worker(NAME, antigravity_worker.ENDPOINT, antigravity_worker.KEY, "sess", isolation.ANTIGRAVITY)


def lines(*messages):
    return [(f"2026-11-03T12:00:0{i}Z", m if isinstance(m, str) else json.dumps(m)) for i, m in enumerate(messages)]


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
        self.assertEqual(self.status("exited", 0, lines({"type": "result", "result": "done"})), "FINISHED")

    def test_an_error_result_or_cut_short_turn_is_an_error(self):
        self.assertEqual(self.status("exited", 0, lines({"type": "result", "finished_reason": "print_timeout"})),
                         "ERROR")
        self.assertEqual(self.status("exited", 3, lines('AGY_ERROR: {"code": "RESOURCE_EXHAUSTED"}')), "ERROR")

    def test_running_is_none_until_past_its_deadline(self):
        self.assertIsNone(self.status("running", None))
        self.assertEqual(self.status("running", None, started=0.0), "ERROR")


class EventTests(unittest.TestCase):
    def events(self, *messages):
        with patch("fleet.claude_worker._log_lines", return_value=lines(*messages)):
            return worker_events.fetch_events(WORKER, None)

    def test_stream_json_becomes_activity(self):
        got = self.events({"type": "init", "session_id": "x"},
                          {"type": "step_update", "step_type": "planner_response", "step_id": "1", "text": "Looking"},
                          {"type": "step_update", "step_type": "tool", "step_id": "2", "tool_name": "run_command",
                           "status": "done", "tool_info": {"command": "ls"}},
                          {"type": "result", "result": "All done", "usage": {"input_tokens": 3}})
        kinds = [event["type"] for event in got]
        self.assertEqual(kinds, ["token", "tool_call", "token", "step_finish"])
        self.assertEqual(got[1]["tool"], "run_command")

        self.assertEqual(got[1]["status"], "completed")
        self.assertEqual(got[3]["cost"], 0)
        self.assertEqual(len({event["id"] for event in got}), len(got))
        self.assertEqual(got, self.events({"type": "init", "session_id": "x"},
                          {"type": "step_update", "step_type": "planner_response", "step_id": "1", "text": "Looking"},
                          {"type": "step_update", "step_type": "tool", "step_id": "2", "tool_name": "run_command",
                           "status": "done", "tool_info": {"command": "ls"}},
                          {"type": "result", "result": "All done", "usage": {"input_tokens": 3}}))

    def test_a_token_in_the_stream_is_redacted_everywhere(self):
        secret = "ya29." + "B" * 40
        got = self.events({"type": "step_update", "step_type": "planner_response", "step_id": "1",
                           "text": f"found {secret}"},
                          {"type": "step_update", "step_type": "tool", "step_id": "2", "tool_name": "run_command",
                           "status": "done", "tool_info": {"command": f"cat x # {secret}"}},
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

    def test_no_read_only_role_starts_on_antigravity(self):
        # Until vap-oq1a proves headless agy keeps a read-only role's rules.
        with patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start") as start, \
                self.assertRaisesRegex(RuntimeError, "read-only"):
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE,
                         read_only=True, writable=("PLAN.md",))
        start.assert_not_called()

    def test_the_provider_cap_refuses_a_second_worker(self):
        with patch("fleet.antigravity.running", return_value=antigravity.MAX_WORKERS), \
                patch("fleet.antigravity_worker.start") as start, \
                self.assertRaises(launch.ProviderBusy):
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE)
        start.assert_not_called()

    def test_a_team_token_is_never_given_to_agy(self):
        with patch("fleet.antigravity.running", return_value=0), \
                patch("fleet.antigravity_worker.start", return_value=WORKER) as start:
            launch.start("/w", "p", "antigravity", settings={}, name=NAME, engine=ENGINE, team_token="t")
        self.assertNotIn("team_token", start.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
