"""Handoff brokers say why they did not start (vap-9uhd, vap-f11b); dropped calls repeat (vap-2d0d)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))

import httpx

from vapula import handoff_local, handoff_opencode, handoff_service


class SenderBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runner = SimpleNamespace(path=self.root / "ledger.sqlite")

    def test_a_socket_path_too_long_for_af_unix_is_refused_before_anything_starts(self):
        directory = self.root / ("d" * 120) / "cs-0123.broker"
        with patch.object(handoff_local.subprocess, "Popen") as popen, \
                self.assertRaisesRegex(RuntimeError, r"AF_UNIX allows at most 107"):
            handoff_local._broker(self.runner, "sender-x", directory)
        popen.assert_not_called()
        self.assertFalse(directory.exists())

    def test_a_broker_that_exits_is_reported_with_its_status_and_output(self):
        fake = self.root / "python"
        fake.write_text("#!/bin/sh\necho 'OSError: something broke' >&2\nexit 3\n")
        fake.chmod(0o755)
        directory = self.root / "cs-0123.broker"
        with patch.object(handoff_local.sys, "executable", str(fake)), \
                self.assertRaises(RuntimeError) as raised:
            handoff_local._broker(self.runner, "sender-x", directory)
        message = str(raised.exception)
        self.assertIn("sender broker exited with status 3", message)
        self.assertIn("OSError: something broke", message)
        log = directory.with_name(directory.name + ".log")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        # The broker directory is mounted into the sandbox; the log stays outside it.
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["token"])


class RecipientBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.handoff = object.__new__(handoff_service.LocalHandoff)
        self.handoff.runner = SimpleNamespace(path=self.root / "ledger.sqlite")
        self.handoff._brokers = {}
        self.addCleanup(self.handoff.close)

    def ensure(self, directory):
        directory.mkdir(parents=True)
        token_file = directory / "token"
        token_file.write_text("t" * 64)
        self.handoff._ensure_broker("gate-x", directory / "handoff.sock", token_file)

    def test_a_socket_path_too_long_for_af_unix_is_refused_before_anything_starts(self):
        directory = self.root / ("d" * 120) / "broker"
        with patch.object(handoff_service.subprocess, "Popen") as popen, \
                self.assertRaisesRegex(handoff_service.HandoffFailure, r"AF_UNIX allows at most 107"):
            self.ensure(directory)
        popen.assert_not_called()

    def test_a_broker_that_exits_is_reported_with_its_status_and_output(self):
        fake = self.root / "python"
        fake.write_text("#!/bin/sh\necho 'OSError: something broke' >&2\nexit 3\n")
        fake.chmod(0o755)
        directory = self.root / "dlg-0123" / "broker"
        with patch.object(handoff_service.sys, "executable", str(fake)), \
                self.assertRaises(handoff_service.HandoffFailure) as raised:
            self.ensure(directory)
        message = str(raised.exception)
        self.assertIn("recipient broker exited with status 3", message)
        self.assertIn("OSError: something broke", message)
        log = directory.with_name(directory.name + ".log")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        # The broker directory is mounted into the sandbox; the log stays outside it.
        self.assertEqual(sorted(path.name for path in directory.iterdir()), ["token"])


class DroppingServer:
    """A loopback HTTP server that closes the first *drops* connections without answering.

    The client sees exactly what a loaded host produced (vap-2d0d):
    httpx.RemoteProtocolError, "Server disconnected without sending a response".
    """

    def __init__(self, case, drops, answer):
        self.drops, self.requests = drops, []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                owner.requests.append((self.command, self.path, body))
                if owner.drops:
                    owner.drops -= 1
                    self.close_connection = True
                    return  # the socket closes with no status line
                status, payload = answer(self.command, self.path)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, args=(.05,), daemon=True).start()
        case.addCleanup(self.httpd.server_close)
        case.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"


class DroppedConnectionTests(unittest.TestCase):
    def setUp(self):
        for module in (handoff_local, handoff_opencode):
            delays = patch.object(module, "RETRY_DELAYS", (0, 0, 0))
            delays.start()
            self.addCleanup(delays.stop)

    def test_a_register_or_heartbeat_whose_connection_drops_once_is_sent_again(self):
        server = DroppingServer(self, 1, lambda *_: (200, {"ok": True}))
        response = handoff_local._post(server.url, "/api/v1/coordination/sessions/cs-1/heartbeat",
                                       headers={"Authorization": "Bearer t"}, json={"status": "working"})
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True}))
        self.assertEqual([path for _, path, _ in server.requests],
                         ["/api/v1/coordination/sessions/cs-1/heartbeat"] * 2)

    def test_a_server_that_keeps_dropping_fails_after_a_bounded_number_of_tries(self):
        server = DroppingServer(self, 99, lambda *_: (200, {}))
        with self.assertRaisesRegex(httpx.RemoteProtocolError, "without sending a response"):
            handoff_local._post(server.url, "/api/v1/coordination/sessions", headers={}, json={})
        self.assertEqual(len(server.requests), len(handoff_local.RETRY_DELAYS) + 1)

    def test_a_refused_connection_is_tried_again_and_an_http_error_is_not(self):
        server = DroppingServer(self, 0, lambda *_: (409, {"error": "replaced"}))
        self.assertEqual(handoff_local._post(server.url, "/x", headers={}, json={}).status_code, 409)
        self.assertEqual(len(server.requests), 1)
        port = server.httpd.server_port
        server.httpd.shutdown()
        server.httpd.server_close()
        with patch.object(handoff_local.time, "sleep") as slept, self.assertRaises(httpx.ConnectError):
            handoff_local._post(f"http://127.0.0.1:{port}", "/x", headers={}, json={})
        self.assertEqual(slept.call_count, len(handoff_local.RETRY_DELAYS))

    def test_binding_an_opencode_worker_survives_dropped_connections(self):
        def answer(method, path):
            if path.startswith("/api/session"):
                return 200, {"data": {"id": "ses-1", "location": {"directory": "/workspace"}}}
            return 200, {"data": [{"id": "vapula.coordination.server", "source": {"type": "file"},
                                   "state": {"status": "active"}}]}

        server = DroppingServer(self, 2, answer)
        bound = []
        runner = SimpleNamespace(session=lambda _gate: None, bind_session=lambda *a: bound.append(a))
        worker = SimpleNamespace(endpoint=server.url, password="p" * 32)
        self.assertEqual(asyncio.run(handoff_opencode.bind_worker(runner, "gate-x", worker)), "ses-1")
        self.assertEqual(bound, [("gate-x", "ses-1")])
        self.assertEqual([(method, path.split("?")[0]) for method, path, _ in server.requests],
                         [("POST", "/api/session")] * 3 + [("GET", "/api/plugin")])



class SourceBranchTests(unittest.TestCase):
    def test_the_sender_starts_from_the_integration_branch_unless_told_otherwise(self):
        client = MagicMock()
        settings = {"integration_branch": "integration"}
        self.assertEqual(handoff_local._source_branch(client, "o/r", settings), "integration")
        client.ensure_branch.assert_called_once_with("o/r", "integration")
        self.assertEqual(handoff_local._source_branch(client, "o/r", settings, "feature"), "feature")
        client.ensure_branch.assert_called_with("o/r", "feature")


from test_vapula_agents import LiveSettingsCase  # noqa: E402


class ConfigTests(LiveSettingsCase):
    def test_config_is_read_within_the_fleet_settings_as_the_service_reads_it(self):
        # An API client whose contacts are fleet agents: plain config.load() refused this (vap-y9ja).
        raw = json.loads(self.messenger.read_text())
        raw["api_clients"] = [{"name": "workstation", "token_sha256": "a" * 64, "contacts": ["local"],
                               "repos": ["o/*"]}]
        self.messenger.write_text(json.dumps(raw))
        config_file = Path(self.dir.name) / "handoff.json"
        config_file.write_text("{}")
        token = Path(self.dir.name) / "token"
        token.write_text("unknown-token")
        args = SimpleNamespace(handoff_config=str(config_file), principal_token_file=str(token),
                               receiver_principal="nobody")
        with self.assertRaisesRegex(RuntimeError, "lacks delegation authority"):
            handoff_local.run(args)


if __name__ == "__main__":
    unittest.main()
