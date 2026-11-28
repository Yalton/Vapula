"""End-to-end tests of the broker's worker-facing proxy against a fake upstream."""

from __future__ import annotations

import http.client
import http.server
import json
import math
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import credentials, grants, proxy

WORKER = "fleet-worker-0123456789abcdef"
# Bounds a wait that only a regression would exhaust. The drain tests order
# threads with events rather than racing the clock, so a loaded host never
# comes near it.
HANG_GUARD = 60
STREAM = (b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
          b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n'
          b'event: message_stop\ndata: {"type":"message_stop"}\n\n')


class FakeCredentials:
    def __init__(self):
        self.refreshed = 0
        self.stale_tokens = []
        self.login = True

    def headers(self, provider):
        if not self.login:
            raise credentials.NeedsLogin(provider)
        token = "real-access" if self.refreshed == 0 else "fresh-access"
        extra = {"ChatGPT-Account-Id": "acct"} if provider == "codex" else {}
        return {"Authorization": f"Bearer {token}", **extra}

    def refresh(self, provider, stale_token=None):
        self.stale_tokens.append(stale_token)
        self.refreshed += 1


_CERT_DIR = None


def self_signed_cert() -> Path:
    """A throwaway certificate+key PEM for 127.0.0.1, made once per run."""
    global _CERT_DIR
    if _CERT_DIR is None:
        _CERT_DIR = tempfile.TemporaryDirectory()
        pem = Path(_CERT_DIR.name) / "upstream.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(pem), "-out", str(pem)],
                       check=True, capture_output=True)
    return Path(_CERT_DIR.name) / "upstream.pem"


class ProxyTests(unittest.TestCase):
    # TlsProxyTests reruns every test here with the upstream behind TLS.
    TLS = False

    def setUp(self):
        self.seen = []
        self.upstream_status = [200]
        # When set, (payload, content_type) overrides the default STREAM /
        # error-JSON response on a 200 -- used by tests that need a specific
        # non-streaming upstream body (e.g. a count_tokens reply).
        self.upstream_response = None
        test = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                test.seen.append((self.path, dict(self.headers), body))
                status = test.upstream_status.pop(0) if len(test.upstream_status) > 1 else test.upstream_status[0]
                if test.upstream_response is not None and status == 200:
                    payload, content_type = test.upstream_response
                else:
                    payload = STREAM if status == 200 else b'{"error":"upstream"}'
                    content_type = "text/event-stream" if status == 200 else "application/json"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                for name, value in test.upstream_headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.upstream_headers = []
        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        scheme, client_context = "http", None
        if self.TLS:
            pem = self_signed_cert()
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(pem)
            self.upstream.socket = server_context.wrap_socket(self.upstream.socket, server_side=True)
            # Verification stays on: the proxy trusts only the test CA.
            scheme, client_context = "https", ssl.create_default_context(cafile=str(pem))
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        # Registered in this order so cleanups run LIFO: shutdown() (stop the
        # serve_forever loop) before server_close() (release the listening
        # socket), avoiding ResourceWarnings for unclosed sockets.
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.table = grants.GrantTable(Path(self.tempdir.name))
        self.creds = FakeCredentials()
        self.logs = []
        self.upstream_url = f"{scheme}://127.0.0.1:{self.upstream.server_address[1]}"
        handler = proxy.make_handler(self.table, self.creds, self.upstream_url, log=self.logs.append,
                                     ssl_context=client_context)
        self.server = proxy.serve(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.token = self.table.register(WORKER, "claude", 1000, 60)

    def request(self, path="/v1/messages?beta=true", body=None, token=None, method="POST", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        payload = json.dumps(body if body is not None else
                             {"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode()
        connection.request(method, path, body=payload, headers={
            "Authorization": f"Bearer {token or self.token}", "anthropic-beta": "claude-code-20250219",
            "Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def raw_exchange(self, request_line, extra_headers="", body=b"", timeout=10):
        """Send a literal HTTP/1.1 request over a raw socket.

        Used where http.client would normalize or reject the request target
        or headers we need to send exactly as written (e.g. absolute-form or
        protocol-relative request targets).
        """
        sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=timeout)
        self.addCleanup(sock.close)
        head = f"{request_line}\r\nHost: 127.0.0.1\r\n{extra_headers}Connection: close\r\n\r\n".encode()
        sock.sendall(head + body)
        response = http.client.HTTPResponse(sock)
        response.begin()
        status, data = response.status, response.read()
        response.close()
        return status, data

    def test_forwards_with_real_credentials_and_meters_usage(self):
        status, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM)
        path, headers, _ = self.seen[0]
        self.assertEqual(path, "/v1/messages?beta=true")
        self.assertEqual(headers["Authorization"], "Bearer real-access")
        self.assertEqual(headers["anthropic-beta"], "claude-code-20250219,oauth-2025-04-20")
        self.assertEqual(self.table.revoke(WORKER)["input_tokens"], 10)

    def test_soft_budget_warning_injects_once_and_hard_limit_still_returns_429(self):
        grant = self.table.check(self.token)
        # Charge to 85% of the 1000-token budget.
        self.table.charge(grant, 850, 0)
        # First request after crossing 85% gets the one-time wrap-up notice in system prompt.
        status, _ = self.request(body={"model": "claude-opus-5-5", "max_tokens": 64, "stream": True,
                                       "system": [{"type": "text", "text": "base"}]})
        self.assertEqual(status, 200)
        forwarded = json.loads(self.seen[-1][2])
        self.assertEqual(len(forwarded["system"]), 2)
        self.assertIn("Vapula broker budget notice", forwarded["system"][1]["text"])
        # Second request still under hard limit does NOT repeat the notice.
        status, _ = self.request(body={"model": "claude-opus-5-5", "max_tokens": 64, "stream": True,
                                       "system": [{"type": "text", "text": "base"}]})
        self.assertEqual(status, 200)
        forwarded2 = json.loads(self.seen[-1][2])
        self.assertEqual(forwarded2["system"], [{"type": "text", "text": "base"}])
        # Crossing the hard limit still refuses with 429.
        self.table.charge(grant, 200, 0)
        status, payload = self.request()
        self.assertEqual(status, 429)
        self.assertIn(b"budget exhausted", payload)

    def test_soft_budget_warning_injects_into_codex_instructions(self):
        token = self.table.register("fleet-worker-fedcba9876543210", "codex", 1_000_000, 60)
        grant = self.table.check(token)
        self.table.charge(grant, 850_000, 0)
        status, _ = self.request(path="/v1/responses", token=token,
                                 body={"model": "gpt-5.4", "instructions": "do work", "stream": True})
        self.assertEqual(status, 200)
        forwarded = json.loads(self.seen[-1][2])
        self.assertTrue(forwarded["instructions"].startswith("do work\n\n[Vapula broker budget notice:"))

    def test_every_claude_family_is_allowed(self):
        for model in ("claude-fable-5-1", "claude-sonnet-5-5", "claude-haiku-4-5-20251001"):
            with self.subTest(model=model):
                status, _ = self.request(body={"model": model, "max_tokens": 64, "stream": True})
                self.assertEqual(status, 200)

    def test_worker_token_never_reaches_upstream_or_logs(self):
        self.request()
        self.assertNotIn(self.token, json.dumps([dict(h) for _, h, _ in self.seen]))
        self.assertNotIn(self.token, "\n".join(self.logs))
        self.assertNotIn("real-access", "\n".join(self.logs))

    def test_refusals(self):
        self.assertEqual(self.request(token="bogus")[0], 401)
        self.assertEqual(self.request(path="/v1/complete")[0], 403)
        self.assertEqual(self.request(method="GET")[0], 403)
        self.assertEqual(self.request(body={"model": "gpt-5.6-terra", "max_tokens": 1})[0], 403)
        self.assertEqual(self.request(body={"model": "claude-3-opus-20240229", "max_tokens": 1})[0], 403)
        self.assertEqual(self.request(headers={"Upgrade": "websocket"})[0], 403)
        self.assertEqual(self.table.revoke(WORKER)["denied"], 5)
        self.assertEqual(self.seen, [])

    def test_oversized_body_is_refused(self):
        # Controller ruling: do NOT send a real >4 MiB body -- the proxy
        # correctly refuses on the Content-Length header before reading the
        # body, so a client actually streaming that much data would just see
        # BrokenPipe/ECONNRESET and the test would flake. Instead send a
        # small JSON body but lie about its size via an explicit
        # Content-Length header, using http.client's header passthrough
        # (supplying our own "Content-Length" suppresses http.client's
        # auto-computed one). The proxy's behavior under test -- checking
        # Content-Length before reading the body -- is unchanged.
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64}).encode()
        connection.request("POST", "/v1/messages", body=body, headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Content-Length": str(proxy.MAX_BODY + 1),
        })
        response = connection.getresponse()
        status = response.status
        response.read()
        connection.close()
        self.assertEqual(status, 403)

    def test_needs_login_is_503(self):
        self.creds.login = False
        self.assertEqual(self.request()[0], 503)

    def test_upstream_401_refreshes_once_and_retries(self):
        self.upstream_status[:] = [401, 200]
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.creds.refreshed, 1)
        self.assertEqual(self.seen[1][1]["Authorization"], "Bearer fresh-access")
        # The refresh names the rejected token, so concurrent 401s refresh once.
        self.assertEqual(self.creds.stale_tokens, ["real-access"])

    def test_upstream_5xx_passes_through_uncharged(self):
        self.upstream_status[:] = [502]
        self.assertEqual(self.request()[0], 502)
        usage = self.table.revoke(WORKER)
        self.assertEqual((usage.get("input_tokens", 0), usage.get("output_tokens", 0)), (0, 0))

    # -- Fix round 2: count_tokens must never be charged ---------------------

    def test_count_tokens_request_is_never_charged(self):
        # count_tokens is free at the vendor. A large body must not be
        # charged against the input-floor estimate, and an upstream reply
        # with a bare "input_tokens" key (no "usage" object -- the real
        # count_tokens response shape) must not be treated as truncated
        # either.
        self.upstream_response = (json.dumps({"input_tokens": 100000}).encode(), "application/json")
        body = {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "x" * (400 * 1024)}]}
        status, response_body = self.request(path="/v1/messages/count_tokens", body=body)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(response_body), {"input_tokens": 100000})
        grant = self.table.check(self.token)
        self.assertEqual((grant.input_tokens, grant.output_tokens), (0, 0))
        self.assertEqual(grant.requests, 1)
        self.assertEqual(self.table.revoke(WORKER)["requests"], 1)

    def test_messages_without_usage_still_charges_the_input_floor(self):
        # Guards against the count_tokens exemption widening by accident:
        # an ordinary /v1/messages response that never reports usage must
        # still be charged the request-body input floor.
        self.upstream_response = (b'{"id":"msg_1"}', "application/json")
        payload = {"model": "claude-opus-5-5", "max_tokens": 64}
        status, _ = self.request(body=payload)
        self.assertEqual(status, 200)
        expected_floor = math.ceil(len(json.dumps(payload).encode()) / 4)
        self.assertEqual(self.table.revoke(WORKER)["input_tokens"], expected_floor)

    def reservation(self, body=None):
        payload = json.dumps(body if body is not None else
                             {"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode()
        return math.ceil(len(payload) / 4) + (body or {"max_tokens": 64}).get("max_tokens", 0)

    def test_budget_exhaustion_refuses_the_next_request(self):
        # Admitted with exactly its worst case left, charged in full; the
        # next request no longer fits.
        self.table.charge(self.table.check(self.token), 1000 - self.reservation(), 0)
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request()[0], 429)

    def test_codex_gets_account_header(self):
        # Without max_output_tokens a Codex request reserves 32,000 output
        # tokens, so its grant must be able to hold that.
        token = self.table.register("fleet-worker-fedcba9876543210", "codex", 100_000, 60)
        status, _ = self.request(path="/v1/responses", token=token,
                                 body={"model": "gpt-5.6-terra", "stream": True})
        self.assertEqual(status, 200)
        self.assertEqual(self.seen[0][1]["ChatGPT-Account-Id"], "acct")

    # -- Security fix F3: in-flight reservations ------------------------------

    def settled(self):
        """The grant once the proxy has run its request's finally block.

        The worker sees the response complete a moment before the handler
        settles it, so poll rather than race the handler thread.
        """
        deadline = time.monotonic() + 5
        grant = self.table.check(self.token)
        while time.monotonic() < deadline and grant.active:
            time.sleep(0.02)
        return grant

    def hold_upstream(self):
        """Make upstream block every request until the returned event is set."""
        release, arrived = threading.Event(), threading.Semaphore(0)
        original = self.upstream.RequestHandlerClass.do_POST

        def do_POST(handler):
            arrived.release()
            release.wait(10)
            original(handler)
        self.upstream.RequestHandlerClass.do_POST = do_POST
        self.addCleanup(release.set)
        return release, arrived

    def test_a_second_request_is_refused_while_the_first_holds_its_reservation(self):
        first = {"model": "claude-opus-5-5", "max_tokens": 800 - self.reservation(
            {"model": "claude-opus-5-5", "max_tokens": 0, "stream": True}), "stream": True}
        # Serialized max_tokens changes length only if its digit count does.
        self.assertEqual(self.reservation(first), 800)
        second = {"model": "claude-opus-5-5", "max_tokens": 300 - 16, "stream": True}
        self.assertEqual(self.reservation(second), 300)
        release, arrived = self.hold_upstream()
        results = []
        thread = threading.Thread(target=lambda: results.append(self.request(body=first)[0]))
        thread.start()
        self.assertTrue(arrived.acquire(timeout=5))
        grant = self.table.check(self.token)
        self.assertEqual(grant.reserved, 800)
        self.assertEqual(self.request(body=second)[0], 429)
        release.set()
        thread.join(10)
        self.assertEqual(results, [200])
        grant = self.settled()
        self.assertEqual((grant.reserved, grant.active), (0, 0))
        self.assertEqual(grant.input_tokens + grant.output_tokens, 15)  # real usage, not 800
        self.assertEqual(self.request(body=second)[0], 200)
        self.assertEqual(self.settled().reserved, 0)

    def test_reservation_is_released_before_the_client_sees_the_response_end(self):
        # No polling: the release must already have happened when the
        # terminal chunk arrives, or the worker's immediate next request near
        # the budget would meet a stale reservation and get a spurious 429.
        for status in ([200], [500]):
            self.upstream_status[:] = status
            self.assertEqual(self.request()[0], status[0])
            grant = self.table.check(self.token)
            self.assertEqual((grant.reserved, grant.active), (0, 0))

    def test_reservation_is_released_on_upstream_error(self):
        self.upstream_status[:] = [500]
        self.assertEqual(self.request()[0], 500)
        grant = self.settled()
        self.assertEqual((grant.reserved, grant.active), (0, 0))

    def test_reservation_is_released_when_upstream_is_unreachable_or_needs_login(self):
        self.creds.login = False
        self.assertEqual(self.request()[0], 503)
        self.creds.login = True
        self.upstream.shutdown()
        self.upstream.server_close()
        self.assertEqual(self.request()[0], 502)
        grant = self.settled()
        self.assertEqual((grant.reserved, grant.active), (0, 0))

    def test_reservation_is_released_on_client_disconnect(self):
        payload = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode()
        sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
        sock.sendall((f"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      f"Authorization: Bearer {self.token}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode() + payload)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        # The release lands when the handler notices the reset; on a loaded
        # runner with 8 workers that took longer than 5 s (CI run 916).
        deadline = time.monotonic() + 30
        grant = self.table.check(self.token)
        while time.monotonic() < deadline and (grant.requests == 0 or grant.active):
            time.sleep(0.02)
        self.assertEqual((grant.requests, grant.active, grant.reserved), (1, 0, 0))

    def test_stalled_uploads_hold_concurrency_slots_until_they_time_out(self):
        # The slot is taken before the body is read, so a worker cannot park
        # unlimited handler threads mid-upload; the socket timeout frees them.
        self.server.RequestHandlerClass.timeout = 0.5
        stalled = []
        for _ in range(grants.MAX_CONCURRENT):
            sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
            self.addCleanup(sock.close)
            sock.sendall((f"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                          f"Authorization: Bearer {self.token}\r\nContent-Type: application/json\r\n"
                          f"Content-Length: 100\r\n\r\n{{").encode())
            stalled.append(sock)
        grant = self.table.check(self.token)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and grant.active < grants.MAX_CONCURRENT:
            time.sleep(0.02)
        self.assertEqual(grant.active, grants.MAX_CONCURRENT)
        status, body = self.request()
        self.assertEqual(status, 403)
        self.assertIn(b"too many concurrent requests", body)
        grant = self.settled()
        self.assertEqual((grant.active, grant.reserved, grant.requests), (0, 0, 0))
        for sock in stalled:
            self.assertEqual(sock.recv(65536), b"")  # closed without an answer
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(len(self.seen), 1)

    def test_count_tokens_reserves_nothing(self):
        self.table.charge(self.table.check(self.token), 999, 0)
        self.upstream_response = (json.dumps({"input_tokens": 100000}).encode(), "application/json")
        body = {"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "x" * 4096}]}
        release, arrived = self.hold_upstream()
        results = []
        thread = threading.Thread(target=lambda: results.append(
            self.request(path="/v1/messages/count_tokens", body=body)[0]))
        thread.start()
        self.assertTrue(arrived.acquire(timeout=5))
        self.assertEqual(self.table.check(self.token).reserved, 0)
        release.set()
        thread.join(10)
        self.assertEqual(results, [200])
        grant = self.settled()
        self.assertEqual((grant.input_tokens, grant.output_tokens, grant.reserved), (999, 0, 0))

    def test_claude_messages_without_max_tokens_is_refused(self):
        for body in ({"model": "claude-opus-5-5", "stream": True},
                     {"model": "claude-opus-5-5", "max_tokens": "64"},
                     {"model": "claude-opus-5-5", "max_tokens": True}):
            status, data = self.request(body=body)
            self.assertEqual(status, 403)
            self.assertIn(b"max_tokens required", data)
        self.assertEqual(self.seen, [])
        self.assertEqual(self.table.check(self.token).requests, 0)

    def test_codex_reservation_falls_back_to_the_output_estimate(self):
        token = self.table.register("fleet-worker-fedcba9876543210", "codex", 32_000, 60)
        body = {"model": "gpt-5.6-terra", "stream": True}
        self.assertEqual(self.request(path="/v1/responses", token=token, body=body)[0], 429)
        body["max_output_tokens"] = 1000
        self.assertEqual(self.request(path="/v1/responses", token=token, body=body)[0], 200)

    # -- Fix round 1: security-boundary regressions --------------------------

    def test_absolute_form_target_is_refused(self):
        # A worker sending an absolute-form request-target (`POST
        # http://evil.example/...`) must not have that raw target forwarded
        # upstream with the real OAuth header attached.
        payload = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64}).encode()
        status, _ = self.raw_exchange(
            "POST http://evil.example/v1/messages HTTP/1.1",
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n",
            payload,
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.seen, [])

    def test_protocol_relative_target_is_refused(self):
        # A `//host/path` (network-path reference) target must be refused
        # the same way, not treated as a same-origin path.
        payload = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64}).encode()
        status, _ = self.raw_exchange(
            "POST //evil.example/v1/messages HTTP/1.1",
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n",
            payload,
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.seen, [])

    def test_negative_content_length_is_refused(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64}).encode()
        try:
            connection.request("POST", "/v1/messages", body=body, headers={
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                "Content-Length": "-10",
            })
            response = connection.getresponse()
            status = response.status
            response.read()
        finally:
            connection.close()
        self.assertEqual(status, 403)
        self.assertEqual(self.seen, [])

    def test_non_numeric_content_length_is_refused(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64}).encode()
        try:
            connection.request("POST", "/v1/messages", body=body, headers={
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                "Content-Length": "banana",
            })
            response = connection.getresponse()
            status = response.status
            response.read()
        finally:
            connection.close()
        self.assertEqual(status, 403)
        self.assertEqual(self.seen, [])

    def test_chunked_request_body_is_refused(self):
        # Even with an otherwise-valid, correctly sized Content-Length, a
        # Transfer-Encoding header must cause an outright refusal (defends
        # against CL/TE request framing ambiguity), not silent forwarding.
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64}).encode()
        connection.request("POST", "/v1/messages", body=body, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
            "Content-Length": str(len(body)), "Transfer-Encoding": "chunked",
        })
        response = connection.getresponse()
        status = response.status
        response.read()
        connection.close()
        self.assertEqual(status, 403)
        self.assertEqual(self.seen, [])

    def test_disallowed_headers_dropped_allowed_headers_forwarded(self):
        status, _ = self.request(headers={
            "X-Headroom-Base-Url": "http://evil.example",
            "Forwarded": "for=1.2.3.4",
            "X-Forwarded-Host": "evil.example",
            "Cookie": "session=abc",
            "chatgpt-account-id": "attacker",
            "anthropic-version": "2023-06-01",
            "x-stainless-os": "Linux",
        })
        self.assertEqual(status, 200)
        _, headers, _ = self.seen[0]
        lowered = {k.lower(): v for k, v in headers.items()}
        for name in ("x-headroom-base-url", "forwarded", "x-forwarded-host", "cookie", "chatgpt-account-id"):
            self.assertNotIn(name, lowered)
        self.assertEqual(lowered["anthropic-version"], "2023-06-01")
        self.assertEqual(lowered["x-stainless-os"], "Linux")

    def test_only_allowed_response_headers_reach_the_worker(self):
        self.upstream_headers = [
            ("Set-Cookie", "__cf_bm=secret"), ("anthropic-organization-id", "org-1"),
            ("X-Headroom-Upstream", "http://10.0.0.1"), ("X-Invented", "1"),
            ("request-id", "req_1"), ("retry-after", "3"),
            ("anthropic-ratelimit-unified-status", "allowed"), ("x-codex-primary-used-percent", "4"),
        ]
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/messages", body=json.dumps(
            {"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        response = connection.getresponse()
        self.assertEqual(response.read(), STREAM)
        names = {name.lower() for name, _ in response.getheaders()}
        for dropped in ("set-cookie", "anthropic-organization-id", "x-headroom-upstream", "x-invented"):
            self.assertNotIn(dropped, names)
        for kept in ("content-type", "request-id", "retry-after",
                     "anthropic-ratelimit-unified-status", "x-codex-primary-used-percent"):
            self.assertIn(kept, names)

    def test_upstream_connection_failure_returns_502_without_denial(self):
        self.upstream.shutdown()
        self.upstream.server_close()
        status, _ = self.request()
        self.assertEqual(status, 502)
        self.assertEqual(self.table.revoke(WORKER)["denied"], 0)

    def test_client_disconnect_after_upstream_accepts_still_charges(self):
        # A client that disappears right as the proxy starts writing the
        # response back (after upstream already accepted the request) must
        # not let the worker dodge the charge for tokens upstream reports.
        payload = json.dumps({"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode()
        request = (
            f"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Authorization: Bearer {self.token}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
        ).encode() + payload
        sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
        sock.sendall(request)
        # Force an RST on close so the proxy's next write to this client
        # fails immediately (a graceful FIN could let it drain the buffer).
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        # The client dies before any upstream bytes reach the meter, so this
        # is charged via Meter's estimate fallback (the request's max_tokens)
        # rather than a vendor-reported count -- check the total, not
        # specifically input_tokens.
        deadline = time.monotonic() + 5
        grant = self.table.check(self.token)
        while time.monotonic() < deadline and not (grant.input_tokens or grant.output_tokens):
            time.sleep(0.02)
            grant = self.table.check(self.token)
        self.assertGreater(grant.input_tokens + grant.output_tokens, 0)

    def test_a_failing_charge_is_never_retried_as_a_second_charge(self):
        calls = []
        def charge(grant, input_tokens, output_tokens):
            calls.append((input_tokens, output_tokens))
            raise OSError("usage record could not be written")
        self.table.charge = charge
        try:
            self.request()
        except (http.client.HTTPException, OSError):
            pass  # the handler died mid-response; only the charge count matters
        deadline = time.monotonic() + 5
        grant = self.table.check(self.token)
        while time.monotonic() < deadline and (grant.active or not calls):
            time.sleep(0.02)
        self.assertEqual(calls, [(10, 5)])


class CodexDrainTests(unittest.TestCase):
    """A worker that hangs up mid-stream still pays for what upstream reports."""

    CODEX_WORKER = "fleet-worker-fedcba9876543210"

    def setUp(self):
        self.client_gone = threading.Event()
        self.stall = threading.Event()  # set: upstream goes silent after the hang-up
        self.unstall = threading.Event()  # set: a silent upstream finally hangs up
        self.send_usage = threading.Event()  # clear: upstream holds back its usage
        self.send_usage.set()
        test = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b'data: {"type":"response.created"}\n\n')
                self.wfile.flush()
                test.client_gone.wait(5)
                time.sleep(0.2)
                # This write reaches the proxy after its worker is gone.
                self.wfile.write(b'data: {"type":"response.output_text.delta","delta":"x"}\n\n')
                self.wfile.flush()
                if test.stall.is_set():
                    test.unstall.wait(HANG_GUARD)
                    return
                test.send_usage.wait(HANG_GUARD)
                time.sleep(0.2)
                self.wfile.write(b'data: {"type":"response.completed","response":{"usage":'
                                 b'{"input_tokens":20,"output_tokens":9}}}\n\n')
                self.wfile.flush()

            def log_message(self, *args):
                pass

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)
        # Runs first: server_close joins upstream handlers held on these.
        self.addCleanup(self.send_usage.set)
        self.addCleanup(self.unstall.set)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.table = grants.GrantTable(Path(self.tempdir.name))
        handler = proxy.make_handler(self.table, FakeCredentials(),
                                     f"http://127.0.0.1:{self.upstream.server_address[1]}",
                                     log=lambda line: None)
        self.server = proxy.serve(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.token = self.table.register(self.CODEX_WORKER, "codex", 1_000_000, 60)

    def test_client_abort_on_a_codex_stream_still_charges_the_completed_usage(self):
        payload = json.dumps({"model": "gpt-5.6-terra", "stream": True, "input": "hi"}).encode()
        sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
        sock.sendall((f"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      f"Authorization: Bearer {self.token}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload)
        self.assertTrue(sock.recv(65536).startswith(b"HTTP/1.1 200"))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        self.client_gone.set()
        deadline = time.monotonic() + 5
        grant = self.table.check(self.token)
        # The charge is final once the proxy has finished the request.
        while time.monotonic() < deadline and (grant.active or not grant.output_tokens):
            time.sleep(0.02)
        self.assertEqual((grant.input_tokens, grant.output_tokens), (20, 9))

    def hang_up(self, payload):
        sock = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10)
        sock.sendall((f"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      f"Authorization: Bearer {self.token}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload)
        self.assertTrue(sock.recv(65536).startswith(b"HTTP/1.1 200"))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.close()
        self.client_gone.set()

    def test_revoke_right_after_the_hang_up_reports_the_drained_charge(self):
        # stop_and_revoke kills the container and revokes at once: the record
        # it gets back must already hold what the drain goes on to meter.
        # Upstream holds back its usage until revoke is waiting, so the drain
        # is still in flight when revoke starts and revoke must wait for it.
        grant = self.table.check(self.token)
        self.send_usage.clear()
        real_wait = self.table._settled.wait

        def wait(timeout=None):
            self.send_usage.set()
            return real_wait(timeout)
        self.table._settled.wait = wait
        self.hang_up(json.dumps({"model": "gpt-5.6-terra", "stream": True, "input": "hi"}).encode())
        usage = self.table.revoke(self.CODEX_WORKER, wait=HANG_GUARD)
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (20, 9))
        self.assertNotIn("pending_requests", usage)
        self.assertEqual((grant.active, grant.reserved), (0, 0))

    def test_a_silent_upstream_cannot_hold_the_drain_past_its_deadline(self):
        self.stall.set()
        payload = json.dumps({"model": "gpt-5.6-terra", "stream": True, "input": "hi",
                              "max_output_tokens": 500}).encode()
        grant = self.table.check(self.token)
        # Upstream stays silent until cleanup, so only DRAIN_TIMEOUT can end
        # the drain: no wall-clock bound is needed to tell the two apart.
        with unittest.mock.patch.object(proxy, "DRAIN_TIMEOUT", 0.5):
            self.hang_up(payload)
            deadline = time.monotonic() + HANG_GUARD
            while time.monotonic() < deadline and (grant.active or not grant.output_tokens):
                time.sleep(0.02)
        self.assertEqual(grant.active, 0)
        # Cut short without usage: charged the worst case, never nothing.
        self.assertEqual((grant.input_tokens, grant.output_tokens), (math.ceil(len(payload) / 4), 500))


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a test certificate")
class TlsProxyTests(ProxyTests):
    """Every proxy test again, with an https upstream and a private CA."""
    TLS = True

    def test_https_upstream_is_reached_over_verified_tls(self):
        status, body = self.request()
        self.assertEqual((status, body), (200, STREAM))
        self.assertTrue(self.upstream_url.startswith("https://"))
        self.assertEqual(self.table.revoke(WORKER)["input_tokens"], 10)

    def test_untrusted_certificate_is_refused_as_upstream_unavailable(self):
        # The default context does not trust the self-signed certificate, so
        # the request never reaches upstream and the worker is not blamed.
        handler = proxy.make_handler(self.table, self.creds, self.upstream_url, log=self.logs.append)
        server = proxy.serve(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/messages", body=json.dumps(
            {"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        response = connection.getresponse()
        self.assertEqual(response.status, 502)
        response.read()
        self.assertEqual(self.seen, [])
        self.assertEqual(self.table.revoke(WORKER)["denied"], 0)


class UpstreamConnectionTests(unittest.TestCase):
    def test_scheme_picks_the_connection_class(self):
        from urllib.parse import urlsplit
        plain = proxy.upstream_connection(urlsplit("http://127.0.0.1:8787"), 5)
        self.assertIs(type(plain), http.client.HTTPConnection)
        self.assertEqual((plain.host, plain.port), ("127.0.0.1", 8787))
        secure = proxy.upstream_connection(urlsplit("https://models.example"), 5)
        self.assertIsInstance(secure, http.client.HTTPSConnection)
        self.assertEqual(secure.port, 443)
        self.assertEqual(secure._context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(secure._context.check_hostname)

    def test_bad_upstream_is_refused_at_start_up(self):
        for upstream in ("ftp://127.0.0.1:8787", "127.0.0.1:8787", "https://", ""):
            with self.subTest(upstream=upstream), self.assertRaises(ValueError):
                proxy.make_handler(None, None, upstream)


if __name__ == "__main__":
    unittest.main()
