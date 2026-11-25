"""The MCP endpoint (/mcp): transport, auth, Origin, and each tool against a test Vapula."""

from __future__ import annotations

import dataclasses
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from vapula import capacity, config, mcp, server
from vapula import store as store_module
from vapula.config import Config, Contact
from vapula.store import Store
from test_vapula_jobapi import OTHER_TOKEN, TOKEN, client
from settings_fixture import SAMPLE, sample, write_settings


class McpTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                           Contact("claude", "Claude", "frontier", "claude", ("direct",)),
                           Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                          (), config.hash_password("pw"), 2,
                          api_clients=(client(contacts=("local", "claude", "frontier"),
                                              callback_hosts=("ancilla.lan",)),
                                       client("other", OTHER_TOKEN, contacts=("local",))),
                          public_url="http://devhost:8800", mcp_origins=("http://localhost:6274",))
        self.engine = MagicMock()
        self.engine.post_message.return_value = "delivered"
        self.wake = threading.Event()
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                              gitea_url="https://repo.example/")
        self.ids = iter(range(1, 10_000))

    def post(self, message, token=TOKEN, headers=None, method="POST"):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        raw = message if isinstance(message, bytes) else json.dumps(message).encode()
        status, out_headers, payload = self.app.handle(method, "/mcp", h, raw)
        return status, json.loads(payload) if payload else None, out_headers

    def rpc(self, method, params=None, **kwargs):
        message = {"jsonrpc": "2.0", "id": next(self.ids), "method": method}
        if params is not None:
            message["params"] = params
        status, body, _ = self.post(message, **kwargs)
        self.assertEqual(status, 200)
        self.assertEqual((body["jsonrpc"], body["id"]), ("2.0", message["id"]))
        return body

    def tool(self, name, token=TOKEN, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments}, token=token)["result"]
        if not result["isError"]:  # structured content is mirrored as JSON text
            self.assertEqual(json.loads(result["content"][-1]["text"]), result["structuredContent"])
        return result

    def submit(self, token=TOKEN, **arguments):
        result = self.tool("submit_job", token=token, **{"contact": "local", "repo": "yalt/lab",
                                                          "task": "add a test", **arguments})
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def refused(self, name, token=TOKEN, **arguments):
        result = self.tool(name, token=token, **arguments)
        self.assertTrue(result["isError"], result)
        self.assertNotIn("structuredContent", result)
        return result["content"][0]["text"]

    # -- transport
    def test_initialize_negotiates_the_protocol_version(self):
        result = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "claude-code", "version": "2"}})["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"]["name"], "vapula-jobs")
        self.assertIn("submit_job", result["instructions"])
        unknown = self.rpc("initialize", {"protocolVersion": "1999-01-01", "capabilities": {}})["result"]
        self.assertEqual(unknown["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])

    def test_notifications_and_responses_get_202_and_ping_answers(self):
        for message in ({"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
                        {"jsonrpc": "2.0", "id": 7, "result": {}}):
            status, body, _ = self.post(message)
            self.assertEqual((status, body), (202, None))
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_tools_list_describes_every_tool_with_an_object_schema(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["submit_job", "job_status", "wait_for_job", "send_message",
                                                      "stop_job", "list_agents", "list_my_jobs",
                                                      "handoff_project", "project_status",
                                                      "list_projects", "save_project_idea", "accept_project"])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])
            self.assertTrue(set(tool["inputSchema"].get("required", [])) <= set(tool["inputSchema"]["properties"]))

    def enable_compute(self):
        self.app.cfg = dataclasses.replace(self.app.cfg, compute=config.ComputeConfig(enabled=True))
        self.store = Store(Path(self.dir.name) / "compute.db", compute=True)
        self.app.store = self.app.compute_router.store = self.store

    def grant_compute(self, repos=("yalt/lab-*",)):
        caller, other = self.app.cfg.api_clients
        self.app.cfg = dataclasses.replace(
            self.app.cfg, api_clients=(dataclasses.replace(caller, may_run_compute=True, repos=repos), other))

    def test_compute_tools_require_both_the_flag_and_the_scope(self):
        names = {"compute_pool", "list_runs", "run_status", "stop_run", "submit_run"}
        self.grant_compute()
        listed = {tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertFalse(names & listed)
        for name in names:
            call = self.rpc("tools/call", {"name": name})["error"]
            self.assertEqual(call["code"], mcp.INVALID_PARAMS)

        self.enable_compute()
        listed = {tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertTrue(names <= listed)
        listed = {tool["name"] for tool in self.rpc("tools/list", token=OTHER_TOKEN)["result"]["tools"]}
        self.assertFalse(names & listed)
        for name in names:
            call = self.rpc("tools/call", {"name": name}, token=OTHER_TOKEN)["error"]
            self.assertEqual(call["code"], mcp.INVALID_PARAMS)
        self.assertEqual(self.tool("compute_pool")["structuredContent"]["hosts"], [])
        self.assertEqual(self.tool("list_runs")["structuredContent"], {"runs": []})

    def test_compute_submit_enforces_repository_globs_and_validates_the_commit(self):
        self.grant_compute()
        self.enable_compute()
        inputs = {"commit": "a" * 40, "command": ["pytest", "-q"]}
        for repository in ("yalt/private", "someone/lab-allowed"):
            reason = self.refused("submit_run", repository=repository, **inputs)
            self.assertIn("HTTP 403", reason)
        self.assertIn("HTTP 400", self.refused("submit_run", repository="yalt/..", **inputs))
        self.assertIn("HTTP 400", self.refused("submit_run", repository="yalt/lab-allowed",
                                              commit="main", command=["true"]))
        self.engine.git.open_commit_archive.assert_not_called()
        self.assertEqual(self.tool("list_runs")["structuredContent"], {"runs": []})
        run_id = self.tool("submit_run", repository="yalt/lab-allowed", **inputs)["structuredContent"]["run_id"]
        status = self.tool("run_status", run_id=run_id)["structuredContent"]
        self.assertEqual(status["repo"], "yalt/lab-allowed")
        self.assertIsNone(status["output_tail"])

    def test_submit_returns_while_the_run_is_waiting_and_stop_releases_it(self):
        self.grant_compute()
        self.enable_compute()
        router = self.app.compute_router
        waiting, release, finished = threading.Event(), threading.Event(), threading.Event()
        assign = router._assign

        def wait_before_assign(*args):
            waiting.set()
            try:
                release.wait(5)
                return assign(*args)
            finally:
                finished.set()

        with patch.object(router, "_assign", side_effect=wait_before_assign):
            started = time.monotonic()
            result = self.tool("submit_run", repository="yalt/lab-allowed", commit="c" * 40, command=["true"])
            try:
                self.assertLess(time.monotonic() - started, 4)
                self.assertTrue(waiting.wait(2))
                run_id = result["structuredContent"]["run_id"]
                self.assertEqual(self.tool("run_status", run_id=run_id)["structuredContent"]["state"], "queued")
                self.assertEqual(self.tool("list_runs", limit=1)["structuredContent"]["runs"][0]["id"], run_id)
                self.assertEqual(self.tool("stop_run", run_id=run_id)["structuredContent"]["state"], "cancelled")
            finally:
                release.set()
                self.assertTrue(finished.wait(5))
        self.engine.git.open_commit_archive.assert_not_called()

    def test_protocol_errors(self):
        self.assertEqual(self.rpc("resources/list")["error"]["code"], mcp.METHOD_NOT_FOUND)
        self.assertEqual(self.rpc("tools/call", {"name": "rm_rf"})["error"]["code"], mcp.INVALID_PARAMS)
        self.assertEqual(self.rpc("tools/call", {"name": "job_status", "arguments": []})["error"]["code"],
                         mcp.INVALID_PARAMS)
        status, body, _ = self.post(b"{not json")
        self.assertEqual((status, body["error"]["code"], body["id"]), (400, mcp.PARSE_ERROR, None))
        for bad in ([{"jsonrpc": "2.0", "id": 1, "method": "ping"}], {"id": 1, "method": "ping"},
                    {"jsonrpc": "2.0", "id": None, "method": "ping"}, {"jsonrpc": "2.0", "id": True, "method": "ping"}):
            with self.subTest(bad=bad):
                status, body, _ = self.post(bad)
                self.assertEqual((status, body["error"]["code"]), (400, mcp.INVALID_REQUEST))
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Accept": "text/html"})
        self.assertEqual(status, 406)
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                 headers={"MCP-Protocol-Version": "2024-01-01"})
        self.assertEqual(status, 400)
        self.rpc("ping", headers={"MCP-Protocol-Version": "2025-06-18"})

    def test_a_tool_name_that_is_not_a_string_is_invalid_params(self):
        for name in (["job_status"], {"a": 1}, 5, None):
            with self.subTest(name=name):
                self.assertEqual(self.rpc("tools/call", {"name": name})["error"]["code"], mcp.INVALID_PARAMS)

    def test_a_failing_tool_is_a_json_rpc_internal_error(self):
        with patch.object(mcp.Server, "_job_status", side_effect=RuntimeError("boom")), \
                patch("sys.stderr"):
            error = self.rpc("tools/call", {"name": "job_status", "arguments": {"job_id": "d-1"}})["error"]
        self.assertEqual(error, {"code": mcp.INTERNAL_ERROR, "message": "internal error"})

    def test_get_and_delete_get_405(self):
        for method in ("GET", "DELETE"):
            status, _, headers = self.post(b"", method=method)
            self.assertEqual((status, headers["Allow"]), (405, "POST"))

    # -- auth and Origin
    def test_a_valid_bearer_token_is_required(self):
        for token in (None, "", "vap_wrong", TOKEN.upper()):
            with self.subTest(token=token):
                status, body, headers = self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, token=token)
                self.assertEqual(status, 401)
                self.assertIn("Bearer", headers["WWW-Authenticate"])
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None,
                                 headers={"Authorization": f"Basic {TOKEN}"})
        self.assertEqual(status, 401)
        login = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                json.dumps({"password": "pw"}).encode())
        cookie = login[1]["Set-Cookie"].split(";")[0]
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None, headers={"Cookie": cookie})
        self.assertEqual(status, 401)  # the owner's session is not a client

    def test_origin_must_be_absent_or_allowed(self):
        for origin in ("http://evil.example", "http://devhost:8800.evil.example", "null", "http://localhost:6275"):
            with self.subTest(origin=origin):
                status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": origin})
                self.assertEqual(status, 403)
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None,
                                 headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)  # refused before the token is even looked at
        for origin in ("http://devhost:8800", "http://devhost:8800", "http://localhost:6274"):
            with self.subTest(origin=origin):
                self.rpc("ping", headers={"Origin": origin})

    def test_an_empty_or_opaque_origin_never_passes(self):
        for cfg in (self.cfg, Config(self.cfg.contacts, (), "x:y", 2, api_clients=self.cfg.api_clients),
                    Config(self.cfg.contacts, (), "x:y", 2, api_clients=self.cfg.api_clients, public_url="nonsense")):
            self.app.cfg = cfg
            for origin in ("", "null", " ", "http://"):
                with self.subTest(public_url=cfg.public_url, origin=origin):
                    status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": origin})
                    self.assertEqual(status, 403)
        self.app.cfg = self.cfg
        self.rpc("ping")  # no Origin at all still passes

    def test_mcp_origins_config(self):
        path = Path(self.dir.name) / "config.json"
        base = {"contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
                "password_scrypt": config.hash_password("pw")}
        path.write_text(json.dumps({**base, "mcp_origins": ["http://LocalHost:6274/"]}))
        self.assertEqual(config.load(path).mcp_origins, ("http://localhost:6274",))
        for bad in (["localhost:6274"], ["http://x/path"], ["ftp://x"], "http://x", [1]):
            with self.subTest(bad=bad):
                path.write_text(json.dumps({**base, "mcp_origins": bad}))
                with self.assertRaises(config.ConfigError):
                    config.load(path)

    # -- tools
    def test_submit_job_creates_the_same_thread_as_the_rest_api(self):
        result = self.tool("submit_job", contact="local", repo="yalt/lab", task="  add a test ",
                           client_ref="t-1", callback_url="https://ancilla.lan/hook")
        self.assertFalse(result["isError"])
        data = result["structuredContent"]
        self.assertTrue(data["created"])
        self.assertTrue(self.wake.is_set())
        row = self.store.thread(data["job"]["id"])
        self.assertEqual((row["kind"], row["contact"], row["repo"], row["instruction"], row["api_client"],
                          row["client_ref"], row["callback_url"]),
                         ("direct", "local", "yalt/lab", "add a test", "ancilla", "t-1", "https://ancilla.lan/hook"))
        rest = json.loads(self.app.handle("GET", f"/api/v1/jobs/{row['id']}", {"Authorization": f"Bearer {TOKEN}"},
                                          b"")[2])
        self.assertEqual(data["job"], rest)
        self.assertIn(f"Job {row['id']} is queued.", result["content"][0]["text"])

    def test_submit_job_forwards_the_base_branch_and_reports_an_unknown_branch(self):
        schema = next(t for t in mcp.TOOLS if t["name"] == "submit_job")["inputSchema"]
        self.assertEqual(schema["properties"]["base_branch"]["type"], "string")
        self.engine.git.branch_exists.side_effect = lambda _repo, branch: branch == "opmodel"
        job = self.submit(base_branch="opmodel")["job"]
        self.assertEqual(job["base_branch"], "opmodel")
        self.assertEqual(self.store.thread(job["id"])["base_branch"], "opmodel")
        error = self.refused("submit_job", contact="local", repo="yalt/lab", task="x", base_branch="missing")
        self.assertIn("Unknown base branch 'missing' in yalt/lab", error)
        self.assertEqual(len(self.store.open_direct()), 1)

    def test_submit_job_can_create_a_team_job_through_the_job_api(self):
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)
        result = self.tool("submit_job", kind="team", repos=["yalt/lab", "yalt/kit"], task="add co-op",
                           client_ref="team-1", epic_mode=True)
        self.assertFalse(result["isError"], result)
        submitted = result["structuredContent"]
        job = submitted["job"]
        row = self.store.thread(job["id"])
        self.assertTrue(submitted["created"])
        self.assertEqual((row["kind"], row["instruction"], row["api_client"], row["client_ref"]),
                         ("team", "add co-op", "ancilla", "team-1"))
        self.assertEqual((job["repos"], job["team"]), (["yalt/lab", "yalt/kit"], SAMPLE["team"]))
        self.assertEqual(job["branches"], [])
        again = self.tool("submit_job", kind="team", repos=["yalt/lab"], task="ignored",
                          client_ref="team-1")["structuredContent"]
        self.assertEqual((again["created"], again["job"]["id"]), (False, job["id"]))
        self.store.add_pieces(job["id"], [{"id": "p1", "repo": "yalt/lab", "title": "API", "description": "",
                                           "acceptance": "", "builder": "local", "depends_on": []}])
        self.store.update_piece(job["id"], "p1", state="building", branch="team/p1")
        status = self.tool("job_status", job_id=job["id"])["structuredContent"]
        self.assertEqual(status["branches"], [{"name": "p1", "branch": "team/p1", "pr_url": None,
                                                "state": "building"}])

    def test_team_job_refusals_hold_the_tokens_scope(self):
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)
        team = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "claude",
                "final_reviewer": "frontier", "max_parallel": 1}
        # Another client's saved team, under the name this one asks for.
        self.store.create_team_job("yalt/lab", "theirs", dict(team, builders=["local", "claude"]), ["yalt/lab"],
                                   api_client="other", standing_team_id="shared")
        cases = [
            ("outside repos", {"repos": ["elsewhere/x"]}, "may not work in elsewhere/x"),
            ("roster outside contacts", {"team": dict(team, builders=["codex"])}, "may not use codex"),
            ("another client's standing team", {"standing_team_id": "shared"}, "no saved team"),
            ("unknown standing team", {"standing_team_id": "typo"}, "no saved team"),
            ("bad standing team name", {"standing_team_id": "Not Valid"}, "standing_team_id"),
            ("team not an object", {"team": ["local"]}, "team needs exactly"),
            ("team with a model", {"team": dict(team, model="gpt-9")}, "team needs exactly"),
            ("team missing a slot", {"team": {k: v for k, v in team.items() if k != "lead"}}, "team needs exactly"),
            ("bad builder", {"team": dict(team, builders=[7])}, "must name an agent"),
        ]
        for label, arguments, expected in cases:
            with self.subTest(label):
                text = self.refused("submit_job", kind="team", task="add co-op",
                                    **{"repos": ["yalt/lab"], **arguments})
                self.assertIn(expected, text)
        self.assertEqual(len(self.store.team_threads()), 1)  # only the other client's
        # A name this client has not used starts a saved team when the team is given.
        started = self.tool("submit_job", kind="team", task="add co-op", repos=["yalt/lab"], team=team,
                            standing_team_id="shared")
        self.assertFalse(started["isError"], started)
        self.assertEqual(started["structuredContent"]["job"]["team"], team)

    def test_submit_passes_the_usage_gate_override(self):
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)
        self.assertIn("may_pass_usage_gate", self.refused("submit_job", contact="local", repo="yalt/lab",
                                                          task="x", past_usage_gate="on"))
        self.app.cfg = dataclasses.replace(self.cfg, api_clients=(
            client(contacts=("local", "claude", "frontier"), may_pass_usage_gate=True),))
        job = self.tool("submit_job", contact="local", repo="yalt/lab", task="x",
                        past_usage_gate="on")["structuredContent"]["job"]
        self.assertEqual(job["past_usage_gate"], "on")
        self.assertEqual(self.store.thread(job["id"])["past_gate"], "on")
        self.assertIn("past_usage_gate", self.refused("submit_job", contact="local", repo="yalt/lab", task="x",
                                                      past_usage_gate="maybe"))

    def test_submit_goal_job(self):
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)
        goal = {"stop_command": "make check", "max_iterations": 2}
        self.assertIn("may_submit_goal_jobs", self.refused("submit_job", kind="goal", contact="local",
                                                           repo="yalt/lab", task="x", goal=goal))
        self.app.cfg = dataclasses.replace(self.cfg, api_clients=(
            client(contacts=("local", "claude", "frontier"), may_submit_goal_jobs=True),))
        job = self.tool("submit_job", kind="goal", contact="local", repo="yalt/lab", task="x",
                        goal=goal)["structuredContent"]["job"]
        self.assertEqual((job["kind"], job["goal"]["command"], job["goal"]["max_iterations"]),
                         ("goal", "make check", 2))
        self.assertIn("stop_command", self.refused("submit_job", kind="goal", contact="local", repo="yalt/lab",
                                                   task="y", goal={"stop_command": ""}))
        self.assertIn("keep", self.refused("submit_job", kind="goal", contact="local", repo="yalt/lab",
                                           task="z", goal={**goal, "keep": "worst"}))
        job = self.tool("submit_job", kind="goal", contact="local", repo="yalt/lab", task="w",
                        goal={"metric_command": "./bench", "target": 1, "direction": "min",
                              "keep": "best"})["structuredContent"]["job"]
        self.assertEqual(job["goal"]["keep"], "best")

    def test_peer_token_without_may_submit_jobs_is_rejected_on_submit_while_desk_succeeds(self):
        """vap-q4d0: read-only peer tokens keep read visibility but cannot submit jobs."""
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)
        self.engine.capacity.decide.return_value = ("local", "")
        peer_tok = "vap_peer-readonly-token"
        self.app.cfg = dataclasses.replace(self.cfg, api_clients=(
            client(name="desk", token=TOKEN, contacts=("local", "claude"), may_submit_jobs=True),
            client(name="peer", token=peer_tok, contacts=("local", "claude"), may_submit_jobs=False),
        ))
        # Peer token can read agents and list its jobs.
        agents_res = self.tool("list_agents", token=peer_tok)
        self.assertFalse(agents_res["isError"])
        jobs_res = self.tool("list_my_jobs", token=peer_tok)
        self.assertFalse(jobs_res["isError"])
        # Peer token is rejected on submit_job (direct, tier-based, team) and on HTTP POST /api/v1/jobs.
        for args in (
            dict(contact="claude", repo="yalt/lab", task="forbidden"),
            dict(tier="local", repo="yalt/lab", task="forbidden"),
            dict(kind="team", repos=["yalt/lab"], task="forbidden"),
        ):
            self.assertIn("may_submit_jobs", self.refused("submit_job", token=peer_tok, **args))
        status, _, raw = self.app.handle("POST", "/api/v1/jobs",
                                         {"Authorization": f"Bearer {peer_tok}", "Content-Type": "application/json"},
                                         json.dumps({"contact": "local", "repo": "yalt/lab", "instruction": "x"}).encode())
        self.assertEqual(status, 403)
        self.assertIn("may_submit_jobs", json.loads(raw)["error"])
        # Desk/orchestrator token still succeeds.
        ok = self.tool("submit_job", contact="local", repo="yalt/lab", task="allowed", token=TOKEN)
        self.assertFalse(ok["isError"])
        self.assertTrue(ok["structuredContent"]["created"])

    def test_submit_merge_review_needs_team_and_scope(self):
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        write_settings(self.app.settings_path)
        refusal = "merge_review needs a team job and may_merge_review"
        self.assertIn(refusal, self.refused("submit_job", contact="local", repo="yalt/lab", task="x",
                                            merge_review=True))
        self.assertIn(refusal, self.refused("submit_job", kind="team", repos=["yalt/lab"], task="x",
                                            merge_review=True))  # this token lacks may_merge_review
        self.assertIn("merge_review must be true or false", self.refused(
            "submit_job", kind="team", repos=["yalt/lab"], task="x", merge_review="yes"))
        self.assertEqual(self.store.team_threads(), [])
        self.app.cfg = dataclasses.replace(self.cfg, api_clients=(
            client(contacts=("local", "claude", "frontier"), may_merge_review=True),))
        self.assertIn(refusal, self.refused("submit_job", contact="local", repo="yalt/lab", task="x",
                                            merge_review=True))
        ok = self.tool("submit_job", kind="team", repos=["yalt/lab"], task="x", merge_review=True)
        self.assertFalse(ok["isError"], ok)
        self.assertEqual(self.store.thread(ok["structuredContent"]["job"]["id"])["merge_review"], 1)
        plain = self.tool("submit_job", kind="team", repos=["yalt/lab"], task="y")
        self.assertEqual(self.store.thread(plain["structuredContent"]["job"]["id"])["merge_review"], 0)
        schema = next(t for t in mcp.TOOLS if t["name"] == "submit_job")["inputSchema"]
        self.assertEqual(schema["properties"]["merge_review"]["type"], "boolean")

    def test_a_team_job_uses_only_visible_fleet_agents(self):
        """Owner rule: every agent (and so every model) a team runs is an unarchived fleet agent;
        a client names agents, never models."""
        self.app.settings_path = Path(self.dir.name) / "fleet.json"
        raw = sample()
        raw["agents"] = [dict(a, archived=True) if a["id"] == "claude" else a
                         for a in raw["agents"] if a["id"] != "frontier"]
        raw["team"] = {"lead": "local", "builders": ["local"], "piece_reviewer": "local",
                       "final_reviewer": "local", "max_parallel": 1}
        write_settings(self.app.settings_path, raw)
        team = {"lead": "local", "builders": ["local"], "piece_reviewer": "local", "final_reviewer": "local",
                "max_parallel": 1}
        for slot, agent, expected in (("piece_reviewer", "claude", "archived"),
                                      ("lead", "frontier", "no agent frontier")):
            with self.subTest(agent=agent):
                text = self.refused("submit_job", kind="team", task="x", repos=["yalt/lab"],
                                    team=dict(team, **{slot: agent}))
                self.assertIn(expected, text)
        # A saved roster is checked again when it is reused: its agent was archived since.
        self.store.create_team_job("yalt/lab", "earlier", dict(team, piece_reviewer="claude"), ["yalt/lab"],
                                   api_client="ancilla", standing_team_id="main")
        self.assertIn("archived", self.refused("submit_job", kind="team", task="x", repos=["yalt/lab"],
                                               standing_team_id="main"))
        for model_field in ("model", "models", "engine"):
            with self.subTest(model_field=model_field):
                self.assertIn("team needs exactly", self.refused(
                    "submit_job", kind="team", task="x", repos=["yalt/lab"],
                    team=dict(team, **{model_field: "gpt-9"})))
        ok = self.tool("submit_job", kind="team", task="x", repos=["yalt/lab"], team=team)
        self.assertFalse(ok["isError"], ok)

    def test_a_title_becomes_the_first_line(self):
        job = self.submit(title="Add a version flag", task="Print the version and exit.")["job"]
        self.assertEqual(self.store.thread(job["id"])["instruction"], "Add a version flag\n\nPrint the version and exit.")
        for bad in ("", "two\nlines", "x" * 81):
            self.assertIn("title", self.refused("submit_job", contact="local", repo="yalt/lab", task="x", title=bad))

    def test_a_tier_picks_the_first_direct_contact_in_it(self):
        job = self.submit(contact=None, tier="frontier")["job"]
        self.assertEqual(job["contact"], "claude")  # "frontier" itself only works tickets
        self.assertEqual(self.submit(contact=None, tier="local")["job"]["contact"], "local")
        self.assertIn("no agent of tier", self.refused("submit_job", tier="frontier", repo="yalt/lab", task="x",
                                                        token=OTHER_TOKEN))
        self.assertIn("exactly one", self.refused("submit_job", contact="local", tier="local", repo="yalt/lab",
                                                  task="x"))
        self.assertIn("exactly one", self.refused("submit_job", repo="yalt/lab", task="x"))

    def test_client_ref_makes_submit_idempotent(self):
        first = self.submit(client_ref="ref-1")
        self.wake.clear()
        again = self.submit(client_ref="ref-1", task="something else")
        self.assertEqual((first["created"], again["created"]), (True, False))
        self.assertEqual(again["job"]["id"], first["job"]["id"])
        self.assertFalse(self.wake.is_set())
        other = self.submit(token=OTHER_TOKEN, client_ref="ref-1")
        self.assertNotEqual(other["job"]["id"], first["job"]["id"])  # refs are per client

    def test_scope_violations_are_tool_errors(self):
        cases = [({"repo": "elsewhere/lab"}, "may not work in elsewhere/lab (HTTP 403)"),
                 ({"contact": "nobody"}, "no such contact (HTTP 404)"),
                 ({"contact": "claude", "token": OTHER_TOKEN}, "no such contact (HTTP 404)"),
                 ({"repo": None, "new_repo": True}, "may not create repositories (HTTP 403)"),
                 ({"callback_url": "https://evil.lan/hook"}, "allowed host (HTTP 400)"),
                 ({"repo": 5}, "exactly one of repo or new_repo"),
                 ({"task": ""}, "task must be")]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                arguments = {"contact": "local", "repo": "yalt/lab", "task": "x", **overrides}
                token = arguments.pop("token", TOKEN)
                arguments = {k: v for k, v in arguments.items() if v is not None}
                self.assertIn(expected, self.refused("submit_job", token=token, **arguments))
        self.assertEqual(self.store.client_jobs("ancilla") + self.store.client_jobs("other"), [])

    def test_the_open_job_cap_reads_as_a_retryable_error(self):
        self.app.cfg = Config(self.cfg.contacts, (), "x:y", 2, api_clients=(client(max_open_jobs=1),))
        self.submit()
        self.assertIn("retry after 60 s", self.refused("submit_job", contact="local", repo="yalt/lab", task="x"))

    def test_job_status_says_where_the_code_went(self):
        job = self.submit()["job"]
        tid = job["id"]
        self.store.new_attempt(tid, f"direct/{tid}", "/w", "local")
        self.store.set_state(tid, "awaiting-ci", pr_number=12, pr_url="https://repo.example/yalt/lab/pulls/12")
        result = self.tool("job_status", job_id=tid)
        status = result["structuredContent"]
        self.assertEqual((status["state"], status["branch"], status["pr_url"], status["pr_state"], status["done"]),
                         ("awaiting-ci", f"direct/{tid}", "https://repo.example/yalt/lab/pulls/12", "open", False))
        self.assertEqual(status["url"], f"http://devhost:8800/?contact=local&thread={tid}")
        self.assertIn("PR #12 https://repo.example/yalt/lab/pulls/12 is open. Branch direct/", result["content"][0]["text"])
        self.assertIn("no such job (HTTP 404)", self.refused("job_status", job_id=tid, token=OTHER_TOKEN))
        owners = self.store.create_direct("local", "yalt/lab", "the owner's own")
        self.assertIn("no such job", self.refused("job_status", job_id=owners))
        self.assertIn("job_id must be a string", self.refused("job_status"))

    def test_wait_for_job_returns_once_the_job_finishes(self):
        tid = self.submit()["job"]["id"]
        self.store.new_attempt(tid, f"direct/{tid}", "/w", "local")

        def finish():
            time.sleep(0.3)
            self.store.set_state(tid, "awaiting-ci", pr_number=3, pr_url="https://repo.example/yalt/lab/pulls/3")
            time.sleep(0.2)
            self.store.set_state(tid, "merged")
        worker = threading.Thread(target=finish)
        started = time.monotonic()
        worker.start()
        self.addCleanup(worker.join)
        # The recheck is far away, so only the write's wake-up can end the wait this soon.
        with patch.object(Store.wait, "__defaults__", (60,)):
            result = self.tool("wait_for_job", job_id=tid, timeout_seconds=30)["structuredContent"]
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual((result["state"], result["pr_state"], result["branch"], result["timed_out"]),
                         ("merged", "merged", f"direct/{tid}", False))

    def test_only_a_thread_write_wakes_waiters(self):
        tid = self.submit()["job"]["id"]
        attempt = self.store.new_attempt(tid, f"direct/{tid}", "/w", "local")
        before = self.store.writes
        self.store.update_attempt(attempt, container="c-1")  # an attempt write, no thread change
        self.assertEqual(self.store.writes, before)
        self.store.set_state(tid, "running")
        self.assertEqual(self.store.writes, before + 1)
        self.store.update_attempt(attempt, stage="pushed")  # bumps the thread's version
        self.assertEqual(self.store.writes, before + 2)

    def test_listing_jobs_opens_one_connection_for_their_details(self):
        for _ in range(5):
            self.submit()
        opened = []
        connect = Store._connect
        with patch.object(Store, "_connect", lambda store: opened.append(1) or connect(store)):
            jobs = self.tool("list_my_jobs", limit=100)["structuredContent"]["jobs"]
        self.assertEqual((len(jobs), len(opened)), (5, 2))  # the list, then every job's PRs and branch

    def test_wait_for_job_returns_when_the_job_needs_input(self):
        tid = self.submit()["job"]["id"]
        threading.Timer(0.2, self.store.set_state, (tid, "stalled", "the agent made no changes")).start()
        result = self.tool("wait_for_job", job_id=tid, timeout_seconds=30)["structuredContent"]
        self.assertEqual((result["state"], result["reason"], result["timed_out"]),
                         ("stalled", "the agent made no changes", False))

    def test_wait_for_job_times_out_with_the_current_status(self):
        tid = self.submit()["job"]["id"]
        started = time.monotonic()
        result = self.tool("wait_for_job", job_id=tid, timeout_seconds=1)["structuredContent"]
        self.assertGreaterEqual(time.monotonic() - started, 1)
        self.assertEqual((result["state"], result["timed_out"]), ("queued", True))
        now = self.tool("wait_for_job", job_id=tid, timeout_seconds=0)["structuredContent"]
        self.assertTrue(now["timed_out"])
        for bad in (-1, "10", True, float("nan"), float("inf"), float("-inf")):  # json.loads reads NaN, Infinity
            self.assertIn("timeout_seconds", self.refused("wait_for_job", job_id=tid, timeout_seconds=bad))
        self.assertIn("no such job", self.refused("wait_for_job", job_id=tid, token=OTHER_TOKEN))

    def test_wait_for_job_caps_the_timeout_and_concurrent_waits(self):
        tid = self.submit()["job"]["id"]
        seen = []
        with patch.object(Store, "wait", lambda store, check, timeout: seen.append(timeout)):
            self.tool("wait_for_job", job_id=tid, timeout_seconds=10_000)
            self.tool("wait_for_job", job_id=tid)
        self.assertEqual(seen, [mcp.WAIT_LIMIT, mcp.WAIT_DEFAULT])
        self.app.mcp.waits["ancilla"] = mcp.WAITS_PER_CLIENT
        self.assertIn("waits running", self.refused("wait_for_job", job_id=tid))
        self.tool("wait_for_job", job_id=self.submit(token=OTHER_TOKEN)["job"]["id"], token=OTHER_TOKEN,
                  timeout_seconds=0)  # per client

    def test_send_message_steers_only_the_clients_own_job(self):
        tid = self.submit()["job"]["id"]
        result = self.tool("send_message", job_id=tid, text="also update the README")["structuredContent"]
        self.assertEqual(result, {"job_id": tid, "result": "delivered"})
        self.engine.post_message.assert_called_once_with(tid, "also update the README")
        self.assertIn("no such job", self.refused("send_message", job_id=tid, text="x", token=OTHER_TOKEN))
        self.engine.post_message.side_effect = ValueError("message must be 1-8000 characters")
        self.assertIn("1-8000 characters (HTTP 400)", self.refused("send_message", job_id=tid, text=""))
        self.assertEqual(self.engine.post_message.call_count, 2)

    def test_send_message_to_a_released_job_is_refused_as_finished(self):
        tid = self.submit()["job"]["id"]
        self.engine.post_message.side_effect = PermissionError(
            "this chat has finished: it was released to vapula/released/x")
        self.assertIn("released to vapula/released/x (HTTP 409)",
                      self.refused("send_message", job_id=tid, text="keep going"))

    def test_stop_job(self):
        tid = self.submit()["job"]["id"]
        self.assertIn("no such job", self.refused("stop_job", job_id=tid, token=OTHER_TOKEN))
        self.engine.stop.assert_not_called()
        self.engine.stop.side_effect = lambda thread_id: self.store.set_state(thread_id, "stopped", "Stopped")
        stopped = self.tool("stop_job", job_id=tid)["structuredContent"]
        self.assertEqual((stopped["state"], stopped["done"]), ("stopped", True))
        self.engine.stop.assert_called_once_with(tid)

    def test_list_my_jobs_shows_only_this_tokens_jobs(self):
        first, second = self.submit()["job"]["id"], self.submit()["job"]["id"]
        self.submit(token=OTHER_TOKEN)
        self.store.create_direct("local", "yalt/lab", "the owner's own")
        self.store.set_state(first, "merged")
        listed = self.tool("list_my_jobs")["structuredContent"]["jobs"]
        self.assertEqual([j["id"] for j in listed], [second, first])
        self.assertEqual([j["id"] for j in self.tool("list_my_jobs", done=False)["structuredContent"]["jobs"]],
                         [second])
        self.assertEqual([j["id"] for j in self.tool("list_my_jobs", done=True, limit=5)["structuredContent"]["jobs"]],
                         [first])
        self.assertIn("limit must be 1-100", self.refused("list_my_jobs", limit=0))
        self.assertIn("done must be", self.refused("list_my_jobs", done="yes"))

    def agents_config(self):
        """The setUp contacts plus an archived one, all in the first token's scope, in reverse order."""
        contacts = self.cfg.contacts + (Contact("old", "Old", "local", None, ("direct",), archived=True),)
        self.app.cfg = Config(contacts, (), self.cfg.password_scrypt, 2,
                              api_clients=(client(contacts=("old", "frontier", "claude", "local")),
                                           client("other", OTHER_TOKEN, contacts=("local",))))
        self.engine.capacity.decide.side_effect = lambda c: (
            (c.tier, "") if c.tier == "local" else (None, "claude at 5h ~90% / 7d ~40% (gate 82%)"))

    def test_list_agents_shows_only_the_tokens_contacts_without_archived_ones(self):
        self.agents_config()
        working = self.store.create_direct("local", "yalt/lab", "busy")
        self.store.set_state(working, "running")
        self.store.create_direct("local", "yalt/lab", "queued, not running")
        listed = self.tool("list_agents")["structuredContent"]
        self.assertEqual(listed["free_workers"], 4)
        self.assertEqual([a["id"] for a in listed["agents"]], ["frontier", "claude", "local"])
        by_id = {a["id"]: a for a in listed["agents"]}
        self.assertEqual(by_id["local"], {
            "id": "local", "name": "Local", "handle": "local", "tier": "local", "provider": None, "engine": "",
            "modes": ["tickets", "direct"], "archived": False, "running": 1, "available": True, "waiting": ""})
        self.assertEqual((by_id["claude"]["provider"], by_id["claude"]["available"], by_id["claude"]["waiting"]),
                         ("claude", False, "claude at 5h ~90% / 7d ~40% (gate 82%)"))
        self.assertEqual((by_id["frontier"]["available"], by_id["frontier"]["waiting"]),
                         (False, "works tickets only"))
        other = self.tool("list_agents", token=OTHER_TOKEN)["structuredContent"]["agents"]
        self.assertEqual([a["id"] for a in other], ["local"])

    def test_list_agents_includes_archived_ones_when_asked(self):
        self.agents_config()
        listed = self.tool("list_agents", include_archived=True)["structuredContent"]["agents"]
        self.assertEqual([a["id"] for a in listed], ["old", "frontier", "claude", "local"])
        self.assertEqual((listed[0]["archived"], listed[0]["available"], listed[0]["waiting"]),
                         (True, False, "archived"))
        self.assertIn("include_archived must be", self.refused("list_agents", include_archived="yes"))

    def test_job_api_availability_counts_team_and_publication_workers_by_agent(self):
        self.agents_config()
        self.engine.capacity.decide.side_effect = lambda c: (c.provider or c.tier, "")
        team = self.store.create_team("yalt/lab", "team task", SAMPLE["team"], ["yalt/lab"])
        lead = self.store.new_attempt(team, "lead", "/lead", "local", agent="local", role="lead")
        direct = self.store.create_direct("claude", "yalt/lab", "publishing")
        self.store.set_state(direct, "publishing")
        publication = self.store.new_attempt(direct, "review", "/review", "local", agent="local",
                                             role="publication-review")
        self.store.update_attempt(publication, container="fleet-direct-review")

        listed = self.tool("list_agents")["structuredContent"]
        self.assertEqual(listed["free_workers"], 3)
        by_id = {agent["id"]: agent for agent in listed["agents"]}
        self.assertEqual((by_id["local"]["running"], by_id["local"]["available"], by_id["local"]["waiting"]),
                         (2, False, "waiting: local has 2 jobs running (limit 2)"))
        self.assertEqual((by_id["claude"]["running"], by_id["claude"]["available"]), (0, True))
        self.engine.capacity.decide.assert_called_once_with(self.app.cfg.contact("claude"))

        self.store.update_attempt(lead, finished_at=store_module.now())
        local = self.tool("list_agents", token=OTHER_TOKEN)["structuredContent"]
        self.assertEqual(local["free_workers"], 1)
        self.assertTrue(local["agents"][0]["available"])

    def test_the_agents_route_refuses_a_bad_archived_flag(self):
        self.agents_config()
        status, _, raw = self.app.handle("GET", "/api/v1/agents?archived=maybe",
                                         {"Authorization": f"Bearer {TOKEN}"}, b"")
        self.assertEqual((status, json.loads(raw)), (400, {"error": "archived must be true or false"}))


def by_id_stage(rows):
    return {row["id"]: row["lifecycle_stage"] for row in rows}


class ProjectMcpTests(unittest.TestCase):
    """handoff_project and project_status (vap-uxa7): the Projects page's start and view, on the
    job MCP, for a token granted may_hand_off_projects."""
    post, rpc, tool, refused = McpTests.post, McpTests.rpc, McpTests.tool, McpTests.refused

    ROWS = [{"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic"},
            {"id": "w-1.1", "title": "Lexer", "status": "closed", "issue_type": "task", "parent": "w-1",
             "metadata": {"fleet_pr": "7", "fleet_pr_url": "https://repo.example/o/r/pulls/7",
                          "fleet_pr_state": "merged"}},
            {"id": "w-2", "title": "Docs", "status": "open", "issue_type": "epic", "labels": ["agent:local"]},
            {"id": "w-3", "title": "Team", "status": "open", "issue_type": "epic", "labels": ["team:docs"]}]

    def setUp(self):
        McpTests.setUp(self)
        from fleet import settings as fleet_settings
        path = Path(self.dir.name) / "fleet-settings.json"
        path.write_text(json.dumps(fleet_settings.validate(sample()).to_json()))
        granted = dataclasses.replace(self.cfg.api_clients[0], may_hand_off_projects=True, repos=("o/*",))
        self.cfg = dataclasses.replace(self.cfg, api_clients=(granted, self.cfg.api_clients[1]))
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                              gitea_url="https://repo.example/", settings_path=path)
        self.engine.git.settings.return_value = {"beads": {"database": "watch"}, "integration_branch": "agent"}
        self.engine.git.open_review_pull.return_value = None
        self.labels = {row["id"]: list(row.get("labels") or []) for row in self.ROWS}
        self.writes = []

        def read(database, args, actor=None):
            if args[0] == "list":
                return [{**row, "labels": self.labels[row["id"]]} for row in self.ROWS]
            row = next(row for row in self.ROWS if row["id"] == args[1])
            return [{**row, "labels": self.labels[row["id"]]}]

        def run(database, args, actor=None):
            self.writes.append((database, args))
            for flag, label in zip(args[2::2], args[3::2]):
                (self.labels[args[1]].append if flag == "--add-label" else self.labels[args[1]].remove)(label)
            return ""

        def attached(database):
            return (lambda args, actor=None: run(database, args, actor)), (lambda args, actor=None: read(database, args))

        for name, fake in (("run_existing_json", read), ("attached", attached)):
            patcher = patch(f"vapula.server.server_beads.{name}", side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.queued = []
        self.app.run_project_write = self.queued.append

    def test_the_tools_are_listed(self):
        names = {tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertLessEqual({"handoff_project", "project_status"}, names)

    def test_handoff_plans_first_and_writes_nothing(self):
        result = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertFalse(data["done"])
        self.assertEqual(data["plan"]["epics"], [{"id": "w-1", "title": "Parser"}])
        self.assertEqual((data["plan"]["agent"], data["plan"]["needs_replace"]), ("claude", False))
        self.assertIn("confirm: true", data["next"])
        self.assertEqual(self.store.projects("o/r"), [])
        self.assertEqual((self.queued, self.writes), ([], []))

    def test_confirm_starts_the_project_and_writes_its_labels(self):
        result = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude", confirm=True)
        self.assertFalse(result["isError"], result)
        self.assertTrue(result["structuredContent"]["done"])
        [row] = self.store.projects("o/r")
        self.assertEqual((row["agent"], row["epics"]), ("claude", ["w-1"]))
        while self.queued:
            self.queued.pop(0)()
        self.assertIn("agent:claude", self.labels["w-1"])

    def test_all_takes_every_open_epic_no_team_holds_and_reports_pins(self):
        data = self.tool("handoff_project", repo="o/r", epics="all", agent="claude")["structuredContent"]
        self.assertEqual([epic["id"] for epic in data["plan"]["epics"]], ["w-1", "w-2"])
        self.assertTrue(data["plan"]["needs_replace"])  # w-2 is pinned to local
        self.assertIn("replace: true", data["next"])
        refused = self.tool("handoff_project", repo="o/r", epics="all", agent="claude", confirm=True)
        self.assertTrue(refused["isError"])
        self.assertIn("Already pinned to another agent", refused["content"][0]["text"])

    def test_a_token_without_the_grant_is_refused(self):
        for name, args in (("handoff_project", {"repo": "o/r", "epics": ["w-1"], "agent": "local"}),
                           ("project_status", {"repo": "o/r"})):
            with self.subTest(name=name):
                result = self.tool(name, token=OTHER_TOKEN, **args)
                self.assertTrue(result["isError"])
                self.assertIn("may_hand_off_projects", result["content"][0]["text"])
        self.assertEqual(self.store.projects("o/r"), [])

    def test_repository_agent_and_gate_must_be_the_tokens(self):
        for args, text in (({"repo": "x/y"}, "may not use x/y"), ({"agent": "codex"}, "may not use agent codex"),
                           ({"past_usage_gate": "on"}, "may_pass_usage_gate")):
            with self.subTest(args=args):
                result = self.tool("handoff_project", **{"repo": "o/r", "epics": ["w-1"], "agent": "claude", **args})
                self.assertTrue(result["isError"])
                self.assertIn(text, result["content"][0]["text"])

    def test_an_unenrolled_repository_is_told_to_enroll_first(self):
        self.engine.git.settings.return_value = {}
        for name, args in (("handoff_project", {"repo": "o/my-tool", "epics": ["w-1"], "agent": "claude"}),
                           ("project_status", {"repo": "o/my-tool"})):
            with self.subTest(name=name):
                result = self.tool(name, **args)
                self.assertTrue(result["isError"])
                self.assertIn("bin/beads-enroll my-tool", result["content"][0]["text"])

    def test_status_reports_epics_beads_and_pull_requests(self):
        self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude", confirm=True)
        result = self.tool("project_status", repo="o/r")
        self.assertFalse(result["isError"], result)
        data = result["structuredContent"]
        self.assertEqual([epic["id"] for epic in data["epics"]], ["w-1", "w-2", "w-3"])
        lexer = next(b for b in data["beads"] if b["id"] == "w-1.1")
        self.assertEqual(lexer["pull"]["state"], "merged")
        self.assertEqual([p["epics"] for p in data["projects"]], [["w-1"]])
        self.assertEqual(data["run"], "finished")  # the only work bead has merged

    def test_handoff_warns_with_resume_time_and_alternatives_when_over_usage_gate(self):
        reset_epoch = 1794506400  # 2026-11-12T18:00:00+00:00
        self.engine.capacity = capacity.Capacity(status=lambda: {
            "claude": {"state": "ok", "window": {"five_hour": 12.0, "seven_day": 74.0,
                                                "resets_at": {"seven_day": reset_epoch}}},
            "codex": {"state": "ok", "window": {"seven_day": 100.0}},
        })
        dry = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]
        plan = dry["plan"]
        self.assertEqual(plan["usage"]["gate"], 70.0)
        self.assertEqual(plan["usage"]["windows"], {"five_hour": 12.0, "seven_day": 74.0})
        self.assertTrue(plan["usage"]["over_gate"])
        self.assertEqual(plan["usage"]["resume_at"], "2026-11-12T18:00:00+00:00")
        self.assertEqual(plan["usage"]["alternatives"], {"agents": ["local"], "past_usage_gate": True})
        self.assertIn("2026-11-12T18:00:00+00:00", plan["warning"])
        self.assertIn("local", plan["warning"])
        self.assertIn("past_usage_gate", plan["warning"])

        confirmed = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude",
                              confirm=True)["structuredContent"]
        self.assertEqual(confirmed["plan"]["usage"]["resume_at"], "2026-11-12T18:00:00+00:00")
        self.assertIn("warning", confirmed["plan"])

    def test_handoff_warns_when_the_repository_cannot_report_ci(self):
        # agents/tally (vap-rvoz): no workflow, so the scanner failed every bead before any worker ran.
        problem = ("o/r has no CI workflow under .gitea/workflows or .github/workflows, so no "
                   "pull request from it can ever report checks")
        self.engine.git.ci_workflow_problem.return_value = problem
        plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.engine.git.ci_workflow_problem.assert_called_with("o/r", "agent")
        self.assertEqual(plan["ci"], {"checked": True, "branch": "agent", "problem": problem})
        self.assertIn("no CI workflow", plan["warning"])
        self.assertIn("before any worker runs", plan["warning"])

    def test_handoff_ci_check_is_quiet_when_ci_works_and_survives_an_outage(self):
        self.engine.git.ci_workflow_problem.return_value = None
        plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.assertEqual(plan["ci"], {"checked": True, "branch": "agent", "problem": None})
        self.assertNotIn("warning", plan)

        self.engine.git.ci_workflow_problem.side_effect = RuntimeError("502")
        with patch("sys.stderr", new_callable=io.StringIO):
            plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.assertFalse(plan["ci"]["checked"])
        self.assertNotIn("warning", plan)

    def test_handoff_joins_the_usage_and_ci_warnings(self):
        self.engine.capacity = capacity.Capacity(status=lambda: {
            "claude": {"state": "ok", "window": {"five_hour": 12.0, "seven_day": 74.0,
                                                "resets_at": {"seven_day": 1794506400}}},
        })
        self.engine.git.ci_workflow_problem.return_value = "o/r has Gitea Actions turned off"
        plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.assertIn("past_usage_gate", plan["warning"])
        self.assertIn("Actions turned off", plan["warning"])

    def test_handoff_notes_siblings_that_will_run_one_after_another(self):
        # vap-ifxc: informational, in its own fields; never a warning.
        self.engine.git.ci_workflow_problem.return_value = None
        self.ROWS = [{"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic"},
                     {"id": "w-1.1", "title": "CLI", "status": "open", "issue_type": "task", "parent": "w-1",
                      "description": "Create tally/cli.py."},
                     {"id": "w-1.2", "title": "Add", "status": "open", "issue_type": "task", "parent": "w-1",
                      "description": "Add a command to tally/cli.py."},
                     {"id": "w-1.3", "title": "List", "status": "open", "issue_type": "task", "parent": "w-1",
                      "description": "Add another to tally/cli.py.",
                      "dependencies": [{"depends_on_id": "w-1.2", "type": "blocks"}]},
                     {"id": "w-1.4", "title": "Docs", "status": "open", "issue_type": "task", "parent": "w-1",
                      "description": "Write docs/usage.md."}]
        self.labels = {row["id"]: [] for row in self.ROWS}
        with patch("vapula.server.server_beads.run_existing_json", wraps=server.server_beads.run_existing_json) as read:
            plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.assertEqual(read.call_count, 1)  # the rows the plan already read: no further query
        self.assertEqual(plan["serial"], [{"epic": "w-1", "path": "tally/cli.py", "beads": ["w-1.1", "w-1.2", "w-1.3"]}])
        self.assertEqual(plan["serial_note"], "w-1.1, w-1.2 and w-1.3 all change tally/cli.py and have no "
                                              "dependency between them: they will run one after another.")
        self.assertNotIn("warning", plan)
        confirmed = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude",
                              confirm=True)["structuredContent"]
        self.assertEqual(confirmed["plan"]["serial"], plan["serial"])

    def test_handoff_has_no_serial_note_when_no_siblings_share_a_file(self):
        self.engine.git.ci_workflow_problem.return_value = None
        plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.assertEqual(plan["serial"], [])
        self.assertNotIn("serial_note", plan)
        self.assertNotIn("warning", plan)

    def test_handoff_caps_a_long_serial_list_and_says_how_many_more(self):
        self.engine.git.ci_workflow_problem.return_value = None
        files = " ".join(f"src/f{i:02}.py" for i in range(25))
        self.ROWS = [{"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic"},
                     {"id": "w-1.1", "title": "A", "status": "open", "issue_type": "task", "parent": "w-1",
                      "description": files},
                     {"id": "w-1.2", "title": "B", "status": "open", "issue_type": "task", "parent": "w-1",
                      "description": files}]
        self.labels = {row["id"]: [] for row in self.ROWS}
        plan = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude")["structuredContent"]["plan"]
        self.assertEqual(len(plan["serial"]), 20)
        self.assertEqual(plan["serial_more"], 5)
        self.assertIn("22 more", plan["serial_note"])
        self.assertLess(len(plan["serial_note"]), 400)

    def test_handoff_allows_over_fleet_gate_when_past_usage_gate_is_on_or_local(self):
        granted = dataclasses.replace(self.cfg.api_clients[0], may_pass_usage_gate=True)
        self.cfg = dataclasses.replace(self.cfg, api_clients=(granted, self.cfg.api_clients[1]))
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                              gitea_url="https://repo.example/", settings_path=self.app.settings_path)
        self.app.run_project_write = self.queued.append
        self.engine.capacity = capacity.Capacity(status=lambda: {
            "claude": {"state": "ok", "window": {"five_hour": 12.0, "seven_day": 74.0,
                                                "resets_at": {"seven_day": 1794506400}}},
        })
        past = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude",
                         past_usage_gate="on")["structuredContent"]["plan"]
        self.assertEqual(past["usage"]["gate"], 100.0)
        self.assertFalse(past["usage"]["over_gate"])
        self.assertNotIn("warning", past)

        local = self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="local")["structuredContent"]["plan"]
        self.assertEqual(local["usage"], {"gated": False, "provider": "local",
                                          "past_usage_gate": False, "over_gate": False})
        self.assertNotIn("warning", local)

    def test_status_reports_usage_wait_and_resume_time(self):
        self.ROWS = [
            {"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic", "labels": ["agent:claude"]},
            {"id": "w-1.1", "title": "Lexer", "status": "in_progress", "issue_type": "task", "parent": "w-1",
             "metadata": {"fleet_usage_wait_until": "2026-11-12T18:00:00+00:00",
                          "fleet_usage_wait_provider": "claude"}},
        ]
        self.labels = {row["id"]: list(row.get("labels") or []) for row in self.ROWS}
        data = self.tool("project_status", repo="o/r")["structuredContent"]
        self.assertEqual(data["run"], "usage-wait")
        self.assertEqual(data["usage_wait_until"], "2026-11-12T18:00:00+00:00")
        self.assertEqual(data["epics"][0]["state"], "usage-wait")
        self.assertEqual(data["epics"][0]["usage_wait_until"], "2026-11-12T18:00:00+00:00")
        lexer = data["beads"][0]
        self.assertEqual(lexer["state"], "usage-wait")
        self.assertEqual(lexer["usage_wait_until"], "2026-11-12T18:00:00+00:00")
        self.assertEqual(lexer["usage_wait_provider"], "claude")

    def close(self, *bead_ids):
        self.ROWS = [{**row, "status": "closed"} if row["id"] in bead_ids else row for row in self.ROWS]
        self.app.project_beads.forget("watch")

    def test_status_says_a_project_is_finished_once_all_its_epics_are_closed(self):
        # vap-r1nq: tally2 read run "finished", complete true, and its project only state "active".
        self.ROWS = [{"id": "w-1", "title": "Parser", "status": "open", "issue_type": "epic"},
                     {"id": "w-1.1", "title": "Lexer", "status": "closed", "issue_type": "task", "parent": "w-1"},
                     {"id": "w-2", "title": "Docs", "status": "open", "issue_type": "epic"},
                     {"id": "w-2.1", "title": "Guide", "status": "open", "issue_type": "task", "parent": "w-2"},
                     {"id": "w-5", "title": "Later", "status": "open", "issue_type": "epic"},
                     {"id": "w-5.1", "title": "More", "status": "open", "issue_type": "task", "parent": "w-5"}]
        self.labels = {row["id"]: [] for row in self.ROWS}
        self.tool("handoff_project", repo="o/r", epics=["w-1", "w-2"], agent="claude", confirm=True)
        while self.queued:
            self.queued.pop(0)()
        status = lambda: self.tool("project_status", repo="o/r")["structuredContent"]

        self.close("w-1")  # one epic of the project is still open
        [mine] = status()["projects"]
        self.assertEqual((mine["state"], mine["complete"], mine["lifecycle_stage"]), ("active", False, "working"))
        self.assertNotEqual(mine["run"], "finished")

        self.close("w-2", "w-2.1")
        data = status()
        self.assertFalse(data["complete"])  # the repository still has w-5; the project is done
        [mine] = data["projects"]
        self.assertEqual((mine["run"], mine["complete"], mine["lifecycle_stage"]),
                         ("finished", True, "checking_results"))
        self.assertEqual(mine["state"], "active")  # the owner's record: it is not released
        [listed] = self.tool("list_projects", repo="o/r")["structuredContent"]["projects"]
        self.assertEqual((listed["state"], listed["lifecycle_stage"]), ("active", "checking_results"))

        # Reading it changes nothing: no label write is queued and the record is as it was.
        writes = list(self.writes)
        self.assertEqual(status()["projects"], data["projects"])
        self.assertEqual((self.queued, self.writes), ([], writes))
        self.assertEqual(self.store.projects("o/r")[0]["labels"], "applied")

        # New epics of the same repository are handed off as before, beside the finished project.
        again = self.tool("handoff_project", repo="o/r", epics=["w-5"], agent="claude", confirm=True)
        self.assertFalse(again["isError"], again)
        by_epics = {tuple(p["epics"]): p for p in status()["projects"]}
        self.assertEqual((by_epics[("w-5",)]["complete"], by_epics[("w-5",)]["lifecycle_stage"]), (False, "working"))
        self.assertTrue(by_epics[("w-1", "w-2")]["complete"])

        accepted = self.tool("accept_project", project_id=mine["id"], note="checked")["structuredContent"]["project"]
        self.assertEqual(accepted["lifecycle_stage"], "accepted")
        self.assertEqual(by_id_stage(status()["projects"])[mine["id"]], "accepted")

    def test_status_reports_no_progress_for_a_project_whose_beads_cannot_be_read(self):
        self.tool("handoff_project", repo="o/r", epics=["w-1"], agent="claude", confirm=True)
        with patch.object(self.app, "_project_run", return_value=("unavailable", None)):
            [mine] = self.tool("project_status", repo="o/r")["structuredContent"]["projects"]
        self.assertEqual((mine["run"], mine["complete"], mine["lifecycle_stage"]), (None, False, "working"))

    def test_save_list_and_accept_project_idea_without_repo(self):
        names = {tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertLessEqual({"list_projects", "save_project_idea", "accept_project"}, names)

        created = self.tool(
            "save_project_idea",
            client_ref="hermes-idea-1",
            title="Expense CLI",
            brief="Track CSV expenses with exact Decimals",
            why="Avoid manual spreadsheet tallying",
            priority=1,
            effort={"unit": "attempts", "limit": 6},
            acceptance=["summary prints category totals"],
            decisions=["Use Decimal, not float"],
            repo_target={"forge": "forgejo", "repo": "o/tally", "enrolled": False},
            next_action="Confirm scope before creating repository",
        )["structuredContent"]["project"]
        self.assertEqual((created["state"], created["lifecycle_stage"], created["source"]), ("idea", "idea", "idea"))
        self.assertEqual((created["repo"], created["priority"], created["effort"]),
                         ("", 1, {"unit": "attempts", "limit": 6}))

        # Idempotent on client_ref
        again = self.tool("save_project_idea", client_ref="hermes-idea-1", title="Duplicate")["structuredContent"]["project"]
        self.assertEqual(again["id"], created["id"])

        # Update metadata and attach permitted repo
        updated = self.tool(
            "save_project_idea",
            project_id=created["id"],
            repo="o/tally",
            increment="M1 library only",
            agent="claude",
        )["structuredContent"]["project"]
        self.assertEqual((updated["repo"], updated["increment"], updated["agent"]), ("o/tally", "M1 library only", "claude"))

        # list_projects filters by client.repos and includes pre-repo/permitted projects
        self.store.create_idea_project(title="Hidden", repo="other/secret")
        listed = self.tool("list_projects")["structuredContent"]["projects"]
        self.assertEqual([p["id"] for p in listed], [created["id"]])

        # Validation: effort requires unit and positive limit; repo/agent scope enforced
        self.assertIn("effort.unit", self.refused("save_project_idea", title="Bad", effort={"limit": 5}))
        self.assertIn("effort.limit", self.refused("save_project_idea", title="Bad", effort={"unit": "usd", "limit": 0}))
        self.assertIn("may not use x/y", self.refused("save_project_idea", title="Bad", repo="x/y"))

        # accept_project records explicit operator acceptance
        accepted = self.tool("accept_project", project_id=created["id"], note="Verified locally",
                             evidence={"revision": "abc123", "passed": True})["structuredContent"]["project"]
        self.assertEqual(accepted["lifecycle_stage"], "accepted")
        self.assertIsNotNone(accepted["accepted_at"])
        self.assertEqual(accepted["acceptance_note"], "Verified locally")
        self.assertEqual(accepted["evidence"], {"revision": "abc123", "passed": True})


class McpOverHttpTests(unittest.TestCase):
    """The endpoint through serve(), the way Claude Code reaches it."""

    def test_initialize_and_call_over_a_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "m.db")
            cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), (), "x:y", 2,
                         api_clients=(client(),))
            app = server.App(cfg, store, MagicMock(), wake=threading.Event(), ui_dir=None)
            ready = []
            thread = threading.Thread(target=server.serve, args=(app, "127.0.0.1", 0, ready.append), daemon=True)
            thread.start()
            while not ready:
                time.sleep(0.01)
            httpd = ready[0]
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            url = f"http://127.0.0.1:{httpd.server_address[1]}/mcp"

            def post(message, token=TOKEN):
                request = urllib.request.Request(url, data=json.dumps(message).encode(), method="POST", headers={
                    "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, response.headers["Content-Type"], response.read()

            status, kind, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                       "params": {"protocolVersion": "2025-11-25", "capabilities": {}}})
            self.assertEqual((status, kind, json.loads(body)["result"]["protocolVersion"]),
                             (200, "application/json", "2025-11-25"))
            self.assertEqual(post({"jsonrpc": "2.0", "method": "notifications/initialized"})[::2], (202, b""))
            _, _, body = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": "submit_job", "arguments": {"contact": "local", "repo": "yalt/lab",
                                                                              "task": "x"}}})
            self.assertTrue(json.loads(body)["result"]["structuredContent"]["created"])
            with self.assertRaises(urllib.error.HTTPError) as caught:
                post({"jsonrpc": "2.0", "id": 3, "method": "ping"}, token="vap_wrong")
            self.assertEqual(caught.exception.code, 401)
            caught.exception.close()


class VapulaCliTests(unittest.TestCase):
    """bin/vapula against a served Vapula, the way a shell on another machine runs it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        cfg = Config((Contact("local", "Local", "local", None, ("direct",), engine="OpenCode · local"),
                      Contact("old", "Old", "local", None, ("direct",), archived=True)), (), "x:y", 2,
                     api_clients=(client(contacts=("local", "old")),))
        engine = MagicMock()
        engine.running_count.return_value = 0
        engine.capacity.decide.return_value = ("local", "")
        app = server.App(cfg, Store(self.home / "m.db"), engine, wake=threading.Event(), ui_dir=None)
        ready = []
        threading.Thread(target=server.serve, args=(app, "127.0.0.1", 0, ready.append), daemon=True).start()
        while not ready:
            time.sleep(0.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        self.url = f"http://127.0.0.1:{ready[0].server_address[1]}"

    @staticmethod
    def cli_module():
        path = Path(__file__).resolve().parents[2] / "bin" / "vapula"
        loader = importlib.machinery.SourceFileLoader("vapula_cli", str(path))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("vapula_cli", loader))
        loader.exec_module(module)
        return module

    def run_cli(self, *args, token=TOKEN, url=True):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home)}  # HOME holds any client.env
        if url:
            env["VAPULA_URL"] = self.url
        if token is not None:
            env["VAPULA_TOKEN"] = token
        return subprocess.run([sys.executable, str(Path(__file__).resolve().parents[2] / "bin" / "vapula"), *args], env=env,
                              capture_output=True, text=True, timeout=30)

    def test_agents_prints_a_table_and_json(self):
        done = self.run_cli("agents")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertEqual(lines[0].split(), ["ID", "NAME", "TIER", "ENGINE", "RUNNING", "STATUS"])
        self.assertEqual(lines[1].split(), ["local", "Local", "local", "OpenCode", "·", "local", "0", "available"])
        self.assertNotIn("old", done.stdout)
        self.assertIn("2 direct worker slot(s) free", done.stdout)
        listed = json.loads(self.run_cli("agents", "--all", "--json").stdout)["agents"]
        self.assertEqual([(a["id"], a["waiting"]) for a in listed], [("local", ""), ("old", "archived")])

    def test_the_address_comes_from_client_env_when_vapula_url_is_unset(self):
        config = self.home / ".config" / "vapula" / "client.env"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f"# client tools\nVAPULA_URL = {self.url}\n")
        done = self.run_cli("agents", "--json", url=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        with patch.dict(os.environ, {"VAPULA_URL": "", "VAPULA_CLIENT_CONFIG": str(config.with_name("gone"))}):
            self.assertEqual(self.cli_module().client_setting("VAPULA_URL", "fallback"), "fallback")

    def test_the_token_comes_from_the_config_file_and_errors_are_one_line(self):
        token_file = self.home / ".config" / "vapula" / "token"
        missing = self.run_cli("agents", token=None)
        self.assertEqual(missing.returncode, 1)
        self.assertIn(f"no job API token: set VAPULA_TOKEN or write it to {token_file}", missing.stderr)
        token_file.parent.mkdir(parents=True)
        token_file.write_text(TOKEN + "\n")
        self.assertEqual(self.run_cli("agents", token=None).returncode, 0)
        wrong = self.run_cli("agents", token="vap_wrong")
        self.assertEqual((wrong.returncode, wrong.stdout), (1, ""))
        self.assertIn("HTTP 401: a valid bearer token is required", wrong.stderr)


TEAM = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}
PIECE = {"repo": "yalt/lab", "description": "d", "acceptance": "a", "builder": "local", "depends_on": []}


class TeamMcpTests(unittest.TestCase):
    """/team-mcp (TeamServer): its tools, team tokens, and isolation between jobs and from port 8800."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("direct",)),), (), config.hash_password("pw"),
                          2, api_clients=(client(contacts=("local",)),),
                          team_limits=(("message_interval_seconds", 0),))
        self.team = mcp.TeamServer(self.store, self.cfg)
        self.ids = iter(range(1, 10_000))
        self.tokens = {}
        self.a = self.job("Job A", ("p1", "p2"))
        self.b = self.job("Job B", ("p1", "p2", "p3", "p4"))
        self.a_lead, self.a_p1, self.a_p2 = (self.member(self.a, *who) for who in
                                             (("lead",), ("builder", "p1"), ("builder", "p2")))
        self.a_review = self.member(self.a, "piece-review", "p1")
        self.b_lead, self.b_p1 = self.member(self.b, "lead"), self.member(self.b, "builder", "p1")

    def job(self, title, pieces):
        tid = self.store.create_team("yalt/lab", title, TEAM, ["yalt/lab"])
        self.store.add_pieces(tid, [dict(PIECE, id=p, title=f"{title} {p}") for p in pieces])
        return tid

    def member(self, tid, role, piece=""):
        """A live attempt of *tid* holding a team token; returns the token."""
        attempt = self.store.new_attempt(tid, "b", "/w", "local", piece_id=piece, role=role)
        token = f"team-token-{attempt}"
        self.store.set_team_token(attempt, store_module.hash_team_token(token))
        self.tokens[token] = attempt
        return token

    def post(self, message, token, headers=None, method="POST"):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})}
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        status, out_headers, payload = self.team.route(method, mcp.TEAM_PATH, h, json.dumps(message).encode())
        return status, json.loads(payload) if payload else None, out_headers

    def rpc(self, method, params=None, token=None):
        message = {"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params or {}}
        status, body, _ = self.post(message, token)
        self.assertEqual(status, 200, body)
        return body

    def tool(self, token, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments}, token)["result"]
        self.assertEqual(json.loads(result["content"][-1]["text"]), result["structuredContent"])
        self.assertIn("unread", result["structuredContent"])  # every result, refusals too
        return result

    def ok(self, token, name, **arguments):
        result = self.tool(token, name, **arguments)
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def refused(self, token, name, **arguments):
        result = self.tool(token, name, **arguments)
        self.assertTrue(result["isError"], result)
        self.assertEqual(result["content"][0]["text"], result["structuredContent"]["error"])
        return result["structuredContent"]

    def wait_for(self, check):
        deadline = time.monotonic() + 5
        while not check():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.01)

    # -- transport and auth
    def test_initialize_and_tools_list(self):
        result = self.rpc("initialize", {"protocolVersion": "2025-06-18"}, self.a_p1)["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"]["name"], "vapula-team")
        self.assertIn("read_inbox", result["instructions"])
        tools = self.rpc("tools/list", token=self.a_p1)["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["send_to_agent", "read_inbox", "list_team"])
        self.assertEqual(self.rpc("tools/call", {"name": "submit_job", "arguments": {}}, self.a_p1)["error"]["code"],
                         mcp.INVALID_PARAMS)  # the job API's tools are not here

    def test_only_a_live_team_token_opens_it_and_every_refusal_is_the_same_401(self):
        self.store.update_attempt(self.tokens[self.a_p2], finished_at="2026-10-12T10:00:00+00:00")
        self.store.set_team_token(self.tokens[self.a_review], "")  # revoked
        refusals = set()
        for token in (None, "", "nope", TOKEN, self.a_p2, self.a_review,
                      store_module.hash_team_token(self.a_p1)):  # the stored hash is no token
            with self.subTest(token=token):
                status, body, headers = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token)
                self.assertEqual(status, 401)
                refusals.add((json.dumps(body), headers["WWW-Authenticate"]))
        self.assertEqual(len(refusals), 1)
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, None,
                                 headers={"Authorization": f"Basic {self.a_p1}"})
        self.assertEqual(status, 401)
        self.store.set_state(self.b, "stopping")  # a finished job's tokens stop working
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, self.b_p1)[0], 401)
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, self.a_p1)[0], 200)
        # The session ended before the attempt finished, and the token's clear was missed (update_attempt
        # clears it, so the status is written behind its back).
        for status in (*sorted(store_module.SESSION_ENDED), "RUNNING"):
            with self.subTest(status=status), closing(self.store._connect()) as db, db:
                db.execute("UPDATE attempts SET status = ? WHERE id = ?", (status, self.tokens[self.a_p1]))
            self.assertEqual(self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, self.a_p1)[0],
                             200 if status == "RUNNING" else 401)

    def test_a_browser_origin_and_other_methods_are_refused(self):
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, self.a_p1,
                                 headers={"Origin": "http://devhost:8800"})
        self.assertEqual(status, 403)
        self.assertEqual(self.post({}, self.a_p1, method="GET")[0], 405)

    def test_team_tokens_open_nothing_on_the_main_listener(self):
        app = server.App(self.cfg, self.store, MagicMock(), wake=threading.Event(), ui_dir=None)
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.a_p1}"}
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        self.assertEqual(app.handle("POST", "/mcp", headers, ping)[0], 401)
        for method, path in (("GET", "/api/v1/jobs"), ("GET", f"/api/v1/jobs/{self.a}"), ("GET", "/api/threads"),
                             ("GET", f"/api/threads/{self.a}"), ("GET", "/api/contacts")):
            with self.subTest(path=path):
                self.assertEqual(app.handle(method, path, headers, b"")[0], 401)
        # 8800 has no /team-mcp: neither a team token nor a job-API token reaches the team tools there.
        for token in (self.a_p1, TOKEN):
            status, _, payload = app.handle("POST", mcp.TEAM_PATH, {**headers, "Authorization": f"Bearer {token}"},
                                            ping)
            self.assertNotEqual(status, 200)
            self.assertNotIn(b"jsonrpc", payload)

    # -- send_to_agent
    def test_send_to_agent_stores_the_message_and_says_how_it_goes(self):
        sent = self.ok(self.a_p1, "send_to_agent", to="lead", text="Is the port 8080?", urgent=True)
        self.assertEqual(sent["messages"], [{"id": sent["messages"][0]["id"], "to": "lead", "delivery": "next-run"}])
        self.assertEqual((sent["left"], sent["woke"], sent["unread"]), (11, True, 0))
        sent = self.ok(self.a_lead, "send_to_agent", to="p1", text="Yes, 8080.")
        self.assertEqual(sent["messages"][0]["delivery"], "inbox")
        self.assertEqual([(m["from_role"], m["to_role"], m["to_piece"], m["text"])
                          for m in self.store.agent_messages(self.a)],
                         [("builder", "lead", "", "Is the port 8080?"), ("lead", "builder", "p1", "Yes, 8080.")])

    def test_send_to_agent_refusals_say_why(self):
        refused = self.refused(self.a_p1, "send_to_agent", to="reviewer:p1", text="hi")
        self.assertEqual(refused["refused"], "not-allowed")
        self.assertIn("ask the lead", refused["error"])
        self.assertIn("a message needs text", self.refused(self.a_p1, "send_to_agent", to="p2", text=" ")["error"])
        self.assertIn("text must be a string", self.refused(self.a_p1, "send_to_agent", to="p2", text=3)["error"])
        self.assertIn("urgent must be", self.refused(self.a_p1, "send_to_agent", to="p2", text="x",
                                                     urgent="yes")["error"])
        self.ok(self.a_p1, "send_to_agent", to="p2", text="once")
        self.assertEqual(self.refused(self.a_p1, "send_to_agent", to="p2", text="once")["refused"], "repeat")

    def test_the_lead_tool_sends_stop_at_lead_tool_messages(self):
        # Pieces p1 and p2 share the eight sends; the pair limit allows six each way.
        for n in range(8):
            self.ok(self.a_lead, "send_to_agent", to=f"p{n % 2 + 1}", text=f"note {n}")
        result = self.tool(self.a_lead, "send_to_agent", to="p1", text="ninth")
        self.assertTrue(result["isError"])
        self.assertEqual((result["structuredContent"]["refused"], result["structuredContent"]["count"]),
                         ("lead_tool_messages", 8))
        # The endpoint's refusal, as a runtime's tool result joins its content, is what the count reads.
        joined = "\n".join(part["text"] for part in result["content"])
        self.assertTrue(store_module._team_refusal(joined))
        self.assertTrue(store_module._team_refusal(result["content"]))
        self.assertTrue(store_module._team_refusal(result["structuredContent"]))

    def test_a_rate_refusal_says_when_to_retry(self):
        team = mcp.TeamServer(self.store, Config((), (), "x:y", 1))  # the default 10 s spacing
        self.team = team
        self.ok(self.a_p1, "send_to_agent", to="lead", text="one")
        refused = self.refused(self.a_p1, "send_to_agent", to="lead", text="two")
        self.assertEqual(refused["refused"], "message_interval_seconds")
        self.assertIn("retry after", refused["error"])
        self.assertGreater(refused["retry_after"], 0)

    def test_a_bad_address_always_reads_no_such_address(self):
        self.store.update_piece(self.a, "p2", state="merged")
        for sender, to in ((self.a_p1, "p3"), (self.a_p1, "p4"), (self.a_p1, "p99"), (self.a_p1, "p2"),
                           (self.a_p1, "owner"), (self.a_p1, ""), (self.a_p1, self.b), (self.a_p1, f"{self.b}/p3"),
                           (self.a_p1, 3), (self.a_p1, None), (self.a_lead, "p3"), (self.a_lead, "reviewer:p3"),
                           (self.a_lead, "reviewer:p2"), (self.a_lead, "Lead")):
            with self.subTest(to=to):
                arguments = {"text": "hello"} if to is None else {"to": to, "text": "hello"}
                refused = self.refused(sender, "send_to_agent", **arguments)
                self.assertEqual((refused["error"], refused["refused"]), ("no such address", "address"))
        self.assertEqual(self.store.agent_messages(self.a), [])
        self.assertEqual(self.store.agent_messages(self.b), [])

    # -- read_inbox
    def test_read_inbox_returns_and_marks_the_messages_once(self):
        self.ok(self.a_lead, "send_to_agent", to="p1", text="first", urgent=True)
        self.ok(self.a_p2, "send_to_agent", to="p1", text="second")
        self.assertEqual(self.ok(self.a_p1, "list_team")["unread"], 2)
        inbox = self.ok(self.a_p1, "read_inbox")
        self.assertEqual([(m["from"], m["text"], m["urgent"]) for m in inbox["messages"]],
                         [("lead", "first", True), ("p2", "second", False)])
        self.assertEqual(set(inbox["messages"][0]), {"id", "from", "text", "urgent", "at"})
        self.assertEqual((inbox["more"], inbox["timed_out"], inbox["unread"]), (False, False, 0))
        self.assertEqual({(m["delivered_attempt"], m["delivered_by"]) for m in self.store.agent_messages(self.a)},
                         {(self.tokens[self.a_p1], "inbox")})
        self.assertEqual(self.ok(self.a_p1, "read_inbox")["messages"], [])

    def test_read_inbox_long_poll_is_woken_by_a_send(self):
        results = []
        reader = threading.Thread(target=lambda: results.append(self.ok(self.a_p1, "read_inbox", wait_seconds=30)))
        started = time.monotonic()
        reader.start()
        self.wait_for(lambda: self.team.waits[("attempt", self.tokens[self.a_p1])] == 1)
        self.assertEqual(self.team.waits[("job", self.a)], 1)
        self.ok(self.a_lead, "send_to_agent", to="p1", text="Your answer: 8080.")
        reader.join(10)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual([m["text"] for m in results[0]["messages"]], ["Your answer: 8080."])
        self.assertEqual((results[0]["timed_out"], results[0]["unread"]), (False, 0))
        self.assertEqual(self.team.waits, Counter())  # every wait let go of its places, and no key is left at 0

    def test_read_inbox_with_mail_waiting_returns_at_once_and_a_wait_times_out_empty(self):
        with patch.object(self.store, "wait", wraps=self.store.wait) as wait:
            self.ok(self.a_lead, "send_to_agent", to="p1", text="here")
            self.assertEqual(len(self.ok(self.a_p1, "read_inbox", wait_seconds=300)["messages"]), 1)
            wait.assert_not_called()
            inbox = self.ok(self.a_p1, "read_inbox", wait_seconds=0.2)
        self.assertEqual((inbox["messages"], inbox["timed_out"]), ([], True))

    def test_read_inbox_waits_at_most_300_seconds(self):
        with patch.object(self.store, "wait") as wait:
            self.ok(self.a_p1, "read_inbox", wait_seconds=10_000)
        self.assertEqual(wait.call_args.args[1], 300)
        for bad in ("10", -1, True, None):
            with self.subTest(wait=bad):
                self.assertIn("wait_seconds must be", self.refused(self.a_p1, "read_inbox", wait_seconds=bad)["error"])

    def test_one_wait_per_attempt_and_eight_per_job(self):
        reader = threading.Thread(target=lambda: self.ok(self.a_p1, "read_inbox", wait_seconds=30))
        reader.start()
        self.wait_for(lambda: self.team.waits[("attempt", self.tokens[self.a_p1])] == 1)
        refused = self.refused(self.a_p1, "read_inbox", wait_seconds=30)
        self.assertIn("already have a read_inbox wait running", refused["error"])
        self.assertEqual(self.ok(self.a_p1, "read_inbox")["messages"], [])  # reading without a wait still works
        self.team.waits[("job", self.a)] = mcp.INBOX_WAITS_PER_JOB  # the job's other waits
        refused = self.refused(self.a_p2, "read_inbox", wait_seconds=30)
        self.assertIn("this job already has 8 read_inbox waits running", refused["error"])
        self.ok(self.b_p1, "read_inbox", wait_seconds=0.1)  # another job's places are its own
        self.team.waits[("job", self.a)] = 1
        self.assertLess(mcp.INBOX_WAITS, server.WORKER_CONNECTIONS)  # sends always find a connection
        self.team.waits[("all",)] = mcp.INBOX_WAITS  # every job's waits together
        refused = self.refused(self.b_p1, "read_inbox", wait_seconds=30)
        self.assertIn("Vapula already has 16 read_inbox waits running", refused["error"])
        self.team.waits[("all",)] = 1
        self.ok(self.a_lead, "send_to_agent", to="p1", text="done")
        reader.join(10)
        self.assertFalse(reader.is_alive())

    def test_mail_a_concurrent_read_took_is_not_a_timeout(self):
        self.ok(self.a_lead, "send_to_agent", to="p1", text="here")
        with patch.object(self.store, "mark_agent_delivered", return_value=[]):  # the other read marked it
            inbox = self.ok(self.a_p1, "read_inbox", wait_seconds=5)
        self.assertEqual((inbox["messages"], inbox["timed_out"]), ([], False))

    def test_a_worker_that_hung_up_leaves_its_messages_unread(self):
        self.ok(self.a_lead, "send_to_agent", to="p1", text="keep me")
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "read_inbox", "arguments": {}}}
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.a_p1}"}
        _, _, payload = self.team.route("POST", mcp.TEAM_PATH, headers, json.dumps(message).encode(), lambda: False)
        result = json.loads(payload)["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["unread"], 1)
        self.assertEqual([m["delivered_attempt"] for m in self.store.agent_messages(self.a)], [None])
        self.assertEqual([m["text"] for m in self.ok(self.a_p1, "read_inbox")["messages"]], ["keep me"])

    def test_a_job_stopped_during_a_wait_ends_it(self):
        results = []
        reader = threading.Thread(target=lambda: results.append(
            self.tool(self.a_p1, "read_inbox", wait_seconds=30)))
        reader.start()
        self.wait_for(lambda: self.team.waits[("attempt", self.tokens[self.a_p1])] == 1)
        self.store.set_state(self.a, "stopping")
        reader.join(10)
        self.assertTrue(results[0]["isError"])
        self.assertEqual(results[0]["structuredContent"]["error"], "your run has finished")

    # -- list_team and isolation
    def test_list_team_shows_only_this_job(self):
        team = self.ok(self.a_p1, "list_team")
        self.assertEqual(team["you"], "p1")
        self.assertEqual(team["lead"], {"address": "lead", "agent": "frontier", "state": "running"})
        self.assertEqual([(p["id"], p["title"], p["repo"], p["builder"], p["live"], p["addressable"])
                          for p in team["pieces"]],
                         [("p1", "Job A p1", "yalt/lab", "local", True, True),
                          ("p2", "Job A p2", "yalt/lab", "local", True, True)])
        self.assertEqual(team["piece_reviewer"], {"address": "reviewer:<piece>", "agent": "local", "live": ["p1"]})
        self.assertEqual(team["final_reviewer"], {"address": "final-reviewer", "agent": "frontier", "live": False})
        self.assertNotIn("Job B", json.dumps(team))
        self.assertEqual(self.ok(self.a_review, "list_team")["you"], "reviewer:p1")
        self.assertEqual(len(self.ok(self.b_lead, "list_team")["pieces"]), 4)

    def test_job_a_cannot_see_or_reach_job_b(self):
        self.ok(self.b_lead, "send_to_agent", to="p1", text="for B's p1 only")
        self.ok(self.b_lead, "send_to_agent", to="p3", text="for B's p3")
        self.assertEqual(self.ok(self.a_p1, "list_team")["unread"], 0)
        self.assertEqual(self.ok(self.a_p1, "read_inbox")["messages"], [])
        self.assertEqual(self.refused(self.a_lead, "send_to_agent", to="p3", text="x")["error"], "no such address")
        self.ok(self.a_lead, "send_to_agent", to="p1", text="for A's p1")
        self.assertEqual([m["text"] for m in self.ok(self.b_p1, "read_inbox")["messages"]], ["for B's p1 only"])
        self.assertEqual([m["text"] for m in self.ok(self.a_p1, "read_inbox")["messages"]], ["for A's p1"])
        self.assertEqual([m["text"] for m in self.store.agent_messages(self.b)], ["for B's p1 only", "for B's p3"])


class TeamMcpListenerTests(unittest.TestCase):
    """/team-mcp on the worker listener, over a socket: a long poll outlasts the socket timeout."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.team = team = mcp.TeamServer(self.store, Config((), (), "x:y", 1,
                                                             team_limits=(("message_interval_seconds", 0),)))
        self.tid = self.store.create_team("yalt/lab", "Job", TEAM, ["yalt/lab"])
        self.store.add_pieces(self.tid, [dict(PIECE, id="p1", title="t")])
        self.lead = self.store.new_attempt(self.tid, "b", "/w", "local", role="lead")
        self.p1 = self.store.new_attempt(self.tid, "b", "/w", "local", piece_id="p1", role="builder")
        self.store.set_team_token(self.p1, store_module.hash_team_token("p1-token"))
        with patch.object(server, "WORKER_TIMEOUT", 0.3):  # read when the listener is made
            httpd = server.worker_server("127.0.0.1", 0, {mcp.TEAM_PATH: team.route})
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(self, path, message, token="p1-token"):
        request = urllib.request.Request(self.base + path, data=json.dumps(message).encode(), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Accept": "application/json, text/event-stream",
                                                  "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())

    def read_inbox(self, wait):
        return self.post(mcp.TEAM_PATH, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "read_inbox", "arguments": {"wait_seconds": wait}}})[1]["result"]["structuredContent"]

    def test_a_long_poll_outlasts_the_socket_timeout_and_is_woken_by_a_send(self):
        def send():
            time.sleep(1)
            self.store.add_agent_message(self.tid, self.lead, "builder", "p1", "answer")
        threading.Thread(target=send, daemon=True).start()
        started = time.monotonic()
        inbox = self.read_inbox(5)
        self.assertGreater(time.monotonic() - started, 0.9)  # three socket timeouts passed meanwhile
        self.assertEqual(([m["text"] for m in inbox["messages"]], inbox["timed_out"]), (["answer"], False))

    def test_a_long_poll_that_times_out_still_answers(self):
        started = time.monotonic()
        inbox = self.read_inbox(1)
        self.assertGreaterEqual(time.monotonic() - started, 1)
        self.assertEqual((inbox["messages"], inbox["timed_out"], inbox["unread"]), ([], True, 0))

    def hang_up_during_a_wait(self):
        """Start a read_inbox wait over a raw socket, then close the socket once it is waiting."""
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "read_inbox", "arguments": {"wait_seconds": 30}}}).encode()
        conn = socket.create_connection(urlsplit(self.base).netloc.split(":"), timeout=5)
        conn.sendall(b"POST /team-mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                     b"Authorization: Bearer p1-token\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        deadline = time.monotonic() + 5
        while not self.team.waits:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        conn.close()

    def wait_until_released(self):
        deadline = time.monotonic() + 5
        while self.team.waits:
            self.assertLess(time.monotonic(), deadline, "the wait kept its place")
            time.sleep(0.01)

    def test_a_hang_up_ends_the_wait_and_frees_its_place(self):
        with patch.object(mcp, "INBOX_POLL_SECONDS", 0.1):
            self.hang_up_during_a_wait()
            self.wait_until_released()  # no message came: the poll noticed the hang-up
        self.store.add_agent_message(self.tid, self.lead, "builder", "p1", "later")
        self.assertEqual([m["delivered_attempt"] for m in self.store.agent_messages(self.tid)], [None])

    def test_mail_that_arrives_after_a_hang_up_stays_unread(self):
        with patch.object(mcp, "INBOX_POLL_SECONDS", 60):  # only the send wakes the wait
            self.hang_up_during_a_wait()
            time.sleep(0.2)  # the close reaches the server
            self.store.add_agent_message(self.tid, self.lead, "builder", "p1", "keep me")
            self.wait_until_released()
        self.assertEqual([m["delivered_attempt"] for m in self.store.agent_messages(self.tid)], [None])
        self.assertEqual([m["text"] for m in self.read_inbox(0)["messages"]], ["keep me"])

    def test_the_listener_serves_nothing_but_team_mcp(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(mcp.TEAM_PATH, ping), (200, {"jsonrpc": "2.0", "id": 1, "result": {}}))
        for path in ("/mcp", "/api/v1/jobs", "/api/threads", "/", "/team-mcp/", "/team-mcpx"):
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as caught:
                self.post(path, ping)
            self.assertEqual(caught.exception.code, 404)
            caught.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post(mcp.TEAM_PATH, ping, token=TOKEN)  # a job-API token
        self.assertEqual(caught.exception.code, 401)
        caught.exception.close()


if __name__ == "__main__":
    unittest.main()
