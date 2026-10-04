"""Controller-only admin protocol for the credential broker.

The socket is created mode 0600 by the broker's own user and is never mounted
into a container, so only the host controller can mint or revoke grants.
"""

from __future__ import annotations

import json
import os
import socketserver
from pathlib import Path

from fleet.subscription import redact


def handle(request, grants, credentials) -> dict:
    if not isinstance(request, dict):
        return {"ok": False, "error": "request must be an object"}
    op = request.get("op")
    try:
        if op == "register":
            provider = request.get("provider")
            if provider in ("claude", "codex") and credentials.state(provider) == "needs-login":
                return {"ok": False, "error": f"{provider} needs login"}
            token = grants.register(request.get("worker"), provider,
                                    request.get("token_budget"), request.get("deadline_seconds"))
            return {"ok": True, "token": token}
        if op == "revoke":
            return {"ok": True, "usage": grants.revoke(request.get("worker"))}
        if op == "usage":
            # Read-only: live grants' usage so far. Tokens never leave here.
            return {"ok": True, "grants": grants.live()}
        if op == "status":
            return {"ok": True, "providers": credentials.status()}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - every request gets a reply
        return {"ok": False, "error": f"{exc.__class__.__name__}: {redact(exc)}"}
    return {"ok": False, "error": "unknown op"}


def serve(path: Path, grants, credentials) -> socketserver.ThreadingUnixStreamServer:
    path = Path(path)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            for line in self.rfile:
                try:
                    request = json.loads(line)
                except ValueError:
                    reply = {"ok": False, "error": "invalid JSON"}
                else:
                    reply = handle(request, grants, credentials)
                self.wfile.write(json.dumps(reply).encode() + b"\n")
                self.wfile.flush()

    try:
        path.unlink()
    except FileNotFoundError:
        pass
    previous = os.umask(0o177)
    try:
        server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
    finally:
        os.umask(previous)
    os.chmod(path, 0o600)
    server.daemon_threads = True
    return server
