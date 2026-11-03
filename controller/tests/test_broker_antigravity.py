"""The broker's status reports Antigravity's usage from Google's own agy (vap-ysdr).

The broker never reads or refreshes the Antigravity token: it only runs the
poll it was given (fleet.antigravity.usage_window in production) and caches it.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import admin, credentials, grants
from fleet import antigravity, subscription


class AntigravityStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = [1000.0]
        self.calls = 0

    def store(self, poll):
        def counted():
            self.calls += 1
            return poll()
        return credentials.CredentialStore(self.root, http=lambda *a: (500, b"{}"), clock=lambda: self.now[0],
                                           antigravity_poll=counted, antigravity_ttl=120)

    def test_without_a_poll_antigravity_is_off(self):
        status = credentials.CredentialStore(self.root, http=lambda *a: (500, b"{}")).status()
        self.assertEqual(status["antigravity"], {"state": "off", "window": None,
                                                 "detail": "Antigravity is not signed in"})

    def test_a_measured_window_is_ok_and_cached(self):
        store = self.store(lambda: {"quota": 12.0})
        self.assertEqual(store.status()["antigravity"], {"state": "ok", "window": {"quota": 12.0}, "detail": ""})
        store.status()
        self.assertEqual(self.calls, 1)
        self.now[0] += 121
        store.status()
        self.assertEqual(self.calls, 2)

    def test_not_signed_in_is_off_and_expired_needs_login(self):
        def off():
            raise antigravity.NotConfigured("no sign-in")
        self.assertEqual(self.store(off).status()["antigravity"]["state"], "off")

        def expired():
            raise subscription.CredentialMissing("agy says the sign-in expired")
        report = self.store(expired).status()["antigravity"]
        self.assertEqual(report["state"], "needs-login")
        self.assertIsNone(report["window"])

    def test_a_failed_poll_is_an_error_without_a_token(self):
        def broken():
            raise subscription.PollError("agy /usage exited 3: Bearer ya29.leaked-access-token-0123456789")
        report = self.store(broken).status()["antigravity"]
        self.assertEqual(report["state"], "error")
        self.assertNotIn("ya29.leaked-access-token-0123456789", report["detail"])

        def crashed():
            raise OSError("ya29.leaked-access-token-0123456789")
        report = self.store(crashed).status()["antigravity"]
        self.assertEqual(report["state"], "error")
        self.assertNotIn("ya29.leaked-access-token-0123456789", report["detail"])

    def test_a_reported_limit_drops_the_cached_usage(self):
        store = self.store(lambda: {"quota": 12.0})
        table = grants.GrantTable(self.root / "usage")
        store.status()
        self.assertEqual(admin.handle({"op": "forget-usage", "provider": "antigravity"}, table, store),
                         {"ok": True})
        store.status()
        self.assertEqual(self.calls, 2)  # polled again at once, inside the TTL
        self.assertFalse(admin.handle({"op": "forget-usage", "provider": "nope"}, table, store)["ok"])

    def test_the_broker_grants_no_antigravity_token(self):
        table = grants.GrantTable(self.root / "usage")
        reply = admin.handle({"op": "register", "worker": "fleet-direct-0123456789abcdef",
                              "provider": "antigravity", "token_budget": 10, "deadline_seconds": 10},
                             table, self.store(lambda: {"quota": 1.0}))
        self.assertFalse(reply["ok"])


if __name__ == "__main__":
    unittest.main()
