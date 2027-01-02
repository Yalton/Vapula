"""`vapula config show` prints the effective-configuration view (vap-ie0t)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "vapula"


def load_cli():
    loader = importlib.machinery.SourceFileLoader("vapula_cli", str(BIN))
    spec = importlib.util.spec_from_loader("vapula_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


VIEW = {
    "service": [{"key": "model_api_key", "value": "set", "source": "env VAPULA_MODEL_API_KEY"}],
    "limits": [{"key": "limits.ci_wait_timeout", "value": "40m", "source": "config.json", "note": "how long one check of a PR may run"}],
    "agents": [],
    "repo": {"repo": "org/app", "read": True,
             "values": [{"key": "verify_command", "value": "make check", "source": ".fleet.json"}]},
}


@pytest.fixture
def server(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps(VIEW).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("VAPULA_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    monkeypatch.setenv("VAPULA_TOKEN", "test-token")
    yield seen
    httpd.shutdown()


def test_config_show_prints_each_value_with_its_source(server, capsys):
    assert load_cli().main(["config", "show", "org/app"]) == 0
    out = capsys.readouterr().out
    assert server == [("/api/v1/config/effective?repo=org%2Fapp", "Bearer test-token")]
    assert "limits.ci_wait_timeout  40m  config.json  how long one check of a PR may run" in out
    assert "repository org/app" in out
    assert "verify_command  make check  .fleet.json" in out


def test_config_show_json_is_the_api_body(server, capsys):
    assert load_cli().main(["config", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == VIEW
    assert server[0][0] == "/api/v1/config/effective"
