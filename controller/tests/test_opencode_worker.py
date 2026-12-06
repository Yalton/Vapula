"""Scanner-owned OpenCode workers: detached launch and later status reads."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from settings_fixture import tier_engine, tier_models
from fleet import isolation, launch, opencode_config, opencode_worker
from fleet.opencode_docker import OpenCodeDockerWorker
from vapula import tickets, worker_events

WORKER = isolation.Worker("fleet-worker-0123456789abcdef", "http://127.0.0.1:4100", "pw",
                          "ses_1", isolation.OPENCODE)


def reply(**info):
    return {"info": {"role": "assistant", "id": "msg_2", "parentID": "msg_1", **info}, "parts": []}


class StatusTests(unittest.TestCase):
    def status(self, responses, *, state="running", age=60):
        def request(worker, path, method="GET", timeout=15, payload=None):
            if path.endswith(("/abort", "/reply")):
                calls.append(path if payload is None else (path, payload))
                return True
            value = responses.get(path, []) if path == "/permission" else responses[path]
            if isinstance(value, Exception):
                raise value
            return value
        calls = []
        started = None if age is None else time.time() - age
        with patch.object(opencode_worker, "_container", return_value=(state, started)), \
             patch.object(opencode_worker, "_request", side_effect=request):
            return opencode_worker.terminal_status(WORKER), calls

    def test_busy_session_is_running(self):
        self.assertEqual(self.status({"/session/status": {"ses_1": {"type": "busy"}}})[0], None)

    def test_idle_session_with_a_completed_reply_finished(self):
        status, _ = self.status({"/session/status": {},
                                 "/session/ses_1/message": [reply(time={"created": 1, "completed": 2})]})
        self.assertEqual(status, "FINISHED")

    def test_idle_session_whose_last_reply_failed_is_an_error(self):
        status, _ = self.status({"/session/status": {},
                                 "/session/ses_1/message": [reply(time={"created": 1, "completed": 2}),
                                                            reply(error={"name": "APIError"})]})
        self.assertEqual(status, "ERROR")

    def test_idle_without_a_reply_waits_out_the_start_grace(self):
        responses = {"/session/status": {}, "/session/ses_1/message": []}
        self.assertEqual(self.status(responses, age=10)[0], None)
        self.assertEqual(self.status(responses, age=opencode_worker.START_GRACE_SECONDS + 1)[0], "ERROR")

    def test_a_stopped_or_missing_container_is_an_error(self):
        self.assertEqual(self.status({}, state="exited")[0], "ERROR")
        self.assertEqual(self.status({}, state="")[0], "ERROR")

    def test_an_unanswered_api_on_a_running_container_is_running(self):
        self.assertEqual(self.status({"/session/status": OSError("refused")})[0], None)

    def busy(self, age, active_ago, limits=(5400, None)):
        """A busy session *age* seconds old whose newest part is *active_ago* seconds old."""
        now_ms = time.time() * 1000
        message = {"info": {"role": "assistant", "id": "msg_2", "time": {"created": now_ms - 9e6}},
                   "parts": [{"type": "tool", "state": {"time": {"start": now_ms - active_ago * 1000}}}]}
        with patch.object(opencode_worker.worker_limits, "limits", return_value=limits):
            return self.status({"/session/status": {"ses_1": {"type": "busy"}},
                                "/session/ses_1/message": [message]}, age=age)

    def test_a_long_running_session_with_recent_tool_activity_keeps_running(self):
        """vap-4vqk.7: workers that were still working were aborted at one hour."""
        self.assertEqual(self.busy(age=3 * 3600, active_ago=120), (None, []))

    def test_a_session_quiet_past_its_agents_idle_limit_is_aborted_with_the_reason(self):
        status, calls = self.busy(age=3 * 3600, active_ago=5500)
        self.assertEqual(status, "ERROR")
        self.assertEqual(calls, ["/session/ses_1/abort"])
        self.assertIn("no output or tool activity for 91 minutes",
                      opencode_worker.worker_limits.reason(WORKER.container))

    def test_the_agents_time_limit_aborts_even_an_active_session(self):
        status, calls = self.busy(age=7300, active_ago=5, limits=(5400, 7200))
        self.assertEqual((status, calls), ("ERROR", ["/session/ses_1/abort"]))

    def test_an_unreadable_session_is_not_quiet_but_the_time_limit_still_applies(self):
        responses = {"/session/status": {"ses_1": {"type": "busy"}}, "/session/ses_1/message": OSError("timed out")}
        for limits, expected in (((5400, None), (None, [])), ((5400, 7200), ("ERROR", ["/session/ses_1/abort"]))):
            with patch.object(opencode_worker.worker_limits, "limits", return_value=limits):
                self.assertEqual(self.status(responses, age=5 * 3600), expected)

    def test_an_unknown_start_time_fails_closed(self):
        idle = {"/session/status": {}, "/session/ses_1/message": []}
        self.assertEqual(self.status(idle, age=None)[0], "ERROR")
        with patch.object(opencode_worker.worker_limits, "limits", return_value=(5400, None)):
            status, calls = self.status({"/session/status": {"ses_1": {"type": "busy"}},
                                         "/session/ses_1/message": []}, age=None)
        self.assertEqual(status, "ERROR")
        self.assertEqual(calls, ["/session/ses_1/abort"])

    def test_an_unanswered_steering_prompt_keeps_a_finished_turn_running(self):
        user = {"info": {"role": "user", "id": "msg_3", "time": {"created": time.time() * 1000}}, "parts": []}
        messages = [reply(time={"created": 1, "completed": 2}), user]
        responses = {"/session/status": {}, "/session/ses_1/message": messages}
        self.assertIsNone(self.status(responses, age=opencode_worker.START_GRACE_SECONDS + 100)[0])
        user["info"]["time"]["created"] = (time.time() - opencode_worker.START_GRACE_SECONDS - 1) * 1000
        self.assertEqual(self.status(responses)[0], "ERROR")

    def test_a_pending_permission_request_is_rejected_with_a_reason(self):
        status, calls = self.status({"/permission": [{"id": "per_1", "permission": "read"}, {"bad": 1}],
                                     "/session/status": {"ses_1": {"type": "busy"}}})
        self.assertIsNone(status)
        self.assertEqual(calls, [("/permission/per_1/reply",
                                  {"reply": "reject", "message": opencode_config.REJECT_MESSAGE})])

    def test_an_unreadable_permission_list_does_not_change_the_status(self):
        status, calls = self.status({"/permission": OSError("refused"),
                                     "/session/status": {"ses_1": {"type": "busy"}}})
        self.assertIsNone(status)
        self.assertEqual(calls, [])

    def test_isolation_dispatches_by_runtime(self):
        with patch.object(opencode_worker, "terminal_status", return_value="FINISHED") as status:
            self.assertEqual(isolation.terminal_status(WORKER), "FINISHED")
        status.assert_called_once_with(WORKER)

    def test_container_start_time_parses_docker_nanoseconds(self):
        result = MagicMock(returncode=0, stdout="running 2026-10-04T15:11:11.612761504Z\n")
        with patch("subprocess.run", return_value=result):
            state, started = opencode_worker._container(WORKER.container)
        self.assertEqual(state, "running")
        self.assertAlmostEqual(started, 1791126671.612761, places=3)


class StartTests(unittest.TestCase):
    def test_start_submits_the_prompt_and_returns_an_opencode_worker(self):
        client = MagicMock()
        client.create_session = AsyncMock(return_value="ses_9")
        client.post_prompt = AsyncMock()
        client.aclose = AsyncMock()
        docker = MagicMock(spec=OpenCodeDockerWorker, container=WORKER.container,
                           endpoint=WORKER.endpoint, password="pw")
        docker.client.return_value = client
        with patch.object(opencode_worker, "start_opencode_worker", AsyncMock(return_value=docker)) as start:
            worker = opencode_worker.start("/w", "fix it", name=WORKER.container)
        self.assertEqual(worker, isolation.Worker(WORKER.container, WORKER.endpoint, "pw", "ses_9",
                                                  isolation.OPENCODE))
        self.assertEqual(start.call_args.kwargs["name"], WORKER.container)
        session, body = client.post_prompt.call_args.args
        self.assertEqual(session, "ses_9")
        self.assertEqual(body["parts"], [{"type": "text", "text": "fix it"}])
        self.assertEqual(body["model"], {"providerID": "fleet", "modelID": opencode_worker.MODEL})
        client.aclose.assert_awaited()

    def test_read_only_start_runs_opencode_with_the_read_only_config(self):
        client = MagicMock()
        client.create_session = AsyncMock(return_value="ses_9")
        client.post_prompt = AsyncMock()
        client.aclose = AsyncMock()
        docker = MagicMock(spec=OpenCodeDockerWorker, container=WORKER.container,
                           endpoint=WORKER.endpoint, password="pw")
        docker.client.return_value = client
        with patch.object(opencode_worker, "start_opencode_worker", AsyncMock(return_value=docker)) as start:
            opencode_worker.start("/w", "plan it", name=WORKER.container, read_only=True,
                                  writable=(".fleet-plan.json",))
            opencode_worker.start("/w", "fix it", name=WORKER.container)
        planner, worker = (json.loads(call.args[1]) for call in start.call_args_list)
        self.assertEqual(planner["permission"], opencode_worker.read_only_permission((".fleet-plan.json",), local=True))
        self.assertEqual(worker["permission"], opencode_config.headless_permission())

    def test_the_team_token_reaches_docker_only_through_its_environment(self):
        runs = []

        def command(args, _timeout, env=None):
            if args[0] == "run":
                runs.append((args, env))
                raise subprocess.CalledProcessError(125, args, stderr="")
            if args[0] == "inspect":
                raise subprocess.CalledProcessError(1, args, stderr="No such container")
            return subprocess.CompletedProcess(args, 0, "", "")

        token = "team-token-0123456789"
        for read_only in (False, True):
            with patch.dict(os.environ, {"FLEET_TEAM_MCP_URL": "http://172.17.0.1:8801/team-mcp"}), \
                 patch("fleet.opencode_docker._docker_command", side_effect=command), \
                 self.assertRaises(subprocess.CalledProcessError):
                opencode_worker.start(".", "fix it", name=WORKER.container, read_only=read_only,
                                      team_token=token)
            args, env = runs[-1]
            self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"])["mcp"]["team"]["headers"],
                             {"Authorization": f"Bearer {token}"})
            self.assertFalse([arg for arg in args if token in arg])

    def test_a_failed_prompt_removes_the_worker(self):
        client = MagicMock()
        client.create_session = AsyncMock(return_value="ses_9")
        client.post_prompt = AsyncMock(side_effect=RuntimeError("500"))
        client.aclose = AsyncMock()
        docker = MagicMock(spec=OpenCodeDockerWorker)
        docker.client.return_value = client
        docker.stop = AsyncMock()
        with patch.object(opencode_worker, "start_opencode_worker", AsyncMock(return_value=docker)):
            with self.assertRaises(RuntimeError):
                opencode_worker.start("/w", "fix it", name=WORKER.container)
        docker.stop.assert_awaited_once()

    def test_launch_runs_local_on_opencode(self):
        with patch.object(opencode_worker, "start", return_value=WORKER) as start:
            got, token = launch.start("/w", "p", "local", settings={}, name=WORKER.container, engine=tier_engine("local"))
        self.assertEqual((got, token), (WORKER, ""))
        start.assert_called_once_with("/w", "p", name=WORKER.container, **tier_models("local"))

    def test_codex_on_opencode_gets_a_grant_and_passes_it_as_the_key(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch.object(opencode_worker, "start", return_value=WORKER) as start:
            got, token = launch.start("/w", "p", "codex", settings=settings, name=WORKER.container, engine=tier_engine("codex"))
        register.assert_called_once_with(WORKER.container, "codex", 10, 60)
        start.assert_called_once_with("/w", "p", name=WORKER.container, provider="codex", token="tok",
                                      **tier_models("codex"))
        self.assertEqual((got, token), (WORKER, "tok"))

    def test_a_failed_codex_opencode_launch_revokes_and_redacts(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="secret-tok"), \
             patch("fleet.broker_client.revoke") as revoke, \
             patch.object(opencode_worker, "start", side_effect=RuntimeError("config secret-tok")):
            with self.assertRaises(RuntimeError) as caught:
                launch.start("/w", "p", "codex", settings=settings, name=WORKER.container, engine=tier_engine("codex"))
        revoke.assert_called_once_with(WORKER.container)
        self.assertNotIn("secret-tok", str(caught.exception))

    def test_claude_never_runs_on_opencode(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch.object(opencode_worker, "start") as start, \
             patch("fleet.claude_worker.start", return_value=WORKER):
            launch.start("/w", "p", "claude", settings=settings, name=WORKER.container, engine=tier_engine("claude"))
        start.assert_not_called()


class SteeringTests(unittest.TestCase):
    def test_send_prompt_posts_prompt_async_with_the_model(self):
        with patch.object(opencode_worker, "_request") as request:
            opencode_worker.send_prompt(WORKER, "use pytest", {"providerID": "openai", "modelID": "m"})
        args = request.call_args.args
        self.assertEqual(args[:2], (WORKER, "/session/ses_1/prompt_async"))
        self.assertEqual(args[2], "POST")
        body = args[4]
        self.assertEqual(body["parts"], [{"type": "text", "text": "use pytest"}])
        self.assertEqual(body["model"], {"providerID": "openai", "modelID": "m"})
        self.assertTrue(body["messageID"].startswith("msg"))

    def test_request_sends_a_json_body(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b""
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            opencode_worker._request(WORKER, "/x", "POST", payload={"a": 1})
        sent = urlopen.call_args.args[0]
        self.assertEqual(json.loads(sent.data), {"a": 1})
        self.assertEqual(sent.get_header("Content-type"), "application/json")

    def test_vapula_steers_opencode_workers_with_the_tier_model(self):
        with patch.object(opencode_worker, "send_prompt") as send:
            worker_events.send_message(WORKER, "use pytest", provider="codex")
        self.assertEqual(send.call_args.args[:3],
                         (WORKER, "use pytest", {"providerID": "openai", "modelID": launch.CODEX_MODEL}))
        self.assertEqual(opencode_worker.prompt_model("local"),
                         {"providerID": "fleet", "modelID": opencode_worker.MODEL})


    def test_vapula_steers_with_the_attempt_model_when_given(self):
        with patch.object(opencode_worker, "send_prompt") as send:
            worker_events.send_message(WORKER, "use pytest", provider="local", model="test-coder-model:30b")
        self.assertEqual(send.call_args.args[2], {"providerID": "fleet", "modelID": "test-coder-model:30b"})


class ConfigTests(unittest.TestCase):
    def test_without_env_there_is_no_built_in_endpoint_and_a_local_config_names_the_key(self):
        env = {k: v for k, v in os.environ.items() if k not in ("FLEET_OPENCODE_MODEL", "FLEET_OPENCODE_BASE_URL")}
        code = ("from fleet import opencode_worker as w\nprint(w.MODEL, repr(w.BASE_URL))\n"
                "try:\n    w.config('local')\nexcept Exception as e:\n    print(e)")
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], env=env,
                             capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(out[0], " ''")
        self.assertIn("FLEET_OPENCODE_BASE_URL is not set", out[1])

    def test_only_the_headroom_endpoint_gets_the_headroom_key_and_both_keep_the_limits(self):
        def fleet_of(url):
            return json.loads(opencode_worker.config(model="m", base_url=url)[0])["provider"]["fleet"]
        small, big = fleet_of("http://172.17.0.1:8787/v1"), fleet_of("http://models.test:8080/v1")
        self.assertEqual(small["options"], {"baseURL": "http://172.17.0.1:8787/v1", "apiKey": "headroom-local"})
        self.assertEqual(big["options"], {"baseURL": "http://models.test:8080/v1"})
        for fleet in (small, big):
            self.assertEqual(fleet["models"]["m"]["limit"], {"context": 131072, "output": 16384})

    def test_codex_config_routes_through_the_broker_with_the_grant(self):
        content, model = opencode_worker.config("codex", "tok")
        parsed = json.loads(content)
        self.assertEqual(parsed["model"], f"openai/{launch.CODEX_MODEL}")
        self.assertEqual(parsed["small_model"], parsed["model"])
        options = parsed["provider"]["openai"]["options"]
        self.assertEqual(options, {"baseURL": "http://172.17.0.1:8790/v1", "apiKey": "tok"})
        self.assertEqual(model, {"providerID": "openai", "modelID": launch.CODEX_MODEL})
        self.assertEqual(parsed["provider"]["openai"]["models"], {launch.CODEX_MODEL: {}})

    def test_a_codex_model_newer_than_opencodes_catalog_is_declared(self):
        content, model = opencode_worker.config("codex", "tok", model="gpt-6.1-sol")
        parsed = json.loads(content)
        self.assertEqual(parsed["model"], "openai/gpt-6.1-sol")
        self.assertEqual(parsed["provider"]["openai"]["models"], {"gpt-6.1-sol": {}})
        self.assertEqual(model, {"providerID": "openai", "modelID": "gpt-6.1-sol"})

    def test_codex_without_a_grant_and_claude_are_refused(self):
        with self.assertRaises(ValueError):
            opencode_worker.config("codex", None)
        with self.assertRaises(ValueError):
            opencode_worker.config("claude", "tok")

    def test_local_config_uses_the_fleet_provider(self):
        content, model = opencode_worker.config()
        self.assertIn("fleet", json.loads(content)["provider"])
        self.assertEqual(model, {"providerID": "fleet", "modelID": opencode_worker.MODEL})


    def test_read_only_config_denies_edits_shell_and_web_but_the_named_file(self):
        content, model = opencode_worker.config("local", read_only=True, writable=(".fleet-plan.json",))
        parsed = json.loads(content)
        self.assertEqual(parsed["permission"], {
            "edit": {"*": "deny", ".fleet-plan.json": "allow", "workspace/.fleet-plan.json": "allow"},
            "bash": "deny", "webfetch": "deny", "websearch": "deny", "searxng_*": "deny",
            "task": "deny", "external_directory": "deny", "doom_loop": "deny", "read": "allow",
            "skill": "deny"})
        self.assertEqual(list(parsed["permission"]["edit"])[0], "*")  # last match wins: deny first
        self.assertIn("fleet", parsed["provider"])
        self.assertEqual(model, opencode_worker.prompt_model("local"))
        codex = json.loads(opencode_worker.config("codex", "tok", read_only=True)[0])
        self.assertEqual(codex["permission"]["edit"], {"*": "deny"})
        self.assertNotIn("skill", codex["permission"])
        self.assertEqual(codex["provider"]["openai"]["options"]["apiKey"], "tok")

    def test_local_read_only_review_hides_skills_while_builder_keeps_them(self):
        reviewer = json.loads(opencode_worker.config("local", read_only=True)[0])
        builder = json.loads(opencode_worker.config("local")[0])
        self.assertEqual(reviewer["permission"]["skill"], "deny")
        self.assertNotIn("skill", builder["permission"])

    def test_read_only_workers_cannot_delegate_to_a_task_subagent_but_builders_can(self):
        # A reviewer that cannot run commands handed them to a subagent, which looped to the deadline.
        for provider in ("local", "codex"):
            reviewer = json.loads(opencode_worker.config(provider, "tok", read_only=True)[0])
            self.assertEqual(reviewer["permission"]["task"], "deny")
        self.assertNotIn("task", json.loads(opencode_worker.config("local")[0])["permission"])

    def test_worker_config_decides_every_default_ask_rule(self):
        # OpenCode 1.18.29 asks for doom_loop, *.env reads and external_directory.
        for content in (opencode_worker.config()[0], opencode_worker.config("codex", "tok")[0]):
            self.assertEqual(json.loads(content)["permission"],
                             {"read": "allow", "doom_loop": "deny", "external_directory": "deny"})

    def test_no_generated_config_asks(self):
        configs = [opencode_worker.config()[0], opencode_worker.config("codex", "tok")[0],
                   opencode_worker.config("local", read_only=True, writable=(".fleet-plan.json",))[0],
                   opencode_worker.config("codex", "tok", read_only=True)[0],
                   opencode_config.local_model_config("m", "http://h/v1", context_tokens=10, output_tokens=5)]
        for content in configs:
            permission = json.loads(content)["permission"]
            self.assertNotIn("ask", _actions(permission))
            for rule in ("read", "doom_loop", "external_directory"):
                self.assertIn(rule, permission)  # a "*" rule replaces OpenCode's default ask

    def test_writing_workers_get_serena_and_playwright_mcp_servers(self):
        local = opencode_config.local_model_config("m", "http://h/v1", context_tokens=10, output_tokens=5)
        for content in (local, opencode_worker.config()[0], opencode_worker.config("codex", "tok")[0]):
            mcp = json.loads(content)["mcp"]
            self.assertEqual(mcp["serena"], {
                "type": "local", "enabled": True,
                "command": ["serena", "start-mcp-server", "--context", "ide", "--project", "/workspace",
                            "--mode", "no-memories", "--mode", "no-onboarding",
                            "--enable-web-dashboard", "false", "--open-web-dashboard", "false"]})
            self.assertEqual(mcp["playwright"], {
                "type": "local", "enabled": True,
                "command": ["playwright-mcp", "--headless", "--browser", "chromium", "--isolated",
                            "--no-sandbox", "--output-dir", "/tmp/playwright-mcp"]})

    def test_read_only_workers_get_no_mcp_servers(self):
        # OpenCode's edit/bash denials do not cover MCP tools, which can write.
        for content in (opencode_worker.config("local", read_only=True)[0],
                        opencode_worker.config("codex", "tok", read_only=True)[0]):
            self.assertNotIn("mcp", json.loads(content))

    def test_local_config_takes_the_model_and_endpoint(self):
        content, model = opencode_worker.config(model="test-coder-model:30b", base_url="http://hosta:11434/v1")
        fleet = json.loads(content)["provider"]["fleet"]
        self.assertEqual(fleet["options"], {"baseURL": "http://hosta:11434/v1"})
        self.assertIn("test-coder-model:30b", fleet["models"])
        self.assertEqual(model, {"providerID": "fleet", "modelID": "test-coder-model:30b"})

    def test_codex_config_takes_the_model(self):
        content, model = opencode_worker.config("codex", "tok", model="gpt-6")
        self.assertEqual(json.loads(content)["model"], "openai/gpt-6")
        self.assertEqual(model, {"providerID": "openai", "modelID": "gpt-6"})


def _actions(permission):
    for value in permission.values():
        yield from (value.values() if isinstance(value, dict) else [value])


class MetadataTests(unittest.TestCase):
    def test_runtime_round_trips_through_bead_metadata(self):
        values = isolation.metadata(WORKER, "conversation_id")
        self.assertEqual(values["worker_runtime"], "opencode")
        self.assertEqual(isolation.from_metadata(values, "conversation_id"), WORKER)

    def test_legacy_metadata_is_unchanged(self):
        worker = isolation.Worker("fleet-worker-a", "http://e", "k", "c")
        values = isolation.metadata(worker, "conversation_id")
        self.assertNotIn("worker_runtime", values)
        self.assertEqual(isolation.from_metadata(values, "conversation_id"), worker)


class MessengerTests(unittest.TestCase):
    def test_events_translate_assistant_parts_with_stable_ids(self):
        messages = [
            {"info": {"role": "user", "id": "msg_1"}, "parts": [{"id": "p0", "type": "text", "text": "task"}]},
            {"info": {"role": "assistant", "id": "msg_2", "parentID": "msg_1", "time": {"created": 1791126820139}},
             "parts": [{"id": "p1", "type": "step-start"},
                       {"id": "p2", "type": "tool", "tool": "write", "callID": "c1",
                        "state": {"status": "completed", "input": {"filePath": "a"}, "output": "ok"}},
                       {"id": "p3", "type": "reasoning", "text": "hmm"},
                       {"id": "p4", "type": "text", "text": "done"}]},
            {"info": {"role": "assistant", "id": "msg_3", "parentID": "msg_1", "time": {"created": 1791126830000},
                      "error": {"name": "APIError"}}, "parts": []},
        ]
        with patch.object(opencode_worker, "_request", return_value=messages):
            first = opencode_worker.fetch_events(WORKER)
            second = opencode_worker.fetch_events(WORKER)
        self.assertEqual([event["type"] for event in first], ["step_start", "tool_call", "token", "error"])
        self.assertEqual([event["id"] for event in first], [event["id"] for event in second])
        self.assertTrue(all(event["messageId"] == "msg_1" for event in first))
        self.assertTrue(first[0]["timestamp"].startswith("2026-10-04T"))

    def test_message_errors_report_the_named_error_message(self):
        messages = [
            {"info": {"role": "user", "id": "msg_1"}, "parts": []},
            {"info": {"role": "assistant", "id": "msg_2", "parentID": "msg_1", "time": {"created": 1791126830000},
                      "error": {"name": "APIError", "data": {"message": "rate limited"}}}, "parts": []},
        ]
        with patch.object(opencode_worker, "_request", return_value=messages):
            events = opencode_worker.fetch_events(WORKER)
        self.assertEqual([event["error"] for event in events if event["type"] == "error"], ["rate limited"])

    def test_vapula_polls_opencode_ticket_workers_through_opencode(self):
        with patch.object(opencode_worker, "fetch_events", return_value=[{"id": "e"}]) as fetch:
            self.assertEqual(worker_events.fetch_events(WORKER, None), [{"id": "e"}])
        fetch.assert_called_once()

    def test_ticket_sync_keeps_the_worker_runtime(self):
        entry = {"container": WORKER.container, "endpoint": WORKER.endpoint, "key": "pw",
                 "conversation": "ses_1", "runtime": "opencode", "tier": "local",
                 "repo": "acme/x", "started_at": "2026-10-04T00:00:00+00:00"}
        store = MagicMock()
        with patch("fleet.view_registry.load", return_value={WORKER.container: entry}):
            live = tickets.sync(store)
        self.assertEqual(live, [(f"t-{WORKER.container}", WORKER, 0)])


if __name__ == "__main__":
    unittest.main()
