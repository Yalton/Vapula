"""The compute router (vap-oq6f.7): /api/v1/compute, host choice, the queue, tickets, lost runners.

Time is a Clock the tests move; the router's pause is replaced, so nothing here sleeps to let
time pass. Tickets are checked with the runner's own code, loaded from runner/."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import http.client
import io
import json
import logging
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runner"))

from fleet import broker_client  # noqa: E402
from vapula import compute, config, mcp, run_ticket, server  # noqa: E402
from vapula.config import ComputeConfig, ComputeRunner, Config, Contact  # noqa: E402
from vapula.http_errors import BadInput  # noqa: E402
from vapula.store import Store  # noqa: E402
from vapula_runner import server as runner_server  # noqa: E402
from vapula_runner import ticket as runner_ticket  # noqa: E402
from vapula_runner import warm as runner_warm  # noqa: E402
from test_vapula_jobapi import OTHER_TOKEN, TOKEN, client, sha  # noqa: E402
from test_vapula_run import git  # noqa: E402

PLAIN_TOKEN = "vap_test-token-three"
MLBOX_TOKEN, MEDIABOX_TOKEN = "vaprun_test-mlbox", "vaprun_test-mediahost"
MLBOX_SECRET, MEDIABOX_SECRET = "5" * 64, "6" * 64
IMAGE = "gitea.example/fleet/run-python:latest"
BASE = "/api/v1/compute"
CLIENT_ROUTES = (("POST", "/runs"), ("POST", "/runs/by-reference"), ("GET", "/runs"),
                 ("GET", "/runs/r-1"), ("POST", "/runs/r-1/stop"),
                 ("POST", "/runs/r-1/ticket"), ("GET", "/pool"))
RUNNER_ROUTES = (("POST", "/hosts/register"), ("POST", "/hosts/heartbeat"), ("POST", "/runs/r-1/result"))


class Clock:
    def __init__(self, at=1_000_000.0):
        self.at = at

    def __call__(self):
        return self.at


class RouterCase(unittest.TestCase):
    enabled = True

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.clock = Clock()
        self.cfg = self.make_config()
        self.store = Store(Path(self.dir.name) / "m.db", compute=self.enabled)
        self.app = self.make_app()
        self.router = self.app.compute_router
        self.pauses = []
        self.router.pause = self.pause

    def make_config(self, **scope):
        scope = {"max_compute_runs": 4, "max_compute_cores": 8, "max_compute_runs_per_hour": 50, **scope}
        return Config((Contact("local", "Local", "local", None, ("tickets", "direct")),), (),
                      config.hash_password("pw"),
                      api_clients=(self.api_client("ancilla", TOKEN, **scope),
                                   self.api_client("other", OTHER_TOKEN, **scope),
                                   client("plain", PLAIN_TOKEN)),
                      public_url="http://devhost:8800",
                      compute=ComputeConfig(self.enabled,
                                            (ComputeRunner("mlbox", sha(MLBOX_TOKEN), MLBOX_SECRET),
                                             ComputeRunner("mediahost", sha(MEDIABOX_TOKEN), MEDIABOX_SECRET)),
                                            (IMAGE,)))

    @staticmethod
    def api_client(name, token, **caps):
        return dataclasses.replace(client(name, token, may_run_compute=True), **caps)

    def make_app(self):
        engine = MagicMock()
        engine.running_count.return_value = 0
        app = server.App(self.cfg, self.store, engine, wake=threading.Event(), ui_dir=None,
                         gitea_url="https://repo.example/")
        app.compute_router.clock = self.clock
        app.compute_router.started = self.clock()
        return app

    def pause(self, seconds):
        """The router's sleep: time passes at once, and a test may act while the request waits."""
        self.pauses.append(seconds)
        self.clock.at += seconds
        self.while_queued()

    def while_queued(self):
        pass

    def call(self, method, path, body=None, token=TOKEN, connected=None, raw=False):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if not path.startswith("/"):
            path = "/" + path
        full = path if path.startswith("/api/") or path == "/mcp" else BASE + path
        status, out, payload = self.app.handle(method, full, headers,
                                               json.dumps(body).encode() if body is not None else b"",
                                               connected=connected)
        if raw:
            return status, out, payload
        return status, json.loads(payload or b"null")

    # -- the runner's side
    def register(self, token=MLBOX_TOKEN, **facts):
        name = {MLBOX_TOKEN: "mlbox", MEDIABOX_TOKEN: "mediahost"}[token]
        body = {"labels": ["python"], "cores": 16, "memory_mb": 64000, "version": "0.1",
                "data_url": f"http://{name}.lan:8787", **facts}
        status, answer = self.call("POST", "/hosts/register", body, token=token)
        self.assertEqual(status, 200, answer)
        return answer

    def beat(self, token=MLBOX_TOKEN, pressure=0.0, running=(), **more):
        status, answer = self.call("POST", "/hosts/heartbeat",
                                   {"pressure": pressure, "running_runs": list(running), **more}, token=token)
        self.assertEqual(status, 200, answer)
        return answer

    def report(self, run_id, token=MLBOX_TOKEN, state="finished", exit_status=0, **more):
        body = {"state": state, **more}
        if state == "finished":
            body["exit_status"] = exit_status
        return self.call("POST", f"/runs/{run_id}/result", body, token=token)

    # -- the client's side
    def request(self, **changes):
        return {"command": ["pytest", "-q"], "cpus": 4, **changes}

    def submit(self, token=TOKEN, request=None, **body):
        return self.call("POST", "/runs", {"request": request or self.request(), **body}, token=token)

    def start(self, token=TOKEN, **body):
        status, answer = self.submit(token, **body)
        self.assertEqual(status, 201, answer)
        return answer

    def run_row(self, run_id):
        return self.store.compute_run(run_id)


class DisabledTests(RouterCase):
    """compute.enabled false: nothing about the feature can be observed."""
    enabled = False

    def test_every_compute_route_answers_exactly_as_an_unknown_route(self):
        for token in (TOKEN, PLAIN_TOKEN, MLBOX_TOKEN, "vap_wrong", None):
            for method, path in CLIENT_ROUTES + RUNNER_ROUTES + (("GET", "/"), ("GET", "/nothing")):
                with self.subTest(token=token, method=method, path=path):
                    body = {} if method == "POST" else None
                    unknown = self.call(method, "/api/v1/no-such-route" + path, body, token=token, raw=True)
                    self.assertEqual(self.call(method, path, body, token=token, raw=True), unknown)
                    self.assertEqual(unknown[0], 404 if token in (TOKEN, PLAIN_TOKEN) else 401)
        status, _, payload = self.call("POST", "/runs", {}, raw=True)
        self.assertEqual((status, json.loads(payload)), (404, {"error": "not found"}))

    def test_a_post_without_json_is_refused_as_on_an_unknown_route(self):
        headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "text/plain"}
        self.assertEqual(self.app.handle("POST", BASE + "/runs", headers, b"x"),
                         self.app.handle("POST", "/api/v1/no-such-route", headers, b"x"))

    def test_the_route_table_has_no_compute_row_and_no_table_or_tool_exists(self):
        self.assertEqual(self.app.compute_routes(), [])
        self.assertIsNone(self.app.compute_runner({"authorization": f"Bearer {MLBOX_TOKEN}"}, "POST",
                                                  BASE + "/hosts/register"))
        self.assertFalse(self.store.compute)
        status, body = self.call("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200)
        self.assertFalse({tool["name"] for tool in body["result"]["tools"]} & mcp._COMPUTE_TOOL_NAMES)
        self.assertEqual(self.call("GET", "/api/v1/jobs"), (200, {"jobs": []}))


class ReferenceDispatchTests(RouterCase):
    def reference_archive(self, contents=b"yes"):
        repo = Path(self.dir.name) / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        source = repo / "committed.txt"
        source.write_bytes(contents)
        git(repo, "add", source.name)
        git(repo, "commit", "-qm", "fixture")
        commit = git(repo, "rev-parse", "HEAD").decode().strip()
        archive = git(repo, "archive", "--format=tar.gz", "--prefix=lab/", commit)
        source.write_bytes(b"uncommitted change")
        self.app.engine.git.open_commit_archive.return_value = io.BytesIO(archive)
        return commit, archive

    def submit_reference(self, commit):
        settled = threading.Event()
        dispatch = self.router._dispatch_reference

        def notify(*args):
            try:
                dispatch(*args)
            finally:
                settled.set()

        with patch.object(self.router, "_dispatch_reference", side_effect=notify):
            status, answer = self.call("POST", "/runs/by-reference",
                                       {"repository": "yalt/lab", "commit": commit, "command": ["false"]})
            self.assertEqual(status, 202, answer)
            self.assertTrue(settled.wait(5))
        return answer

    def test_reference_archive_ticket_runner_result_and_tail(self):
        self.register()
        commit, archive = self.reference_archive()
        with self.assertRaisesRegex(compute.Refused, "does not match the requested commit"):
            self.router._prepare_archive(io.BytesIO(archive), io.BytesIO(), repo_name="lab",
                                         commit="0" * 40, expires=self.clock() + 10)

        connection = MagicMock()
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 202
        with patch.object(self.router, "_runner_connection", return_value=connection):
            submit = self.submit_reference(commit)
        run_id = submit["run_id"]
        self.assertEqual(submit, {"run_id": run_id})
        self.app.engine.git.open_commit_archive.assert_called_once_with("yalt/lab", commit)
        connection.request.assert_called_once()
        method, path = connection.request.call_args.args
        headers = connection.request.call_args.kwargs["headers"]
        body = b"".join(call.args[0] for call in connection.send.call_args_list)
        self.assertEqual((method, path), ("POST", f"/v1/runs/{run_id}"))
        self.assertEqual(headers["Content-Length"], str(len(body)))
        request = base64.urlsafe_b64decode(headers["Vapula-Run"] + "===")
        found = runner_ticket.verify(MLBOX_SECRET, headers["Authorization"].split()[1], run_id, now=self.clock())
        runner_ticket.check_request(found, request)
        self.assertEqual((found.run_id, found.client, found.repo), (run_id, "ancilla", "yalt/lab"))
        self.assertEqual(json.loads(request), {"command": ["false"], "cpus": 1, "detach": True, "workdir": "lab"})
        workspace = Path(self.dir.name) / "unpacked"
        workspace.mkdir()
        runner_server.unpack_snapshot(io.BytesIO(body), workspace, max_unpacked_bytes=1024, max_members=10)
        self.assertEqual((workspace / "lab" / "committed.txt").read_bytes(), b"yes")
        self.assertEqual(self.report(run_id, exit_status=1)[0], 200)

        response.status = 200
        response.read.return_value = b'{"output_tail": "last line"}'
        with patch.object(self.router, "_runner_connection", return_value=connection) as dial:
            self.assertEqual(self.call("GET", f"/runs/{run_id}?output=tail", token=OTHER_TOKEN)[0], 404)
            dial.assert_not_called()
            status, run = self.call("GET", f"/runs/{run_id}?output=tail")
        self.assertEqual((status, run["state"], run["exit_status"], run["output_tail"]),
                         (200, "finished", 1, "last line"))
        method, path = connection.request.call_args.args
        self.assertEqual((method, path), ("GET", f"/v1/runs/{run_id}"))
        signed = connection.request.call_args.kwargs["headers"]["Authorization"].split()[1]
        found = runner_ticket.verify(MLBOX_SECRET, signed, run_id, now=self.clock())
        self.assertEqual((found.run_id, found.client, found.request), (run_id, "ancilla", ""))

    def test_reference_upload_stops_at_the_ticket_deadline(self):
        self.register()
        commit, archive = self.reference_archive(hashlib.shake_256(b"snapshot").digest(4 << 16))

        def download(*args):
            self.clock.at += 280
            return io.BytesIO(archive)

        self.app.engine.git.open_commit_archive.side_effect = download
        connection = http.client.HTTPConnection("mlbox.lan", timeout=compute.RUNNER_IO_TIMEOUT)
        wire = MagicMock()
        wire.makefile.return_value = io.BytesIO(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")
        sent_timeouts = []

        def send(data):
            if data.startswith(b"POST "):
                return
            timeout = wire.settimeout.call_args.args[0] if wire.settimeout.called else connection.timeout
            sent_timeouts.append(timeout)
            self.clock.at += min(8, timeout)
            if timeout < 8:
                raise TimeoutError("send timed out")

        wire.sendall.side_effect = send

        def connect():
            connection.sock = wire

        with patch.object(connection, "connect", side_effect=connect), \
                patch.object(self.router, "_runner_connection", return_value=connection):
            run_id = self.submit_reference(commit)["run_id"]
        run = self.run_row(run_id)
        self.assertEqual((run["state"], run["failure_reason"]),
                         ("failed", "commit archive upload exceeded the start ticket deadline"))
        self.assertEqual(len(sent_timeouts), 3)
        self.assertAlmostEqual(sent_timeouts[-1], 4, delta=0.1)
        wire.close.assert_called()

    def test_reference_upload_reads_a_runner_rejection_after_a_broken_pipe(self):
        self.register()
        commit, _ = self.reference_archive()
        connection = http.client.HTTPConnection("mlbox.lan", timeout=compute.RUNNER_IO_TIMEOUT)
        wire = MagicMock()
        wire.sendall.side_effect = [None, BrokenPipeError("runner closed the upload")]
        body = b'{"error": "the compressed snapshot is too large"}'
        wire.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 413 Payload Too Large\r\nConnection: close\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)

        def connect():
            connection.sock = wire

        with patch.object(connection, "connect", side_effect=connect), \
                patch.object(self.router, "_runner_connection", return_value=connection):
            run_id = self.submit_reference(commit)["run_id"]
        run = self.run_row(run_id)
        self.assertEqual((run["state"], run["failure_reason"]),
                         ("failed", "runner refused the commit archive (HTTP 413): the compressed snapshot is too large"))


class AuthTests(RouterCase):
    def test_a_runner_token_is_a_token_only_on_the_three_runner_routes(self):
        self.register()
        self.assertEqual(self.beat(), {"stop": []})
        self.assertEqual(self.report("r-1")[0], 404)  # authenticated; the run does not exist
        for method, path in CLIENT_ROUTES + (("GET", "/hosts/register"), ("GET", "/runs/r-1/result"),
                                             ("POST", "/api/v1/jobs"), ("GET", "/api/v1/jobs"),
                                             ("GET", "/api/v1/agents"), ("POST", "/mcp")):
            with self.subTest(method=method, path=path):
                status, body = self.call(method, path, {} if method == "POST" else None, token=MLBOX_TOKEN)
                self.assertEqual(status, 401, body)
        self.assertEqual(self.store.compute_runs(), [])

    def test_a_client_token_opens_no_runner_route(self):
        self.register()
        before = self.store.compute_host("mlbox")
        for token in (TOKEN, PLAIN_TOKEN):
            for method, path in RUNNER_ROUTES:
                with self.subTest(token=token, path=path):
                    body = {"labels": [], "cores": 99, "memory_mb": 1, "version": "x",
                            "data_url": "http://evil.lan:1", "pressure": 0, "running_runs": [],
                            "state": "cancelled"}
                    status, answer = self.call(method, path, body, token=token)
                    self.assertEqual((status, answer), (403, {"error": "this route takes a pool host's "
                                                                       "runner token"}))
        self.assertEqual(self.store.compute_host("mlbox"), before)

    def test_client_routes_need_may_run_compute(self):
        self.register()
        for method, path in CLIENT_ROUTES:
            with self.subTest(path=path):
                body = {"request": self.request()} if method == "POST" else None
                self.assertEqual(self.call(method, path, body, token=PLAIN_TOKEN),
                                 (403, {"error": "compute runs need may_run_compute"}))
        self.assertEqual(self.store.compute_runs(), [])
        self.assertEqual(self.call("GET", "/pool")[0], 200)
        self.assertEqual(self.call("GET", "/api/v1/jobs", token=PLAIN_TOKEN)[0], 200)  # its job routes still work

    def test_unknown_tokens_and_unknown_compute_paths(self):
        for token in ("vap_wrong", "vaprun_wrong", "", None):
            for method, path in CLIENT_ROUTES + RUNNER_ROUTES:
                with self.subTest(token=token, path=path):
                    self.assertEqual(self.call(method, path, {} if method == "POST" else None, token=token)[0],
                                     401)
        for method, path in (("GET", "/nothing"), ("POST", "/hosts"), ("DELETE", "/runs/r-1"),
                             ("GET", "/runs/NOT_AN_ID"), ("PUT", "/pool")):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, {} if method == "POST" else None),
                                 (404, {"error": "not found"}))

    def test_a_runner_acts_only_for_its_own_host_and_its_own_runs(self):
        self.register()
        self.register(MEDIABOX_TOKEN, cores=2)
        run_id = self.start(host="mlbox")["run"]["id"]
        # mediahost cannot register as mlbox, and its heartbeat changes only its own row.
        status, body = self.call("POST", "/hosts/register",
                                 {"name": "mlbox", "labels": [], "cores": 1, "memory_mb": 1, "version": "x",
                                  "data_url": "http://mediahost.lan:1"}, token=MEDIABOX_TOKEN)
        self.assertEqual(status, 403, body)
        self.assertEqual(self.store.compute_host("mlbox")["data_url"], "http://mlbox.lan:8787")
        self.clock.at += 5
        self.assertEqual(self.beat(MEDIABOX_TOKEN, pressure=50, running=[run_id]), {"stop": []})
        self.assertEqual(self.store.compute_host("mlbox")["last_heartbeat_at"], self.clock.at - 5)
        self.assertEqual(self.store.compute_host("mediahost")["running_runs"], [run_id])
        # It cannot finish, fail or cancel mlbox's run; the id reads as unknown.
        for state in ("finished", "failed", "cancelled"):
            with self.subTest(state=state):
                self.assertEqual(self.report(run_id, MEDIABOX_TOKEN, state=state, reason="x"),
                                 (404, {"error": "no such run"}))
        self.assertEqual(self.report("r-unknown", MEDIABOX_TOKEN), (404, {"error": "no such run"}))
        self.assertEqual(self.run_row(run_id)["state"], "running")
        self.assertEqual(self.report(run_id, exit_status=3), (200, {"recorded": True, "state": "finished"}))
        self.assertEqual(self.run_row(run_id)["exit_status"], 3)

    def test_a_run_still_queued_cannot_be_reported_by_any_runner(self):
        self.register()
        run_id = self.store.compute_create_run("ancilla", ["true"], cores=1, queue_until=self.clock() + 60,
                                               clock=self.clock)
        self.assertEqual(self.report(run_id)[0], 404)
        self.assertEqual(self.run_row(run_id)["state"], "queued")


class RegistrationTests(RouterCase):
    def test_a_host_registers_and_heartbeats(self):
        self.assertEqual(self.call("POST", "/hosts/heartbeat", {"pressure": 0, "running_runs": []},
                                   token=MLBOX_TOKEN),
                         (409, {"error": "this host is not registered; register first"}))
        answer = self.register(labels=["python", "dotnet8", "python"], name="mlbox")
        self.assertEqual(answer, {"name": "mlbox", "enabled": True, "data_url": "http://mlbox.lan:8787",
                                  "heartbeat_seconds": 5})
        self.clock.at += 4
        self.assertEqual(self.beat(pressure=12.5, disk={"warm_bytes": 10, "cache_bytes": 20}), {"stop": []})
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["labels"], host["cores"], host["memory_mb"], host["runner_version"],
                          host["pressure"], host["disk"], host["last_heartbeat_at"]),
                         (["dotnet8", "python"], 16, 64000, "0.1", 12.5, {"warm_bytes": 10, "cache_bytes": 20},
                          self.clock.at))
        self.assertEqual(self.beat(pressure=None), {"stop": []})  # no pressure reading is allowed

    def test_the_data_url_is_one_http_host_and_port_and_nothing_else(self):
        for good, kept in (("http://192.168.1.20:8787", "http://192.168.1.20:8787"),
                           ("http://MLBOX.lan:8787/", "http://mlbox.lan:8787"),
                           ("http://[fd00::20]:8787", "http://[fd00::20]:8787")):
            with self.subTest(good=good):
                self.assertEqual(compute.data_url(good), kept)
        for bad in ("https://mlbox.lan:8787", "ftp://mlbox.lan:21", "mlbox.lan:8787", "http://mlbox.lan",
                    "http://:8787", "http://user:pw@mlbox.lan:8787", "http://user@mlbox.lan:8787",
                    "http://@mlbox.lan:8787", "http://mlbox.lan:8787/v1", "http://mlbox.lan:8787?x=1",
                    "http://mlbox.lan:8787#x", "http://mlbox.lan:8787?", "http://mlbox.lan:0",
                    "http://mlbox.lan:99999", "http://mlbox.lan:port", "http://0.0.0.0:8787", "http://[::]:8787",
                    "http://224.0.0.1:8787", "http://ml box.lan:8787", "http://mlbox.lan:8787\n",
                    "http://ml\\box:8787", "http://mlbox_lan!:8787", "http://" + "a" * 300 + ":1", "", None, 7,
                    ["http://mlbox.lan:8787"]):
            with self.subTest(bad=bad):
                with self.assertRaises(BadInput):
                    compute.data_url(bad)
                status, body = self.call("POST", "/hosts/register",
                                         {"labels": [], "cores": 1, "memory_mb": 1, "version": "x",
                                          "data_url": bad}, token=MLBOX_TOKEN)
                self.assertEqual((status, body.get("field")), (400, "data_url"))
        self.assertEqual(self.store.compute_hosts(), [])

    def test_malformed_runner_bodies_are_refused(self):
        good = {"labels": ["python"], "cores": 4, "memory_mb": 1, "version": "0.1", "data_url": "http://m:1"}
        for bad in ([], None, {**good, "extra": 1}, {**good, "labels": "python"}, {**good, "labels": ["Py"]},
                    {**good, "cores": 0}, {**good, "cores": True}, {**good, "cores": 1.5},
                    {**good, "memory_mb": -1}, {**good, "version": "x" * 65}, {**good, "version": "a\nb"},
                    {**good, "max_runs": 0}, {**good, "max_runs": 1.5}, {**good, "max_runs": True},
                    {**good, "max_run_cpus": 0}, {**good, "max_run_cpus": "4"}, {**good, "max_run_cpus": float("inf")},
                    {**good, "max_run_memory_bytes": 0}, {**good, "max_run_memory_bytes": "8g"},
                    {**good, "warm_slots": 1}, {**good, "warm_slots": "yes"},
                    {**good, "busy": 1}, {**good, "busy": "yes"}, {**good, "busy": True, "busy_reason": 7},
                    {**good, "busy": True, "busy_reason": "x" * 201}, {**good, "busy": True, "busy_reason": "a\nb"},
                    {key: value for key, value in good.items() if key != "cores"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("POST", "/hosts/register", bad, token=MLBOX_TOKEN)[0], 400)
        self.register()
        for bad in ({}, {"pressure": 0}, {"pressure": "high", "running_runs": []},
                    {"pressure": -1, "running_runs": []}, {"pressure": float("inf"), "running_runs": []},
                    {"pressure": 0, "running_runs": "r-1"}, {"pressure": 0, "running_runs": ["R_1"]},
                    {"pressure": 0, "running_runs": [], "disk": {"other": 1}},
                    {"pressure": 0, "running_runs": [], "disk": {"warm_bytes": -1}},
                    {"pressure": 0, "running_runs": [], "slots": {}},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 32, "free": True}] * 2},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "%032x" % n, "free": True}
                                                                  for n in range(65)]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 31, "free": True}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 16, "free": True}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 33, "free": True}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "A" * 32, "free": True}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 32 + "\n", "free": True}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": 16, "free": True}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 32, "free": 1}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 32}]},
                    {"pressure": 0, "running_runs": [], "slots": [{"key": "0" * 32, "free": True, "host": "mediahost"}]},
                    {"pressure": 0, "running_runs": [], "slots": ["0" * 32]},
                    {"pressure": 0, "running_runs": [], "busy": 1},
                    {"pressure": 0, "running_runs": [], "busy": "no"},
                    {"pressure": 0, "running_runs": [], "busy": True, "busy_reason": ["lock"]},
                    {"pressure": 0, "running_runs": [], "busy": True, "busy_reason": "x" * 201},
                    {"pressure": 0, "running_runs": [], "busy": True, "busy_reason": "a\tb"},
                    {"pressure": 0, "running_runs": [], "extra": 1}):
            with self.subTest(bad=bad):
                raw = json.dumps(bad).encode()
                status, _, _ = self.app.handle("POST", BASE + "/hosts/heartbeat",
                                               {"Content-Type": "application/json",
                                                "Authorization": f"Bearer {MLBOX_TOKEN}"}, raw)
                self.assertEqual(status, 400)
        run_id = self.start()["run"]["id"]
        for bad in ({}, {"state": "running"}, {"state": "finished"}, {"state": "finished", "exit_status": "0"},
                    {"state": "finished", "exit_status": 256}, {"state": "failed"},
                    {"state": "failed", "reason": "x" * 501}, {"state": "cancelled", "exit_status": 1},
                    {"state": "finished", "exit_status": 0, "timings": {"run": "long"}},
                    {"state": "finished", "exit_status": 0, "timings": []},
                    {"state": "finished", "exit_status": 0, "ticket": "x"}):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("POST", f"/runs/{run_id}/result", bad, token=MLBOX_TOKEN)[0], 400)
        self.assertEqual(self.run_row(run_id)["state"], "running")


class HostChoiceTests(RouterCase):
    """Each rule of "Choosing a host", on the pure function and through POST /runs."""

    def host(self, name, **facts):
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python"],
                "cores": 16, "pressure": 1.0, **facts}

    def choose(self, hosts, cores=4, free=None, **more):
        free = free or {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, cores=cores, now=self.clock(), **more)
        return chosen and chosen["name"]

    def test_only_enabled_hosts(self):
        self.assertEqual(self.choose([self.host("a", enabled=False, pressure=0.0), self.host("b")]), "b")
        self.assertIsNone(self.choose([self.host("a", enabled=False)]))

    def test_only_hosts_that_heartbeated_within_15_seconds(self):
        fresh, stale = self.host("a", last_heartbeat_at=self.clock() - 15), self.host("b", pressure=0.0)
        stale["last_heartbeat_at"] = self.clock() - 15.5
        self.assertEqual(self.choose([fresh, stale]), "a")
        self.assertIsNone(self.choose([stale]))

    def test_only_hosts_with_every_required_label(self):
        hosts = [self.host("a", pressure=0.0), self.host("b", labels=["python", "dotnet8", "gpu"])]
        self.assertEqual(self.choose(hosts, labels=["python", "dotnet8"]), "b")
        self.assertEqual(self.choose(hosts, labels=[]), "a")
        self.assertIsNone(self.choose(hosts, labels=["godot47"]))

    def test_only_hosts_with_enough_free_cores(self):
        hosts = [self.host("a", pressure=0.0), self.host("b")]
        self.assertEqual(self.choose(hosts, cores=4, free={"a": 3, "b": 4}), "b")
        self.assertIsNone(self.choose(hosts, cores=5, free={"a": 3, "b": 4}))

    def test_the_lowest_cpu_pressure_wins_and_an_unknown_pressure_ranks_last(self):
        hosts = [self.host("a", pressure=20.0), self.host("b", pressure=3.0), self.host("c", pressure=None)]
        self.assertEqual(self.choose(hosts, free={"a": 16, "b": 4, "c": 16}), "b")
        self.assertEqual(self.choose(hosts[::2]), "a")
        self.assertEqual(self.choose(hosts[2:]), "c")

    def test_ties_go_to_the_most_free_cores_then_the_name(self):
        hosts = [self.host("a"), self.host("b"), self.host("c")]
        self.assertEqual(self.choose(hosts, free={"a": 8, "b": 12, "c": 12}), "b")

    def test_a_pinned_host_is_the_only_candidate(self):
        hosts = [self.host("a", pressure=0.0), self.host("b", pressure=50.0)]
        self.assertEqual(self.choose(hosts, pinned="b"), "b")
        self.assertIsNone(self.choose(hosts, pinned="c"))

    def test_runs_land_by_the_rules_through_the_api(self):
        self.register(cores=8)
        self.register(MEDIABOX_TOKEN, cores=8, labels=["python", "dotnet8"])
        self.beat(pressure=5.0)
        self.beat(MEDIABOX_TOKEN, pressure=1.0)
        self.assertEqual(self.start()["host"], "mediahost")                      # lowest pressure
        self.assertEqual(self.start(request=self.request(cpus=6))["host"], "mlbox")  # mediahost has 4 free
        self.assertEqual(self.start()["host"], "mediahost")                      # mlbox has 2 free
        self.assertEqual(self.submit()[0], 503)                                 # nobody has 4 free
        self.assertEqual(self.start(TOKEN, request=self.request(cpus=2), requires=["python"])["host"], "mlbox")
        pool = self.call("GET", "/pool")[1]
        self.assertEqual({host["name"]: (host["free_cores"], host["running"]) for host in pool["hosts"]},
                         {"mediahost": (0, 2), "mlbox": (0, 2)})

    def test_labels_disabled_and_pinned_hosts_through_the_api(self):
        self.register(labels=["python"])
        self.register(MEDIABOX_TOKEN, labels=["python", "dotnet8"])
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=19.0)
        self.assertEqual(self.start(requires=["dotnet8"])["host"], "mediahost")
        self.assertEqual(self.start(host="mediahost")["host"], "mediahost")
        self.assertEqual(self.submit(requires=["gpu"])[0], 503)
        self.assertEqual(self.submit(TOKEN, host="nobody")[0], 503)
        self.store.compute_set_host_enabled("mlbox", False)
        self.assertEqual(self.start(OTHER_TOKEN)["host"], "mediahost")
        self.register()  # registering again does not turn a host the owner disabled back on
        self.assertEqual(self.start(OTHER_TOKEN)["host"], "mediahost")

    def test_a_stale_host_is_skipped_until_it_heartbeats_again(self):
        self.register()
        self.register(MEDIABOX_TOKEN)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        self.clock.at += 16
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        pool = {host["name"]: host["live"] for host in self.call("GET", "/pool")[1]["hosts"]}
        self.assertEqual(pool, {"mediahost": True, "mlbox": False})
        self.assertEqual(self.start()["host"], "mediahost")  # mlbox is idle but silent for 16 s
        self.beat(pressure=0.0)
        self.assertEqual(self.start()["host"], "mlbox")

    def test_a_host_whose_runner_left_the_configuration_is_not_chosen(self):
        self.register()
        self.register(MEDIABOX_TOKEN)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        self.app.cfg = dataclasses.replace(
            self.cfg, compute=ComputeConfig(True, self.cfg.compute.runners[1:], (IMAGE,)))
        self.assertEqual(self.start()["host"], "mediahost")
        pool = {host["name"]: host["enabled"] for host in self.call("GET", "/pool")[1]["hosts"]}
        self.assertEqual(pool, {"mediahost": True, "mlbox": False})


class RunnerLimitTests(RouterCase):
    """vap-oq6f.34: the runner says how many runs it holds and how large one may be, and a run is
    sent only where it will be taken."""

    LIMITS = {"max_runs": 1, "max_run_cpus": 4, "max_run_memory_bytes": 8 << 30}

    def host(self, name, **facts):
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python"],
                "cores": 16, "pressure": 1.0, **facts}

    def choose(self, hosts, cores=4, **more):
        free = more.pop("free", None) or {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, cores=cores, now=self.clock(), **more)
        return chosen and chosen["name"]

    def test_a_host_with_no_run_slot_left_is_not_chosen(self):
        hosts = [self.host("a", pressure=0.0), self.host("b")]
        self.assertEqual(self.choose(hosts, slots={"a": 0, "b": 1}), "b")
        self.assertEqual(self.choose(hosts, slots={"a": 0}), "b")             # b's runner said no limit
        self.assertEqual(self.choose(hosts, slots={"a": 1, "b": 0}), "a")
        self.assertIsNone(self.choose(hosts, slots={"a": 0, "b": -1}))
        self.assertEqual(self.choose(hosts), "a")

    def test_a_host_whose_limit_for_one_run_is_below_the_request_is_not_chosen(self):
        hosts = [self.host("a", pressure=0.0, max_run_cpus=2.5, max_run_memory_bytes=4 << 30),
                 self.host("b", max_run_cpus=8, max_run_memory_bytes=None)]
        self.assertEqual(self.choose(hosts, cores=3, cpus=2.5), "a")          # the cpus as asked, not rounded up
        self.assertEqual(self.choose(hosts, cores=3, cpus=2.6), "b")
        self.assertEqual(self.choose(hosts, cores=3), "b")                    # an old row: its cores stand in
        self.assertEqual(self.choose(hosts, cores=2, cpus=2, memory=4 << 30), "a")
        self.assertEqual(self.choose(hosts, cores=2, cpus=2, memory=(4 << 30) + 1), "b")
        self.assertIsNone(self.choose(hosts, cores=9, cpus=9))
        self.assertIsNone(self.choose(hosts[:1], cores=2, cpus=2, memory=5 << 30))
        # More cores than the host gives the pool can never be free there.
        self.assertFalse(compute.takes(self.host("c", cores=4), cores=5))
        self.assertTrue(compute.takes(self.host("c", cores=4), cores=4, cpus=3.5, memory=1 << 40))

    def test_a_runner_registers_what_it_takes_and_one_that_does_not_is_treated_as_before(self):
        self.register(**self.LIMITS)
        self.register(MEDIABOX_TOKEN)                                         # an older runner: cores only
        rows = {host["name"]: host for host in self.store.compute_hosts()}
        self.assertEqual([(rows[name]["cores"], rows[name]["max_runs"], rows[name]["max_run_cpus"],
                           rows[name]["max_run_memory_bytes"]) for name in ("mlbox", "mediahost")],
                         [(16, 1, 4.0, 8 << 30), (16, None, None, None)])
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        self.app.cfg = self.cfg = self.make_config(max_compute_runs=10)
        self.assertEqual(self.start()["host"], "mlbox")
        # The older runner is held to its cores alone: four runs of four cores, then none.
        self.assertEqual([self.start()["host"] for _ in range(4)], ["mediahost"] * 4)
        self.assertEqual(self.submit()[0], 503)
        pool = {host["name"]: host for host in self.call("GET", "/pool")[1]["hosts"]}
        self.assertEqual([(pool[name]["running"], pool[name]["max_runs"], pool[name]["free_cores"])
                          for name in ("mlbox", "mediahost")], [(1, 1, 12), (4, None, 0)])
        # Registering again without them forgets them, as every other fact is replaced.
        self.register()
        self.assertEqual(self.start()["host"], "mlbox")

    def test_a_host_at_its_run_limit_is_passed_over_for_one_that_is_free(self):
        self.register(**self.LIMITS)
        self.register(MEDIABOX_TOKEN, **self.LIMITS)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        request = self.request(cpus=1)
        first = self.start(request=request)
        self.assertEqual(first["host"], "mlbox")
        # mlbox has 15 cores free and the lower pressure, and one run is all its runner takes.
        second = self.start(request=request)
        self.assertEqual(second["host"], "mediahost")
        status, answer = self.submit(request=request, wait=3)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0] * 3))
        self.assertEqual(self.submit(request=request, host="mlbox")[1]["reason"], "no host free")
        pool = {host["name"]: (host["free_cores"], host["running"]) for host in self.call("GET", "/pool")[1]["hosts"]}
        self.assertEqual(pool, {"mlbox": (15, 1), "mediahost": (15, 1)})
        self.assertEqual(self.report(second["run"]["id"], MEDIABOX_TOKEN)[0], 200)
        self.assertEqual(self.start(request=request)["host"], "mediahost")

    def test_the_count_is_the_routers_own_not_the_heartbeats(self):
        self.register(**self.LIMITS)
        request = self.request(cpus=1)
        run_id = self.start(request=request)["run"]["id"]
        # The run is on its way: the runner's heartbeat does not list it yet, and it holds the slot.
        self.assertEqual(self.beat(running=[]), {"stop": []})
        self.assertEqual(self.store.compute_host("mlbox")["running_runs"], [])
        self.assertEqual(self.submit(request=request)[0], 503)
        # A heartbeat that still lists a run whose result has arrived does not hold the slot.
        self.beat(running=[run_id])
        self.assertEqual(self.report(run_id)[0], 200)
        self.beat(running=[run_id])
        self.assertEqual(self.start(request=request)["host"], "mlbox")

    def test_a_request_above_a_hosts_limit_for_one_run_goes_to_a_host_that_takes_it(self):
        self.register(max_runs=4, max_run_cpus=2, max_run_memory_bytes=4 << 30)
        self.register(MEDIABOX_TOKEN, max_runs=4, max_run_cpus=8, max_run_memory_bytes=16 << 30)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        self.app.cfg = self.cfg = self.make_config(max_compute_runs=10)
        for request, host in ((self.request(cpus=2), "mlbox"), (self.request(cpus=2.5), "mediahost"),
                              (self.request(cpus=1, memory="4g"), "mlbox"),
                              (self.request(cpus=1, memory="4097m"), "mediahost"),
                              (self.request(cpus=1, memory="lots"), "mlbox"),    # not a size: the runner's to refuse
                              (self.request(cpus=1, memory=4), "mlbox")):
            with self.subTest(request=request):
                made = self.start(request=request)
                self.assertEqual(made["host"], host)
                # The request is signed as it stands, whatever was read from it.
                runner_ticket.check_request(
                    runner_ticket.verify({"mlbox": MLBOX_SECRET, "mediahost": MEDIABOX_SECRET}[host], made["ticket"],
                                         made["run"]["id"], now=self.clock()),
                    runner_ticket.canonical_request(request))
        row = self.run_row(self.start(request=self.request(cpus=2.5, memory="2g"))["run"]["id"])
        self.assertEqual((row["cores"], row["cpus"], row["memory_bytes"]), (3, 2.5, 2 << 30))

    def test_a_run_no_host_could_ever_take_is_refused_at_once_whatever_the_wait(self):
        self.register(labels=["python"], max_runs=2, max_run_cpus=4, max_run_memory_bytes=8 << 30)
        self.register(MEDIABOX_TOKEN, cores=8, labels=["python", "dotnet8"], max_runs=2, max_run_cpus=6,
                      max_run_memory_bytes=4 << 30)
        began = self.clock()
        for body, why in (
                ({"request": self.request(cpus=7)}, "no enabled pool host with those labels takes a run of this size"),
                ({"request": self.request(cpus=5, memory="6g")}, "takes a run of this size"),
                ({"request": self.request(memory="9g")}, "takes a run of this size"),
                ({"request": self.request(cpus=5), "requires": ["python"], "host": "mlbox"},
                 "mlbox does not take a run of this size"),
                ({"request": self.request(), "requires": ["gpu", "python"]},
                 "no enabled pool host has the labels gpu, python"),
                ({"request": self.request(), "requires": ["dotnet8"], "host": "mlbox"},
                 "mlbox does not have the labels dotnet8"),
                ({"request": self.request(), "host": "nobody"}, "nobody is not an enabled pool host")):
            with self.subTest(body=body):
                status, headers, payload = self.call("POST", "/runs", {**body, "wait": 600}, raw=True)
                answer = json.loads(payload)
                self.assertEqual((status, answer["reason"]), (503, "no host can take the run"), answer)
                self.assertIn(why, answer["error"])
                self.assertNotIn("Retry-After", headers)
                self.assertNotIn("ticket", answer)
                run = self.run_row(answer["run"]["id"])
                self.assertEqual((run["state"], run["failure_reason"], run["host"]),
                                 ("failed", "no host can take the run", ""))
        self.assertEqual((self.pauses, self.clock()), ([], began))            # nobody waited
        # A host that is disabled, or whose runner left the configuration, is no host to wait for.
        self.store.compute_set_host_enabled("mediahost", False)
        status, answer = self.submit(request=self.request(cpus=5), wait=600)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host can take the run", []))
        self.app.cfg = dataclasses.replace(
            self.cfg, compute=ComputeConfig(True, self.cfg.compute.runners[1:], (IMAGE,)))
        status, answer = self.submit(wait=600)
        self.assertEqual((status, answer["error"], self.pauses), (503, "no pool host is registered and enabled", []))

    def test_a_run_a_host_could_take_later_still_waits(self):
        """Busy, full or silent now is not never: those are what the wait is for."""
        self.register(cores=4, **self.LIMITS)
        self.start(request=self.request(cpus=1))                               # the one slot is taken
        status, answer = self.submit(request=self.request(cpus=4), wait=2)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0, 1.0]))
        self.clock.at += 20                                                    # and now it is not heard from
        status, answer = self.submit(request=self.request(cpus=4), wait=1)
        self.assertEqual((status, answer["reason"]), (503, "no host free"))

    def test_queued_runs_are_placed_on_paper_with_the_run_slots_too(self):
        self.register(**self.LIMITS)
        holder = self.start(request=self.request(cpus=1))["run"]["id"]
        until = self.clock() + 100
        first = self.store.compute_create_run("other", ["a"], cores=1, cpus=1, queue_until=until, clock=self.clock)
        self.clock.at += 1
        big = self.store.compute_create_run("ancilla", ["c"], cores=5, cpus=5, queue_until=until, clock=self.clock)
        self.clock.at += 1
        second = self.store.compute_create_run("ancilla", ["b"], cores=1, cpus=1, queue_until=until,
                                               clock=self.clock)
        self.beat(running=[holder])
        self.assertEqual([self.router._place(self.run_row(run)) for run in (first, big, second)], [None] * 3)
        self.report(holder)
        # Fourteen cores are free and one slot: the first in line has it, the next does not.
        self.assertEqual(self.router._place(self.run_row(first))["name"], "mlbox")
        self.assertIsNone(self.router._place(self.run_row(second)))
        self.assertTrue(self.store.compute_start_run(first, "mlbox", clock=self.clock))
        self.report(first)
        # A queued run above the host's limit for one run holds no slot back from those behind it.
        self.assertIsNone(self.router._place(self.run_row(big)))
        self.assertEqual(self.router._place(self.run_row(second))["name"], "mlbox")


WARM = {"paths": ["obj"], "repo": "fleet/demo", "tree": "t1"}


def key_of(client="ancilla", repo="fleet/demo", tree="t1"):
    return run_ticket.slot_key(client, repo, tree)


class WarmChoiceTests(RouterCase):
    """Step 4 of "Choosing a host" (vap-oq6f.45): the host that holds the tree's warm slot free is
    preferred among the hosts that fit, and is nothing more than preferred."""
    KEY = "0123456789abcdef" * 2

    def host(self, name, held=None, **facts):
        """A host row; *held* is whether its slot KEY is free (None: it does not hold it)."""
        slots = [] if held is None else [{"key": self.KEY, "free": held}]
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python"],
                "cores": 16, "pressure": 1.0, "max_runs": None, "max_run_cpus": None,
                "max_run_memory_bytes": None, "warm_slots": True, "slots": slots, **facts}

    def choose(self, hosts, free=None, key=KEY, **more):
        free = free or {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, now=self.clock(), key=key, **{"cores": 4, **more})
        return chosen and chosen["name"]

    def test_the_key_is_one_function_shared_by_both_sides(self):
        """The slot's name on the runner and the router's key for it are one function, in the file
        the controller carries a byte-for-byte copy of (TicketTests checks the copy)."""
        self.assertIs(runner_warm.slot_key, runner_ticket.slot_key)
        self.assertNotIn("def slot_key", Path(runner_warm.__file__).read_text())
        self.assertNotIn("def slot_key", Path(compute.__file__).read_text().replace("def slot_key(client, warm)", ""))
        for client_name, repo, tree in (("ancilla", "fleet/demo", "t1"), ("é", "a b", "x" * 64), ("a", "b", "c")):
            self.assertEqual(run_ticket.slot_key(client_name, repo, tree),
                             runner_warm.slot_key(client_name, repo, tree))
        self.assertEqual(key_of(), "af2893df266cfc7752f16f7d4a29e1b7")     # fixed: a change here orphans every slot there is
        self.assertTrue(compute._SLOT_KEY.fullmatch(key_of()))
        self.assertEqual((compute.MAX_SLOTS, runner_warm.KEY_LENGTH), (runner_warm.MAX_REPORTED, 32))

    def test_the_router_computes_the_key_from_the_authenticated_client_and_the_request(self):
        ancilla = self.cfg.api_clients[0]
        self.assertEqual(self.router.slot_key(ancilla, WARM), key_of())
        for no_key in (None, [], "t1", {}, {"repo": "fleet/demo"}, {"repo": "fleet/demo", "tree": 1},
                       {"repo": "", "tree": "t1"}, {"repo": ["fleet/demo"], "tree": "t1"}):
            self.assertEqual(self.router.slot_key(ancilla, no_key), "", no_key)
        self.register()
        run_id = self.start(request=self.request(warm=WARM))["run"]["id"]
        other = self.start(OTHER_TOKEN, request=self.request(warm=WARM))["run"]["id"]
        plain = self.start()["run"]["id"]
        self.assertEqual([self.run_row(run)["warm_key"] for run in (run_id, other, plain)],
                         [key_of(), key_of("other"), ""])
        self.assertNotEqual(key_of(), key_of("other"))
        # The key is the router's own business: no answer to a client carries it.
        self.assertNotIn(key_of(), json.dumps([self.call("GET", f"/runs/{run_id}"), self.call("GET", "/runs")]))

    def test_the_host_that_holds_the_slot_free_is_preferred_to_one_with_less_pressure(self):
        hosts = [self.host("a", pressure=0.0), self.host("b", held=True, pressure=5.0)]
        self.assertEqual(self.choose(hosts), "b")
        self.assertEqual(self.choose(hosts, key=""), "a")                # a run without `warm`
        self.assertEqual(self.choose(hosts, key="f" * 32), "a")          # another tree
        both = [self.host("a", held=True, pressure=5.0), self.host("b", held=True, pressure=3.0)]
        self.assertEqual(self.choose(both), "b")                         # among holders, the usual order

    def test_not_when_its_cpu_pressure_is_high(self):
        limit = compute.HIGH_PRESSURE
        self.assertEqual(self.choose([self.host("a", pressure=limit - 1), self.host("b", held=True, pressure=limit)]),
                         "b")
        # Above the threshold the host is not chosen at all (vap-oq6f.32), slot or no slot.
        self.assertEqual(self.choose([self.host("a", pressure=limit - 1),
                                      self.host("b", held=True, pressure=limit + 0.5)]), "a")
        self.assertIsNone(self.choose([self.host("a", pressure=50.0), self.host("b", held=True, pressure=limit + 1)]))
        # A host whose kernel reports no pressure is not known to be busy: its slot still counts.
        self.assertEqual(self.choose([self.host("a", pressure=0.0), self.host("b", held=True, pressure=None)]), "b")

    def test_a_slot_another_run_uses_is_not_free(self):
        hosts = [self.host("a", pressure=0.0), self.host("b", held=False, pressure=5.0)]
        self.assertEqual(self.choose(hosts), "a")                        # the runner says a run holds it
        hosts[1] = self.host("b", held=True, pressure=5.0)
        self.assertEqual(self.choose(hosts, busy={"b": {self.KEY}}), "a")    # the router gave it to a run just now
        self.assertEqual(self.choose(hosts, busy={"a": {self.KEY}, "b": {"f" * 32}}), "b")

    def test_the_slot_never_brings_in_a_host_that_a_rule_dropped(self):
        other = self.host("a", pressure=9.0)
        for why, holder, more in (
                ("disabled", self.host("b", held=True, enabled=False), {}),
                ("not heard from", self.host("b", held=True, last_heartbeat_at=self.clock() - 16), {}),
                ("lacks a label", self.host("b", held=True, labels=[]), {"labels": ["python"]}),
                ("too few free cores", self.host("b", held=True), {"free": {"a": 16, "b": 3}}),
                ("no run slot left", self.host("b", held=True, max_runs=1), {"slots": {"b": 0}}),
                ("above its limit for one run", self.host("b", held=True, max_run_cpus=2), {}),
                ("above its memory limit", self.host("b", held=True, max_run_memory_bytes=1 << 30),
                 {"memory": 2 << 30}),
                ("holds an exclusive run", self.host("b", held=True), {"locked": {"b"}}),
                ("has a run, and this one is exclusive", self.host("b", held=True),
                 {"exclusive": True, "running": {"b": 1}}),
                ("not the pinned host", self.host("b", held=True), {"pinned": "a"})):
            with self.subTest(why=why):
                self.assertEqual(self.choose([other, holder], **more), "a")
        self.assertIsNone(self.choose([self.host("b", held=True)], free={"b": 3}))

    def test_a_host_that_did_not_register_warm_slots_is_not_believed_to_hold_one(self):
        hosts = [self.host("a", pressure=0.0, warm_slots=False), self.host("b", held=True, pressure=5.0,
                                                                           warm_slots=False)]
        self.assertEqual(self.choose(hosts), "a")

    # -- through the API
    def pool_of_two(self, **mediahost):
        self.register(cores=8, warm_slots=True)
        self.register(MEDIABOX_TOKEN, cores=8, warm_slots=True)
        self.beat(pressure=0.0, slots=[])
        self.beat(MEDIABOX_TOKEN, **{"pressure": 5.0, "slots": [{"key": key_of(), "free": True}], **mediahost})

    def warm_run(self, token=TOKEN, **body):
        return self.submit(token, request=self.request(warm=WARM), **body)

    def test_a_run_goes_to_the_host_that_holds_its_trees_slot(self):
        self.pool_of_two()
        self.assertEqual(self.start()["host"], "mlbox")                      # no `warm`: by pressure
        self.assertEqual(self.warm_run()[1]["host"], "mediahost")
        # The same repository and tree of another client is another slot.
        self.assertEqual(self.warm_run(OTHER_TOKEN)[1]["host"], "mlbox")

    def test_a_second_run_of_the_tree_does_not_wait_for_the_slot_and_starts_elsewhere(self):
        self.pool_of_two()
        first = self.warm_run()[1]
        self.assertEqual(first["host"], "mediahost")
        # The heartbeat still lists the slot as free (it is seconds old); the router knows better.
        self.assertTrue(self.store.compute_host("mediahost")["slots"][0]["free"])
        status, second = self.warm_run(wait=60)
        self.assertEqual((status, second["host"], self.pauses), (201, "mlbox", []))
        self.report(first["run"]["id"], MEDIABOX_TOKEN)
        self.report(second["run"]["id"])
        self.assertEqual(self.warm_run()[1]["host"], "mediahost")             # free again

    def test_a_run_never_waits_for_a_full_host_that_has_its_slot(self):
        self.pool_of_two()
        self.start(request=self.request(cpus=8), host="mediahost")
        status, answer = self.warm_run(wait=60)
        self.assertEqual((status, answer["host"], self.pauses), (201, "mlbox", []))

    def test_a_host_under_high_pressure_is_not_preferred_for_its_slot(self):
        self.pool_of_two(pressure=compute.HIGH_PRESSURE + 1)
        self.assertEqual(self.warm_run()[1]["host"], "mlbox")

    def test_queued_runs_are_placed_on_paper_with_their_slots_too(self):
        self.pool_of_two()
        self.start(request=self.request(cpus=8), host="mlbox")
        blocker = self.start(request=self.request(cpus=8), host="mediahost")["run"]["id"]
        first = self.store.compute_create_run("ancilla", ["x"], cores=4, queue_until=self.clock() + 60,
                                              warm_key=key_of(), clock=self.clock)
        second = self.store.compute_create_run("ancilla", ["x"], cores=4, queue_until=self.clock() + 60,
                                               warm_key=key_of(), clock=self.clock)
        self.register(cores=16, warm_slots=True)        # mlbox gains room, with less pressure than mediahost
        self.beat(pressure=0.0, slots=[])
        self.report(blocker, MEDIABOX_TOKEN)
        # The first in line takes the slot on mediahost; the one behind it is not promised the same slot.
        self.assertEqual(self.router._place(self.run_row(first))["name"], "mediahost")
        self.assertEqual(self.router._place(self.run_row(second))["name"], "mlbox")

    def test_a_runner_speaks_of_its_own_slots_only(self):
        self.pool_of_two()
        # mlbox claims the slot too, at any pressure it likes: all it gains is the runs it could
        # have been given anyway. Nothing it sends changes what is known of mediahost.
        before = self.store.compute_host("mediahost")
        self.beat(pressure=0.0, slots=[{"key": key_of(), "free": True}])
        self.assertEqual(self.store.compute_host("mediahost"), before)
        self.assertEqual(self.store.compute_host("mlbox")["slots"], [{"key": key_of(), "free": True}])
        self.assertEqual(self.call("POST", "/hosts/heartbeat", {"pressure": 0, "running_runs": [], "name": "mediahost",
                                                                "slots": []}, token=MLBOX_TOKEN)[0], 400)

    def test_the_slots_are_stored_as_sent_within_the_bound_and_kept_by_a_heartbeat_without_them(self):
        self.register(warm_slots=True)
        slots = [{"key": "%032x" % n, "free": bool(n % 2)} for n in range(64, 0, -1)]
        self.beat(slots=slots)
        self.assertEqual(self.store.compute_host("mlbox")["slots"], sorted(slots, key=lambda slot: slot["key"]))
        self.beat()                                         # an older runner, or one told to leave them out
        self.assertEqual(len(self.store.compute_host("mlbox")["slots"]), 64)
        self.beat(slots=[])
        self.assertEqual(self.store.compute_host("mlbox")["slots"], [])
        self.beat(slots=slots[:1])
        self.register(warm_slots=True)                      # the runner restarted: what it held is asked anew
        self.assertEqual(self.store.compute_host("mlbox")["slots"], [])

    # -- runners from before warm slots
    def test_a_warm_request_is_not_sent_to_a_runner_from_before_warm_slots_while_another_takes_it(self):
        self.register(cores=8)                              # says nothing of warm slots: an older runner
        self.register(MEDIABOX_TOKEN, cores=8, warm_slots=True)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0, slots=[])
        self.assertEqual((self.store.compute_host("mlbox")["warm_slots"],
                          self.store.compute_host("mediahost")["warm_slots"]), (False, True))
        self.assertEqual(self.start()["host"], "mlbox")                      # no `warm`: as ever
        first = self.warm_run()[1]
        self.assertEqual(first["host"], "mediahost")
        self.start(request=self.request(cpus=4), host="mediahost")           # mediahost is full now
        status, answer = self.warm_run()
        self.assertEqual((status, answer["reason"]), (503, compute.NO_HOST))  # it waits; mlbox would refuse it
        self.report(first["run"]["id"], MEDIABOX_TOKEN)
        self.assertEqual(self.warm_run()[1]["host"], "mediahost")

    def test_when_no_runner_takes_warm_requests_the_run_is_placed_all_the_same(self):
        self.register(cores=8)
        self.register(MEDIABOX_TOKEN, cores=8, warm_slots=False)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=5.0)
        status, answer = self.warm_run()
        self.assertEqual((status, answer["host"]), (201, "mlbox"))          # that runner answers 400 to the client
        self.report(answer["run"]["id"], state="failed", reason="not started: the request was refused")
        # Nor is it held for a host that takes them but is not there to be given a run.
        self.register(MEDIABOX_TOKEN, cores=8, warm_slots=True)
        self.clock.at += 20
        self.beat(pressure=0.0)
        status, answer = self.warm_run()
        self.assertEqual((status, answer["host"]), (201, "mlbox"))
        self.report(answer["run"]["id"], state="failed", reason="not started: the request was refused")
        # Once it is heard from, it is the one. A client that names the older host gets that host.
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)
        self.assertEqual(self.warm_run()[1]["host"], "mediahost")
        self.assertEqual(self.warm_run(host="mlbox")[1]["host"], "mlbox")

    def test_the_only_host_that_takes_warm_requests_is_waited_for_when_full_and_passed_over_when_disabled(self):
        self.register(cores=8)                              # an older runner
        self.register(MEDIABOX_TOKEN, cores=8, warm_slots=True)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=0.0, slots=[])
        holder = self.start(request=self.request(cpus=8), host="mediahost")["run"]["id"]     # full
        # Both stay live through the wait.
        self.while_queued = lambda: (self.beat(pressure=0.0),
                                     self.beat(MEDIABOX_TOKEN, pressure=0.0, slots=[], running=[holder]))
        began = self.clock()
        status, answer = self.warm_run(wait=30)
        self.assertEqual((status, answer["reason"], self.clock() - began), (503, compute.NO_HOST, 30))
        self.assertEqual(self.run_row(answer["run"]["id"])["host"], "")     # never the older runner meanwhile
        # Disabled by the owner, it is not waited for: the run is placed at once, on the runner
        # that will refuse it (400 to the client), as when no runner takes warm requests.
        self.store.compute_set_host_enabled("mediahost", False)
        self.beat(pressure=0.0)
        began = self.clock()
        status, answer = self.warm_run(wait=30)
        self.assertEqual((status, answer.get("host"), self.clock() - began), (201, "mlbox", 0))

    def test_the_pool_says_which_hosts_take_warm_requests_and_hold_the_asked_trees_slot(self):
        self.pool_of_two()
        status, pool = self.call("GET", "/pool")
        self.assertEqual((status, pool["high_pressure"]), (200, compute.HIGH_PRESSURE))
        self.assertEqual([(host["name"], host["warm_slots"], "slot" in host) for host in pool["hosts"]],
                         [("mediahost", True, False), ("mlbox", True, False)])
        self.assertNotIn(key_of(), json.dumps(pool))        # no slot key is shown to any client

        def asked(token=TOKEN, repo="fleet/demo", tree="t1"):
            status, pool = self.call("GET", f"/pool?repo={repo.replace('/', '%2F')}&tree={tree}", token=token)
            self.assertEqual(status, 200, pool)
            self.assertNotIn(key_of(), json.dumps(pool))
            return {host["name"]: host["slot"] for host in pool["hosts"]}

        self.assertEqual(asked(), {"mediahost": True, "mlbox": False})
        self.assertEqual(asked(OTHER_TOKEN), {"mediahost": False, "mlbox": False})    # their tree is another slot
        self.assertEqual(asked(tree="t2"), {"mediahost": False, "mlbox": False})
        self.warm_run()
        self.assertEqual(asked(), {"mediahost": False, "mlbox": False})               # a run is using it
        self.assertEqual(self.call("GET", "/pool?repo=" + "x" * 201 + "&tree=t1")[0], 400)
        self.assertEqual(self.call("GET", "/pool?tree=t1")[1]["hosts"][0].get("slot"), None)


class TicketTests(RouterCase):
    def test_the_vendored_ticket_module_is_the_runners_file_byte_for_byte(self):
        """The controller is deployed without runner/, so it carries a copy. Change one, copy it over."""
        self.assertEqual(Path(run_ticket.__file__).read_bytes(), Path(runner_ticket.__file__).read_bytes(),
                         "controller/vapula/run_ticket.py must be a copy of runner/vapula_runner/ticket.py")
        self.assertIs(compute.ticket, run_ticket)
        self.assertNotIn("vapula_runner", Path(compute.__file__).read_text().replace("runner/vapula_runner", ""))

    def test_the_ticket_verifies_with_the_runners_code_for_the_request_as_sent(self):
        self.register()
        request = {"command": ["pytest", "-q", "tests/é"], "cpus": 2.0, "image": IMAGE, "outputs": ["out/**"],
                   "caches": {"pip": "/home/worker/.cache/pip"}}
        answer = self.start(request=request, repo="fleet/sundering")
        run_id = answer["run"]["id"]
        self.assertEqual((answer["host"], answer["data_url"], answer["ticket_expires"]),
                         ("mlbox", "http://mlbox.lan:8787", int(self.clock()) + runner_ticket.DEFAULT_LIFETIME))
        found = runner_ticket.verify(MLBOX_SECRET, answer["ticket"], run_id, now=self.clock())
        self.assertEqual((found.run_id, found.client, found.expires, found.repo),
                         (run_id, "ancilla", answer["ticket_expires"], "fleet/sundering"))
        # What the client will send: the canonical encoding of the object it gave, nothing filled in.
        sent = runner_ticket.canonical_request(request)
        runner_ticket.check_request(found, sent)
        self.assertNotIn(b"timeout", sent)
        for other in ({**request, "cpus": 4}, {**request, "detach": False}, {**request, "image": "other:latest"},
                      {key: value for key, value in request.items() if key != "image"}):
            with self.subTest(other=other):
                with self.assertRaises(runner_ticket.TicketError) as refused:
                    runner_ticket.check_request(found, runner_ticket.canonical_request(other))
                self.assertEqual(refused.exception.reason, runner_ticket.OTHER_REQUEST)
        # It is this runner's ticket, for this run, for a few minutes.
        for secret, run, now in ((MEDIABOX_SECRET, run_id, self.clock()), (MLBOX_SECRET, "r-other", self.clock()),
                                 (MLBOX_SECRET, run_id, self.clock() + runner_ticket.DEFAULT_LIFETIME)):
            with self.subTest(run=run, now=now):
                with self.assertRaises(runner_ticket.TicketError):
                    runner_ticket.verify(secret, answer["ticket"], run, now=now)

    def test_each_host_signs_with_its_own_secret(self):
        self.register()
        self.register(MEDIABOX_TOKEN)
        for name, secret in (("mlbox", MLBOX_SECRET), ("mediahost", MEDIABOX_SECRET)):
            answer = self.start(host=name)
            runner_ticket.verify(secret, answer["ticket"], answer["run"]["id"], now=self.clock())

    def test_run_ids_are_the_controllers_random_and_fit_the_runner(self):
        self.register(cores=64)
        self.app.cfg = self.cfg = self.make_config(max_compute_runs=40)
        ids = [self.start(request=self.request(cpus=1))["run"]["id"] for _ in range(20)]
        self.assertEqual(len(set(ids)), 20)
        for run_id in ids:
            self.assertRegex(run_id, r"\Ar-[0-9a-f]{32}\Z")  # 128 bits from secrets
            self.assertTrue(runner_server._ROUTE.fullmatch(f"/v1/runs/{run_id}"))
            self.assertTrue(runner_ticket._RUN_ID.fullmatch(run_id))
        # A client cannot name its run's id.
        for body in ({"request": self.request(), "id": "r-mine"}, {"request": self.request(), "run_id": "r-mine"}):
            self.assertEqual(self.call("POST", "/runs", body)[0], 400)
        self.assertEqual(self.call("POST", "/runs", {"request": {**self.request(), "run_id": "r-mine"}})[0], 201)
        self.assertIsNone(self.store.compute_run("r-mine"))  # a key inside the request is the runner's to refuse


class ReissueTests(RouterCase):
    """POST /runs/ID/ticket (vap-oq6f.24): a fresh ticket for a run that outlived its first."""

    def setUp(self):
        super().setUp()
        self.register()

    def fresh(self, run_id, token=TOKEN):
        return self.call("POST", f"/runs/{run_id}/ticket", token=token)

    def test_a_ticket_issued_again_after_the_first_expired_is_accepted_by_the_runners_verify(self):
        made = self.start(request=self.request(outputs=["out/**"]))
        run_id = made["run"]["id"]
        for _ in range(runner_ticket.DEFAULT_LIFETIME // 10 + 1):   # the run goes on; its runner is heard from
            self.clock.at += 10
            self.beat(running=[run_id])
        with self.assertRaises(runner_ticket.TicketError) as refused:
            runner_ticket.verify(MLBOX_SECRET, made["ticket"], run_id, now=self.clock())
        self.assertEqual(refused.exception.reason, runner_ticket.EXPIRED)
        status, headers, payload = self.call("POST", f"/runs/{run_id}/ticket", raw=True)
        answer = json.loads(payload)
        self.assertEqual((status, headers.get("Cache-Control")), (200, "no-store"))
        self.assertEqual({key: value for key, value in answer.items() if key != "ticket"},
                         {"id": run_id, "state": "running", "host": "mlbox", "data_url": "http://mlbox.lan:8787",
                          "ticket_expires": int(self.clock()) + runner_ticket.DEFAULT_LIFETIME})
        found = runner_ticket.verify(MLBOX_SECRET, answer["ticket"], run_id, now=self.clock())
        self.assertEqual((found.run_id, found.client, found.expires, found.request),
                         (run_id, "ancilla", answer["ticket_expires"], ""))
        # It reads and cancels, and can never start a run: not this request, not any.
        self.assertEqual(answer["ticket"].split(".")[3], "-")
        with self.assertRaises(runner_ticket.TicketError) as refused:
            runner_ticket.check_request(found, runner_ticket.canonical_request(self.request(outputs=["out/**"])))
        self.assertEqual(refused.exception.reason, runner_ticket.NOT_FOR_START)
        # This runner's, this run's, and for a few minutes, as the first was.
        for secret, run, now in ((MEDIABOX_SECRET, run_id, self.clock()), (MLBOX_SECRET, "r-other", self.clock()),
                                 (MLBOX_SECRET, run_id, self.clock() + runner_ticket.DEFAULT_LIFETIME)):
            with self.assertRaises(runner_ticket.TicketError):
                runner_ticket.verify(secret, answer["ticket"], run, now=now)
        self.assertEqual(self.run_row(run_id)["state"], "running")  # asking changes nothing about the run

    def test_only_the_runs_own_client_is_given_one(self):
        mine = self.start()["run"]["id"]
        missing = self.call("GET", "/runs/r-" + "0" * 32, raw=True)
        self.assertEqual(missing[0], 404)
        for run_id in (mine, "r-" + "0" * 32):
            # Another client's run and an id nobody has answer the same bytes, as GET does.
            status, headers, payload = self.call("POST", f"/runs/{run_id}/ticket", token=OTHER_TOKEN, raw=True)
            self.assertEqual((status, headers, payload), missing)
            self.assertEqual(json.loads(payload), {"error": "no such run"})
        self.assertEqual(self.fresh(mine, PLAIN_TOKEN), (403, {"error": "compute runs need may_run_compute"}))
        for token in (MLBOX_TOKEN, MEDIABOX_TOKEN, "vap_wrong", None):  # a runner token is no token here
            self.assertEqual(self.fresh(mine, token)[0], 401)
        self.assertEqual(self.call("GET", f"/runs/{mine}/ticket")[0], 404)  # POST only
        self.assertEqual(self.call("POST", f"/runs/{mine}/ticket", {"client": "other"})[0], 400)
        self.assertEqual(self.call("POST", f"/runs/{mine}/ticket", {})[0], 200)
        self.assertEqual(self.router._reissued.get("other"), None)

    def test_which_runs_are_given_one(self):
        self.register(MEDIABOX_TOKEN, cores=4)
        queued = self.store.compute_create_run("ancilla", ["x"], cores=64, queue_until=self.clock() + 900,
                                               clock=self.clock)
        self.assertEqual(self.fresh(queued)[1]["reason"], "run is queued")
        self.store.compute_end_run(queued, "failed", failure_reason=compute.NO_HOST, clock=self.clock)
        status, answer = self.fresh(queued)
        self.assertEqual((status, answer["reason"]), (409, "run never had a host"))
        self.assertNotIn("ticket", answer)

        run_id = self.start(host="mlbox")["run"]["id"]
        self.beat(running=[run_id])
        self.assertEqual(self.report(run_id)[0], 200)
        ended = self.clock()
        # A finished run's outputs wait at the runner: a ticket for as long as an hour after the end.
        self.clock.at = ended + compute.TICKET_AFTER_END_SECONDS
        status, answer = self.fresh(run_id)
        self.assertEqual((status, answer["state"]), (200, "finished"))
        runner_ticket.verify(MLBOX_SECRET, answer["ticket"], run_id, now=self.clock())
        self.clock.at += 1
        status, answer = self.fresh(run_id)
        self.assertEqual((status, answer["reason"]), (409, "run ended too long ago"))
        self.assertNotIn("ticket", answer)

        # A run the router failed as lost may still be at its runner: its client may read and cancel it there.
        self.beat(MEDIABOX_TOKEN)
        lost = self.start(host="mediahost")["run"]["id"]
        self.clock.at += compute.RUNNER_LOST_SECONDS + 1
        status, answer = self.fresh(lost)
        self.assertEqual((status, answer["state"], self.run_row(lost)["failure_reason"]),
                         (200, "failed", "runner lost"))
        runner_ticket.verify(MEDIABOX_SECRET, answer["ticket"], lost, now=self.clock())
        # A host whose runner has left the configuration has no secret to sign with.
        self.app.cfg = dataclasses.replace(
            self.cfg, compute=ComputeConfig(True, self.cfg.compute.runners[:1], (IMAGE,)))
        status, answer = self.fresh(lost)
        self.assertEqual((status, answer["reason"]), (409, "host is not a configured pool host"))
        self.assertNotIn("ticket", answer)

    def test_a_cancelled_run_that_had_a_host_is_given_one(self):
        run_id = self.start()["run"]["id"]
        self.beat(running=[run_id])
        self.call("POST", f"/runs/{run_id}/stop", {})
        self.assertEqual(self.report(run_id, state="cancelled")[0], 200)
        status, answer = self.fresh(run_id)
        self.assertEqual((status, answer["state"]), (200, "cancelled"))

    def test_a_client_is_held_to_thirty_fresh_tickets_a_minute(self):
        mine = self.start()["run"]["id"]
        theirs = self.start(OTHER_TOKEN)["run"]["id"]
        for _ in range(compute.TICKETS_PER_MINUTE):
            self.assertEqual(self.fresh(mine)[0], 200)
            self.clock.at += 1
        self.beat(running=[mine, theirs])
        status, headers, payload = self.call("POST", f"/runs/{mine}/ticket", raw=True)
        answer = json.loads(payload)
        self.assertEqual((status, headers["Retry-After"], answer["limit"]), (429, "30", "tickets"))
        self.assertNotIn("ticket", answer)
        self.assertEqual(self.fresh(theirs, OTHER_TOKEN)[0], 200)   # each client has its own count
        self.assertEqual(self.fresh(theirs)[0], 404)                # and a refusal is not counted
        self.clock.at += 30
        self.beat(running=[mine, theirs])
        self.assertEqual(self.fresh(mine)[0], 200)
        self.assertEqual(self.fresh(mine)[0], 429)

    def test_the_lifetime_can_be_set_for_tests(self):
        self.router.ticket_lifetime = 2
        made = self.start()
        self.assertEqual(made["ticket_expires"], int(self.clock()) + 2)
        self.clock.at += 2
        self.beat(running=[made["run"]["id"]])
        again = self.fresh(made["run"]["id"])[1]
        self.assertEqual(again["ticket_expires"], int(self.clock()) + 2)
        runner_ticket.verify(MLBOX_SECRET, again["ticket"], made["run"]["id"], now=self.clock() + 1.5)

    def test_mcp_run_status_explains_a_rate_limited_output_tail(self):
        run_id = self.start()["run"]["id"]
        for _ in range(compute.TICKETS_PER_MINUTE):
            self.assertEqual(self.fresh(run_id)[0], 200)
        status, result = self.call("POST", "/mcp", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "run_status", "arguments": {"run_id": run_id}},
        })
        self.assertEqual(status, 200)
        run = result["result"]["structuredContent"]
        self.assertEqual((run["state"], run["output_tail"], run["output_tail_unavailable"]),
                         ("running", None, "rate limited"))


class ApprovalTests(RouterCase):
    def setUp(self):
        super().setUp()
        self.register()

    def refused(self, status, token=TOKEN, **body):
        """POST /runs is refused with *status* before a host is looked for or a run recorded."""
        with patch.object(compute, "choose_host", side_effect=AssertionError("a host was chosen")):
            got, answer = self.submit(token, **body)
        self.assertEqual(got, status, answer)
        self.assertEqual(self.store.compute_runs(), [])
        self.assertNotIn("ticket", answer)
        return answer

    def test_an_image_off_the_allowlist_is_refused_before_any_host_is_chosen(self):
        for image in ("evil:latest", IMAGE + "x", IMAGE.upper(), "", 7, None, [IMAGE]):
            with self.subTest(image=image):
                answer = self.refused(403, request=self.request(image=image))
                self.assertIn("allowlist", answer["error"])
        self.assertEqual(self.start(request=self.request(image=IMAGE))["host"], "mlbox")
        # No image named: the runner's own default image, from its own allowlist.
        self.assertEqual(self.start(request=self.request())["host"], "mlbox")

    def test_an_empty_allowlist_refuses_every_named_image(self):
        self.app.cfg = dataclasses.replace(
            self.cfg, compute=ComputeConfig(True, self.cfg.compute.runners, ()))
        self.refused(403, request=self.request(image=IMAGE))

    def test_cores_above_the_clients_cap_are_refused(self):
        for cpus in (9, 8.01, 4096):
            with self.subTest(cpus=cpus):
                answer = self.refused(403, request=self.request(cpus=cpus))
                self.assertIn("max_compute_cores (8)", answer["error"])
        answer = self.start(request=self.request(cpus=7.5))  # a part of a core counts as a whole one
        self.assertEqual(answer["run"]["cores"], 8)

    def test_a_request_must_say_its_cores_and_its_command(self):
        for request in ({"command": ["true"]}, {"command": ["true"], "cpus": 0}, {"command": ["true"], "cpus": -1},
                        {"command": ["true"], "cpus": "4"}, {"command": ["true"], "cpus": True},
                        {"command": ["true"], "cpus": 5000}, {"cpus": 1}, {"command": [], "cpus": 1},
                        {"command": "true", "cpus": 1}, {"command": ["true", 7], "cpus": 1}, [], "run", None,
                        {"command": ["x" * 50000], "cpus": 1}):
            with self.subTest(request=str(request)[:60]):
                with patch.object(compute, "choose_host", side_effect=AssertionError("a host was chosen")):
                    status, answer = self.call("POST", "/runs", {"request": request})
                self.assertEqual(status, 400, answer)
        for body in ({}, [], {"request": self.request(), "requires": "python"},
                     {"request": self.request(), "requires": ["Python"]}, {"request": self.request(), "wait": -1},
                     {"request": self.request(), "wait": 601}, {"request": self.request(), "wait": "long"},
                     {"request": self.request(), "host": "ML Box"}, {"request": self.request(), "host": 7},
                     {"request": self.request(), "repo": "a\nb"}, {"request": self.request(), "ticket": "x"}):
            with self.subTest(body=str(body)[:80]):
                self.assertEqual(self.call("POST", "/runs", body)[0], 400)
        self.assertEqual(self.store.compute_runs(), [])

    def test_a_client_is_held_to_its_concurrent_and_hourly_limits(self):
        self.app.cfg = self.cfg = self.make_config(max_compute_runs=2, max_compute_runs_per_hour=3)
        first = self.start(request=self.request(cpus=1))["run"]["id"]
        self.start(request=self.request(cpus=1))
        status, headers, payload = self.call("POST", "/runs", {"request": self.request(cpus=1)}, raw=True)
        self.assertEqual((status, headers["Retry-After"], json.loads(payload)["limit"]), (429, "60", "concurrent"))
        self.assertEqual(self.start(OTHER_TOKEN, request=self.request(cpus=1))["host"], "mlbox")  # its own count
        self.report(first)
        self.start(request=self.request(cpus=1))
        status, answer = self.submit(request=self.request(cpus=1))
        self.assertEqual((status, answer["limit"]), (429, "concurrent"))
        for row in self.store.compute_runs(client="ancilla", states=("running",)):
            self.report(row["id"])
        status, answer = self.submit(request=self.request(cpus=1))
        self.assertEqual((status, answer["limit"]), (429, "hourly"))
        self.assertIn("max_compute_runs_per_hour 3", answer["error"])
        self.clock.at += 3601
        self.beat()
        self.start(request=self.request(cpus=1))

    def test_requests_that_never_got_a_host_do_not_use_up_the_hour_but_are_bounded(self):
        """vap-oq6f.9: a client asking a busy pool again and again keeps its runs per hour."""
        self.app.cfg = self.cfg = self.make_config(max_compute_runs=2, max_compute_runs_per_hour=3)
        self.register(cores=4)
        holder = self.start(OTHER_TOKEN)["run"]["id"]                         # the pool is full
        for body in ({}, {"requires": ["gpu"]}, {"wait": 1}) * 3:              # busy, never, busy after a wait
            status, answer = self.submit(**body)
            self.assertEqual((status, answer["run"]["host"]), (503, ""), answer)
            self.beat(running=[holder])
        queued = self.store.compute_create_run("ancilla", ["q"], cores=4, queue_until=self.clock() + 60,
                                               clock=self.clock)
        self.assertEqual(self.call("POST", f"/runs/{queued}/stop")[1]["state"], "cancelled")   # stopped while queued
        # Ten of them within a minute, and the eleventh is not taken, with no run recorded for it.
        status, headers, payload = self.call("POST", "/runs", {"request": self.request()}, raw=True)
        answer = json.loads(payload)
        self.assertEqual((status, headers["Retry-After"], answer["limit"]), (429, "60", "attempts"), answer)
        self.assertIn("10 requests end without a host within 60 seconds", answer["error"])
        self.assertEqual(len(self.store.compute_runs(client="ancilla")), 10)
        self.assertEqual(self.submit(OTHER_TOKEN)[0], 503)                    # another client's own count
        self.clock.at += 61
        self.beat(running=[holder])
        self.report(holder)
        # None of the ten was a run of this hour: the cap of three is whole.
        for _ in range(3):
            self.report(self.start()["run"]["id"])
        status, answer = self.submit()
        self.assertEqual((status, answer["limit"]), (429, "hourly"))


class ExclusiveTests(RouterCase):
    """vap-oq6f.9: a run that requires a label in compute.exclusive_labels takes the whole host."""

    def setUp(self):
        super().setUp()
        clients = tuple(
            dataclasses.replace(c, may_require_exclusive=True) if c.name == "ancilla" else c
            for c in self.cfg.api_clients
        )
        self.app.cfg = self.cfg = dataclasses.replace(
            self.cfg, api_clients=clients,
            compute=dataclasses.replace(self.cfg.compute, exclusive_labels=("gpu",)))
        self.register(labels=["python", "gpu"])
        self.actions = []

    def while_queued(self):
        self.beat()
        if self.actions:
            self.actions.pop(0)()

    def host(self, name, **facts):
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python", "gpu"],
                "cores": 16, "pressure": 1.0, **facts}

    def choose(self, hosts, **more):
        free = {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, cores=4, now=self.clock(), **more)
        return chosen and chosen["name"]

    def queue(self, who, cores=1, labels=(), **more):
        self.clock.at += 1
        return self.store.compute_create_run(who, ["q"], cores=cores, cpus=cores, labels=labels,
                                             queue_until=self.clock() + 500, clock=self.clock, **more)

    def place(self, run_id):
        host = self.router._place(self.run_row(run_id))
        return host and host["name"]

    def test_the_rule_on_the_pure_function(self):
        hosts = [self.host("a", pressure=0.0), self.host("b")]
        self.assertEqual(self.choose(hosts, exclusive=True, running={"a": 1}), "b")     # a holds a run
        self.assertEqual(self.choose(hosts, exclusive=True, running={"a": 0, "b": 0}), "a")
        self.assertIsNone(self.choose(hosts, exclusive=True, running={"a": 1, "b": 2}))
        self.assertEqual(self.choose(hosts, running={"a": 1}, locked={"a"}), "b")       # a is taken whole
        self.assertIsNone(self.choose(hosts, running={"a": 1, "b": 1}, locked={"a", "b"}))
        self.assertEqual(self.choose(hosts, running={"a": 3, "b": 3}), "a")             # an ordinary run shares

    def test_an_exclusive_run_takes_an_empty_host_and_the_host_then_takes_nothing_else(self):
        whole = self.start(requires=["gpu"])
        self.assertEqual(whole["host"], "mlbox")
        pool = self.call("GET", "/pool")[1]
        self.assertEqual((pool["exclusive_labels"], pool["hosts"][0]["exclusive"], pool["hosts"][0]["free_cores"]),
                         (["gpu"], True, 12))
        # Twelve cores are free on paper, and neither an ordinary run nor another exclusive one gets them.
        for body in ({}, {"requires": ["python"]}, {"requires": ["gpu"]}):
            status, answer = self.submit(request=self.request(cpus=1), **body)
            self.assertEqual((status, answer["reason"]), (503, "no host free"), answer)
        self.report(whole["run"]["id"])
        self.assertEqual(self.call("GET", "/pool")[1]["hosts"][0]["exclusive"], False)
        self.assertEqual(self.start(request=self.request(cpus=1))["host"], "mlbox")

    def test_a_run_that_does_not_require_the_label_may_use_a_host_that_has_it(self):
        first = self.start(requires=["python"])
        second = self.start()
        self.assertEqual((first["host"], second["host"]), ("mlbox", "mlbox"))
        self.assertEqual(self.call("GET", "/pool")[1]["hosts"][0]["exclusive"], False)

    def test_an_exclusive_run_goes_past_a_busy_host_to_an_empty_one(self):
        self.register(MEDIABOX_TOKEN, labels=["gpu"], cores=8)
        self.beat(MEDIABOX_TOKEN, pressure=15.0)                               # the worse host by every other rule
        self.beat()
        self.assertEqual(self.start(request=self.request(cpus=1))["host"], "mlbox")     # mlbox has one run
        self.assertEqual(self.start(requires=["gpu"])["host"], "mediahost")
        self.assertEqual(self.start(request=self.request(cpus=1))["host"], "mlbox")     # mediahost takes nothing

    def test_an_exclusive_request_on_a_busy_host_waits_and_is_not_refused_at_once(self):
        holder = self.start(request=self.request(cpus=1))["run"]["id"]
        status, answer = self.submit(requires=["gpu"], wait=3)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0] * 3), answer)
        self.pauses.clear()
        self.actions = [lambda: None, lambda: self.report(holder)]
        began = self.clock()
        answer = self.start(requires=["gpu"], wait=120)                        # the host empties while it waits
        self.assertEqual((answer["host"], self.clock() - began), ("mlbox", 2))

    def test_no_host_can_take_the_run_is_still_judged_whatever_the_host_is_doing(self):
        self.start(requires=["gpu"])                                           # the only gpu host is taken whole
        status, answer = self.submit(requires=["gpu"], wait=2)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0, 1.0]))
        self.pauses.clear()
        for body in ({"requires": ["gpu", "dotnet8"]}, {"requires": ["gpu"], "request": self.request(cpus=8),
                                                        "host": "mediahost"}):
            status, answer = self.submit(wait=600, **body)
            self.assertEqual((status, answer["reason"], self.pauses), (503, "no host can take the run", []), answer)

    def test_queued_runs_are_placed_on_paper_with_exclusive_runs_too(self):
        holder = self.start(request=self.request(cpus=1))["run"]["id"]
        whole = self.queue("other", labels=["gpu"])
        small = self.queue("ancilla")
        later = self.queue("ancilla", labels=["gpu"])
        self.beat(running=[holder])
        # The exclusive run waits for the host to empty, and holds it back from those behind it,
        # though fifteen cores are free: otherwise it would never empty.
        self.assertEqual([self.place(run) for run in (whole, small, later)], [None] * 3)
        self.assertEqual(self.submit(request=self.request(cpus=1))[0], 503)    # a newcomer does not jump in
        self.report(holder)
        self.assertEqual([self.place(run) for run in (whole, small, later)], ["mlbox", None, None])
        self.assertTrue(self.store.compute_start_run(whole, "mlbox", clock=self.clock))
        self.assertEqual([self.place(run) for run in (small, later)], [None, None])
        self.report(whole)
        # In arrival order again: the ordinary run first, so the second exclusive one waits for it.
        self.assertEqual([self.place(run) for run in (small, later)], ["mlbox", None])

    def test_an_ordinary_run_placed_on_paper_keeps_an_exclusive_run_behind_it_off_the_host(self):
        self.register(cores=4, labels=["python", "gpu"])
        holder = self.start()["run"]["id"]                                     # all four cores
        small = self.queue("other", cores=2)
        whole = self.queue("ancilla", labels=["gpu"])
        self.beat(running=[holder])
        self.report(holder)
        self.assertEqual([self.place(run) for run in (small, whole)], ["mlbox", None])

    def test_a_waiting_exclusive_run_holds_back_one_host_only_and_only_one_it_could_take(self):
        self.register(MEDIABOX_TOKEN, labels=["python"], cores=8)
        first, second = (self.start(request=self.request(cpus=1), host=name)["run"]["id"]
                         for name in ("mlbox", "mediahost"))
        whole = self.queue("other", labels=["gpu"])                            # only mlbox has the label
        small = self.queue("ancilla")
        self.beat(running=[first])
        self.beat(MEDIABOX_TOKEN, running=[second])
        self.assertEqual([self.place(run) for run in (whole, small)], [None, "mediahost"])
        # One whose wait is over, or that no live host could take, holds nothing back.
        self.store.compute_end_run(whole, "cancelled", clock=self.clock)
        gone = self.queue("other", labels=["gpu"], pinned_host="mediahost")
        pinned = self.queue("ancilla", pinned_host="mlbox")
        self.assertEqual([self.place(run) for run in (gone, pinned)], [None, "mlbox"])

    def test_two_waiting_exclusive_runs_close_a_second_host_only_while_none_is_empty(self):
        self.register(MEDIABOX_TOKEN, labels=["python", "gpu"], cores=8)
        first, second = (self.start(request=self.request(cpus=1), host=name)["run"]["id"]
                         for name in ("mlbox", "mediahost"))
        one, two = self.queue("other", labels=["gpu"]), self.queue("other", labels=["gpu"])
        small = self.queue("ancilla")
        self.beat(running=[first])
        self.beat(MEDIABOX_TOKEN, running=[second])
        # Both hosts are busy: each waiting exclusive run has one held back, so both empty.
        self.assertEqual([self.place(run) for run in (one, two, small)], [None, None, None])
        # One empties. The first exclusive run has it on paper; the second holds nothing back
        # while a host it could take stands empty, so the other host goes on taking runs.
        self.report(first)
        self.assertEqual([self.place(run) for run in (one, two, small)], ["mlbox", None, "mediahost"])
        # Once the first has started there, no host is empty and the second holds one again.
        self.assertTrue(self.store.compute_start_run(one, "mlbox", clock=self.clock))
        self.assertEqual([self.place(run) for run in (two, small)], [None, None])

    def test_which_labels_are_exclusive_is_read_from_the_configuration_as_it_is_now(self):
        holder = self.start(requires=["gpu"])["run"]["id"]
        self.assertEqual(self.submit(request=self.request(cpus=1))[0], 503)
        self.app.cfg = dataclasses.replace(
            self.cfg, compute=dataclasses.replace(self.cfg.compute, exclusive_labels=()))
        self.assertEqual(self.start(request=self.request(cpus=1))["host"], "mlbox")
        self.assertEqual(self.run_row(holder)["state"], "running")

    def test_exclusive_label_requires_may_require_exclusive_scope(self):
        clients = tuple(
            dataclasses.replace(c, may_require_exclusive=False) if c.name == "ancilla" else c
            for c in self.cfg.api_clients
        )
        self.app.cfg = self.cfg = dataclasses.replace(self.cfg, api_clients=clients)
        status, body = self.submit(requires=["gpu"])
        self.assertEqual(status, 403, body)
        self.assertIn("may_require_exclusive", body["error"])
        # Ordinary runs still work without may_require_exclusive.
        self.assertEqual(self.start(requires=["python"])["host"], "mlbox")

    def test_exclusive_drain_hold_expires_after_exclusive_hold_seconds(self):
        self.app.cfg = self.cfg = dataclasses.replace(
            self.cfg, compute=dataclasses.replace(self.cfg.compute, exclusive_hold_seconds=60))
        holder = self.start(request=self.request(cpus=1))["run"]["id"]
        whole = self.queue("other", labels=["gpu"])
        small = self.queue("ancilla")
        self.beat(running=[holder])
        # Within the 60s hold cap, the waiting exclusive run keeps mlbox closed to small.
        self.assertEqual([self.place(whole), self.place(small)], [None, None])
        # Once the hold cap expires (while holder stays live via heartbeats), mlbox is no longer held closed.
        for _ in range(4):
            self.clock.at += 20
            self.beat(running=[holder])
        self.assertEqual([self.place(whole), self.place(small)], [None, "mlbox"])


class QueueTests(RouterCase):
    def setUp(self):
        super().setUp()
        self.register(cores=4)
        self.actions = []

    def while_queued(self):
        self.beat()  # the host stays live while time passes; also a write, so no transaction is held
        if self.actions:
            self.actions.pop(0)()

    def test_a_run_that_fits_nowhere_queues_for_the_clients_wait_and_then_reports_no_host(self):
        holder = self.start()["run"]["id"]
        began = self.clock()
        status, headers, payload = self.call("POST", "/runs", {"request": self.request(), "wait": 30}, raw=True)
        answer = json.loads(payload)
        self.assertEqual((status, answer["reason"], headers["Retry-After"]), (503, "no host free", "30"))
        self.assertEqual(self.clock() - began, 30)
        self.assertEqual(self.pauses, [1.0] * 30)
        self.assertNotIn("ticket", answer)
        run = self.run_row(answer["run"]["id"])
        self.assertEqual((run["state"], run["failure_reason"], run["host"]), ("failed", "no host free", ""))
        self.assertEqual(self.run_row(holder)["state"], "running")

    def test_without_a_wait_the_answer_is_immediate(self):
        self.start()
        status, answer = self.submit()
        self.assertEqual((status, answer["run"]["state"], self.pauses), (503, "failed", []))
        status, answer = self.submit(wait=0.5)
        self.assertEqual((status, self.pauses), (503, [0.5]))

    def test_a_queued_run_starts_when_cores_come_free(self):
        holder = self.start()["run"]["id"]
        seen = []
        self.actions = [lambda: seen.append(self.call("GET", "/pool")[1]["queue"]), lambda: None,
                        lambda: self.report(holder)]
        began = self.clock()
        answer = self.start(wait=120)
        self.assertEqual((answer["host"], self.clock() - began, seen), ("mlbox", 3, [1]))
        run = self.run_row(answer["run"]["id"])
        self.assertEqual((run["state"], run["started_at"] - run["queued_at"]), ("running", 3))
        # The ticket is signed when the host is given, not when the request arrived.
        self.assertEqual(answer["ticket_expires"], int(self.clock()) + runner_ticket.DEFAULT_LIFETIME)
        runner_ticket.verify(MLBOX_SECRET, answer["ticket"], run["id"], now=self.clock())

    def test_a_waiting_request_holds_no_lock_and_no_transaction(self):
        self.start()
        checks = []

        def look():
            taken = []
            other = threading.Thread(target=lambda: taken.append(self.router._lock.acquire(timeout=5)
                                                                 and self.router._lock.release() is None))
            other.start()
            other.join(10)
            checks.append(taken == [True])
            # Another thread's write goes through at once: SQLite would refuse it within a transaction.
            wrote = []
            writer = threading.Thread(target=lambda: wrote.append(
                self.store.compute_heartbeat("mlbox", pressure=1.0, running_runs=[], clock=self.clock)))
            writer.start()
            writer.join(10)
            checks.append(wrote == [True])

        self.actions = [look]
        self.assertEqual(self.submit(wait=3)[0], 503)
        self.assertEqual(checks, [True, True])

    def test_the_queue_is_served_in_arrival_order(self):
        holder = self.start()["run"]["id"]
        until = self.clock() + 100
        first = self.store.compute_create_run("other", ["a"], cores=4, queue_until=until, clock=self.clock)
        self.clock.at += 1
        second = self.store.compute_create_run("ancilla", ["b"], cores=4, queue_until=until, clock=self.clock)
        self.clock.at += 1
        small = self.store.compute_create_run("ancilla", ["c"], cores=1, queue_until=until, clock=self.clock)
        self.beat()
        self.assertEqual([self.router._place(self.run_row(run)) for run in (first, second, small)], [None] * 3)
        self.report(holder)
        # Four cores are free: the first in line gets them, and the later runs are not offered them.
        self.assertEqual(self.router._place(self.run_row(first))["name"], "mlbox")
        self.assertIsNone(self.router._place(self.run_row(second)))
        self.assertIsNone(self.router._place(self.run_row(small)))
        self.assertEqual(self.submit(TOKEN, request=self.request(cpus=1))[0], 503)  # a newcomer does not jump in
        self.assertTrue(self.store.compute_start_run(first, "mlbox", clock=self.clock))
        self.report(first)
        self.assertEqual(self.router._place(self.run_row(second))["name"], "mlbox")

    def test_a_run_that_fits_nowhere_does_not_hold_back_the_runs_behind_it(self):
        until = self.clock() + 100
        self.store.compute_create_run("other", ["big"], cores=8, queue_until=until, clock=self.clock)
        self.store.compute_create_run("other", ["gpu"], cores=1, labels=["gpu"], queue_until=until,
                                      clock=self.clock)
        self.store.compute_create_run("other", ["pinned"], cores=1, pinned_host="mediahost", queue_until=until,
                                      clock=self.clock)
        self.clock.at += 1
        self.beat()
        self.assertEqual(self.start()["host"], "mlbox")

    def test_a_queued_run_whose_wait_is_over_holds_nothing_back(self):
        self.store.compute_create_run("other", ["old"], cores=4, queue_until=self.clock() + 5, clock=self.clock)
        self.clock.at += 6
        self.beat()
        self.assertEqual(self.start()["host"], "mlbox")

    def test_a_client_that_goes_away_gives_up_its_place(self):
        self.start()
        answers = [True, True, False]
        status, answer = self.call("POST", "/runs", {"request": self.request(), "wait": 600},
                                   connected=lambda: answers.pop(0))
        run = self.run_row(answer["run"]["id"])
        self.assertEqual((run["state"], run["failure_reason"]), ("cancelled", "client went away while queued"))
        self.assertEqual(self.pauses, [1.0, 1.0])  # noticed within one look, not after the 600 s
        self.assertEqual(self.call("GET", "/pool")[1]["queue"], 0)

    def test_a_queued_run_can_be_stopped_by_its_client(self):
        self.start()
        stopped = []

        def stop():
            queued = self.store.compute_runs(states=("queued",))[0]["id"]
            self.assertEqual(self.call("POST", f"/runs/{queued}/stop", {}, token=OTHER_TOKEN)[0], 404)
            stopped.append(self.call("POST", f"/runs/{queued}/stop", {}))

        self.actions = [stop]
        status, answer = self.submit(wait=600)
        self.assertEqual((status, answer["run"]["state"]), (409, "cancelled"))
        self.assertEqual((stopped[0][0], stopped[0][1]["state"]), (200, "cancelled"))
        self.assertEqual(len(self.pauses), 1)

    def test_a_request_that_dies_while_queued_does_not_leave_its_run_behind(self):
        self.start()
        self.actions = [lambda: (_ for _ in ()).throw(RuntimeError("the thread died"))]
        with self.assertRaises(RuntimeError):
            self.submit(wait=600)
        self.assertEqual([run["state"] for run in self.store.compute_runs(states=("queued",))], [])

    def test_a_queued_run_nobody_waits_for_is_swept_after_its_deadline(self):
        """The controller restarted while a request was queued: the row has no thread behind it."""
        orphan = self.store.compute_create_run("other", ["x"], cores=1, queue_until=self.clock() + 60,
                                               clock=self.clock)
        self.clock.at += 60 + compute.QUEUE_GRACE_SECONDS
        self.call("GET", "/pool")
        self.assertEqual(self.run_row(orphan)["state"], "queued")
        self.clock.at += 1
        self.assertEqual(self.call("GET", "/pool")[1]["queue"], 0)
        run = self.run_row(orphan)
        self.assertEqual((run["state"], run["failure_reason"]), ("failed", "no host free"))

    def test_the_real_pause_returns_when_capacity_changes(self):
        router = compute.Router(lambda: self.cfg, self.store)
        woke = []
        waiter = threading.Thread(target=lambda: woke.append(router.pause(60) is None))
        waiter.start()
        deadline = time.monotonic() + 10
        while waiter.is_alive() and time.monotonic() < deadline:
            router._wake()
            waiter.join(0.01)
        self.assertEqual(woke, [True])


class LostRunnerTests(RouterCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.register(MEDIABOX_TOKEN)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=10.0)

    def test_a_run_whose_runner_is_silent_for_30_seconds_fails_as_runner_lost(self):
        run_id = self.start()["run"]["id"]
        other = self.start(OTHER_TOKEN, host="mediahost")["run"]["id"]
        for _ in range(6):
            self.clock.at += 5
            self.beat(MEDIABOX_TOKEN, running=[other])
        self.assertEqual(self.call("GET", f"/runs/{run_id}")[1]["state"], "running")  # 30 s exactly
        self.clock.at += 1
        self.beat(MEDIABOX_TOKEN, running=[other])
        status, view = self.call("GET", f"/runs/{run_id}")
        self.assertEqual((status, view["state"], view["failure_reason"], view["exit_status"]),
                         (200, "failed", "runner lost", None))
        self.assertEqual(self.run_row(other)["state"], "running")  # the live runner's run is untouched
        pool = {host["name"]: (host["live"], host["free_cores"]) for host in self.call("GET", "/pool")[1]["hosts"]}
        self.assertEqual(pool, {"mediahost": (True, 12), "mlbox": (False, 16)})

    def test_the_check_runs_on_any_compute_request_not_on_a_timer(self):
        looks = {"its client lists its runs": lambda run: self.call("GET", "/runs"),
                 "its client reads it": lambda run: self.call("GET", f"/runs/{run}"),
                 "another runner heartbeats": lambda run: self.beat(MEDIABOX_TOKEN),
                 "another client reads the pool": lambda run: self.call("GET", "/pool", token=OTHER_TOKEN),
                 "another client asks for a run": lambda run: self.submit(OTHER_TOKEN, host="nobody"),
                 "its own runner heartbeats again": lambda run: self.beat(running=[run])}
        for name, look in looks.items():
            with self.subTest(look=name):
                self.beat()
                run_id = self.start(host="mlbox")["run"]["id"]
                self.clock.at += 300
                self.assertEqual(self.run_row(run_id)["state"], "running")  # nobody has asked
                look(run_id)
                run = self.run_row(run_id)
                self.assertEqual((run["state"], run["failure_reason"]), ("failed", "runner lost"))

    def test_after_a_controller_restart_runners_get_30_seconds_to_be_heard(self):
        run_id = self.start()["run"]["id"]
        self.clock.at += 120  # the controller was down for two minutes
        self.app = self.make_app()
        self.call("GET", f"/runs/{run_id}")
        self.assertEqual(self.run_row(run_id)["state"], "running")
        self.clock.at += 29
        self.call("GET", f"/runs/{run_id}")
        self.assertEqual(self.run_row(run_id)["state"], "running")
        self.beat(running=[run_id])  # the runner is back
        self.clock.at += 29
        self.assertEqual(self.call("GET", f"/runs/{run_id}")[1]["state"], "running")
        self.clock.at += 2
        self.assertEqual(self.call("GET", f"/runs/{run_id}")[1]["failure_reason"], "runner lost")

    def test_a_lost_runners_own_result_replaces_the_routers_guess(self):
        run_id = self.start()["run"]["id"]
        self.clock.at += 31
        self.assertEqual(self.call("GET", f"/runs/{run_id}")[1]["state"], "failed")
        self.register()
        self.assertEqual(self.beat(running=[run_id]), {"stop": [run_id]})
        self.assertEqual(self.report(run_id, MEDIABOX_TOKEN)[0], 404)
        self.assertEqual(self.report(run_id, exit_status=1, timings={"run": 40.5}),
                         (200, {"recorded": True, "state": "finished"}))
        view = self.call("GET", f"/runs/{run_id}")[1]
        self.assertEqual((view["state"], view["exit_status"], view["failure_reason"], view["timings"]),
                         ("finished", 1, "", {"run": 40.5}))
        # A report sent again changes nothing and is still accepted, so the runner stops retrying.
        self.assertEqual(self.report(run_id, state="failed", reason="docker"),
                         (200, {"recorded": False, "state": "finished"}))

    def test_a_run_that_never_reaches_its_runner_stops_holding_cores(self):
        run_id = self.start()["run"]["id"]
        for _ in range(compute.START_GRACE_SECONDS // 10):
            self.clock.at += 10
            self.assertEqual(self.beat(), {"stop": []})
        self.assertEqual(self.run_row(run_id)["state"], "running")  # its ticket could still start it
        self.clock.at += 1
        self.beat()
        run = self.run_row(run_id)
        self.assertEqual((run["state"], run["failure_reason"]), ("failed", "runner does not have the run"))
        self.assertEqual(self.call("GET", "/pool")[1]["hosts"][1]["free_cores"], 16)
        self.assertEqual(self.beat(MEDIABOX_TOKEN, running=[run_id]), {"stop": []})
        self.assertEqual(self.beat(running=[run_id]), {"stop": [run_id]})

    def test_a_run_its_runner_lists_is_kept_however_long_it_takes(self):
        run_id = self.start()["run"]["id"]
        for _ in range(100):
            self.clock.at += 10
            self.assertEqual(self.beat(running=[run_id]), {"stop": []})
        self.assertEqual(self.run_row(run_id)["state"], "running")


class ClientRunTests(RouterCase):
    def setUp(self):
        super().setUp()
        self.register()

    def test_a_client_sees_and_stops_only_its_own_runs(self):
        mine = self.start(repo="yalt/lab", requires=["python"])["run"]["id"]
        theirs = self.start(OTHER_TOKEN)["run"]["id"]
        status, view = self.call("GET", f"/runs/{mine}")
        self.assertEqual(status, 200)
        self.assertEqual(view, {"id": mine, "state": "running", "host": "mlbox", "data_url": "http://mlbox.lan:8787",
                                "command": ["pytest", "-q"], "requires": ["python"], "cores": 4,
                                "pinned_host": "", "repo": "yalt/lab", "queued_at": self.clock(),
                                "started_at": self.clock(), "finished_at": None, "exit_status": None,
                                "failure_reason": "", "stop_requested": False, "timings": {}})
        for path in (f"/runs/{theirs}", "/runs/r-" + "0" * 32):
            self.assertEqual(self.call("GET", path), (404, {"error": "no such run"}))
            self.assertEqual(self.call("POST", path + "/stop", {}), (404, {"error": "no such run"}))
        self.assertEqual(self.run_row(theirs)["stop_requested_at"], None)
        self.assertEqual([run["id"] for run in self.call("GET", "/runs")[1]["runs"]], [mine])
        self.assertEqual([run["id"] for run in self.call("GET", "/runs", token=OTHER_TOKEN)[1]["runs"]], [theirs])
        self.assertEqual(self.beat(running=[mine, theirs]), {"stop": []})

    def test_the_run_list_is_newest_first_and_capped(self):
        ids = []
        for _ in range(3):
            self.clock.at += 1
            self.beat()
            ids.append(self.start(request=self.request(cpus=1))["run"]["id"])
        self.assertEqual([run["id"] for run in self.call("GET", "/runs")[1]["runs"]], ids[::-1])
        self.assertEqual([run["id"] for run in self.call("GET", "/runs?limit=2")[1]["runs"]], ids[:0:-1])
        for bad in ("0", "101", "x", "-1"):
            self.assertEqual(self.call("GET", f"/runs?limit={bad}")[0], 400)

    def test_stopping_a_running_run_tells_its_runner_on_the_next_heartbeat(self):
        run_id = self.start()["run"]["id"]
        self.assertEqual(self.beat(running=[run_id]), {"stop": []})
        status, view = self.call("POST", f"/runs/{run_id}/stop", {})
        self.assertEqual((status, view["state"], view["stop_requested"]), (200, "running", True))
        self.assertEqual(self.call("GET", "/pool")[1]["hosts"][0]["free_cores"], 12)  # still on the host
        self.assertEqual(self.beat(running=[run_id]), {"stop": [run_id]})
        self.assertEqual(self.beat(running=[run_id]), {"stop": [run_id]})  # until the runner reports
        self.assertEqual(self.report(run_id, state="cancelled"), (200, {"recorded": True, "state": "cancelled"}))
        self.assertEqual(self.beat(), {"stop": []})
        status, view = self.call("POST", f"/runs/{run_id}/stop", {})  # stopping again is harmless
        self.assertEqual((status, view["state"]), (200, "cancelled"))

    def test_a_run_stopped_before_it_reached_the_runner_is_cancelled_and_stopped_if_it_arrives(self):
        run_id = self.start()["run"]["id"]
        self.call("POST", f"/runs/{run_id}/stop", {})
        self.assertEqual(self.beat(), {"stop": []})
        self.assertEqual(self.run_row(run_id)["state"], "cancelled")
        self.assertEqual(self.beat(running=[run_id]), {"stop": [run_id]})  # the upload came after the stop
        # Another host that claims the id is told nothing, and so is a runner listing unknown ids.
        self.register(MEDIABOX_TOKEN)
        self.assertEqual(self.beat(MEDIABOX_TOKEN, running=[run_id, "r-unknown"]), {"stop": []})

    def test_the_pool_shows_hosts_and_the_queue_without_other_clients_runs(self):
        self.register(MEDIABOX_TOKEN, cores=8, labels=["dotnet8"], max_runs=2, max_run_cpus=4,
                      max_run_memory_bytes=8 << 30)
        self.beat(pressure=2.5, disk={"warm_bytes": 5, "cache_bytes": 6})
        theirs = self.start(OTHER_TOKEN, host="mlbox")["run"]["id"]
        self.store.compute_create_run("other", ["x"], cores=64, queue_until=self.clock() + 60, clock=self.clock)
        status, pool = self.call("GET", "/pool")
        self.assertEqual(status, 200)
        not_now = {"disabled_reason": "", "busy": False, "busy_reason": "", "high_pressure": compute.HIGH_PRESSURE,
                   "over_pressure": False,
                   # Neither runner says how many cores other work is using: not known, and no limit.
                   "host_cores": None, "cores_in_use_elsewhere": None, "idle_cores": None}
        self.assertEqual(pool, {"queue": 1, "exclusive_labels": [], "high_pressure": compute.HIGH_PRESSURE,
                                "idle_slack": compute.IDLE_SLACK, "hosts": [
            {"name": "mediahost", "labels": ["dotnet8"], "cores": 8, "free_cores": 8, "memory_mb": 64000,
             "pressure": None, "running": 0, "exclusive": False, "max_runs": 2, "max_run_cpus": 4.0,
             "max_run_memory_bytes": 8 << 30, "enabled": True, "live": True, "runner_version": "0.1", "disk": {},
             "warm_slots": False, **not_now},
            {"name": "mlbox", "labels": ["python"], "cores": 16, "free_cores": 12, "memory_mb": 64000,
             "pressure": 2.5, "running": 1, "exclusive": False, "max_runs": None, "max_run_cpus": None,
             "max_run_memory_bytes": None, "enabled": True, "live": True, "runner_version": "0.1",
             "disk": {"warm_bytes": 5, "cache_bytes": 6}, "warm_slots": False, **not_now}]})
        self.assertNotIn(theirs, json.dumps(pool))


class SecretTests(RouterCase):
    def test_no_secret_and_no_ticket_leaves_except_in_the_two_answers_that_issue_one(self):
        errors, records = io.StringIO(), []
        handler = logging.Handler()
        handler.emit = records.append
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        answers = []

        def call(method, path, body=None, token=TOKEN):
            status, headers, payload = self.call(method, path, body, token=token, raw=True)
            answers.append((method, path, status, json.dumps(headers) + payload.decode()))
            return status, json.loads(payload or b"null")

        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(errors):
            call("POST", "/hosts/register", {"labels": [], "cores": 4, "memory_mb": 1, "version": "0.1",
                                             "data_url": "http://mlbox.lan:8787"}, MLBOX_TOKEN)
            _, made = call("POST", "/runs", {"request": self.request()})
            run_id, issued = made["run"]["id"], made["ticket"]
            call("POST", "/hosts/heartbeat", {"pressure": 1, "running_runs": [run_id]}, MLBOX_TOKEN)
            call("GET", f"/runs/{run_id}")
            call("GET", "/runs")
            call("GET", "/pool")
            call("GET", f"/runs/{run_id}", token=OTHER_TOKEN)
            _, again = call("POST", f"/runs/{run_id}/ticket")                            # 200: the second ticket
            call("POST", f"/runs/{run_id}/ticket", token=OTHER_TOKEN)                    # 404
            call("POST", f"/runs/{run_id}/ticket", {"ticket": issued})                   # 400
            call("GET", f"/runs/{run_id}")
            call("GET", "/runs")
            call("POST", "/runs", {"request": self.request(), "wait": 2})                # no host: 503
            call("POST", "/runs", {"request": self.request(image="evil")})               # 403
            call("POST", "/runs", {"request": {"command": ["x"], "cpus": float("nan")}})  # 400
            call("POST", "/runs", {"request": self.request(), "ticket": issued})         # 400
            call("POST", f"/runs/{run_id}/stop", {})
            call("POST", "/hosts/heartbeat", {"pressure": 1, "running_runs": [run_id]}, MLBOX_TOKEN)
            call("POST", f"/runs/{run_id}/result", {"state": "cancelled"}, MLBOX_TOKEN)
            call("POST", f"/runs/{run_id}/result", {"state": "bogus"}, MLBOX_TOKEN)
            call("POST", "/hosts/register", {"labels": [], "cores": 4, "memory_mb": 1, "version": "0.1",
                                             "data_url": f"http://{MLBOX_SECRET}@x:1"}, MLBOX_TOKEN)
            call("GET", f"/runs/{run_id}")
            self.clock.at += 1
            _, last = call("POST", f"/runs/{run_id}/ticket")                             # 200 for an ended run
        self.assertEqual([status for _, _, status, _ in answers],
                         [200, 201, 200, 200, 200, 200, 404, 200, 404, 400, 200, 200, 503, 403, 400, 400, 200,
                          200, 200, 400, 400, 200, 200])
        with_ticket = [index for index, (_, _, _, text) in enumerate(answers) if '"ticket' in text]
        self.assertEqual(with_ticket, [1, 7, 22])
        self.assertEqual([answers[index][:2] for index in with_ticket],
                         [("POST", "/runs"), ("POST", f"/runs/{run_id}/ticket"), ("POST", f"/runs/{run_id}/ticket")])
        again, last = again["ticket"], last["ticket"]
        self.assertEqual(len({issued, again, last}), 3)
        signatures = [text.rsplit(".", 1)[1] for text in (issued, again, last)]
        everything = "".join(text for index, (_, _, _, text) in enumerate(answers) if index not in with_ticket)
        logged = errors.getvalue() + "".join(record.getMessage() for record in records)
        for secret in (MLBOX_SECRET, MEDIABOX_SECRET, issued, again, last, *signatures, MLBOX_TOKEN, TOKEN):
            self.assertNotIn(secret, everything)
            self.assertNotIn(secret, logged)
        for index in with_ticket:
            self.assertNotIn(MLBOX_SECRET, answers[index][3])
            self.assertEqual(answers[index][3].count('"ticket"'), 1)
        self.assertNotIn(MLBOX_SECRET, repr(self.cfg))
        # The ticket is not kept: nothing in the database holds it or the secret.
        stored = Path(self.dir.name, "m.db").read_bytes()
        for secret in (MLBOX_SECRET, issued, again, last, *signatures):
            self.assertNotIn(secret.encode(), stored)


class ServedTests(RouterCase):
    """Through the real listener: the server tells a queued request when its client has hung up."""

    def test_a_client_that_hangs_up_while_queued_is_noticed_by_the_server(self):
        self.register(cores=4)
        self.start()
        entered, released, finished = threading.Event(), threading.Event(), threading.Event()

        def pause(seconds):
            entered.set()
            released.wait(10)
            self.clock.at += seconds  # so a server that never notices still ends, at the 600 s

        queue = self.router._queue

        def queued(*args):
            try:
                return queue(*args)
            finally:
                finished.set()

        self.router.pause, self.router._queue = pause, queued
        ready = []
        threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
                         kwargs={"on_ready": ready.append}, daemon=True).start()
        while not ready:
            time.sleep(.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        body = json.dumps({"request": self.request(), "wait": 600}).encode()
        sock = socket.create_connection(("127.0.0.1", ready[0].server_port), timeout=10)
        sock.sendall(b"POST /api/v1/compute/runs HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                     b"Authorization: Bearer " + TOKEN.encode() + b"\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\n\r\n" + body)
        self.assertTrue(entered.wait(10))
        queued_run = self.store.compute_runs(states=("queued",))[0]["id"]
        sock.close()
        with contextlib.redirect_stderr(io.StringIO()):
            released.set()
            self.assertTrue(finished.wait(10))
        run = self.run_row(queued_run)
        self.assertEqual((run["state"], run["failure_reason"]), ("cancelled", "client went away while queued"))

    def test_a_served_request_gets_its_ticket(self):
        self.register()
        ready = []
        threading.Thread(target=server.serve, args=(self.app, "127.0.0.1", 0),
                         kwargs={"on_ready": ready.append}, daemon=True).start()
        while not ready:
            time.sleep(.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", ready[0].server_port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", BASE + "/runs", json.dumps({"request": self.request()}),
                     {"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})
        response = conn.getresponse()
        answer = json.loads(response.read())
        self.assertEqual(response.status, 201)
        runner_ticket.verify(MLBOX_SECRET, answer["ticket"], answer["run"]["id"], now=self.clock())


class NotNowTests(RouterCase):
    """A host that says it is busy with other work, or that the owner disabled, is sent no run
    (vap-oq6f.54, vap-oq6f.31). A busy host is waited for; a disabled one is not."""
    LOCK = "another process holds the lock file /home/bench/sundering-eval/lock"

    def host(self, name, **facts):
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python"],
                "cores": 16, "pressure": 1.0, **facts}

    def choose(self, hosts, **more):
        free = {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, now=self.clock(), **{"cores": 4, **more})
        return chosen and chosen["name"]

    def pool(self):
        return {host["name"]: host for host in self.call("GET", "/pool")[1]["hosts"]}

    def two(self):
        self.register(cores=8)
        self.register(MEDIABOX_TOKEN, cores=8)
        self.beat(pressure=0.0)
        self.beat(MEDIABOX_TOKEN, pressure=5.0)

    def test_the_rule_on_the_pure_function(self):
        hosts = [self.host("a", pressure=0.0, busy=True, busy_reason=self.LOCK), self.host("b", pressure=9.0)]
        self.assertEqual(self.choose(hosts), "b")
        self.assertIsNone(self.choose(hosts[:1]))
        self.assertIsNone(self.choose(hosts, pinned="a"))          # a pin does not override the host's own word
        # A runner from before the key says nothing: its row has no such value, or none at all.
        self.assertEqual(self.choose([self.host("a", pressure=0.0, busy=False), self.host("b")]), "a")
        self.assertEqual(self.choose([self.host("a", pressure=0.0, busy=None), self.host("b")]), "a")
        self.assertEqual(self.choose([self.host("a", pressure=0.0), self.host("b")]), "a")

    def test_a_busy_host_is_sent_no_run_and_the_pool_says_why(self):
        self.two()
        self.beat(pressure=0.0, busy=True, busy_reason=self.LOCK)
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["busy"], host["busy_reason"]), (True, self.LOCK))
        for _ in range(2):
            self.assertEqual(self.start()["host"], "mediahost")      # mlbox has the lower pressure, and is busy
        pool = self.pool()
        self.assertEqual((pool["mlbox"]["busy"], pool["mlbox"]["busy_reason"], pool["mlbox"]["enabled"],
                          pool["mlbox"]["live"]), (True, self.LOCK, True, True))
        self.assertEqual((pool["mediahost"]["busy"], pool["mediahost"]["busy_reason"]), (False, ""))
        # Not "no host can take the run": the host is only busy now, so the run waits its wait out.
        status, answer = self.submit(wait=3)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0] * 3))
        self.beat(pressure=0.0, busy=False, busy_reason="")
        self.assertEqual(self.start()["host"], "mlbox")
        self.assertEqual((self.pool()["mlbox"]["busy"], self.pool()["mlbox"]["busy_reason"]), (False, ""))

    def test_a_run_waits_for_the_only_host_while_it_is_busy_and_starts_when_it_is_not(self):
        self.register(cores=8, busy=True, busy_reason=self.LOCK)     # said at registration too
        self.assertTrue(self.store.compute_host("mlbox")["busy"])
        beats = [lambda: self.beat(busy=True, busy_reason=self.LOCK)] * 2 + [lambda: self.beat(busy=False)]
        self.while_queued = lambda: beats.pop(0)() if beats else self.beat(busy=False)
        status, answer = self.submit(wait=30)
        self.assertEqual((status, answer["host"], self.pauses), (201, "mlbox", [1.0] * 3))

    def test_a_pinned_run_obeys_a_busy_host_and_a_disabled_one(self):
        self.two()
        self.beat(busy=True, busy_reason=self.LOCK)
        status, answer = self.submit(host="mlbox", wait=2)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0] * 2))
        self.beat(busy=False)
        self.store.compute_set_host_enabled("mlbox", False, "kept for the benchmark week")
        status, answer = self.submit(host="mlbox", wait=30)
        self.assertEqual((status, answer["reason"]), (503, "no host can take the run"))
        self.assertIn("mlbox is not an enabled pool host", answer["error"])
        self.assertEqual(self.pauses, [1.0] * 2)                    # answered at once: nothing to wait for

    def test_a_runner_that_does_not_say_is_not_busy_and_one_that_stops_saying_is_not_either(self):
        self.register()
        self.beat()
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["busy"], host["busy_reason"]), (False, ""))
        self.assertEqual(self.pool()["mlbox"]["busy"], False)
        self.assertEqual(self.start()["host"], "mlbox")
        self.beat(busy=True, busy_reason=self.LOCK)
        # The runner is replaced by an older one, whose heartbeats and registration have no such key.
        self.beat()
        self.assertEqual((self.store.compute_host("mlbox")["busy"], self.store.compute_host("mlbox")["busy_reason"]),
                         (False, ""))
        self.beat(busy=True, busy_reason=self.LOCK)
        self.register()
        self.assertFalse(self.store.compute_host("mlbox")["busy"])
        self.assertEqual(self.start()["host"], "mlbox")

    def test_a_reason_without_busy_is_not_kept(self):
        self.register()
        self.beat(busy=False, busy_reason="stale words")
        self.assertEqual(self.store.compute_host("mlbox")["busy_reason"], "")
        self.beat(busy=True)                                        # busy, and no reason given
        self.assertEqual((self.store.compute_host("mlbox")["busy"], self.store.compute_host("mlbox")["busy_reason"]),
                         (True, ""))

    def test_runs_already_on_a_host_that_becomes_busy_are_not_stopped(self):
        self.two()
        run_id = self.start(host="mlbox")["run"]["id"]
        self.assertEqual(self.beat(running=[run_id], busy=True, busy_reason=self.LOCK), {"stop": []})
        self.assertEqual(self.run_row(run_id)["state"], "running")
        self.assertEqual(self.report(run_id)[1]["state"], "finished")

    def test_the_owner_disables_a_host_and_enables_it_again(self):
        self.two()
        self.assertTrue(self.store.compute_set_host_enabled("mlbox", False, "benchmarks until Friday"))
        pool = self.pool()
        self.assertEqual((pool["mlbox"]["enabled"], pool["mlbox"]["disabled_reason"]),
                         (False, "benchmarks until Friday"))
        self.assertEqual((pool["mediahost"]["enabled"], pool["mediahost"]["disabled_reason"]), (True, ""))
        self.assertEqual(self.start()["host"], "mediahost")
        self.assertEqual(self.register()["enabled"], False)         # registering again does not undo it
        self.beat(pressure=0.0)
        self.assertEqual(self.start()["host"], "mediahost")
        self.assertTrue(self.store.compute_set_host_enabled("mlbox", True))
        self.assertEqual((self.pool()["mlbox"]["enabled"], self.pool()["mlbox"]["disabled_reason"]), (True, ""))
        self.assertEqual(self.start()["host"], "mlbox")

    def test_a_waiting_exclusive_run_does_not_hold_back_a_busy_host(self):
        self.app.cfg = dataclasses.replace(self.cfg, compute=dataclasses.replace(
            self.cfg.compute, exclusive_labels=("python",)))
        self.two()
        self.beat(busy=True, busy_reason=self.LOCK)
        holder = self.start(request=self.request(cpus=1))["run"]["id"]      # on mediahost, without the label
        self.assertEqual(self.run_row(holder)["host"], "mediahost")
        # An exclusive run waits for mediahost to empty; it must not "hold back" mlbox, which no
        # run can use anyway, and leave mediahost open to the runs behind it.
        waiting = self.store.compute_create_run("other", ["x"], cores=4, labels=["python"],
                                                queue_until=self.clock() + 60, clock=self.clock)
        self.assertEqual(self.submit(request=self.request(cpus=1))[0], 503)
        self.assertEqual(self.run_row(waiting)["state"], "queued")


class PressureTests(RouterCase):
    """A host whose CPU pressure is above the threshold is not chosen (vap-oq6f.32): the run goes
    to a host below it, or waits as for a full pool."""

    def host(self, name, pressure, **facts):
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python"],
                "cores": 16, "pressure": pressure, **facts}

    def choose(self, hosts, **more):
        free = {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, now=self.clock(), **{"cores": 4, **more})
        return chosen and chosen["name"]

    def with_compute(self, **changes):
        self.app.cfg = dataclasses.replace(self.cfg, compute=dataclasses.replace(self.cfg.compute, **changes))

    def test_the_default_threshold_is_twenty_percent(self):
        self.assertEqual((compute.HIGH_PRESSURE, ComputeConfig().high_pressure), (20.0, 20.0))

    def test_the_rule_on_the_pure_function(self):
        self.assertEqual(self.choose([self.host("a", 20.5), self.host("b", 19.0)]), "b")
        self.assertEqual(self.choose([self.host("a", 20.0), self.host("b", 20.1)]), "a")    # at it is not above it
        self.assertIsNone(self.choose([self.host("a", 20.1), self.host("b", 99.0)]))        # all above: none
        self.assertIsNone(self.choose([self.host("a", 20.1)]))
        # A kernel that reports no pressure is not known to be busy.
        self.assertEqual(self.choose([self.host("a", 30.0), self.host("b", None)]), "b")
        # The threshold is the caller's, for the whole pool or for one host.
        self.assertEqual(self.choose([self.host("a", 30.0), self.host("b", 45.0)], high=40.0), "a")
        self.assertIsNone(self.choose([self.host("a", 30.0)], high=10.0))
        self.assertEqual(self.choose([self.host("a", 30.0), self.host("b", 45.0)], highs={"b": 50.0}), "b")
        self.assertEqual(self.choose([self.host("a", 5.0), self.host("b", 4.0)], highs={"b": 3.0}), "a")

    def test_a_pinned_run_does_not_obey_the_threshold(self):
        hosts = [self.host("a", 0.0), self.host("b", 90.0)]
        self.assertEqual(self.choose(hosts, pinned="b"), "b")

    def test_with_one_host_above_it_the_run_goes_to_the_other(self):
        self.register(cores=8)
        self.register(MEDIABOX_TOKEN, cores=8)
        self.beat(pressure=20.5)
        self.beat(MEDIABOX_TOKEN, pressure=19.5)
        self.assertEqual([self.start()["host"] for _ in range(2)], ["mediahost"] * 2)
        # mediahost is full now. The run waits for it, and is not started on the loaded host.
        status, answer = self.submit(wait=2)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0] * 2))
        pool = {host["name"]: host for host in self.call("GET", "/pool")[1]["hosts"]}
        self.assertEqual((pool["mlbox"]["over_pressure"], pool["mediahost"]["over_pressure"]), (True, False))
        self.assertEqual(self.start(host="mlbox")["host"], "mlbox")     # pinned: taken

    def test_with_every_host_above_it_the_run_waits_as_for_a_full_pool(self):
        self.register()
        self.register(MEDIABOX_TOKEN)
        self.beat(pressure=35.0)
        self.beat(MEDIABOX_TOKEN, pressure=60.0)
        self.while_queued = lambda: (self.beat(pressure=35.0), self.beat(MEDIABOX_TOKEN, pressure=60.0))
        status, headers, payload = self.call("POST", "/runs", {"request": self.request(), "wait": 5}, raw=True)
        answer = json.loads(payload)
        self.assertEqual((status, answer["reason"], headers["Retry-After"], self.pauses),
                         (503, "no host free", "30", [1.0] * 5))
        self.assertEqual(self.run_row(answer["run"]["id"])["host"], "")
        # Without a wait it is answered at once, and still as a busy pool, not as a run nobody takes.
        status, answer = self.submit()
        self.assertEqual((status, answer["reason"]), (503, "no host free"))

    def test_a_waiting_run_starts_when_a_hosts_pressure_falls(self):
        self.register()
        beats = [lambda: self.beat(pressure=50.0)] * 3
        self.beat(pressure=50.0)
        self.while_queued = lambda: beats.pop(0)() if beats else self.beat(pressure=4.0)
        status, answer = self.submit(wait=30)
        self.assertEqual((status, answer["host"], self.pauses), (201, "mlbox", [1.0] * 4))

    def test_the_threshold_is_a_controller_setting_and_one_host_may_have_its_own(self):
        self.register()
        self.register(MEDIABOX_TOKEN)
        self.beat(pressure=30.0)
        self.beat(MEDIABOX_TOKEN, pressure=33.0)
        self.assertEqual(self.submit()[0], 503)
        self.with_compute(high_pressure=32.0)
        self.assertEqual(self.start()["host"], "mlbox")
        runners = (self.cfg.compute.runners[0], dataclasses.replace(self.cfg.compute.runners[1], high_pressure=50.0))
        self.with_compute(high_pressure=10.0, runners=runners)
        self.assertEqual(self.start()["host"], "mediahost")
        status, pool = self.call("GET", "/pool")
        self.assertEqual(pool["high_pressure"], 10.0)
        self.assertEqual({host["name"]: (host["high_pressure"], host["over_pressure"]) for host in pool["hosts"]},
                         {"mlbox": (10.0, True), "mediahost": (50.0, False)})

    def test_the_setting_is_read_from_the_configuration_file(self):
        base = {"contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None,
                              "modes": ["direct"]}], "password_scrypt": config.hash_password("pw")}
        runner = {"name": "mlbox", "token_sha256": sha(MLBOX_TOKEN), "ticket_secret": MLBOX_SECRET}
        path = Path(self.dir.name) / "config.json"

        def load(compute_settings):
            path.write_text(json.dumps({**base, "compute": compute_settings}))
            return config.load(path).compute

        self.assertEqual(load({}).high_pressure, 20.0)
        self.assertEqual(load({"runners": [runner]}).runners[0].high_pressure, None)
        found = load({"high_pressure": 35, "runners": [{**runner, "high_pressure": 12.5}]})
        self.assertEqual((found.high_pressure, found.runners[0].high_pressure), (35.0, 12.5))
        self.assertEqual(load({"high_pressure": 100}).high_pressure, 100.0)     # never above it: the rule is off
        for bad in ({"high_pressure": -1}, {"high_pressure": 101}, {"high_pressure": "20"},
                    {"high_pressure": True}, {"high_pressure": None}, {"high_pressure": float("nan")},
                    {"runners": [{**runner, "high_pressure": -0.5}]}, {"runners": [{**runner, "high_pressure": 200}]},
                    {"runners": [{**runner, "high_pressure": "low"}]}, {"runners": [{**runner, "high_pressure": False}]}):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError):
                    load(bad)


class IdleCoreTests(RouterCase):
    """A run of N cores is given only to a host with N cores idle (vap-oq6f.58): all the host's
    cores, less those in use by work Vapula did not start, less those of the pool runs it has.
    CPU pressure does not say this: ten threads on twelve cores wait for nothing."""

    def host(self, name, **facts):
        return {"name": name, "enabled": True, "last_heartbeat_at": self.clock(), "labels": ["python"],
                "cores": 12, "pressure": 0.0, **facts}

    def choose(self, hosts, free=None, **more):
        free = free or {host["name"]: host["cores"] for host in hosts}
        chosen = compute.choose_host(hosts, free, now=self.clock(), **{"cores": 4, **more})
        return chosen and chosen["name"]

    def pool(self):
        return {host["name"]: host for host in self.call("GET", "/pool")[1]["hosts"]}

    def mlbox(self, in_use, **more):
        """mlbox heartbeats as on 2026-11-15: twelve cores, next to no pressure, *in_use* cores busy."""
        return self.beat(pressure=0.45, host_cores=12, cores_in_use_elsewhere=in_use, **more)

    def two(self):
        self.register(cores=12)
        self.register(MEDIABOX_TOKEN, cores=16)
        self.mlbox(0.0)
        self.beat(MEDIABOX_TOKEN, pressure=3.0, host_cores=16, cores_in_use_elsewhere=0.0)

    def test_the_rule_on_the_pure_function(self):
        used = self.host("a", host_cores=12, cores_in_use_elsewhere=10.0)
        free = self.host("b", pressure=9.0, cores=16, host_cores=16, cores_in_use_elsewhere=1.0)
        self.assertEqual(self.choose([used, free]), "b")       # a has the lower pressure, and no room
        self.assertIsNone(self.choose([used]))
        self.assertEqual(self.choose([used], cores=2), "a")    # two cores are idle there
        self.assertIsNone(self.choose([used], cores=3))
        # The cores of the pool runs the host already has are not idle either.
        some = self.host("a", host_cores=12, cores_in_use_elsewhere=4.0)
        self.assertEqual(self.choose([some], free={"a": 8}), "a")      # 12 - 4 - 4 = 4
        self.assertIsNone(self.choose([some], free={"a": 4}))           # 12 - 4 - 8 = 0, though the pool has 4 left
        # Other work of under half a core is the system's own noise, and keeps no run out.
        self.assertEqual(self.choose([self.host("a", host_cores=12, cores_in_use_elsewhere=8.5)]), "a")
        self.assertIsNone(self.choose([self.host("a", host_cores=12, cores_in_use_elsewhere=8.51)]))
        # It is the host's cores that count, not the fewer it gives the pool.
        self.assertEqual(self.choose([self.host("a", cores=8, host_cores=32, cores_in_use_elsewhere=20.0)]), "a")
        self.assertIsNone(self.choose([self.host("a", cores=8, host_cores=32, cores_in_use_elsewhere=29.0)]))

    def test_a_runner_that_says_nothing_has_every_core_idle(self):
        # A runner from before the keys: its row has no such value, or none at all.
        for facts in ({}, {"host_cores": None, "cores_in_use_elsewhere": None},
                      {"host_cores": 12, "cores_in_use_elsewhere": None},      # no figure yet: a first sample
                      {"host_cores": None, "cores_in_use_elsewhere": 11.0}):
            with self.subTest(facts=facts):
                self.assertEqual(self.choose([self.host("a", **facts)]), "a")
                self.assertIsNone(compute.idle_cores(self.host("a", **facts)))
        self.assertEqual(compute.idle_cores(self.host("a", host_cores=12, cores_in_use_elsewhere=9.6)), 2.4)
        self.assertEqual(compute.idle_cores(self.host("a", host_cores=12, cores_in_use_elsewhere=9.6), 2), 0.4)
        self.assertEqual(compute.idle_cores(self.host("a", host_cores=12, cores_in_use_elsewhere=9.6), 4), 0.0)

    def test_a_pinned_run_obeys_it_on_the_pure_function(self):
        hosts = [self.host("a", host_cores=12, cores_in_use_elsewhere=10.0), self.host("b")]
        self.assertIsNone(self.choose(hosts, pinned="a"))
        self.assertEqual(self.choose(hosts, pinned="a", cores=2), "a")

    def test_a_host_whose_cores_are_in_use_is_passed_over_and_the_pool_says_why(self):
        self.two()
        self.mlbox(9.6)                     # ten threads of somebody's test run; pressure 0.45
        for _ in range(2):
            self.assertEqual(self.start()["host"], "mediahost")      # mlbox has the lower pressure, and no room
        pool = self.pool()
        self.assertEqual({key: pool["mlbox"][key] for key in ("cores", "free_cores", "host_cores",
                                                               "cores_in_use_elsewhere", "idle_cores",
                                                               "over_pressure", "busy")},
                         {"cores": 12, "free_cores": 12, "host_cores": 12, "cores_in_use_elsewhere": 9.6,
                          "idle_cores": 2.4, "over_pressure": False, "busy": False})
        self.assertEqual((pool["mediahost"]["host_cores"], pool["mediahost"]["cores_in_use_elsewhere"],
                          pool["mediahost"]["idle_cores"]), (16, 0.0, 8.0))
        self.assertEqual(self.call("GET", "/pool")[1]["idle_slack"], 0.5)
        # A run small enough for what is idle there is taken.
        self.assertEqual(self.start(request=self.request(cpus=2), host="mlbox")["host"], "mlbox")
        self.assertEqual(self.pool()["mlbox"]["idle_cores"], 0.4)

    def test_with_no_room_on_any_host_the_run_queues_for_the_wait_as_for_a_full_pool(self):
        self.register(cores=12)
        self.register(MEDIABOX_TOKEN, cores=16)
        beats = lambda: (self.mlbox(9.6), self.beat(MEDIABOX_TOKEN, host_cores=16, cores_in_use_elsewhere=13.0))  # noqa: E731
        beats()
        self.while_queued = beats
        status, headers, payload = self.call("POST", "/runs", {"request": self.request(), "wait": 5}, raw=True)
        answer = json.loads(payload)
        self.assertEqual((status, answer["reason"], headers["Retry-After"], self.pauses),
                         (503, "no host free", "30", [1.0] * 5))
        self.assertEqual(self.run_row(answer["run"]["id"])["host"], "")
        # Without a wait it is answered at once, and as a busy pool, not as a run nobody takes.
        status, answer = self.submit()
        self.assertEqual((status, answer["reason"]), (503, "no host free"))

    def test_a_waiting_run_starts_when_the_other_work_ends(self):
        self.register(cores=12)
        beats = [lambda: self.mlbox(9.6)] * 3
        self.mlbox(9.6)
        self.while_queued = lambda: beats.pop(0)() if beats else self.mlbox(0.3)
        status, answer = self.submit(wait=30)
        self.assertEqual((status, answer["host"], self.pauses), (201, "mlbox", [1.0] * 4))

    def test_a_pinned_run_waits_for_its_host_and_is_not_started_on_top_of_other_work(self):
        self.two()
        self.mlbox(9.6)
        self.while_queued = lambda: self.mlbox(9.6)
        status, answer = self.submit(host="mlbox", wait=2)
        self.assertEqual((status, answer["reason"], self.pauses), (503, "no host free", [1.0] * 2))
        self.assertEqual(self.run_row(answer["run"]["id"])["host"], "")
        self.mlbox(1.0)
        self.assertEqual(self.start(host="mlbox")["host"], "mlbox")

    def test_the_pool_runs_a_host_has_count_against_its_idle_cores(self):
        self.register(cores=12)             # every core is the pool's
        self.mlbox(3.6)
        first, second = self.start(), self.start()
        # 12 - 3.6 - 8 leaves 0.4: the pool has four cores free there, and the host has not.
        self.assertEqual((self.pool()["mlbox"]["free_cores"], self.pool()["mlbox"]["idle_cores"]), (4, 0.4))
        self.assertEqual(self.submit()[0], 503)
        # Queued runs are placed on paper with it too: the one ahead takes what comes free.
        self.report(first["run"]["id"])
        ahead = self.store.compute_create_run("other", ["x"], cores=4, queue_until=self.clock() + 60,
                                              clock=self.clock)
        self.assertEqual(self.submit()[0], 503)
        self.store.compute_end_run(ahead, "cancelled", clock=self.clock)
        self.assertEqual(self.start()["host"], "mlbox")
        self.assertEqual(self.run_row(second["run"]["id"])["state"], "running")     # no run was stopped for it

    def test_an_older_runner_says_nothing_and_is_given_runs_as_before(self):
        self.register()
        self.beat()
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["host_cores"], host["cores_in_use_elsewhere"]), (None, None))
        self.assertEqual((self.pool()["mlbox"]["idle_cores"], self.start()["host"]), (None, "mlbox"))
        self.mlbox(11.0)
        self.assertEqual(self.submit()[0], 503)
        # The runner is replaced by an older one: a heartbeat without the keys says nothing, and
        # what an earlier one said is not kept.
        self.beat()
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["host_cores"], host["cores_in_use_elsewhere"]), (None, None))
        self.assertEqual(self.start()["host"], "mlbox")
        self.mlbox(11.0)
        self.register()
        self.assertIsNone(self.store.compute_host("mlbox")["cores_in_use_elsewhere"])

    def test_a_registration_may_say_it_too(self):
        self.register(host_cores=12, cores_in_use_elsewhere=9.5)
        host = self.store.compute_host("mlbox")
        self.assertEqual((host["cores"], host["host_cores"], host["cores_in_use_elsewhere"]), (16, 12, 9.5))
        self.assertEqual(self.submit()[0], 503)
        self.register(host_cores=12)        # a runner that has just started: its cores, and no figure yet
        self.assertEqual(self.start()["host"], "mlbox")

    def test_malformed_figures_are_refused(self):
        self.register()
        good = {"labels": ["python"], "cores": 16, "memory_mb": 64000, "version": "0.1",
                "data_url": "http://mlbox.lan:8787"}
        for bad in ({"host_cores": 0}, {"host_cores": "12"}, {"host_cores": 1.5}, {"host_cores": True},
                    {"host_cores": 5000}, {"cores_in_use_elsewhere": -0.1}, {"cores_in_use_elsewhere": "9"},
                    {"cores_in_use_elsewhere": True}, {"cores_in_use_elsewhere": float("inf")},
                    {"cores_in_use_elsewhere": 5000}, {"idle_cores": 3}):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("POST", "/hosts/register", {**good, **bad}, token=MLBOX_TOKEN)[0], 400)
                self.assertEqual(self.call("POST", "/hosts/heartbeat", {"pressure": 0, "running_runs": [], **bad},
                                           token=MLBOX_TOKEN)[0], 400)
        self.assertEqual(self.store.compute_host("mlbox")["host_cores"], None)

    def test_a_database_from_before_the_columns_gains_them(self):
        path = Path(self.dir.name) / "old.db"
        old = Store(path, compute=True)
        old.compute_register_host("mlbox", labels=[], cores=4, memory_mb=1, runner_version="0", data_url="",
                                  clock=self.clock)
        old.close()
        import sqlite3
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE compute_hosts DROP COLUMN host_cores")
            db.execute("ALTER TABLE compute_hosts DROP COLUMN cores_in_use_elsewhere")
        again = Store(path, compute=True)
        self.addCleanup(again.close)
        host = again.compute_host("mlbox")
        self.assertEqual((host["host_cores"], host["cores_in_use_elsewhere"]), (None, None))
        self.assertTrue(again.compute_heartbeat("mlbox", pressure=0, running_runs=[], host_cores=12,
                                                cores_in_use_elsewhere=2.5, clock=self.clock))
        self.assertEqual(again.compute_host("mlbox")["cores_in_use_elsewhere"], 2.5)

    def test_sweep_deletes_ended_runs_older_than_retention_and_keeps_recent_or_live(self):
        self.register()
        old_id = self.start()["run"]["id"]
        self.store.compute_end_run(old_id, "finished", exit_status=0, clock=self.clock)
        self.clock.at += compute.RUN_RETENTION_SECONDS - 100
        self.beat()
        recent_id = self.start()["run"]["id"]
        self.store.compute_end_run(recent_id, "finished", exit_status=0, clock=self.clock)
        live_id = self.start()["run"]["id"]

        # Advance 200s: old_id is > RUN_RETENTION_SECONDS old, recent_id is 200s old, live_id is running.
        self.clock.at += 200
        # Keep heartbeat fresh so sweep does not mark live_id as runner-lost.
        self.beat()
        self.router.sweep()
        self.assertIsNone(self.store.compute_run(old_id))
        self.assertIsNotNone(self.store.compute_run(recent_id))
        self.assertIsNotNone(self.store.compute_run(live_id))

    def test_choose_host_ranks_most_idle_cores_ahead_of_lowest_pressure(self):
        self.register()
        self.register(MEDIABOX_TOKEN)
        self.beat(pressure=0.45, host_cores=12, cores_in_use_elsewhere=7.5)
        self.beat(token=MEDIABOX_TOKEN, pressure=3.0, host_cores=16, cores_in_use_elsewhere=0.0)
        hosts = self.store.compute_hosts()
        free = {h["name"]: h["cores"] for h in hosts}
        picked = compute.choose_host(hosts, free, cores=4, now=self.clock())
        self.assertEqual(picked["name"], "mediahost")

    def test_continue_preserves_original_queued_at_across_wait_spans(self):
        self.register()
        self.beat(busy=True)
        status, first_body = self.submit(wait=1)
        self.assertEqual(status, 503, first_body)
        first_id = first_body["run"]["id"]
        first_queued = first_body["run"]["queued_at"]

        self.clock.at += 10
        self.beat(busy=True)
        newer_id = self.store.compute_create_run("ancilla", ["true"], cores=4, clock=self.clock)
        self.clock.at += 10
        status, cont_body = self.submit(wait=1, **{"continue": first_id})
        self.assertEqual(status, 503, cont_body)
        self.assertEqual(cont_body["run"]["queued_at"], first_queued)
        self.assertLess(cont_body["run"]["queued_at"], self.store.compute_run(newer_id)["queued_at"])

    def test_queue_position_is_reported_in_view_and_no_host_free_503(self):
        self.register()
        self.beat(busy=True)
        # Keep mlbox busy so queued runs wait.
        first_id = self.store.compute_create_run("ancilla", ["true"], cores=4, clock=self.clock)
        self.clock.at += 1
        second_id = self.store.compute_create_run("ancilla", ["true"], cores=4, clock=self.clock)
        self.assertEqual(self.router.view(self.store.compute_run(first_id))["queue_position"], 1)
        self.assertEqual(self.router.view(self.store.compute_run(second_id))["queue_position"], 2)

        # POST /runs with wait=1 returns 503 no host free with queue_position=3 while the two above are queued.
        status, body = self.submit(wait=1)
        self.assertEqual(status, 503, body)
        self.assertEqual(body["reason"], compute.NO_HOST)
        self.assertEqual(body["queue_position"], 3)


class PoolManageTests(RouterCase):
    def _grant_manage(self, enabled=True):
        clients = tuple(
            dataclasses.replace(c, may_manage_compute=enabled) if c.name == "ancilla" else c
            for c in self.cfg.api_clients
        )
        self.cfg = dataclasses.replace(self.cfg, api_clients=clients)
        self.app.cfg = self.cfg

    def test_disable_and_enable_require_may_manage_compute(self):
        self.register()
        # Plain may_run_compute client is refused with 403.
        status, body = self.call("POST", "/hosts/mlbox/disable", {"reason": "maintenance"})
        self.assertEqual(status, 403, body)
        self.assertIn("may_manage_compute", body["error"])
        # Grant may_manage_compute: disable and enable succeed.
        self._grant_manage(True)
        status, body = self.call("POST", "/hosts/mlbox/disable", {"reason": "maintenance"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"host": "mlbox", "enabled": False, "disabled_reason": "maintenance"})
        pool = self.call("GET", "/pool")[1]
        self.assertEqual(pool["hosts"][0]["enabled"], False)
        self.assertEqual(pool["hosts"][0]["disabled_reason"], "maintenance")

        status, body = self.call("POST", "/hosts/mlbox/enable", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"host": "mlbox", "enabled": True, "disabled_reason": ""})
        pool = self.call("GET", "/pool")[1]
        self.assertEqual(pool["hosts"][0]["enabled"], True)
        self.assertEqual(pool["hosts"][0]["disabled_reason"], "")

        # Unknown host -> 404.
        status, body = self.call("POST", "/hosts/no-such-host/disable", {})
        self.assertEqual(status, 404, body)

    def test_disable_route_is_hidden_when_compute_is_off(self):
        self._grant_manage(True)
        self.cfg = dataclasses.replace(self.cfg, compute=dataclasses.replace(self.cfg.compute, enabled=False))
        self.app.cfg = self.cfg
        status, _body = self.call("POST", "/hosts/mlbox/disable", {})
        self.assertEqual(status, 404)

    def test_pool_cli_list_disable_enable(self):
        import io
        from contextlib import redirect_stdout
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        from unittest.mock import patch

        loader = SourceFileLoader("vapula_cli_pool_test", str(ROOT / "bin" / "vapula"))
        spec = spec_from_loader("vapula_cli_pool_test", loader)
        cli = module_from_spec(spec)
        loader.exec_module(cli)

        self.register()
        self._grant_manage(True)

        def fake_get(path, query=None):
            status, body = self.call("GET", "/" + path.removeprefix("compute/"))
            assert status == 200, body
            return body

        def fake_post(path, payload=None):
            status, body = self.call("POST", "/" + path.removeprefix("compute/"), payload)
            assert status == 200, body
            return body

        with patch.object(cli, "get", side_effect=fake_get), patch.object(cli, "post", side_effect=fake_post):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["pool", "list"]), 0)
            self.assertIn("mlbox", buf.getvalue())
            self.assertIn("ready", buf.getvalue())

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["pool", "disable", "mlbox", "--reason", "bios update"]), 0)
            self.assertIn("mlbox: disabled (bios update)", buf.getvalue())

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["pool", "enable", "mlbox"]), 0)
            self.assertIn("mlbox: enabled", buf.getvalue())


class DocsTests(unittest.TestCase):
    def test_every_route_is_documented_under_the_experimental_heading(self):
        text = (ROOT / "controller" / "docs" / "job-api.md").read_text()
        start = text.index("## Compute offload (experimental)")
        section = text[start:]
        self.assertNotIn("\n## ", section[1:])  # the last section, so the rest of the page does not name it
        for route in ("POST /api/v1/compute/runs", "POST /api/v1/compute/runs/by-reference",
                      "GET /api/v1/compute/runs/{id}",
                      "POST /api/v1/compute/runs/{id}/stop", "POST /api/v1/compute/runs/{id}/ticket",
                      "GET /api/v1/compute/runs",
                      "GET /api/v1/compute/pool", "POST /api/v1/compute/hosts/register",
                      "POST /api/v1/compute/hosts/heartbeat", "POST /api/v1/compute/runs/{id}/result"):
            self.assertIn(route, section)
        self.assertEqual(len(re.findall(r"/api/v1/compute", text[:start])), 0)


if __name__ == "__main__":
    unittest.main()
