"""Worker-facing HTTP proxy: the only path from a worker to a subscription.

The worker's bearer token is looked up, never forwarded. Every allowed request
gets the provider's real OAuth header here, on the host, and is streamed back
unchanged while its vendor-reported usage is charged to the worker's grant.
"""

from __future__ import annotations

import http.client
import http.server
import json
import time
from urllib.parse import urlsplit

from broker.credentials import NeedsLogin
from broker.grants import Refused
from broker.meter import Meter

ROUTES = {
    "claude": {("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens")},
    "codex": {("POST", "/v1/responses")},
}
MODEL_PREFIXES = {
    "claude": ("claude-opus-", "claude-sonnet-", "claude-haiku-"),
    "codex": ("gpt-5",),
}
MAX_BODY = 4 * 1024 * 1024
OAUTH_BETA = "oauth-2025-04-20"
UPSTREAM_TIMEOUT = 1800
# Hop-by-hop, framing, and credential headers never cross the broker.
DROP_REQUEST = {"authorization", "x-api-key", "host", "content-length", "connection",
                "accept-encoding", "transfer-encoding", "keep-alive", "upgrade",
                "proxy-authorization", "te", "trailer"}
DROP_RESPONSE = {"content-length", "transfer-encoding", "connection", "content-encoding", "keep-alive"}


def _bearer(headers) -> str | None:
    value = headers.get("Authorization") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip() or None
    return headers.get("x-api-key") or None


def make_handler(grants, credentials, upstream: str, log=print):
    target = urlsplit(upstream)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _refuse(self, status: int, reason: str, grant=None) -> None:
            if grant is not None:
                grants.deny(grant)
            payload = json.dumps({"error": {"type": "fleet_broker", "message": reason}}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            log(json.dumps({"worker": grant.worker if grant else None, "path": urlsplit(self.path).path,
                            "status": status, "reason": reason}))

        def _upstream_headers(self, provider: str) -> dict[str, str]:
            headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP_REQUEST}
            headers.update(credentials.headers(provider))
            if provider == "claude":
                beta = next((k for k in headers if k.lower() == "anthropic-beta"), None)
                if beta is None:
                    headers["anthropic-beta"] = OAUTH_BETA
                elif OAUTH_BETA not in headers[beta]:
                    headers[beta] = f"{headers[beta]},{OAUTH_BETA}"
            return headers

        def _send_upstream(self, provider: str, body: bytes):
            headers = self._upstream_headers(provider)
            headers["Content-Length"] = str(len(body))
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=UPSTREAM_TIMEOUT)
            connection.request(self.command, self.path, body=body, headers=headers)
            return connection, connection.getresponse()

        def _handle(self) -> None:
            started = time.monotonic()
            try:
                grant = grants.check(_bearer(self.headers))
            except Refused as refusal:
                return self._refuse(refusal.status, refusal.reason)
            provider = grant.provider
            if self.headers.get("Upgrade"):
                return self._refuse(403, "protocol upgrade not allowed", grant)
            if (self.command, urlsplit(self.path).path) not in ROUTES[provider]:
                return self._refuse(403, "path not allowed", grant)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._refuse(403, "request body too large", grant)
            body = self.rfile.read(length) if length else b""
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                return self._refuse(403, "request body is not JSON", grant)
            model = parsed.get("model") if isinstance(parsed, dict) else None
            if not (isinstance(model, str) and model.startswith(MODEL_PREFIXES[provider])):
                return self._refuse(403, "model not allowed", grant)
            try:
                grants.admit(grant)
            except Refused as refusal:
                return self._refuse(refusal.status, refusal.reason, grant)
            status, charged = 0, (0, 0)
            try:
                try:
                    connection, response = self._send_upstream(provider, body)
                    if response.status == 401:
                        response.read()
                        connection.close()
                        credentials.refresh(provider)
                        connection, response = self._send_upstream(provider, body)
                except NeedsLogin:
                    return self._refuse(503, f"{provider} needs login", grant)
                status = response.status
                streaming = "text/event-stream" in (response.getheader("Content-Type") or "")
                meter = Meter(provider, streaming, Meter.max_tokens_from(provider, parsed))
                self.send_response(status)
                for key, value in response.getheaders():
                    if key.lower() not in DROP_RESPONSE:
                        self.send_header(key, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    while chunk := response.read1(65536):
                        if 200 <= status < 300:
                            meter.feed(chunk)
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                finally:
                    connection.close()
                    if 200 <= status < 300:
                        charged = meter.finish()
                        grants.charge(grant, *charged)
            finally:
                grants.finish(grant)
                log(json.dumps({"worker": grant.worker, "provider": provider,
                                "path": urlsplit(self.path).path, "status": status,
                                "input_tokens": charged[0], "output_tokens": charged[1],
                                "seconds": round(time.monotonic() - started, 3)}))

        do_POST = do_GET = do_PUT = do_DELETE = do_PATCH = _handle

        def log_message(self, *args):
            pass

    return Handler


def serve(address, handler) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(address, handler)
    server.daemon_threads = True
    return server
