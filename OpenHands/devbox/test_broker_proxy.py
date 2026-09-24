"""End-to-end tests of the broker's worker-facing proxy against a fake upstream."""

from __future__ import annotations

import http.client
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import credentials, grants, proxy

WORKER = "fleet-worker-0123456789abcdef"
STREAM = (b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
          b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n'
          b'event: message_stop\ndata: {"type":"message_stop"}\n\n')


class FakeCredentials:
    def __init__(self):
        self.refreshed = 0
        self.login = True

    def headers(self, provider):
        if not self.login:
            raise credentials.NeedsLogin(provider)
        token = "real-access" if self.refreshed == 0 else "fresh-access"
        extra = {"ChatGPT-Account-Id": "acct"} if provider == "codex" else {}
        return {"Authorization": f"Bearer {token}", **extra}

    def refresh(self, provider):
        self.refreshed += 1


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.upstream_status = [200]
        test = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                test.seen.append((self.path, dict(self.headers), body))
                status = test.upstream_status.pop(0) if len(test.upstream_status) > 1 else test.upstream_status[0]
                payload = STREAM if status == 200 else b'{"error":"upstream"}'
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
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
        handler = proxy.make_handler(self.table, self.creds,
                                     f"http://127.0.0.1:{self.upstream.server_address[1]}", log=self.logs.append)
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

    def test_forwards_with_real_credentials_and_meters_usage(self):
        status, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM)
        path, headers, _ = self.seen[0]
        self.assertEqual(path, "/v1/messages?beta=true")
        self.assertEqual(headers["Authorization"], "Bearer real-access")
        self.assertEqual(headers["anthropic-beta"], "claude-code-20250219,oauth-2025-04-20")
        self.assertEqual(self.table.revoke(WORKER)["input_tokens"], 10)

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
        self.assertEqual(self.request(headers={"Upgrade": "websocket"})[0], 403)
        self.assertEqual(self.table.revoke(WORKER)["denied"], 4)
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

    def test_upstream_5xx_passes_through_uncharged(self):
        self.upstream_status[:] = [502]
        self.assertEqual(self.request()[0], 502)
        usage = self.table.revoke(WORKER)
        self.assertEqual((usage.get("input_tokens", 0), usage.get("output_tokens", 0)), (0, 0))

    def test_budget_exhaustion_refuses_the_next_request(self):
        self.table.charge(self.table.check(self.token), 995, 0)
        self.assertEqual(self.request()[0], 200)  # admitted with 5 tokens left, charged in full
        self.assertEqual(self.request()[0], 429)

    def test_codex_gets_account_header(self):
        token = self.table.register("fleet-worker-fedcba9876543210", "codex", 1000, 60)
        status, _ = self.request(path="/v1/responses", token=token,
                                 body={"model": "gpt-5.6-terra", "stream": True})
        self.assertEqual(status, 200)
        self.assertEqual(self.seen[0][1]["ChatGPT-Account-Id"], "acct")


if __name__ == "__main__":
    unittest.main()
