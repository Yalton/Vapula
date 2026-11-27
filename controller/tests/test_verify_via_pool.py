"""Tests for routing controller isolation.verify() through the compute pool (vap-oq6f.15)."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fleet import isolation  # noqa: E402
from vapula import compute, config  # noqa: E402
from vapula.store import Store  # noqa: E402


def _frame(kind: bytes, payload: bytes) -> bytes:
    return kind + len(payload).to_bytes(4, "big") + payload


class FakeRunnerServer:
    """Minimal HTTP server speaking the runner's 5-byte framed POST /v1/runs/{id} protocol."""

    def __init__(self, handler_fn):
        self.received = []
        received = self.received

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                received.append({"path": self.path, "headers": dict(self.headers), "size": len(body)})
                status, chunks = handler_fn(self.path, dict(self.headers), body)
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                payload = b"".join(chunks)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class VerifyViaPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "repo"
        self.ws.mkdir()
        (self.ws / "hello.txt").write_text("hi\n")
        self.db_path = Path(self.tmp.name) / "vapula.db"
        self.store = Store(self.db_path, compute=True)
        self.addCleanup(lambda: isolation.set_pool_verifier(None))

    def _make_router(self, *, enabled=True, runner_url="http://127.0.0.1:8787"):
        runner = config.ComputeRunner(name="box1", token_sha256="a" * 64, ticket_secret="s" * 40)
        comp = config.ComputeConfig(enabled=enabled, runners=(runner,), images=("run-python:local", "run-dotnet8:local"))
        cfg = type("Cfg", (), {"compute": comp})()
        router = compute.Router(lambda: cfg, self.store)
        if enabled:
            router.register(runner, {
                "cores": 4, "host_cores": 4, "memory_mb": 8192, "labels": ["linux", "python", "dotnet8"],
                "version": "1", "data_url": runner_url,
                "max_runs": 1, "max_run_cpus": 4, "max_run_memory_bytes": 4 * 1024 ** 3,
                "warm_slots": True,
            })
            router.heartbeat(runner, {"running_runs": [], "pressure": 0.0, "cores_in_use_elsewhere": 0.0})
        return router

    def test_flag_off_never_calls_pool_and_uses_local_verify(self):
        router = self._make_router(enabled=False)
        isolation.set_pool_verifier(router.verify_snapshot)
        with patch.object(router, "create") as create_mock, \
             patch.object(isolation, "stop_worker"), \
             patch.object(isolation.subprocess, "run") as run_mock:
            run_mock.return_value = type("Proc", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()
            passed, _detail, code, _digest = isolation.verify_with_status(self.ws, "echo hi")
        self.assertTrue(passed)
        self.assertEqual(code, 0)
        create_mock.assert_not_called()

    def test_flag_on_routes_clean_offline_verify_to_free_pool_host(self):
        srv = FakeRunnerServer(lambda path, headers, body: (
            200,
            [_frame(b"K", b""), _frame(b"O", b"42 passed in 0.1s\n"),
             _frame(b"X", json.dumps({"exit_code": 0, "timed_out": False}).encode())],
        ))
        self.addCleanup(srv.close)
        router = self._make_router(enabled=True, runner_url=srv.url)
        isolation.set_pool_verifier(router.verify_snapshot)

        with patch.object(isolation.subprocess, "run") as local_docker:
            passed, detail, code, digest = isolation.verify_with_status(self.ws, "pytest -q")

        self.assertTrue(passed)
        self.assertEqual(code, 0)
        self.assertIn("42 passed", detail)
        self.assertIsNotNone(digest)
        local_docker.assert_not_called()
        self.assertEqual(len(srv.received), 1)
        # Verify the signed request kept network="none", no caches, and no warm slot.
        import base64
        raw_req = srv.received[0]["headers"]["Vapula-Run"]
        padded = raw_req + "=" * (-len(raw_req) % 4)
        req_json = json.loads(base64.urlsafe_b64decode(padded))
        self.assertEqual(req_json["network"], "none")
        self.assertEqual(req_json["caches"], {})
        self.assertNotIn("warm", req_json)

    def test_pool_runner_error_falls_back_to_local_verify(self):
        srv = FakeRunnerServer(lambda path, headers, body: (
            200,
            [_frame(b"E", json.dumps({"error": "container image missing"}).encode())],
        ))
        self.addCleanup(srv.close)
        router = self._make_router(enabled=True, runner_url=srv.url)
        isolation.set_pool_verifier(router.verify_snapshot)

        with patch.object(isolation, "stop_worker"), \
             patch.object(isolation.subprocess, "run") as local_docker:
            local_docker.return_value = type("Proc", (), {"returncode": 0, "stdout": "local ok", "stderr": ""})()
            passed, _detail, code, _digest = isolation.verify_with_status(self.ws, "pytest -q")

        self.assertTrue(passed)
        self.assertEqual(code, 0)
        self.assertTrue(local_docker.called)

    def test_pool_timeout_is_reported_as_verify_timeout_not_fallback(self):
        srv = FakeRunnerServer(lambda path, headers, body: (
            200,
            [_frame(b"O", b"hanging...\n"),
             _frame(b"X", json.dumps({"exit_code": None, "timed_out": True}).encode())],
        ))
        self.addCleanup(srv.close)
        router = self._make_router(enabled=True, runner_url=srv.url)
        isolation.set_pool_verifier(router.verify_snapshot)

        with patch.object(isolation.subprocess, "run") as local_docker:
            passed, detail, code, digest = isolation.verify_with_status(self.ws, "sleep 99", timeout_seconds=5)

        self.assertFalse(passed)
        self.assertIsNone(code)
        self.assertIsNone(digest)
        self.assertIn("verification timed out", detail)
        local_docker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
