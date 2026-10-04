"""Scanner-owned OpenCode workers: detached launch and later status reads."""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation, launch, opencode_worker
from fleet.opencode_docker import OpenCodeDockerWorker
from messenger import tickets, worker_events

WORKER = isolation.Worker("fleet-worker-0123456789abcdef", "http://127.0.0.1:4100", "pw",
                          "ses_1", isolation.OPENCODE)


def reply(**info):
    return {"info": {"role": "assistant", "id": "msg_2", "parentID": "msg_1", **info}, "parts": []}


class StatusTests(unittest.TestCase):
    def status(self, responses, *, state="running", age=60):
        def request(worker, path, method="GET", timeout=15):
            if path.endswith("/abort"):
                calls.append(path)
                return True
            value = responses[path]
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

    def test_a_worker_past_its_deadline_is_aborted_and_failed(self):
        status, calls = self.status({"/session/status": {"ses_1": {"type": "busy"}}},
                                    age=opencode_worker.MAX_SECONDS + 1)
        self.assertEqual(status, "ERROR")
        self.assertEqual(calls, ["/session/ses_1/abort"])

    def test_an_unknown_start_time_fails_closed(self):
        idle = {"/session/status": {}, "/session/ses_1/message": []}
        self.assertEqual(self.status(idle, age=None)[0], "ERROR")
        status, calls = self.status({"/session/status": {"ses_1": {"type": "busy"}}}, age=None)
        self.assertEqual(status, "ERROR")
        self.assertEqual(calls, ["/session/ses_1/abort"])

    def test_an_unanswered_steering_prompt_keeps_a_finished_turn_running(self):
        user = {"info": {"role": "user", "id": "msg_3", "time": {"created": time.time() * 1000}}, "parts": []}
        messages = [reply(time={"created": 1, "completed": 2}), user]
        responses = {"/session/status": {}, "/session/ses_1/message": messages}
        self.assertIsNone(self.status(responses, age=opencode_worker.START_GRACE_SECONDS + 100)[0])
        user["info"]["time"]["created"] = (time.time() - opencode_worker.START_GRACE_SECONDS - 1) * 1000
        self.assertEqual(self.status(responses)[0], "ERROR")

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

    def test_launch_uses_opencode_for_local_only_when_selected(self):
        with patch.object(opencode_worker, "start", return_value=WORKER) as start, \
             patch("fleet.isolation.start_worker") as agent_server, \
             patch.dict("os.environ", {"FLEET_OPENCODE_TIERS": "local"}):
            got, token = launch.start("/w", "p", "local", used=None, max_iterations=5,
                                      settings={}, name=WORKER.container)
        self.assertEqual((got, token), (WORKER, ""))
        start.assert_called_once_with("/w", "p", name=WORKER.container)
        agent_server.assert_not_called()
        with patch.object(opencode_worker, "start") as start, \
             patch("fleet.isolation.start_worker", return_value=WORKER), \
             patch.dict("os.environ", {"FLEET_OPENCODE_TIERS": "codex"}):
            launch.start("/w", "p", "local", used=None, max_iterations=5,
                         settings={}, name=WORKER.container)
        start.assert_not_called()


    def test_codex_on_opencode_gets_a_grant_and_passes_it_as_the_key(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch.object(opencode_worker, "start", return_value=WORKER) as start, \
             patch("fleet.isolation.start_worker") as agent_server, \
             patch.dict("os.environ", {"FLEET_OPENCODE_TIERS": "local,codex"}):
            got, token = launch.start("/w", "p", "codex", used={}, max_iterations=5,
                                      settings=settings, name=WORKER.container)
        register.assert_called_once_with(WORKER.container, "codex", 10, 60)
        start.assert_called_once_with("/w", "p", name=WORKER.container, provider="codex", token="tok")
        agent_server.assert_not_called()
        self.assertEqual((got, token), (WORKER, "tok"))

    def test_a_failed_codex_opencode_launch_revokes_and_redacts(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="secret-tok"), \
             patch("fleet.broker_client.revoke") as revoke, \
             patch.object(opencode_worker, "start", side_effect=RuntimeError("config secret-tok")), \
             patch.dict("os.environ", {"FLEET_OPENCODE_TIERS": "codex"}):
            with self.assertRaises(RuntimeError) as caught:
                launch.start("/w", "p", "codex", used={}, max_iterations=5,
                             settings=settings, name=WORKER.container)
        revoke.assert_called_once_with(WORKER.container)
        self.assertNotIn("secret-tok", str(caught.exception))

    def test_claude_stays_on_agent_server_even_if_listed(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch.object(opencode_worker, "start") as start, \
             patch("fleet.isolation.start_worker", return_value=WORKER), \
             patch.dict("os.environ", {"FLEET_OPENCODE_TIERS": "local"}):
            launch.start("/w", "p", "claude", used={}, max_iterations=5,
                         settings=settings, name=WORKER.container)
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

    def test_messenger_steers_opencode_workers_with_the_tier_model(self):
        with patch.object(opencode_worker, "send_prompt") as send:
            worker_events.send_message(WORKER, "use pytest", provider="codex")
        self.assertEqual(send.call_args.args[:3],
                         (WORKER, "use pytest", {"providerID": "openai", "modelID": launch.CODEX_MODEL}))
        self.assertEqual(opencode_worker.prompt_model("local"),
                         {"providerID": "fleet", "modelID": opencode_worker.MODEL})


class ConfigTests(unittest.TestCase):
    def test_codex_config_routes_through_the_broker_with_the_grant(self):
        content, model = opencode_worker.config("codex", "tok")
        parsed = json.loads(content)
        self.assertEqual(parsed["model"], f"openai/{launch.CODEX_MODEL}")
        self.assertEqual(parsed["small_model"], parsed["model"])
        options = parsed["provider"]["openai"]["options"]
        self.assertEqual(options, {"baseURL": "http://172.17.0.1:8790/v1", "apiKey": "tok"})
        self.assertEqual(model, {"providerID": "openai", "modelID": launch.CODEX_MODEL})

    def test_codex_without_a_grant_and_claude_are_refused(self):
        with self.assertRaises(ValueError):
            opencode_worker.config("codex", None)
        with self.assertRaises(ValueError):
            opencode_worker.config("claude", "tok")

    def test_local_config_uses_the_fleet_provider(self):
        content, model = opencode_worker.config()
        self.assertIn("fleet", json.loads(content)["provider"])
        self.assertEqual(model, {"providerID": "fleet", "modelID": opencode_worker.MODEL})


class MetadataTests(unittest.TestCase):
    def test_runtime_round_trips_through_bead_metadata(self):
        values = isolation.metadata(WORKER, "conversation_id")
        self.assertEqual(values["worker_runtime"], "opencode")
        self.assertEqual(isolation.from_metadata(values, "conversation_id"), WORKER)

    def test_agent_server_metadata_is_unchanged(self):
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

    def test_messenger_polls_opencode_ticket_workers_through_opencode(self):
        with patch.object(opencode_worker, "fetch_events", return_value=[{"id": "e"}]) as fetch:
            self.assertEqual(worker_events.fetch_events(WORKER, None), [{"id": "e"}])
        fetch.assert_called_once()

    def test_ticket_sync_keeps_the_worker_runtime(self):
        entry = {"container": WORKER.container, "endpoint": WORKER.endpoint, "key": "pw",
                 "conversation": "ses_1", "runtime": "opencode", "tier": "local",
                 "repo": "yalt/x", "started_at": "2026-10-04T00:00:00+00:00"}
        store = MagicMock()
        with patch("fleet.view_registry.load", return_value={WORKER.container: entry}):
            live = tickets.sync(store)
        self.assertEqual(live, [(f"t-{WORKER.container}", WORKER, 0)])


if __name__ == "__main__":
    unittest.main()
