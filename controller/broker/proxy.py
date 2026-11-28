"""Worker-facing HTTP proxy: the only path from a worker to a subscription.

The worker's bearer token is looked up, never forwarded. Every allowed request
gets the provider's real OAuth header here, on the host, and is streamed back
unchanged while its vendor-reported usage is charged to the worker's grant.
"""

from __future__ import annotations

import http.client
import http.server
import json
import math
import ssl
import time
from urllib.parse import urlsplit

from broker.credentials import NeedsLogin
from broker.grants import Refused
from broker.meter import CODEX_OUTPUT_ESTIMATE, Meter

ROUTES = {
    "claude": {("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens")},
    "codex": {("POST", "/v1/responses")},
}
# count_tokens is free at the vendor: metering and charging are skipped for
# it entirely (see _handle), rather than relying on the meter to compute a
# zero charge.
COUNT_TOKENS_PATH = "/v1/messages/count_tokens"
MODEL_PREFIXES = {
    "claude": ("claude-fable-", "claude-opus-", "claude-sonnet-", "claude-haiku-"),
    "codex": ("gpt-",),
}
MAX_BODY = 4 * 1024 * 1024
OAUTH_BETA = "oauth-2025-04-20"
UPSTREAM_TIMEOUT = 1800
# After a worker hangs up, upstream keeps generating (and billing). The proxy
# keeps reading so the vendor-reported usage is still charged, up to this much
# and for at most DRAIN_TIMEOUT seconds from the hang-up -- including time
# spent blocked in a read. A drain cut short is charged the meter's worst case.
DRAIN_LIMIT = 64 * 1024 * 1024
DRAIN_TIMEOUT = 300
# A worker socket that stalls this long while the broker reads its request,
# waits for its next keep-alive request, or writes to it is given up on. Its
# concurrency slot is taken before its body is read, so stalled uploads cannot
# hold more than MAX_CONCURRENT handler threads per grant.
CLIENT_TIMEOUT = 60
# TimeoutError covers a worker that stopped reading (or an upstream read that
# timed out mid-stream): either way the stream is abandoned without its
# terminal chunk and the request is charged what the meter can tell.
CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)

# Request headers are an allow-list, not a deny-list: only what a legitimate
# API client needs crosses the broker. Everything else -- Authorization,
# x-api-key, Cookie, Forwarded/X-Forwarded-*, X-Headroom-*, hop-by-hop and
# framing headers, and any worker-invented header -- is dropped by omission.
ALLOWED_REQUEST_HEADERS = {
    "content-type", "accept", "user-agent", "anthropic-version", "anthropic-beta",
    "anthropic-dangerous-direct-browser-access", "openai-beta", "originator",
    "session-id", "thread-id", "x-client-request-id",
}
ALLOWED_REQUEST_PREFIXES = ("x-stainless-", "x-claude-code-", "x-codex-")
# Response headers are an allow-list too: only what the vendor CLIs read
# (content type, request ids, retry hints, rate-limit and Codex usage
# headers) reaches a worker. Set-Cookie, vendor org/account ids, X-Headroom-*
# and framing headers are dropped by omission; the proxy re-frames the body.
ALLOWED_RESPONSE_HEADERS = {
    "content-type", "cache-control", "retry-after", "retry-after-ms", "x-should-retry",
    "request-id", "x-request-id", "openai-model", "openai-processing-ms", "openai-version",
    "x-models-etag", "x-reasoning-included",
}
ALLOWED_RESPONSE_PREFIXES = ("anthropic-ratelimit-", "x-ratelimit-", "x-codex-")


def _bearer(headers) -> str | None:
    value = headers.get("Authorization") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip() or None
    return headers.get("x-api-key") or None


def _allowed_request_header(name: str) -> bool:
    lowered = name.lower()
    return lowered in ALLOWED_REQUEST_HEADERS or lowered.startswith(ALLOWED_REQUEST_PREFIXES)


def _allowed_response_header(name: str) -> bool:
    lowered = name.lower()
    return lowered in ALLOWED_RESPONSE_HEADERS or lowered.startswith(ALLOWED_RESPONSE_PREFIXES)


def upstream_headers(credentials, provider: str, request_headers=()) -> tuple[dict[str, str], str]:
    """(headers for the vendor, the access token they carry).

    Shared by the worker proxy and the admin "models" op, so credential
    injection has one implementation. The token is remembered by the caller so
    a 401 refreshes only if no one else already has.
    """
    headers = {k: v for k, v in request_headers if _allowed_request_header(k)}
    injected = credentials.headers(provider)
    sent_token = injected.get("Authorization", "").removeprefix("Bearer ")
    # Credential headers injected here always win: a worker-supplied
    # header of the same name (in any case) can never coexist with,
    # let alone override, the real one.
    injected_lower = {k.lower() for k in injected}
    headers = {k: v for k, v in headers.items() if k.lower() not in injected_lower}
    headers.update(injected)
    if provider == "claude":
        beta = next((k for k in headers if k.lower() == "anthropic-beta"), None)
        if beta is None:
            headers["anthropic-beta"] = OAUTH_BETA
        elif OAUTH_BETA not in headers[beta]:
            headers[beta] = f"{headers[beta]},{OAUTH_BETA}"
    return headers, sent_token


def upstream_connection(target, timeout: float, ssl_context: ssl.SSLContext | None = None):
    """A connection to the parsed upstream URL *target*, honouring its scheme.

    https gets TLS with certificate and hostname verification, through the
    default context unless the caller supplies one (tests use a private CA).
    Shared by the worker proxy and the admin "models" op.
    """
    if target.scheme == "https":
        return http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout,
                                           context=ssl_context or ssl.create_default_context())
    if target.scheme == "http":
        return http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    raise ValueError(f"upstream must be an http:// or https:// URL, not {target.scheme or 'no'} scheme")


def _inject_budget_warning(provider: str, parsed: dict, spent: int, budget: int) -> bytes:
    """Append a one-time wrap-up notice to the outgoing provider request body (vap-w0w9)."""
    pct = min(99, int((spent * 100) // budget)) if budget else 100
    notice = (
        f"[Vapula broker budget notice: you have used {spent:,} of {budget:,} tokens (~{pct}%). "
        "Stop starting new work, commit/save your progress, write a concise partial summary and "
        "evidence of what is done and what remains, and finish now before the hard 429 budget "
        "limit stops this run.]"
    )
    updated = dict(parsed)
    if provider == "claude":
        system = updated.get("system")
        if isinstance(system, list):
            updated["system"] = [*system, {"type": "text", "text": notice}]
        elif isinstance(system, str) and system:
            updated["system"] = f"{system}\n\n{notice}"
        else:
            updated["system"] = notice
    elif provider == "codex":
        instructions = updated.get("instructions")
        if isinstance(instructions, str) and instructions:
            updated["instructions"] = f"{instructions}\n\n{notice}"
        else:
            updated["instructions"] = notice
    return json.dumps(updated).encode()


def make_handler(grants, credentials, upstream: str, log=print, ssl_context: ssl.SSLContext | None = None):
    target = urlsplit(upstream)
    # Checked once at start-up: a bad FLEET_BROKER_UPSTREAM stops the broker
    # with a clear error instead of failing every worker request with a 502.
    if target.scheme not in ("http", "https") or not target.hostname:
        raise ValueError(f"FLEET_BROKER_UPSTREAM must be an http:// or https:// URL with a host, got {upstream!r}")
    # One context for the life of the handler, so its CA store loads once.
    if target.scheme == "https" and ssl_context is None:
        ssl_context = ssl.create_default_context()

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = CLIENT_TIMEOUT

        def _refuse(self, status: int, reason: str, grant=None, deny: bool = True) -> None:
            if grant is not None and deny:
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
            headers, self._sent_token = upstream_headers(credentials, provider, self.headers.items())
            return headers

        def _send_upstream(self, provider: str, body: bytes, target_path: str):
            headers = self._upstream_headers(provider)
            headers["Content-Length"] = str(len(body))
            connection = upstream_connection(target, UPSTREAM_TIMEOUT, ssl_context)
            connection.request(self.command, target_path, body=body, headers=headers)
            # Kept for the drain's read timeout: getresponse() drops
            # connection.sock when upstream will close, but the response
            # keeps reading from this same socket.
            self._upstream_sock = connection.sock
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
            # Only accept an origin-form request-target ("/path[?query]").
            # Anything else -- absolute-form ("http://host/path", which a
            # naive urlsplit(self.path).path check would still resolve to a
            # route-looking path) or a protocol-relative/network-path
            # reference ("//host/path") -- gets refused outright, and the
            # target actually forwarded upstream is rebuilt from the parsed
            # path+query only, never the raw request-line text.
            if not self.path.startswith("/") or self.path.startswith("//"):
                return self._refuse(403, "invalid request target", grant)
            parts = urlsplit(self.path)
            target_path = parts.path + (f"?{parts.query}" if parts.query else "")
            if (self.command, parts.path) not in ROUTES[provider]:
                return self._refuse(403, "path not allowed", grant)
            if self.headers.get("Transfer-Encoding"):
                return self._refuse(403, "chunked request body not allowed", grant)
            raw_length = self.headers.get("Content-Length")
            try:
                length = int(raw_length) if raw_length is not None else 0
            except ValueError:
                return self._refuse(403, "invalid content-length", grant)
            if length < 0 or length > MAX_BODY:
                return self._refuse(403, "request body too large", grant)
            # The concurrency slot comes before the body is read: reading up
            # to MAX_BODY from a slow worker must count against its limit.
            try:
                grants.acquire(grant)
            except Refused as refusal:
                return self._refuse(refusal.status, refusal.reason, grant)
            status, charged = 0, (0, 0)
            reservation, forwarded = 0, False
            settled = False

            def settle() -> None:
                # Idempotent: the normal path settles before the terminal
                # chunk, and the outer finally only catches what it missed.
                nonlocal settled
                if not settled:
                    settled = True
                    grants.finish(grant, reservation)
            try:
                try:
                    body = self.rfile.read(length) if length else b""
                except OSError:  # stalled past CLIENT_TIMEOUT, or reset
                    body = b""
                if len(body) != length:
                    # The worker stalled or hung up mid-body: no one to answer.
                    self.close_connection = True
                    return
                try:
                    parsed = json.loads(body or b"{}")
                except ValueError:
                    return self._refuse(403, "request body is not JSON", grant)
                model = parsed.get("model") if isinstance(parsed, dict) else None
                if not (isinstance(model, str) and model.startswith(MODEL_PREFIXES[provider])):
                    return self._refuse(403, "model not allowed", grant)
                # count_tokens is free: no Meter is built, nothing is reserved and
                # nothing is ever charged for it, but everything else (admission,
                # header swap, streaming, the request count) proceeds as normal.
                free = parts.path == COUNT_TOKENS_PATH
                output_limit = Meter.max_tokens_from(provider, parsed)
                if provider == "claude" and not free and output_limit is None:
                    return self._refuse(403, "max_tokens required", grant)
                # Reserve the request's worst case -- the same input floor and
                # output limit the meter charges a truncated stream -- so that
                # concurrent requests cannot together overshoot the budget.
                need = 0 if free else (math.ceil(len(body) / 4) +
                                       (output_limit or CODEX_OUTPUT_ESTIMATE))
                try:
                    grants.reserve(grant, need)
                except Refused as refusal:
                    return self._refuse(refusal.status, refusal.reason, grant)
                reservation, forwarded = need, True
                warning = None if free else grants.consume_soft_warning(grant)
                if warning is not None and isinstance(parsed, dict):
                    body = _inject_budget_warning(provider, parsed, *warning)
                    log(json.dumps({"worker": grant.worker, "event": "soft_budget_warning",
                                    "spent": warning[0], "budget": warning[1]}))
                try:
                    connection, response = self._send_upstream(provider, body, target_path)
                    if response.status == 401:
                        response.read()
                        connection.close()
                        credentials.refresh(provider, stale_token=self._sent_token)
                        connection, response = self._send_upstream(provider, body, target_path)
                except NeedsLogin:
                    return self._refuse(503, f"{provider} needs login", grant)
                except (OSError, TimeoutError, http.client.HTTPException):
                    # Upstream refused/timed out, or the refresh call itself
                    # hit a network error -- not the worker's fault, so this
                    # doesn't count against them.
                    return self._refuse(502, "upstream unavailable", grant, deny=False)
                status = response.status
                ok = 200 <= status < 300
                streaming = "text/event-stream" in (response.getheader("Content-Type") or "")
                meter = None if free else Meter(provider, streaming, output_limit, len(body))
                charged_already = client_gone = False
                # Header sending and body streaming both live inside this
                # try/finally: a client that disconnects the instant upstream
                # accepted must still get charged for what upstream reports.
                # A disconnect does not stop the read either: upstream keeps
                # generating, so a 2xx response is drained (up to DRAIN_LIMIT
                # bytes or DRAIN_TIMEOUT) and its usage metered. The
                # charge lands and the reservation is released right after the
                # last upstream chunk is read but *before* the terminal
                # "0\r\n\r\n" is written, so both are in place before any
                # observer can see the response complete -- the worker's very
                # next request never meets this one's stale reservation.
                try:
                    try:
                        self.send_response(status)
                        for key, value in response.getheaders():
                            if _allowed_response_header(key):
                                self.send_header(key, value)
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                    except CLIENT_GONE:
                        client_gone = True
                    drained, drain_deadline = 0, None
                    while not (client_gone and not ok):
                        if client_gone:
                            # The drain clock starts at the hang-up and also
                            # bounds a read that blocks: its timeout raises
                            # TimeoutError, which ends the stream below.
                            if drain_deadline is None:
                                drain_deadline = time.monotonic() + DRAIN_TIMEOUT
                            remaining = drain_deadline - time.monotonic()
                            if drained >= DRAIN_LIMIT or remaining <= 0:
                                break
                            self._upstream_sock.settimeout(remaining)
                        chunk = response.read1(65536)
                        if not chunk:
                            break
                        if ok and meter is not None:
                            meter.feed(chunk)
                        if not client_gone:
                            try:
                                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                                self.wfile.flush()
                            except CLIENT_GONE:
                                client_gone = True
                            continue
                        drained += len(chunk)
                    if ok and meter is not None:
                        charged = meter.finish()
                        # Flagged before charging: a raise from charge() must
                        # not let the finally below charge a second time.
                        charged_already = True
                        grants.charge(grant, *charged)
                    settle()
                    if not client_gone:
                        self.wfile.write(b"0\r\n\r\n")
                except CLIENT_GONE:
                    client_gone = True
                finally:
                    if client_gone:
                        self.close_connection = True
                    connection.close()
                    if ok and meter is not None and not charged_already:
                        charged = meter.finish()
                        grants.charge(grant, *charged)
            finally:
                # Every path above (success, upstream error, 502, 503,
                # disconnect, exception) has settled by here, exactly once.
                settle()
                if forwarded:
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
