"""Credential store tests for the fleet credential broker."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import credentials
from fleet import subscription


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.calls = []

    def claude(self, expires_at_ms):
        home = self.root / "claude"
        home.mkdir(exist_ok=True)
        (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "real-access", "refreshToken": "real-refresh", "expiresAt": expires_at_ms}}))

    def codex(self):
        home = self.root / "codex"
        home.mkdir(exist_ok=True)
        (home / "auth.json").write_text(json.dumps({"tokens": {
            "access_token": "codex-access", "refresh_token": "codex-refresh", "account_id": "acct"},
            "last_refresh": "2026-09-23T00:00:00.000000Z"}))

    def store(self, http=None):
        def default(method, url, headers, body):
            self.calls.append(url)
            time.sleep(0.05)
            return 200, json.dumps({"access_token": "fresh-access", "refresh_token": "fresh-refresh",
                                    "expires_in": 3600}).encode()
        return credentials.CredentialStore(self.root, http=http or default, clock=lambda: 1000.0)

    def test_claude_headers_use_the_stored_token(self):
        self.claude(10_000_000)
        self.assertEqual(self.store().headers("claude"), {"Authorization": "Bearer real-access"})

    def test_codex_headers_include_the_account(self):
        self.codex()
        self.assertEqual(self.store().headers("codex"),
                         {"Authorization": "Bearer codex-access", "ChatGPT-Account-Id": "acct"})

    def test_codex_headers_always_carry_the_account_header(self):
        # Headroom routes to chatgpt.com on the header's presence; never omit it.
        self.codex()
        auth = json.loads((self.root / "codex/auth.json").read_text())
        del auth["tokens"]["account_id"]
        (self.root / "codex/auth.json").write_text(json.dumps(auth))
        self.assertEqual(self.store().headers("codex")["ChatGPT-Account-Id"], "")

    def test_missing_credentials_need_login(self):
        store = self.store()
        with self.assertRaises(credentials.NeedsLogin):
            store.headers("claude")
        self.assertEqual(store.state("claude"), "needs-login")

    def test_expiring_claude_token_is_refreshed_once_under_concurrency(self):
        self.claude(1_000_000)  # expires at t=1000s, inside the buffer
        store = self.store()
        results = []
        threads = [threading.Thread(target=lambda: results.append(store.headers("claude"))) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.calls, [subscription.CLAUDE_TOKEN_URL])
        self.assertEqual({r["Authorization"] for r in results}, {"Bearer fresh-access"})

    def test_failed_refresh_needs_login_and_keeps_the_file(self):
        self.claude(1_000_000)
        path = self.root / "claude" / ".credentials.json"
        before = path.read_text()
        store = self.store(http=lambda *args: (400, b"{}"))
        with self.assertRaises(credentials.NeedsLogin):
            store.headers("claude")
        self.assertEqual(store.state("claude"), "needs-login")
        self.assertEqual(path.read_text(), before)

    def test_a_dead_login_stays_needs_login_across_proxied_reads(self):
        # The proxy's 401 path refreshes; a rejected refresh token must keep
        # the register gate closed even though the next headers() read of
        # the unchanged file succeeds.
        self.claude(10_000_000)
        store = self.store(http=lambda *args: (400, b"{}"))
        with self.assertRaises(credentials.NeedsLogin):
            store.refresh("claude")
        self.assertEqual(store.headers("claude"), {"Authorization": "Bearer real-access"})
        self.assertEqual(store.state("claude"), "needs-login")
        self.claude(100_000_000)  # broker.login rewrites the file (new size)
        self.assertEqual(store.state("claude"), "ok")

    def test_status_reports_windows_and_login_state(self):
        self.claude(10_000_000)
        def http(method, url, headers, body):
            return 200, json.dumps({"five_hour": {"utilization": 12}, "seven_day": {"utilization": 34}}).encode()
        status = self.store(http=http).status()
        self.assertEqual(status["claude"], {"state": "ok", "window": {"five_hour": 12.0, "seven_day": 34.0},
                                            "detail": ""})
        self.assertEqual(status["codex"]["state"], "needs-login")
        self.assertIsNone(status["codex"]["window"])

    def test_status_detail_never_contains_a_token(self):
        self.claude(10_000_000)
        status = self.store(http=lambda *args: (500, b"Bearer real-access")).status()
        self.assertEqual(status["claude"]["state"], "error")
        self.assertNotIn("real-access", json.dumps(status))

    def test_status_flags_a_credential_file_without_an_access_token_as_needs_login(self):
        home = self.root / "claude"
        home.mkdir(exist_ok=True)
        (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "refreshToken": "real-refresh", "expiresAt": 10_000_000}}))
        status = self.store().status()
        self.assertEqual(status["claude"]["state"], "needs-login")
        self.assertIsNone(status["claude"]["window"])

    def test_status_flags_a_usage_response_missing_the_weekly_window_as_an_error(self):
        self.codex()
        def http(method, url, headers, body):
            return 200, json.dumps({"rate_limit": {"primary_window": {
                "used_percent": 5, "limit_window_seconds": 18_000}}}).encode()
        status = self.store(http=http).status()
        self.assertEqual(status["codex"]["state"], "error")
        self.assertIsNone(status["codex"]["window"])

    CLAUDE_USAGE = json.dumps({"five_hour": {"utilization": 1}, "seven_day": {"utilization": 2}}).encode()

    def test_a_transient_token_endpoint_failure_recovers_without_a_new_store(self):
        self.claude(1_000_000)  # expiring: status must refresh first
        outage = [True]
        def http(method, url, headers, body):
            if url == subscription.CLAUDE_TOKEN_URL:
                if outage[0]:
                    return 503, b"{}"
                return 200, json.dumps({"access_token": "fresh-access", "expires_in": 3600}).encode()
            return 200, self.CLAUDE_USAGE
        store = self.store(http=http)
        self.assertEqual(store.status()["claude"]["state"], "error")
        self.assertNotEqual(store.state("claude"), "needs-login")
        outage[0] = False
        self.assertEqual(store.status()["claude"]["state"], "ok")
        self.assertEqual(store.state("claude"), "ok")

    def test_a_rejected_refresh_token_needs_login(self):
        self.claude(1_000_000)
        store = self.store(http=lambda *args: (400, b"{}"))
        self.assertEqual(store.status()["claude"]["state"], "needs-login")
        self.assertEqual(store.state("claude"), "needs-login")

    def test_a_fresh_login_clears_needs_login_without_a_restart(self):
        self.claude(1_000_000)
        rejected = [True]
        def http(method, url, headers, body):
            if url == subscription.CLAUDE_TOKEN_URL and rejected[0]:
                return 401, b"{}"
            return 200, self.CLAUDE_USAGE
        store = self.store(http=http)
        self.assertEqual(store.status()["claude"]["state"], "needs-login")
        self.assertEqual(store.state("claude"), "needs-login")
        rejected[0] = False
        # broker.login rewrites the credential file in place.
        path = self.root / "claude" / ".credentials.json"
        path.write_text(json.dumps({"claudeAiOauth": {"accessToken": "new-access",
                                                      "refreshToken": "new-refresh",
                                                      "expiresAt": 10_000_000}}))
        self.assertNotEqual(store.state("claude"), "needs-login")
        self.assertEqual(store.status()["claude"]["state"], "ok")
        self.assertEqual(store.headers("claude"), {"Authorization": "Bearer new-access"})

    def test_a_network_error_is_reported_per_provider_without_a_token(self):
        import urllib.error
        self.claude(10_000_000)
        self.codex()
        def http(method, url, headers, body):
            if url == subscription.CLAUDE_USAGE_URL:
                raise urllib.error.URLError("unreachable Bearer real-access")
            return 200, json.dumps({"rate_limit": {"primary_window": {
                "used_percent": 5, "limit_window_seconds": 604_800}}}).encode()
        status = self.store(http=http).status()
        self.assertEqual(status["claude"]["state"], "error")
        self.assertIn("URLError", status["claude"]["detail"])
        self.assertNotIn("real-access", json.dumps(status))
        self.assertEqual(status["codex"], {"state": "ok", "window": {"seven_day": 5.0}, "detail": ""})

    def test_status_refreshes_a_rejected_codex_token_once_and_retries(self):
        self.codex()
        seen = []
        def http(method, url, headers, body):
            seen.append(url)
            if url == subscription.CODEX_TOKEN_URL:
                return 200, json.dumps({"access_token": "codex-new", "refresh_token": "r2"}).encode()
            if headers["Authorization"] == "Bearer codex-access":
                return 401, b"{}"
            return 200, json.dumps({"rate_limit": {"primary_window": {
                "used_percent": 7, "limit_window_seconds": 604_800}}}).encode()
        store = self.store(http=http)
        self.assertEqual(store.status()["codex"]["window"], {"seven_day": 7.0})
        self.assertEqual(seen, [subscription.CODEX_USAGE_URL, subscription.CODEX_TOKEN_URL,
                                subscription.CODEX_USAGE_URL])
        self.assertEqual(store.headers("codex")["Authorization"], "Bearer codex-new")

    def test_a_rejected_claude_usage_token_is_refreshed_and_retried(self):
        self.claude(10_000_000)
        seen = []
        def http(method, url, headers, body):
            seen.append(url)
            if url == subscription.CLAUDE_TOKEN_URL:
                return 200, json.dumps({"access_token": "fresh-access", "expires_in": 3600}).encode()
            if headers["Authorization"] == "Bearer real-access":
                return 401, b"{}"
            return 200, self.CLAUDE_USAGE
        status = self.store(http=http).status()
        self.assertEqual(status["claude"]["state"], "ok")
        self.assertEqual(seen, [subscription.CLAUDE_USAGE_URL, subscription.CLAUDE_TOKEN_URL,
                                subscription.CLAUDE_USAGE_URL])

    def test_a_claude_usage_401_after_a_refresh_needs_login(self):
        self.claude(10_000_000)
        def http(method, url, headers, body):
            if url == subscription.CLAUDE_TOKEN_URL:
                return 200, json.dumps({"access_token": "fresh-access", "expires_in": 3600}).encode()
            return 401, b"{}"
        store = self.store(http=http)
        self.assertEqual(store.status()["claude"]["state"], "needs-login")
        self.assertEqual(store.state("claude"), "needs-login")

    def test_concurrent_proxy_401s_refresh_the_rejected_token_once(self):
        self.claude(10_000_000)
        store = self.store()
        threads = [threading.Thread(target=store.refresh, args=("claude",),
                                    kwargs={"stale_token": "real-access"}) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.calls, [subscription.CLAUDE_TOKEN_URL])
        self.assertEqual(store.headers("claude"), {"Authorization": "Bearer fresh-access"})

    def test_a_slow_usage_call_does_not_hold_the_provider_lock(self):
        self.claude(10_000_000)
        entered, release = threading.Event(), threading.Event()
        def http(method, url, headers, body):
            if url == subscription.CLAUDE_USAGE_URL:
                entered.set()
                release.wait(5)
                return 200, self.CLAUDE_USAGE
            return 200, json.dumps({"access_token": "fresh-access", "expires_in": 3600}).encode()
        store = self.store(http=http)
        poller = threading.Thread(target=store.status)
        poller.start()
        self.addCleanup(poller.join)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(5))
        results = []
        def proxy_path():
            store.refresh("claude")  # the proxy's 401 path takes the provider lock
            results.append(store.headers("claude"))
        worker = threading.Thread(target=proxy_path)
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive(), "headers()/refresh() blocked behind a usage poll")
        self.assertEqual(results, [{"Authorization": "Bearer fresh-access"}])
        release.set()

    def test_antigravity_needs_login_skips_repolling_until_gemini_dir_changes(self):
        agy_home = self.root / "agy"
        (agy_home / ".gemini").mkdir(parents=True)
        cred_file = agy_home / ".gemini" / "oauth_creds.json"
        cred_file.write_text('{"refresh_token": "expired"}')

        now = [1000.0]
        polls = []
        expired = [True]

        def fake_poll():
            polls.append(now[0])
            if expired[0]:
                raise subscription.CredentialMissing("agy says the sign-in expired")
            return {"quota": 10.0}

        store = credentials.CredentialStore(
            self.root, clock=lambda: now[0], antigravity_poll=fake_poll,
            antigravity_ttl=120.0, antigravity_home=agy_home,
        )
        first = store.antigravity_status()
        self.assertEqual(first["state"], "needs-login")
        self.assertEqual(len(polls), 1)

        # Past the 120s TTL: unchanged .gemini signature must NOT re-poll agy.
        now[0] += 600.0
        second = store.antigravity_status()
        self.assertEqual(second["state"], "needs-login")
        self.assertEqual(len(polls), 1)

        # Once the owner logs in again (modifying .gemini), re-poll immediately even within TTL.
        expired[0] = False
        cred_file.write_text('{"refresh_token": "fresh-new-token-value"}')
        now[0] += 5.0
        recovered = store.antigravity_status()
        self.assertEqual(recovered, {"state": "ok", "window": {"quota": 10.0}, "detail": ""})
        self.assertEqual(len(polls), 2)


if __name__ == "__main__":
    unittest.main()
