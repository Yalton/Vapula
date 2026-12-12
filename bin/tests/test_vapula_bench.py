"""`vapula bench` starts benchmark runs and prints their results (vap-fl20)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "vapula"

RESULTS = {
    "runs": [{"run_id": "r1", "suite": "local-smoke", "configuration": "local-opencode", "release": "abc",
              "tasks": 1, "passed": 0, "failed": 1, "errors": 0, "queued": 0, "seconds": 300}],
    "results": [{"run_id": "r1", "task_id": "map-ri1j", "outcome": "failed", "verify_state": "passed",
                 "started_at": 100, "ended_at": 400, "model": "deep", "detail": "fail_to_pass still fails:\nboom"}],
}


def load_cli():
    loader = importlib.machinery.SourceFileLoader("vapula_cli", str(BIN))
    spec = importlib.util.spec_from_loader("vapula_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def server(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            seen.append(("GET", self.path, None))
            self._send(RESULTS)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            seen.append(("POST", self.path, body))
            self._send({"run_id": "r2", "suite": body["suite"], "configuration": body["configuration"], "tasks": 1})

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("VAPULA_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    monkeypatch.setenv("VAPULA_TOKEN", "test-token")
    yield seen
    httpd.shutdown()


def test_bench_start_queues_a_run(server, capsys):
    assert load_cli().main(["bench", "start", "local-smoke", "local-opencode"]) == 0
    assert server == [("POST", "/api/v1/bench/runs",
                       {"suite": "local-smoke", "configuration": "local-opencode", "allow_paid": False})]
    assert "run r2: 1 tasks of local-smoke queued on local-opencode" in capsys.readouterr().out


def test_bench_results_prints_each_task_of_a_run(server, capsys):
    assert load_cli().main(["bench", "results", "--run", "r1"]) == 0
    out = capsys.readouterr().out
    assert server[0][1] == "/api/v1/bench/runs?run=r1"
    assert "passed 0/1  failed 1" in out
    assert "map-ri1j  failed  verify passed  300s  model deep" in out
    assert "fail_to_pass still fails" in out
