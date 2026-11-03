"""Controller-only admin protocol for the credential broker.

The socket is created mode 0600 by the broker's own user and is never mounted
into a container, so only the host controller can mint or revoke grants.
"""

from __future__ import annotations

import json
import os
import socketserver
from pathlib import Path
from urllib.parse import urlsplit

from broker.proxy import MODEL_PREFIXES, upstream_connection, upstream_headers
from fleet.subscription import redact

MODELS_PATH = "/v1/models?limit=100"
# The list the Codex CLI reads with a ChatGPT login. The backend hides models
# from clients older than they need, so the version is any current one.
CODEX_MODELS_URL = "https://chatgpt.com/backend-api/codex/models?client_version=1.0.0"
MODELS_TIMEOUT = 10
MAX_LISTING = 1_000_000  # bytes; a model list is a few KB


def list_models(provider, credentials, upstream) -> dict:
    """The vendor's model list for *provider*, trimmed to what the proxy allows.

    Claude's comes through the upstream (Anthropic's /v1/models); codex's
    straight from the ChatGPT backend, which Headroom does not route.
    Only ids and display names leave here: never headers, tokens or the raw reply.
    """
    if provider not in ("claude", "codex"):
        return {"ok": False, "error": "models are only listed for claude and codex"}
    if provider == "codex":
        target = urlsplit(CODEX_MODELS_URL)
        path = target.path + (f"?{target.query}" if target.query else "")
    else:
        target, path = urlsplit(upstream or ""), MODELS_PATH
    if not target.hostname:
        return {"ok": False, "error": "no upstream configured"}

    def get():
        headers, sent = upstream_headers(credentials, provider)
        if provider == "claude":
            headers["anthropic-version"] = "2023-06-01"
        connection = upstream_connection(target, MODELS_TIMEOUT)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            return response.status, response.read(MAX_LISTING + 1), sent
        finally:
            connection.close()

    status, body, sent = get()
    if status == 401:
        credentials.refresh(provider, stale_token=sent)
        status, body, sent = get()
    if status != 200:
        return {"ok": False, "error": f"upstream returned {status}"}
    if len(body) > MAX_LISTING:
        return {"ok": False, "error": "model list reply too large"}
    try:
        items = json.loads(body).get("data" if provider == "claude" else "models")
    except (ValueError, AttributeError):
        items = None
    if not isinstance(items, list):
        return {"ok": False, "error": "no model list in the reply"}
    if provider == "codex":  # {slug, display_name, visibility}; "hide" marks models the CLI keeps off its picker
        items = [dict(item, id=item.get("slug")) for item in items
                 if isinstance(item, dict) and item.get("visibility") == "list"]
    models = [{"id": item["id"], "name": item["display_name"] if isinstance(item.get("display_name"), str)
               and item["display_name"] else item["id"]}
              for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
              and item["id"].startswith(MODEL_PREFIXES[provider])]
    return {"ok": True, "models": models}


def handle(request, grants, credentials, upstream=None) -> dict:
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
        if op == "forget-usage":
            credentials.forget_usage(request.get("provider"))
            return {"ok": True}
        if op == "models":
            return list_models(request.get("provider"), credentials, upstream)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - every request gets a reply
        return {"ok": False, "error": f"{exc.__class__.__name__}: {redact(exc)}"}
    return {"ok": False, "error": "unknown op"}


def serve(path: Path, grants, credentials, upstream=None) -> socketserver.ThreadingUnixStreamServer:
    path = Path(path)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            for line in self.rfile:
                try:
                    request = json.loads(line)
                except ValueError:
                    reply = {"ok": False, "error": "invalid JSON"}
                else:
                    reply = handle(request, grants, credentials, upstream)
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
