"""Tests for the scanner's credential broker client."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from broker import admin, grants
from fleet import broker_client

WORKER = "fleet-worker-0123456789abcdef"


class FakeCredentials:
    def state(self, provider):
        return "ok"

    def status(self):
        return {"claude": {"state": "ok", "window": {"five_hour": 1.0, "seven_day": 2.0}, "detail": ""}}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "admin.sock"
        self.table = grants.GrantTable(Path(self.tempdir.name))
        server = admin.serve(self.path, self.table, FakeCredentials())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        patcher = patch.object(broker_client, "SOCKET", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_usage_reports_running_workers(self):
        broker_client.register(WORKER, "claude", 10, 60)
        self.assertEqual(broker_client.usage()[WORKER]["input_tokens"], 0)

    def test_register_revoke_status_round_trip(self):
        token = broker_client.register(WORKER, "claude", 10, 60)
        self.assertEqual(self.table.check(token).worker, WORKER)
        self.assertEqual(broker_client.revoke(WORKER)["worker"], WORKER)
        self.assertEqual(broker_client.status()["claude"]["window"]["seven_day"], 2.0)

    def test_refusal_is_a_runtime_error(self):
        with self.assertRaisesRegex(RuntimeError, "invalid worker name"):
            broker_client.register("bad", "claude", 10, 60)

    def test_models_round_trip_and_refusal(self):
        with patch.object(admin, "list_models", lambda p, c, u: {"ok": True, "models": [{"id": "a", "name": "A"}]}):
            self.assertEqual(broker_client.models(), [{"id": "a", "name": "A"}])
        with self.assertRaisesRegex(RuntimeError, "only listed for claude and codex"):
            broker_client.models("local")

    def test_missing_socket_is_broker_unavailable(self):
        with patch.object(broker_client, "SOCKET", Path(self.tempdir.name) / "missing.sock"):
            with self.assertRaises(broker_client.BrokerUnavailable):
                broker_client.status()

    def test_an_empty_reply_is_broker_unavailable(self):
        import socket
        path = Path(self.tempdir.name) / "mute.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(path))
        listener.listen(1)
        self.addCleanup(listener.close)
        def hang_up():
            connection, _ = listener.accept()
            connection.recv(4096)
            connection.close()
        threading.Thread(target=hang_up, daemon=True).start()
        with self.assertRaises(broker_client.BrokerUnavailable):
            broker_client.call({"op": "status"}, socket_path=path)

    def test_status_waits_longer_than_register(self):
        with patch.object(broker_client, "call", return_value={"providers": {}}) as call:
            broker_client.status()
        self.assertEqual(call.call_args.kwargs["timeout"], broker_client.STATUS_TIMEOUT)
        self.assertGreaterEqual(broker_client.STATUS_TIMEOUT, 8 * 15)

    def test_worker_env_is_for_claude_code_only(self):
        with patch.object(broker_client, "BROKER_URL", "http://172.17.0.1:8790"):
            self.assertEqual(broker_client.worker_env("claude", "t"), {
                "ANTHROPIC_BASE_URL": "http://172.17.0.1:8790", "ANTHROPIC_AUTH_TOKEN": "t"})
        # Codex takes its grant in its OpenCode configuration instead.
        with self.assertRaises(ValueError):
            broker_client.worker_env("codex", "t")


if __name__ == "__main__":
    unittest.main()
