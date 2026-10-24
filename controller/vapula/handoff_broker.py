"""Host-only Unix socket bridge from an isolated OpenCode session to HandoffRunner.

The OpenCode process sees the project read-only. This service is the only path
from its custom command tool to the host's durable writable runner.
"""

from __future__ import annotations

import argparse
import hmac
import http.server
import json
import os
from pathlib import Path
import socket
import socketserver
import sqlite3
import stat

from vapula.handoff_runner import HandoffRunner, RunnerError


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # Never log the bearer token or arbitrary command text.

    def _reply(self, code, value):
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _request(self):
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + self.server.token):
            self._reply(401, {"error": "unauthorized"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 2 or size > 16384:
                raise ValueError("invalid request size")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict) or set(data) - {"sessionId", "clientRef", "command"}:
                raise ValueError("invalid request")
            runner = self.server.runner
            runner.require_session(self.server.gate_id, data.get("sessionId"))
            ref = data.get("clientRef")
            if not isinstance(ref, str) or not ref:
                raise ValueError("invalid clientRef")
            if self.path == "/run" and self.command == "POST":
                command = data.get("command")
                if not isinstance(command, str) or not command or len(command) > 8192:
                    raise ValueError("invalid command")
                value = runner.admit(self.server.gate_id, ref, ["sh", "-lc", command])
            elif self.path == "/result" and self.command == "POST" and "command" not in data:
                value = runner.result(self.server.gate_id, ref)
            else:
                raise ValueError("unsupported request")
            self._reply(200, value)
        except (RunnerError, ValueError, OSError) as exc:
            self._reply(409, {"error": str(exc)})
        except sqlite3.Error as exc:
            # Another ledger writer outlasted the 30 s busy timeout. A request
            # that hits it never reached docker start: its reservation either
            # rolled back or stays, and /run deduplicates on clientRef. So 503
            # tells the client to ask again; 409 would end the tool call.
            busy = isinstance(exc, sqlite3.OperationalError) and (
                "locked" in str(exc) or "busy" in str(exc))
            if busy:
                self._reply(503, {"error": "runner ledger is busy; retry with the same clientRef"})
            else:
                self._reply(500, {"error": f"runner ledger failed: {exc}"})

    def do_POST(self):
        self._request()


def serve(ledger: str, gate_id: str, socket_path: str, token_file: str):
    token = Path(token_file).read_text().strip()
    if len(token) < 32:
        raise ValueError("broker token is too short")
    runner = HandoffRunner(ledger)
    path = Path(socket_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not stat.S_ISSOCK(path.stat().st_mode):
            raise ValueError("broker path is not a socket")
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.settimeout(1)
            probe.connect(str(path))
        except OSError:
            path.unlink()  # A dead broker leaves no admission authority.
        else:
            raise ValueError("broker already listening")
        finally:
            probe.close()
    with _Server(str(path), _Handler) as server:
        server.runner = runner
        server.gate_id = gate_id
        server.token = token
        os.chmod(path, 0o666)  # The bearer token, not local UID, grants one gate.
        try:
            server.serve_forever(poll_interval=.1)
        finally:
            path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("db", "id", "socket", "token-file"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    serve(args.db, args.id, args.socket, args.token_file)


if __name__ == "__main__":
    main()
