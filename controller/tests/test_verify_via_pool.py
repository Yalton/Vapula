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

    def _make_router(self, *, enabled=True, runner_url="http://127.0.0.1:8787", store=None):
        runner = config.ComputeRunner(name="box1", token_sha256="a" * 64, ticket_secret="s" * 40)
        comp = config.ComputeConfig(enabled=enabled, runners=(runner,), images=("run-python:local", "run-dotnet8:local"))
        cfg = type("Cfg", (), {"compute": comp})()
        router = compute.Router(lambda: cfg, store or self.store)
        if enabled:
            router.register(runner, {
                "cores": 4, "host_cores": 4, "memory_mb": 8192, "labels": ["linux", "python", "dotnet8"],
                "version": "1", "data_url": runner_url,
                "max_runs": 4, "max_run_cpus": 4, "max_run_memory_bytes": 4 * 1024 ** 3,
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

    def test_runner_exit_status_ok_passes_without_false_timeout(self):
        """Reproduces d-77c983cc7924: real runner sends exit_status/outcome, not exit_code/timed_out."""
        srv = FakeRunnerServer(lambda path, headers, body: (
            200,
            [_frame(b"O", b"Ran 40 tests in 0.005s\n\nOK\n"),
             _frame(b"X", json.dumps({"run_id": "r1", "state": "finished",
                                      "exit_status": 0, "outcome": "ok"}).encode())],
        ))
        self.addCleanup(srv.close)
        router = self._make_router(enabled=True, runner_url=srv.url)
        isolation.set_pool_verifier(router.verify_snapshot)

        with patch.object(isolation.subprocess, "run") as local_docker:
            passed, detail, code, digest = isolation.verify_with_status(self.ws, "python -m unittest discover")

        self.assertTrue(passed)
        self.assertEqual(code, 0)
        self.assertIn("Ran 40 tests", detail)
        self.assertNotIn("timed out", detail)
        self.assertIsNotNone(digest)
        local_docker.assert_not_called()

    def test_runner_outcome_timeout_is_reported_as_timeout(self):
        srv = FakeRunnerServer(lambda path, headers, body: (
            200,
            [_frame(b"O", b"still running...\n"),
             _frame(b"X", json.dumps({"run_id": "r2", "state": "finished",
                                      "exit_status": 124, "outcome": "timeout"}).encode())],
        ))
        self.addCleanup(srv.close)
        router = self._make_router(enabled=True, runner_url=srv.url)
        isolation.set_pool_verifier(router.verify_snapshot)

        passed, detail, code, digest = isolation.verify_with_status(self.ws, "pytest -q", timeout_seconds=10)
        self.assertFalse(passed)
        self.assertIsNone(code)
        self.assertIsNone(digest)
        self.assertIn("verification timed out after 10s", detail)

    def test_missing_python_module_is_classified_as_environment_fault(self):
        """Reproduces d-70412a9e1cea (yaml) and d-ec9982ca9bfb (fastapi)."""
        from fleet import recovery
        for pkg in ("yaml", "fastapi"):
            srv = FakeRunnerServer(lambda path, headers, body, p=pkg: (
                200,
                [_frame(b"O", f"E   ModuleNotFoundError: No module named '{p}'\n".encode()),
                 _frame(b"X", json.dumps({"run_id": "r3", "state": "finished",
                                          "exit_status": 2, "outcome": "nonzero"}).encode())],
            ))
            self.addCleanup(srv.close)
            sub_store = Store(Path(self.tmp.name) / f"vapula-{pkg}.db", compute=True)
            router = self._make_router(enabled=True, runner_url=srv.url, store=sub_store)
            isolation.set_pool_verifier(router.verify_snapshot)
            cand = recovery.Candidate(self.ws, "abc123", True, "changed")
            res = recovery.verify(cand, "pytest -q", capture_exit_code=True)
            self.assertFalse(res.passed)
            self.assertFalse(res.timed_out)
            self.assertEqual(res.exit_code, 2)
            self.assertEqual(res.environment_fault, f"missing Python package '{pkg}'")
            self.assertNotIn("timed out", res.detail)

    def test_run_toml_requires_and_timeout_are_honored_per_repo(self):
        """Reproduces d-ec9982ca9bfb/d-fa4dfb0b0205 per-repo timeout and run.toml requires."""
        from fleet import recovery
        (self.ws / ".vapula").mkdir(exist_ok=True)
        (self.ws / ".vapula" / "run.toml").write_text(
            'requires = ["dotnet8"]\ncpus = 2\ntimeout = 1200\n', encoding="utf-8"
        )
        self.assertEqual(recovery.run_toml_timeout(self.ws), 1200)

        srv = FakeRunnerServer(lambda path, headers, body: (
            200,
            [_frame(b"O", b"ok\n"),
             _frame(b"X", json.dumps({"exit_status": 0, "outcome": "ok"}).encode())],
        ))
        self.addCleanup(srv.close)
        router = self._make_router(enabled=True, runner_url=srv.url)
        isolation.set_pool_verifier(router.verify_snapshot)
        cand = recovery.Candidate(self.ws, "abc123", True, "changed")
        res = recovery.verify(cand, "dotnet test")
        self.assertTrue(res.passed)

        import base64
        raw_req = srv.received[0]["headers"]["Vapula-Run"]
        padded = raw_req + "=" * (-len(raw_req) % 4)
        req_json = json.loads(base64.urlsafe_b64decode(padded))
        self.assertEqual(req_json["image"], "run-dotnet8:local")
        self.assertEqual(req_json["cpus"], 2)
        self.assertEqual(req_json["timeout"], 1200)

    def test_engine_ends_environment_fault_as_failed_not_stalled(self):
        """An environment fault during verification ends the job as failed without retrying."""
        from fleet import recovery
        from vapula import engine
        eng = object.__new__(engine.Engine)
        eng._asked = {}
        eng.store = type("Store", (), {
            "update_attempt": lambda self, *a, **k: setattr(self, "attempt_update", (a, k)),
            "set_state": lambda self, *a, **k: setattr(self, "state_update", (a, k)),
        })()
        eng.beaded = lambda thread: False
        cand = recovery.Candidate(self.ws, "abc123", True, "changed")
        ver = recovery.Verification(False, "ModuleNotFoundError: No module named 'yaml'",
                                    exit_code=2, environment_fault="missing Python package 'yaml'")
        gated = eng._verified(cand, ("", None), ver, {"verify_command": "pytest -q"}, {"id": 1})
        self.assertEqual(gated.environment_fault, "missing Python package 'yaml'")
        self.assertIn("environment fault", gated.reason)
        self.assertIn("yaml", gated.reason)
        eng._fail_environment({"id": "d-test"}, {"id": 1, "bead_seq": 0, "finished_at": ""}, gated.reason)
        self.assertEqual(eng.store.state_update[0][1], "failed")
        self.assertIn("missing Python package 'yaml'", eng.store.state_update[0][2])


if __name__ == "__main__":
    unittest.main()
