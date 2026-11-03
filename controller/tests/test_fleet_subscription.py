"""Tests for direct subscription polling without real network calls."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import subscription, usage

NOW = 1_800_000_000.0
CODEX_NOW = datetime(2026, 9, 20, 1, tzinfo=timezone.utc).timestamp()


class FakeHttp:
    def __init__(self, responses): self.responses, self.calls = responses, []
    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        response = self.responses[(method, url)]
        if callable(response): response = response(headers, body)
        status, payload = response
        return status, json.dumps(payload).encode()


def claude_home(tmp, expires=None):
    path = Path(tmp) / ".credentials.json"
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-LIVE", "refreshToken": "sk-ant-ort01-REFRESH", "expiresAt": expires or int((NOW + 3600) * 1000), "extra": True}, "unrelated": {"keep": True}}))
    os.chmod(path, 0o600)
    return Path(tmp)


def codex_home(tmp, last="2026-09-20T00:00:00Z"):
    path = Path(tmp) / "auth.json"
    path.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"id_token": "id-OLD", "access_token": "eyJ-ACCESS", "refresh_token": "rt-REFRESH", "account_id": "acct_1"}, "last_refresh": last}))
    os.chmod(path, 0o600)
    return Path(tmp)


def claude_usage(five=12, seven=41): return {"five_hour": {"utilization": five}, "seven_day": {"utilization": seven}}
def codex_usage(five=30, seven=55): return {"rate_limit": {"primary_window": {"used_percent": five}, "secondary_window": {"used_percent": seven}}}


def codex_weekly_only_usage(weekly=23):
    return {"rate_limit": {"primary_window": {"used_percent": weekly, "limit_window_seconds": 604800}, "secondary_window": None}}


class SubscriptionTests(unittest.TestCase):
    def test_claude_reads_valid_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (200, claude_usage())})
            self.assertEqual(subscription.claude_window(claude_home(tmp), http, NOW), {"five_hour": 12.0, "seven_day": 41.0})
        self.assertEqual(http.calls[0][2]["Authorization"], "Bearer sk-ant-oat01-LIVE")

    def test_claude_without_an_open_five_hour_window_reads_it_as_unused(self):
        # The usage endpoint answers five_hour: null until the first request of a window.
        body = {"five_hour": None, "seven_day": {"utilization": 70.0, "resets_at": "2026-11-05T20:00:00Z"}}
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (200, body)})
            window = subscription.claude_window(claude_home(tmp), http, NOW)
        self.assertEqual(window["five_hour"], 0.0)
        self.assertEqual(window["seven_day"], 70.0)
        self.assertNotIn("five_hour", window["resets_at"])

    def test_claude_without_a_weekly_window_is_still_an_error(self):
        body = {"five_hour": {"utilization": 3}, "seven_day": None}
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (200, body)})
            with self.assertRaises(subscription.PollError):
                subscription.claude_window(claude_home(tmp), http, NOW)

    def test_claude_refreshes_and_writes_private_rotated_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp, int((NOW - 1) * 1000))
            http = FakeHttp({("POST", subscription.CLAUDE_TOKEN_URL): (200, {"access_token": "sk-ant-oat01-NEW", "refresh_token": "sk-ant-ort01-NEW", "expires_in": 60}), ("GET", subscription.CLAUDE_USAGE_URL): (200, claude_usage())})
            subscription.claude_window(home, http, NOW)
            saved = json.loads((home / ".credentials.json").read_text())
            self.assertEqual(stat.S_IMODE((home / ".credentials.json").stat().st_mode), 0o600)
        self.assertEqual([call[0] for call in http.calls], ["POST", "GET"])
        self.assertEqual(saved["claudeAiOauth"]["accessToken"], "sk-ant-oat01-NEW")
        self.assertTrue(saved["claudeAiOauth"]["extra"])
        self.assertEqual(saved["unrelated"], {"keep": True})

    def test_claude_errors_do_not_expose_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (429, {})})
            with self.assertRaises(subscription.PollError) as caught: subscription.claude_window(claude_home(tmp), http, NOW)
        self.assertNotIn("sk-ant-oat01-LIVE", str(caught.exception))

    def test_codex_refreshes_once_on_401_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = codex_home(tmp)
            def usage(headers, _): return (401, {}) if headers["Authorization"].endswith("ACCESS") else (200, codex_usage(1, 2))
            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): usage, ("POST", subscription.CODEX_TOKEN_URL): (200, {"id_token": "id-NEW", "access_token": "eyJ-NEW", "refresh_token": "rt-NEW"})})
            self.assertEqual(subscription.codex_window(home, http, CODEX_NOW), {"five_hour": 1.0, "seven_day": 2.0})
            saved = json.loads((home / "auth.json").read_text())
        self.assertEqual([call[0] for call in http.calls], ["GET", "POST", "GET"])
        self.assertEqual(saved["tokens"]["access_token"], "eyJ-NEW")

    def test_codex_stale_token_refreshes_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("POST", subscription.CODEX_TOKEN_URL): (200, {"access_token": "eyJ-NEW", "refresh_token": "rt-NEW"}), ("GET", subscription.CODEX_USAGE_URL): (200, codex_usage())})
            subscription.codex_window(codex_home(tmp, "2026-09-10T00:00:00.123456789Z"), http, CODEX_NOW)
        self.assertEqual([call[0] for call in http.calls], ["POST", "GET"])

    def test_poll_redacts_unexpected_errors_and_keeps_other_provider(self):
        with tempfile.TemporaryDirectory() as c, tempfile.TemporaryDirectory() as x:
            def failure(*args): raise ConnectionError(f"lost {args[2].get('Authorization')}")
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): failure, ("GET", subscription.CODEX_USAGE_URL): (200, codex_usage(9, 19))})
            printed = []
            with patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                used = subscription.poll(claude_home(c), codex_home(x), http=http, now=CODEX_NOW)
        self.assertIsNone(used["claude"]); self.assertEqual(used["codex"]["seven_day"], 19.0)
        self.assertNotIn("sk-ant-oat01-LIVE", "\n".join(printed))

    def test_codex_accepts_a_weekly_only_primary_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): (200, codex_weekly_only_usage())})
            window = subscription.codex_window(codex_home(tmp), http, CODEX_NOW)
            self.assertEqual(window, {"seven_day": 23.0})
        self.assertTrue(usage.available("codex", window))
        self.assertEqual(usage.choose_provider({"claude": None, "codex": window}), "codex")
        self.assertEqual(
            subscription.summary({"claude": None, "codex": {"seven_day": 23.0}}),
            "usage: claude unknown; codex 7d 23%",
        )

    def test_codex_rejects_a_response_without_a_weekly_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"rate_limit": {"primary_window": {"used_percent": 12, "limit_window_seconds": 18000}}}
            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): (200, payload)})
            with self.assertRaises(subscription.PollError):
                subscription.codex_window(codex_home(tmp), http, CODEX_NOW)

    def test_summary(self):
        self.assertEqual(subscription.summary({"claude": {"five_hour": 12, "seven_day": 41}, "codex": None}), "usage: claude 5h 12% / 7d 41%; codex unknown")


class ResetTimeTests(unittest.TestCase):
    def test_claude_reset_times_parsed(self):
        body = {"five_hour": {"utilization": 12, "resets_at": "2026-11-02T20:00:00Z"},
                "seven_day": {"utilization": 41, "resets_at": "2026-11-06T15:30:00.123456+00:00"}}
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (200, body)})
            window = subscription.claude_window(claude_home(tmp), http, NOW)
        self.assertEqual(window["five_hour"], 12.0)
        self.assertEqual(window["resets_at"]["five_hour"], datetime(2026, 11, 2, 20, tzinfo=timezone.utc).timestamp())
        self.assertIn("seven_day", window["resets_at"])

    def test_codex_reset_times_parsed_from_reset_at_and_reset_after(self):
        body = {"rate_limit": {"primary_window": {"used_percent": 30, "limit_window_seconds": 18000, "reset_after_seconds": 600},
                               "secondary_window": {"used_percent": 55, "limit_window_seconds": 604800, "reset_at": CODEX_NOW + 86400}}}
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): (200, body)})
            window = subscription.codex_window(codex_home(tmp), http, CODEX_NOW)
        self.assertEqual(window["resets_at"], {"five_hour": CODEX_NOW + 600, "seven_day": CODEX_NOW + 86400})

    def test_payload_without_reset_times_has_no_resets_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (200, claude_usage())})
            self.assertNotIn("resets_at", subscription.claude_window(claude_home(tmp), http, NOW))
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): (200, codex_usage())})
            self.assertNotIn("resets_at", subscription.codex_window(codex_home(tmp), http, CODEX_NOW))


class PublicRefreshTests(unittest.TestCase):
    def test_refresh_claude_rewrites_credentials(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / ".credentials.json"
            path.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "old-access", "refreshToken": "old-refresh", "expiresAt": 0}}))
            def http(method, url, headers, body):
                self.assertEqual(url, subscription.CLAUDE_TOKEN_URL)
                return 200, json.dumps({"access_token": "new-access", "refresh_token": "new-refresh",
                                        "expires_in": 3600}).encode()
            oauth = subscription.refresh_claude(Path(home), http, 1000.0)
            self.assertEqual(oauth["accessToken"], "new-access")
            saved = json.loads(path.read_text())["claudeAiOauth"]
            self.assertEqual(saved["refreshToken"], "new-refresh")
            self.assertEqual(saved["expiresAt"], 4_600_000)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_failed_claude_refresh_keeps_the_old_file(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / ".credentials.json"
            original = json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 0}})
            path.write_text(original)
            with self.assertRaises(subscription.PollError):
                subscription.refresh_claude(Path(home), lambda *args: (400, b"{}"), 1000.0)
            self.assertEqual(path.read_text(), original)

    def test_refresh_codex_rewrites_tokens(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "auth.json"
            path.write_text(json.dumps({"tokens": {"access_token": "old", "refresh_token": "r",
                                                   "account_id": "acct"}}))
            http = lambda *args: (200, json.dumps({"access_token": "new", "refresh_token": "r2"}).encode())
            tokens = subscription.refresh_codex(Path(home), http, 1000.0)
            self.assertEqual(tokens["access_token"], "new")
            self.assertEqual(json.loads(path.read_text())["tokens"]["account_id"], "acct")


class DurableWriteTests(unittest.TestCase):
    def test_credentials_are_fsynced_before_replace_and_the_directory_after(self):
        events = []
        real_fsync, real_replace = os.fsync, os.replace
        def fsync(fd):
            events.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode)))
            real_fsync(fd)
        def replace(src, dst):
            events.append(("replace", None))
            real_replace(src, dst)
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "auth.json"
            path.write_text("{}")
            with patch.object(subscription.os, "fsync", side_effect=fsync), \
                    patch.object(subscription.os, "replace", side_effect=replace):
                subscription.write_json_atomically(path, {"tokens": {"access_token": "a"}})
            self.assertEqual(json.loads(path.read_text()), {"tokens": {"access_token": "a"}})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(os.listdir(home), ["auth.json"])
        self.assertEqual(events, [("fsync", False), ("replace", None), ("fsync", True)])


class CredentialMissingTests(unittest.TestCase):
    def test_token_endpoint_failure_raises_credential_missing(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / ".credentials.json"
            path.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "a", "refreshToken": "r", "expiresAt": 0}}))
            with self.assertRaises(subscription.CredentialMissing):
                subscription.refresh_claude(Path(home), lambda *args: (400, b"{}"), 1000.0)

    def test_only_a_rejected_refresh_token_is_credential_missing(self):
        for status, missing in ((400, True), (401, True), (429, False), (500, False), (503, False)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as home:
                (Path(home) / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
                    "accessToken": "a", "refreshToken": "r", "expiresAt": 0}}))
                with self.assertRaises(subscription.PollError) as caught:
                    subscription.refresh_claude(Path(home), lambda *args: (status, b"{}"), 1000.0)
                self.assertEqual(isinstance(caught.exception, subscription.CredentialMissing), missing)

    def test_usage_endpoint_failure_is_a_poll_error_but_not_credential_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (500, {})})
            with self.assertRaises(subscription.PollError) as caught:
                subscription.claude_window(claude_home(tmp), http, NOW)
            self.assertNotIsInstance(caught.exception, subscription.CredentialMissing)


class UserAgentTests(unittest.TestCase):
    def test_urllib_http_sends_an_explicit_user_agent(self):
        # Cloudflare in front of the Claude token endpoint answers Python's
        # default User-Agent with 403 (error 1010), which looked like a dead
        # login while the refresh token was never even presented.
        seen = {}

        class Response:
            status = 200

            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout):
            seen.update({k.lower(): v for k, v in request.header_items()})
            return Response()

        with patch.object(subscription.urllib.request, "urlopen", side_effect=fake_urlopen):
            subscription.urllib_http("POST", "https://example.test/token",
                                     {"Content-Type": "application/json"}, b"{}")
        self.assertEqual(seen["user-agent"], subscription.USER_AGENT)
        self.assertNotIn("python-urllib", seen["user-agent"].lower())


class AntigravitySummaryTests(unittest.TestCase):
    def test_summary_names_antigravity_quota_when_reported(self):
        self.assertEqual(subscription.summary({"claude": None, "codex": {"seven_day": 2.0},
                                               "antigravity": {"quota": 64.0, "buckets": {"m": 64.0}}}),
                         "usage: claude unknown; codex 7d 2%; antigravity quota 64%")
        self.assertEqual(subscription.summary({"claude": None, "codex": None, "antigravity": None}),
                         "usage: claude unknown; codex unknown; antigravity unknown")

    def test_google_tokens_are_redacted(self):
        access, refresh = "ya29.a0AfB_" + "s" * 30, "1//0gSecret-refresh" + "r" * 30
        text = subscription.redact(f"token {access} and refresh {refresh}; half = n 1//2")
        self.assertNotIn(access, text)
        self.assertNotIn(refresh, text)
        self.assertIn("n 1//2", text)

