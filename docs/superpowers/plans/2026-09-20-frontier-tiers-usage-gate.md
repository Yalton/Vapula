# Frontier tiers with a working usage gate — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let hand-tagged or project-defaulted issues run on Claude (Opus) or Codex, and only while each subscription's weekly (and, for Claude, five-hour) usage is under 70%.

**Architecture:** A new `fleet/subscription.py` polls both vendors' usage endpoints directly from the scanner using the fleet's mounted OAuth homes, refreshing and writing back tokens itself. `fleet/usage.py` becomes a pure gate over that snapshot. The scanner drops the Headroom-dependent gate and blind-run bootstrap, runs Opus for the Claude tier, makes frontier tiers terminal in escalation, and creates the three `tier:*` labels on every enrolled repo. Sync applies the project's default tier to new beads.

**Tech Stack:** Python 3.11 stdlib only (`urllib`, `json`, `os`, `tempfile`), `unittest` via `pytest -q`. No new dependencies — the scanner is copied to a container that has none.

**Spec:** `docs/superpowers/specs/2026-09-20-frontier-tiers-usage-gate-design.md`

## Global Constraints

- Threshold 70, overridable by `FLEET_USAGE_THRESHOLD`.
- Claude available iff `seven_day < threshold and five_hour < threshold`; Codex iff `seven_day < threshold`.
- Claude tier runs `acp_model: "opus"`.
- Claude OAuth: token URL `https://platform.claude.com/v1/oauth/token`, client id `9d1c250a-e61b-44d9-88ed-5944d1962f5e`, usage `GET https://api.anthropic.com/api/oauth/usage` with header `anthropic-beta: oauth-2025-04-20`.
- Codex OAuth: token URL `https://auth.openai.com/oauth/token`, client id `app_EMoamEEZ73f0CkXaXp7hrann`, usage `GET https://chatgpt.com/backend-api/wham/usage` with header `ChatGPT-Account-Id`.
- Fleet homes inside the container: `/home/openhands/.claude/.credentials.json`, `/home/openhands/.codex/auth.json`. Overridable by `FLEET_CLAUDE_HOME`, `FLEET_CODEX_HOME`.
- No token value may appear in any printed line, exception message, or file other than the credentials file. Tests assert this.
- Credentials write-back: temp file beside target, mode 600, `os.replace`. Unmanaged keys preserved.
- All work in `OpenHands/devhost/`. Run tests from there: `python3 -m pytest -q .`. Deploy only with `./deploy.sh`.
- Commit after every task. Do not push; do not deploy until Task 11.

---

## File map

- Create `OpenHands/devhost/fleet/subscription.py` — vendor usage polling + token refresh. Pure functions over an injected `http` callable and a `home` path.
- Create `OpenHands/devhost/test_fleet_subscription.py`.
- Rewrite `OpenHands/devhost/fleet/usage.py` — gate over a `{"claude": window|None, "codex": window|None}` snapshot. Blind-run code deleted.
- Rewrite `OpenHands/devhost/test_fleet_usage.py`.
- Modify `OpenHands/devhost/agent-fleet-scan.py` — `provider_usage`, legacy gate removal, spawn blind-run removal, `agent_settings`, `next_tier`, `ensure_tier_labels`, sync wiring.
- Modify `OpenHands/devhost/test_agent_fleet_scan.py`.
- Modify `OpenHands/devhost/fleet/sync.py` — default tier parameter.
- Modify `OpenHands/devhost/test_fleet_sync.py`.
- `deploy.sh` needs no change: it derives the file list from `fleet/*.py`.

---

### Task 1: Claude usage read with a valid token

**Files:**
- Create: `OpenHands/devhost/fleet/subscription.py`
- Create: `OpenHands/devhost/test_fleet_subscription.py`

**Interfaces:**
- Produces: `subscription.claude_window(home: Path, http, now: float) -> dict` returning `{"five_hour": float, "seven_day": float}`; `http(method, url, headers, body) -> (status: int, body: bytes)`; `subscription.CLAUDE_USAGE_URL`, `subscription.CLAUDE_BETA`.

- [ ] **Step 1: Write the failing tests**

```python
"""Tests for direct vendor usage polling and token refresh."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import subscription

NOW = 1_800_000_000.0  # seconds


class FakeHttp:
    """Scripted responses keyed by (method, url); records every call."""

    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        reply = self.responses[(method, url)]
        if callable(reply):
            reply = reply(headers, body)
        status, payload = reply
        return status, json.dumps(payload).encode()


def claude_home(tmp, access="sk-ant-oat01-LIVE", refresh="sk-ant-ort01-REFRESH",
                expires_ms=int((NOW + 3600) * 1000)):
    home = Path(tmp)
    (home / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": access, "refreshToken": refresh,
                          "expiresAt": expires_ms, "scopes": ["user:inference"],
                          "subscriptionType": "max"},
        "unrelated": {"keep": True},
    }))
    os.chmod(home / ".credentials.json", 0o600)
    return home


def claude_usage_payload(five=12.0, seven=41.0):
    return {"five_hour": {"utilization": five, "resets_at": "2026-09-20T10:00:00Z"},
            "seven_day": {"utilization": seven, "resets_at": "2026-09-27T00:00:00Z"}}


class ClaudeWindowTests(unittest.TestCase):
    def test_reads_both_windows_with_a_live_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp)
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (200, claude_usage_payload())})

            window = subscription.claude_window(home, http, NOW)

        self.assertEqual(window, {"five_hour": 12.0, "seven_day": 41.0})
        method, url, headers, body = http.calls[0]
        self.assertEqual(headers["Authorization"], "Bearer sk-ant-oat01-LIVE")
        self.assertEqual(headers["anthropic-beta"], subscription.CLAUDE_BETA)
        self.assertIsNone(body)

    def test_a_non_200_usage_response_raises_without_the_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp)
            http = FakeHttp({("GET", subscription.CLAUDE_USAGE_URL): (429, {"error": "slow down"})})
            with self.assertRaises(subscription.PollError) as caught:
                subscription.claude_window(home, http, NOW)
        self.assertIn("429", str(caught.exception))
        self.assertNotIn("sk-ant-oat01-LIVE", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify failure**

Run: `cd OpenHands/devhost && python3 -m pytest -q test_fleet_subscription.py`
Expected: `ImportError: cannot import name 'subscription'` (or ModuleNotFoundError).

- [ ] **Step 3: Minimal implementation**

```python
"""Direct subscription-usage polling for the frontier tiers.

The scanner reads each vendor's usage window itself, from the fleet's own OAuth
homes, and owns token refresh. Headroom cannot do this for us: it polls only
after traffic has flowed through it, reads the host user's credentials rather
than the fleet's, and never refreshes an expired token, which is why the gate
had no figure for eleven days.

Every function here takes an ``http`` callable ``(method, url, headers, body)
-> (status, bytes)`` so tests run without a network, and a ``now`` in seconds so
expiry is deterministic.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# Read out of the vendored claude binary on devhost, 2026-09-20 (TOKEN_URL and
# CLIENT_ID in its OAuth config; the 22422756-... id is the local-oauth profile).
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_BETA = "oauth-2025-04-20"

# Read out of the vendored codex binary on devhost, 2026-09-20.
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

HTTP_TIMEOUT = 15


class PollError(RuntimeError):
    """A usage poll failed. The message never contains a token."""


def _json(body):
    try:
        return json.loads(body.decode() or "null")
    except (ValueError, UnicodeDecodeError) as exc:
        raise PollError(f"unparseable response body: {exc.__class__.__name__}") from None


def _read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise PollError(f"{path} missing") from None
    except ValueError:
        raise PollError(f"{path} is not valid JSON") from None


def claude_window(home, http, now):
    """Claude's five-hour and seven-day utilisation, in percent."""
    path = Path(home) / ".credentials.json"
    oauth = _read_json(path).get("claudeAiOauth") or {}
    token = oauth.get("accessToken")
    if not token:
        raise PollError(f"{path} has no accessToken")
    status, body = http("GET", CLAUDE_USAGE_URL,
                        {"Authorization": f"Bearer {token}", "anthropic-beta": CLAUDE_BETA}, None)
    if status != 200:
        raise PollError(f"usage endpoint returned {status}")
    data = _json(body)
    return {
        "five_hour": float(((data.get("five_hour") or {}).get("utilization")) or 0.0),
        "seven_day": float(((data.get("seven_day") or {}).get("utilization")) or 0.0),
    }
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q test_fleet_subscription.py`
Expected: `2 passed`.

- [ ] **Step 5: Commit**

```bash
git add fleet/subscription.py test_fleet_subscription.py
git commit -m "feat: read Claude's usage windows directly from the fleet credentials"
```

---

### Task 2: Claude token refresh with atomic write-back

**Files:**
- Modify: `OpenHands/devhost/fleet/subscription.py`
- Test: `OpenHands/devhost/test_fleet_subscription.py`

**Interfaces:**
- Produces: `subscription.write_json_atomically(path: Path, data: dict) -> None`; `subscription.EXPIRY_BUFFER_S = 60`; `subscription.CLAUDE_TOKEN_URL`, `subscription.CLAUDE_CLIENT_ID`.
- Refresh response shape (Anthropic): `{"access_token", "refresh_token", "expires_in"}` (seconds).

- [ ] **Step 1: Write the failing tests** — append to `ClaudeWindowTests`

```python
    def test_an_expired_token_is_refreshed_and_rotated_tokens_written_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp, expires_ms=int((NOW - 10) * 1000))

            def refresh(headers, body):
                sent = json.loads(body)
                self.assertEqual(sent, {"grant_type": "refresh_token",
                                        "refresh_token": "sk-ant-ort01-REFRESH",
                                        "client_id": subscription.CLAUDE_CLIENT_ID})
                return 200, {"access_token": "sk-ant-oat01-NEW",
                             "refresh_token": "sk-ant-ort01-NEW", "expires_in": 28800}

            def usage(headers, body):
                self.assertEqual(headers["Authorization"], "Bearer sk-ant-oat01-NEW")
                return 200, claude_usage_payload(five=5.0, seven=50.0)

            http = FakeHttp({("POST", subscription.CLAUDE_TOKEN_URL): refresh,
                             ("GET", subscription.CLAUDE_USAGE_URL): usage})

            window = subscription.claude_window(home, http, NOW)

            saved = json.loads((home / ".credentials.json").read_text())
            mode = stat.S_IMODE(os.stat(home / ".credentials.json").st_mode)

        self.assertEqual(window, {"five_hour": 5.0, "seven_day": 50.0})
        self.assertEqual([c[0] for c in http.calls], ["POST", "GET"])
        oauth = saved["claudeAiOauth"]
        self.assertEqual(oauth["accessToken"], "sk-ant-oat01-NEW")
        self.assertEqual(oauth["refreshToken"], "sk-ant-ort01-NEW")
        self.assertEqual(oauth["expiresAt"], int((NOW + 28800) * 1000))
        self.assertEqual(oauth["subscriptionType"], "max")     # unmanaged key kept
        self.assertEqual(saved["unrelated"], {"keep": True})   # sibling key kept
        self.assertEqual(mode, 0o600)

    def test_a_token_inside_the_expiry_buffer_is_refreshed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp, expires_ms=int((NOW + subscription.EXPIRY_BUFFER_S - 1) * 1000))
            http = FakeHttp({
                ("POST", subscription.CLAUDE_TOKEN_URL): (200, {"access_token": "a", "refresh_token": "r", "expires_in": 60}),
                ("GET", subscription.CLAUDE_USAGE_URL): (200, claude_usage_payload()),
            })
            subscription.claude_window(home, http, NOW)
        self.assertEqual(http.calls[0][0], "POST")

    def test_a_failed_refresh_raises_and_leaves_the_file_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp, expires_ms=int((NOW - 10) * 1000))
            before = (home / ".credentials.json").read_text()
            http = FakeHttp({("POST", subscription.CLAUDE_TOKEN_URL): (400, {"error": "invalid_grant"})})
            with self.assertRaises(subscription.PollError) as caught:
                subscription.claude_window(home, http, NOW)
            after = (home / ".credentials.json").read_text()
        self.assertEqual(before, after)
        self.assertIn("400", str(caught.exception))
        self.assertNotIn("REFRESH", str(caught.exception))

    def test_a_failed_write_back_raises_before_any_usage_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = claude_home(tmp, expires_ms=int((NOW - 10) * 1000))
            http = FakeHttp({
                ("POST", subscription.CLAUDE_TOKEN_URL): (200, {"access_token": "a", "refresh_token": "r", "expires_in": 60}),
                ("GET", subscription.CLAUDE_USAGE_URL): (200, claude_usage_payload()),
            })
            os.chmod(home, 0o500)  # directory not writable: temp file cannot be created
            try:
                with self.assertRaises(subscription.PollError):
                    subscription.claude_window(home, http, NOW)
            finally:
                os.chmod(home, 0o700)
        self.assertEqual([c[0] for c in http.calls], ["POST"])
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_fleet_subscription.py`
Expected: 4 new tests fail; the expired-token test fails because `claude_window` sent the stale token (`AssertionError` on `Authorization`) or because `EXPIRY_BUFFER_S` is missing.

- [ ] **Step 3: Implement refresh and write-back**

Add after `_read_json`:

```python
EXPIRY_BUFFER_S = 60


def write_json_atomically(path, data):
    """Replace *path* with *data* without a window where it is empty or partial.

    Written beside the target and renamed, mode 600: the CLI that owns this
    file reads it at startup, and a half-written or world-readable credentials
    file is worse than a stale one.
    """
    path = Path(path)
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        raise PollError(f"could not write {path}: {exc.__class__.__name__}") from None


def _post_json(http, url, payload):
    status, body = http("POST", url, {"Content-Type": "application/json"},
                        json.dumps(payload).encode())
    if status != 200:
        raise PollError(f"token endpoint returned {status}")
    return _json(body)


def _refresh_claude(path, data, oauth, http, now):
    reply = _post_json(http, CLAUDE_TOKEN_URL, {
        "grant_type": "refresh_token",
        "refresh_token": oauth["refreshToken"],
        "client_id": CLAUDE_CLIENT_ID,
    })
    oauth = dict(oauth)
    oauth["accessToken"] = reply["access_token"]
    oauth["refreshToken"] = reply.get("refresh_token") or oauth["refreshToken"]
    oauth["expiresAt"] = int((now + int(reply["expires_in"])) * 1000)
    data = dict(data)
    data["claudeAiOauth"] = oauth
    # Written before the token is used: the refresh rotated the refresh token,
    # and a process that used the new pair without persisting it would strand
    # the CLI on a revoked one.
    write_json_atomically(path, data)
    return oauth
```

Replace the body of `claude_window`:

```python
def claude_window(home, http, now):
    """Claude's five-hour and seven-day utilisation, in percent."""
    path = Path(home) / ".credentials.json"
    data = _read_json(path)
    oauth = data.get("claudeAiOauth") or {}
    if not oauth.get("accessToken"):
        raise PollError(f"{path} has no accessToken")
    expires_at = float(oauth.get("expiresAt") or 0) / 1000.0
    if expires_at - now < EXPIRY_BUFFER_S:
        if not oauth.get("refreshToken"):
            raise PollError(f"{path} token expired and no refreshToken")
        oauth = _refresh_claude(path, data, oauth, http, now)
    status, body = http("GET", CLAUDE_USAGE_URL,
                        {"Authorization": f"Bearer {oauth['accessToken']}",
                         "anthropic-beta": CLAUDE_BETA}, None)
    if status != 200:
        raise PollError(f"usage endpoint returned {status}")
    data = _json(body)
    return {
        "five_hour": float(((data.get("five_hour") or {}).get("utilization")) or 0.0),
        "seven_day": float(((data.get("seven_day") or {}).get("utilization")) or 0.0),
    }
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q test_fleet_subscription.py`
Expected: `6 passed`.

- [ ] **Step 5: Commit**

```bash
git add fleet/subscription.py test_fleet_subscription.py
git commit -m "feat: refresh an expired Claude token and write it back atomically"
```

---

### Task 3: Codex usage read, refresh on 401 or stale

**Files:**
- Modify: `OpenHands/devhost/fleet/subscription.py`
- Test: `OpenHands/devhost/test_fleet_subscription.py`

**Interfaces:**
- Produces: `subscription.codex_window(home, http, now) -> {"five_hour", "seven_day"}`; `subscription.CODEX_STALE_S = 86400`.
- `auth.json` shape: `{"auth_mode": ..., "OPENAI_API_KEY": null, "tokens": {"id_token", "access_token", "refresh_token", "account_id"}, "last_refresh": "<RFC3339>"}`.
- Refresh response: `{"id_token", "access_token", "refresh_token"}`.

- [ ] **Step 1: Write the failing tests** — add helpers and a class

```python
def codex_home(tmp, access="eyJ-ACCESS", refresh="rt-REFRESH", account="acct_1",
               last_refresh="2026-09-20T00:00:00Z"):
    home = Path(tmp)
    (home / "auth.json").write_text(json.dumps({
        "auth_mode": "chatgpt", "OPENAI_API_KEY": None,
        "tokens": {"id_token": "id-OLD", "access_token": access,
                   "refresh_token": refresh, "account_id": account},
        "last_refresh": last_refresh,
    }))
    os.chmod(home / "auth.json", 0o600)
    return home


def codex_usage_payload(primary=30.0, secondary=55.0):
    return {"plan_type": "pro", "rate_limit": {
        "primary_window": {"used_percent": primary, "limit_window_seconds": 18000, "reset_at": 1},
        "secondary_window": {"used_percent": secondary, "limit_window_seconds": 604800, "reset_at": 2}}}


# One hour after the fixture's last_refresh, so the token is fresh unless a
# test says otherwise.
CODEX_NOW = datetime(2026, 9, 20, 1, 0, tzinfo=timezone.utc).timestamp()


class CodexWindowTests(unittest.TestCase):
    def test_reads_primary_as_session_and_secondary_as_weekly(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = codex_home(tmp)
            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): (200, codex_usage_payload())})
            window = subscription.codex_window(home, http, CODEX_NOW)
        self.assertEqual(window, {"five_hour": 30.0, "seven_day": 55.0})
        headers = http.calls[0][2]
        self.assertEqual(headers["Authorization"], "Bearer eyJ-ACCESS")
        self.assertEqual(headers["ChatGPT-Account-Id"], "acct_1")

    def test_a_401_triggers_one_refresh_then_a_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = codex_home(tmp)
            seen = {"gets": 0}

            def usage(headers, body):
                seen["gets"] += 1
                if headers["Authorization"] == "Bearer eyJ-ACCESS":
                    return 401, {"detail": "expired"}
                return 200, codex_usage_payload(primary=1.0, secondary=2.0)

            def refresh(headers, body):
                sent = json.loads(body)
                self.assertEqual(sent["grant_type"], "refresh_token")
                self.assertEqual(sent["refresh_token"], "rt-REFRESH")
                self.assertEqual(sent["client_id"], subscription.CODEX_CLIENT_ID)
                return 200, {"id_token": "id-NEW", "access_token": "eyJ-NEW", "refresh_token": "rt-NEW"}

            http = FakeHttp({("GET", subscription.CODEX_USAGE_URL): usage,
                             ("POST", subscription.CODEX_TOKEN_URL): refresh})
            window = subscription.codex_window(home, http, CODEX_NOW)
            saved = json.loads((home / "auth.json").read_text())

        self.assertEqual(window, {"five_hour": 1.0, "seven_day": 2.0})
        self.assertEqual(seen["gets"], 2)
        self.assertEqual(saved["tokens"]["access_token"], "eyJ-NEW")
        self.assertEqual(saved["tokens"]["refresh_token"], "rt-NEW")
        self.assertEqual(saved["tokens"]["id_token"], "id-NEW")
        self.assertEqual(saved["tokens"]["account_id"], "acct_1")
        self.assertEqual(saved["auth_mode"], "chatgpt")
        self.assertNotEqual(saved["last_refresh"], "2026-09-20T00:00:00Z")

    def test_a_stale_last_refresh_refreshes_before_the_first_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = codex_home(tmp, last_refresh="2026-09-10T16:06:16.100318844Z")
            http = FakeHttp({
                ("POST", subscription.CODEX_TOKEN_URL): (200, {"id_token": "i", "access_token": "eyJ-NEW", "refresh_token": "rt-NEW"}),
                ("GET", subscription.CODEX_USAGE_URL): (200, codex_usage_payload()),
            })
            subscription.codex_window(home, http, CODEX_NOW)
        self.assertEqual([c[0] for c in http.calls], ["POST", "GET"])
        self.assertEqual(http.calls[1][2]["Authorization"], "Bearer eyJ-NEW")

    def test_a_second_401_after_refresh_raises_without_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = codex_home(tmp)
            http = FakeHttp({
                ("GET", subscription.CODEX_USAGE_URL): (401, {"detail": "no"}),
                ("POST", subscription.CODEX_TOKEN_URL): (200, {"id_token": "i", "access_token": "eyJ-NEW", "refresh_token": "rt-NEW"}),
            })
            with self.assertRaises(subscription.PollError) as caught:
                subscription.codex_window(home, http, CODEX_NOW)
        msg = str(caught.exception)
        self.assertIn("401", msg)
        for secret in ("eyJ-ACCESS", "eyJ-NEW", "rt-REFRESH", "rt-NEW"):
            self.assertNotIn(secret, msg)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_fleet_subscription.py -k Codex`
Expected: `AttributeError: module 'fleet.subscription' has no attribute 'codex_window'`.

- [ ] **Step 3: Implement**

```python
from datetime import datetime, timezone

CODEX_STALE_S = 24 * 60 * 60


def _parse_rfc3339(stamp):
    """Codex writes nanosecond timestamps; fromisoformat takes at most six digits."""
    if not stamp:
        return None
    stamp = stamp.strip().replace("Z", "+00:00")
    head, _, tail = stamp.partition(".")
    if tail:
        frac, _, zone = tail.partition("+")
        stamp = f"{head}.{frac[:6]}+{zone}" if zone else f"{head}.{frac[:6]}"
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def _refresh_codex(path, data, tokens, http, now):
    reply = _post_json(http, CODEX_TOKEN_URL, {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": CODEX_CLIENT_ID,
    })
    tokens = dict(tokens)
    tokens["access_token"] = reply["access_token"]
    tokens["refresh_token"] = reply.get("refresh_token") or tokens["refresh_token"]
    if reply.get("id_token"):
        tokens["id_token"] = reply["id_token"]
    data = dict(data)
    data["tokens"] = tokens
    data["last_refresh"] = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    write_json_atomically(path, data)
    return tokens


def _codex_usage(http, tokens):
    return http("GET", CODEX_USAGE_URL,
                {"Authorization": f"Bearer {tokens['access_token']}",
                 "ChatGPT-Account-Id": tokens.get("account_id") or ""}, None)


def codex_window(home, http, now):
    """Codex's primary (five-hour) and secondary (weekly) usage, in percent."""
    path = Path(home) / "auth.json"
    data = _read_json(path)
    tokens = data.get("tokens") or {}
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise PollError(f"{path} has no tokens")
    refreshed_at = _parse_rfc3339(data.get("last_refresh"))
    if refreshed_at is None or now - refreshed_at > CODEX_STALE_S:
        tokens = _refresh_codex(path, data, tokens, http, now)
        status, body = _codex_usage(http, tokens)
    else:
        status, body = _codex_usage(http, tokens)
        if status == 401:
            tokens = _refresh_codex(path, data, tokens, http, now)
            status, body = _codex_usage(http, tokens)
    if status != 200:
        raise PollError(f"usage endpoint returned {status}")
    limits = _json(body).get("rate_limit") or {}
    return {
        "five_hour": float(((limits.get("primary_window") or {}).get("used_percent")) or 0.0),
        "seven_day": float(((limits.get("secondary_window") or {}).get("used_percent")) or 0.0),
    }
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q test_fleet_subscription.py`
Expected: `10 passed`.

- [ ] **Step 5: Commit**

```bash
git add fleet/subscription.py test_fleet_subscription.py
git commit -m "feat: read Codex's usage windows and refresh on 401 or a stale token"
```

---

### Task 4: `poll()` never raises; default `urllib` transport; summary line

**Files:**
- Modify: `OpenHands/devhost/fleet/subscription.py`
- Test: `OpenHands/devhost/test_fleet_subscription.py`

**Interfaces:**
- Produces: `subscription.poll(claude_home, codex_home, http=None, now=None) -> {"claude": window|None, "codex": window|None}`; `subscription.summary(used) -> str`; `subscription.urllib_http(method, url, headers, body) -> (status, bytes)`.

- [ ] **Step 1: Write the failing tests**

```python
class PollTests(unittest.TestCase):
    def test_a_failing_provider_is_none_and_the_other_still_measured(self):
        with tempfile.TemporaryDirectory() as c, tempfile.TemporaryDirectory() as x:
            claude_home(c)
            codex_home(x)
            http = FakeHttp({
                ("GET", subscription.CLAUDE_USAGE_URL): (503, {"error": "down"}),
                ("GET", subscription.CODEX_USAGE_URL): (200, codex_usage_payload(primary=9.0, secondary=19.0)),
            })
            printed = []
            with unittest.mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                used = subscription.poll(c, x, http=http, now=CODEX_NOW)
        self.assertIsNone(used["claude"])
        self.assertEqual(used["codex"], {"five_hour": 9.0, "seven_day": 19.0})
        self.assertTrue(any("claude" in line and "503" in line for line in printed), printed)
        self.assertFalse(any("sk-ant" in line for line in printed))

    def test_a_missing_home_is_unknown_not_a_crash(self):
        with tempfile.TemporaryDirectory() as empty:
            used = subscription.poll(Path(empty) / "nope", Path(empty) / "nope2",
                                     http=FakeHttp({}), now=NOW)
        self.assertEqual(used, {"claude": None, "codex": None})

    def test_an_unexpected_exception_is_unknown_and_redacted(self):
        with tempfile.TemporaryDirectory() as c, tempfile.TemporaryDirectory() as x:
            claude_home(c)
            codex_home(x)

            def boom(method, url, headers, body):
                raise ConnectionError(f"reset while sending {headers.get('Authorization')}")

            printed = []
            with unittest.mock.patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
                used = subscription.poll(c, x, http=boom, now=CODEX_NOW)
        self.assertEqual(used, {"claude": None, "codex": None})
        joined = "\n".join(printed)
        self.assertIn("ConnectionError", joined)
        self.assertNotIn("sk-ant-oat01-LIVE", joined)
        self.assertNotIn("eyJ-ACCESS", joined)


class SummaryTests(unittest.TestCase):
    def test_measured_and_unknown_render_on_one_line(self):
        line = subscription.summary({"claude": {"five_hour": 12.0, "seven_day": 41.0}, "codex": None})
        self.assertEqual(line, "usage: claude 5h 12% / 7d 41%; codex unknown")

    def test_both_measured(self):
        line = subscription.summary({"claude": {"five_hour": 0.0, "seven_day": 70.5},
                                     "codex": {"five_hour": 3.0, "seven_day": 30.0}})
        self.assertEqual(line, "usage: claude 5h 0% / 7d 71%; codex 5h 3% / 7d 30%")
```

(`unittest.mock` is already imported at the top of the test file.)

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_fleet_subscription.py -k "Poll or Summary"`
Expected: `AttributeError: ... no attribute 'poll'`.

- [ ] **Step 3: Implement**

```python
import re
import time

PROVIDERS = ("claude", "codex")

_SECRET = re.compile(r"(sk-ant-[A-Za-z0-9_-]+|Bearer [^\s'\"]+|eyJ[A-Za-z0-9_.-]+|rt-[A-Za-z0-9_-]+)")


def redact(text):
    return _SECRET.sub("[redacted]", str(text))


def urllib_http(method, url, headers, body):
    """The production transport. Non-2xx is returned, not raised, so callers
    decide what a 401 means."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def poll(claude_home, codex_home, http=None, now=None):
    """Both windows, or None per provider that could not be measured.

    Never raises: an unmeasured provider is unavailable to the gate, which is
    the safe outcome, and the reason is printed once so it is not silent.
    """
    http = http or urllib_http
    now = time.time() if now is None else now
    readers = {"claude": (claude_window, claude_home), "codex": (codex_window, codex_home)}
    used = {}
    for name, (reader, home) in readers.items():
        try:
            used[name] = reader(home, http, now)
        except Exception as exc:  # noqa: BLE001 - one vendor must not hide the other
            used[name] = None
            print(f"usage: {name} unknown ({exc.__class__.__name__}: {redact(exc)})")
    return used


def summary(used):
    parts = []
    for name in PROVIDERS:
        window = used.get(name)
        if window is None:
            parts.append(f"{name} unknown")
        else:
            parts.append(f"{name} 5h {window['five_hour']:.0f}% / 7d {window['seven_day']:.0f}%")
    return "usage: " + "; ".join(parts)
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q test_fleet_subscription.py`
Expected: `15 passed`.

- [ ] **Step 5: Commit**

```bash
git add fleet/subscription.py test_fleet_subscription.py
git commit -m "feat: poll both vendors without raising and summarise on one line"
```

---

### Task 5: Gate rule in `fleet/usage.py`

**Files:**
- Rewrite: `OpenHands/devhost/fleet/usage.py`
- Rewrite: `OpenHands/devhost/test_fleet_usage.py`

**Interfaces:**
- Consumes: the `used` dict shape from Task 4.
- Produces: `usage.THRESHOLD` (70.0 default), `usage.PROVIDERS`, `usage.LOCAL_TIERS`, `usage.available(name, window, threshold=None) -> bool`, `usage.choose_provider(used, allowed=PROVIDERS, threshold=None) -> str|None`, `usage.unavailable_tiers(used, threshold=None) -> list[str]`.
- Removed: `percent_used`, `blind_run_available`, `record_blind_run`, `STATE_DIR`, the `state_dir` parameters.

- [ ] **Step 1: Replace `test_fleet_usage.py` entirely**

```python
"""Tests for the frontier usage gate."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import usage


def w(five, seven):
    return {"five_hour": five, "seven_day": seven}


class AvailableTests(unittest.TestCase):
    def test_unknown_is_unavailable(self):
        self.assertFalse(usage.available("claude", None))
        self.assertFalse(usage.available("codex", None))

    def test_claude_is_blocked_by_the_weekly_window_alone(self):
        self.assertFalse(usage.available("claude", w(10, 70)))

    def test_claude_is_blocked_by_the_session_window_alone(self):
        self.assertFalse(usage.available("claude", w(70, 10)))

    def test_claude_is_available_under_both(self):
        self.assertTrue(usage.available("claude", w(69.9, 69.9)))

    def test_codex_ignores_the_session_window(self):
        self.assertTrue(usage.available("codex", w(95, 50)))

    def test_codex_is_blocked_by_the_weekly_window(self):
        self.assertFalse(usage.available("codex", w(0, 70)))

    def test_threshold_defaults_to_seventy(self):
        self.assertEqual(usage.THRESHOLD, 70.0)

    def test_threshold_override(self):
        self.assertTrue(usage.available("codex", w(0, 80), threshold=90))


class ChooseProviderTests(unittest.TestCase):
    def test_picks_the_available_provider_with_the_most_weekly_headroom(self):
        self.assertEqual(usage.choose_provider({"claude": w(0, 40), "codex": w(0, 10)}), "codex")

    def test_a_session_blocked_claude_loses_to_codex_even_with_more_weekly_room(self):
        self.assertEqual(usage.choose_provider({"claude": w(80, 5), "codex": w(0, 60)}), "codex")

    def test_unknown_is_never_chosen(self):
        self.assertEqual(usage.choose_provider({"claude": None, "codex": w(0, 60)}), "codex")
        self.assertIsNone(usage.choose_provider({"claude": None, "codex": None}))

    def test_none_when_both_are_spent(self):
        self.assertIsNone(usage.choose_provider({"claude": w(0, 70), "codex": w(0, 90)}))

    def test_restricted_to_one_provider(self):
        used = {"claude": w(0, 5), "codex": w(0, 5)}
        self.assertEqual(usage.choose_provider(used, allowed=("codex",)), "codex")

    def test_ties_break_on_name(self):
        self.assertEqual(usage.choose_provider({"claude": w(0, 20), "codex": w(0, 20)}), "claude")


class UnavailableTiersTests(unittest.TestCase):
    def test_nothing_excluded_when_both_have_headroom(self):
        self.assertEqual(usage.unavailable_tiers({"claude": w(0, 10), "codex": w(0, 10)}), [])

    def test_a_spent_provider_is_excluded_but_frontier_remains(self):
        self.assertEqual(usage.unavailable_tiers({"claude": w(0, 75), "codex": w(0, 10)}), ["tier:claude"])

    def test_frontier_is_excluded_only_when_neither_is_usable(self):
        self.assertEqual(usage.unavailable_tiers({"claude": None, "codex": w(0, 70)}),
                         ["tier:claude", "tier:codex", "tier:frontier"])

    def test_local_is_never_excluded(self):
        excluded = usage.unavailable_tiers({"claude": None, "codex": None})
        for tier in usage.LOCAL_TIERS:
            self.assertNotIn(f"tier:{tier}", excluded)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_fleet_usage.py`
Expected: `AttributeError: module 'fleet.usage' has no attribute 'available'` and threshold assertion `75.0 != 70.0`.

- [ ] **Step 3: Rewrite `fleet/usage.py`**

```python
"""Deciding whether a frontier provider may take work right now.

The scanner measures each vendor's windows itself (see ``subscription``); this
module is the rule over that measurement. An unmeasured provider is unknown,
never zero: treating "no evidence" as "completely free" would send every
frontier issue at a window that might already be spent.
"""

from __future__ import annotations

import os

PROVIDERS = ("claude", "codex")

# Tiers that run on our own hardware. They meter nothing, so the usage gate has
# no opinion about them and must never exclude them from a claim.
LOCAL_TIERS = ("local", "local-coder")

# Refuse to start frontier work once this share of a window is gone. Claude is
# held to both its weekly and its five-hour window; Codex to its weekly only.
THRESHOLD = float(os.environ.get("FLEET_USAGE_THRESHOLD", "70"))


def available(name, window, threshold=None):
    threshold = THRESHOLD if threshold is None else threshold
    if not window:
        return False
    if window["seven_day"] >= threshold:
        return False
    if name == "claude" and window["five_hour"] >= threshold:
        return False
    return True


def choose_provider(used, allowed=PROVIDERS, threshold=None):
    """The allowed, available provider with the most weekly window left.

    Ties break on provider name so the choice is deterministic; with equal
    headroom either is equally good, and a stable answer reads better in a log.
    """
    candidates = [
        (100.0 - used[name]["seven_day"], name)
        for name in PROVIDERS
        if name in allowed and available(name, used.get(name), threshold)
    ]
    if not candidates:
        return None
    return sorted(candidates, key=lambda c: (-c[0], c[1]))[0][1]


def unavailable_tiers(used, threshold=None):
    """Tier labels that must not be claimed this scan.

    Expressed as labels because that is what the claim understands: these go
    straight into `bd ready --claim --exclude-label`, so an issue with no
    capacity is never claimed rather than claimed and then abandoned.
    """
    excluded = [f"tier:{name}" for name in PROVIDERS
                if not available(name, used.get(name), threshold)]
    if choose_provider(used, threshold=threshold) is None:
        excluded.append("tier:frontier")
    return excluded
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q test_fleet_usage.py`
Expected: `18 passed`.

Run: `python3 -m pytest -q .`
Expected: failures only in `test_agent_fleet_scan.py` referencing `percent_used`, `record_blind_run`, or `blind_run` (fixed in Task 6). Note the count.

- [ ] **Step 5: Commit**

```bash
git add fleet/usage.py test_fleet_usage.py
git commit -m "feat: gate frontier tiers on weekly and session windows at 70%"
```

---

### Task 6: Scanner uses the new poll; legacy gate and blind runs removed

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — constants near line 130-145 (`BACKEND`, `USAGE_THRESHOLD`, `HEADROOM_STATS`, `ON_UNKNOWN_USAGE`), functions `subscription_usage` and `usage_gate_blocks` (~257-318), `provider_usage` (~1430), the blind-run branch in `spawn` (~1543-1548), the `usage-gate` phase in `main` (~1590-1597), the `--ignore-usage-gate` argument (~1578).
- Modify: `OpenHands/devhost/test_agent_fleet_scan.py`.

**Interfaces:**
- Consumes: `subscription.poll`, `subscription.summary`.
- Produces: `CLAUDE_HOME`, `CODEX_HOME` module constants; `provider_usage()` now returns the Task 4 shape and prints the summary line.

- [ ] **Step 1: Write the failing tests** — add a class to `test_agent_fleet_scan.py`

```python
class ProviderUsageTests(unittest.TestCase):
    def test_polls_the_fleet_homes_and_prints_one_summary_line(self):
        printed = []
        snapshot = {"claude": {"five_hour": 12.0, "seven_day": 41.0}, "codex": None}
        with patch.object(scan.subscription, "poll", return_value=snapshot) as poll, \
                patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            used = scan.provider_usage()
        self.assertEqual(used, snapshot)
        poll.assert_called_once_with(scan.CLAUDE_HOME, scan.CODEX_HOME)
        self.assertIn("usage: claude 5h 12% / 7d 41%; codex unknown", printed)

    def test_no_blind_run_helpers_remain(self):
        self.assertFalse(hasattr(scan, "usage_gate_blocks"))
        self.assertFalse(hasattr(scan, "subscription_usage"))
        self.assertFalse(hasattr(scan.usage, "record_blind_run"))
```

Then find every existing test that references `percent_used`, `record_blind_run`, `blind_run_available`, `usage_gate_blocks`, `ON_UNKNOWN_USAGE`, `HEADROOM_STATS`, or `--ignore-usage-gate`:

Run: `grep -n "percent_used\|blind_run\|usage_gate_blocks\|ON_UNKNOWN_USAGE\|HEADROOM_STATS\|ignore_usage_gate\|ignore-usage-gate" test_agent_fleet_scan.py`

Delete those tests. They test behaviour the spec removes. If a test also covers something unrelated (for example `FrontierRoutingTests` cases that patch `provider_usage` with a dict of floats), update the patched return value to the new shape: `{"claude": {"five_hour": 5.0, "seven_day": 5.0}, "codex": {"five_hour": 5.0, "seven_day": 5.0}}` for "both have room", `None` for spent/unknown.

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_agent_fleet_scan.py -k ProviderUsage`
Expected: `AttributeError: module 'agent_fleet_scan' has no attribute 'subscription'` or the `hasattr` assertions fail.

- [ ] **Step 3: Implement**

Import: change `from fleet import beads, merge, project, recovery, sync, usage` to `from fleet import beads, merge, project, recovery, subscription, sync, usage`.

Delete the block from `# The local fleet has nothing to meter` through the `ON_UNKNOWN_USAGE = ...` line (`BACKEND`, `USAGE_THRESHOLD`, `HEADROOM_STATS`, `ON_UNKNOWN_USAGE`). Keep `HEADROOM_BASE` and `HEADROOM_OPENAI_BASE`; `tier_secrets` still routes ACP traffic through Headroom.

Add in their place:

```python
# The fleet's subscription homes, mounted into the container. The scanner runs
# as the same uid as the ACP agents, so it can read and refresh these itself.
CLAUDE_HOME = Path(os.environ.get("FLEET_CLAUDE_HOME", "/home/openhands/.claude"))
CODEX_HOME = Path(os.environ.get("FLEET_CODEX_HOME", "/home/openhands/.codex"))
```

Delete `subscription_usage()` and `usage_gate_blocks()` entirely. If `_default_state_dir`/`STATE_DIR` is only used by them, leave it: `STATE_DIR` is still used by the scan lock and pending-delete state.

Replace `provider_usage`:

```python
def provider_usage():
    """Each frontier provider's windows, or None where it could not be measured."""
    used = subscription.poll(CLAUDE_HOME, CODEX_HOME)
    print(subscription.summary(used))
    return used
```

In `spawn`, delete the four lines from `# Spending an unmeasured provider's one blind run` through `print(f"    spending the one blind run ...")`.

In `main`, replace:

```python
    phase("usage-gate")
    if not args.ignore_usage_gate and usage_gate_blocks():
        if not args.dry_run:
            key = canvas_key()
            drain_pending_deletions(key)
            queue_self_for_deletion(key)
        print("spawned 0 agent(s)")
        return 0
```

with:

```python
    phase("usage-gate")
    # Per-tier, not fleet-wide: local tiers meter nothing, so a spent
    # subscription excludes the frontier labels from the claim and nothing else.
```

and remove the `parser.add_argument("--ignore-usage-gate", ...)` lines.

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q .`
Expected: all pass. If a test fails on `provider_usage` being called with a network, patch `scan.subscription.poll` in it.

- [ ] **Step 5: Commit**

```bash
git add agent-fleet-scan.py test_agent_fleet_scan.py
git commit -m "feat: measure frontier usage in the scanner and drop the blind-run bootstrap"
```

---

### Task 7: Opus for the Claude tier; frontier tiers are terminal in escalation

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — `agent_settings` (~1457), `next_tier` (~604).
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`.

- [ ] **Step 1: Write the failing tests**

```python
class FrontierTierTests(unittest.TestCase):
    def test_the_claude_tier_runs_opus(self):
        settings = scan.agent_settings("claude")
        self.assertEqual(settings["agent_kind"], "acp")
        self.assertEqual(settings["acp_server"], "claude-code")
        self.assertEqual(settings["acp_model"], "opus")

    def test_a_declared_frontier_tier_outside_the_ladder_is_terminal(self):
        ladder = ["local", "local-coder", "frontier"]
        self.assertIsNone(scan.next_tier("claude", ladder))
        self.assertIsNone(scan.next_tier("codex", ladder))
        self.assertIsNone(scan.next_tier("frontier", ["local", "local-coder"]))

    def test_an_unknown_tier_still_restarts_at_the_bottom(self):
        self.assertEqual(scan.next_tier("typo", ["local", "local-coder"]), "local")

    def test_a_tier_in_the_ladder_escalates_normally(self):
        self.assertEqual(scan.next_tier("local", ["local", "local-coder", "frontier"]), "local-coder")
        self.assertIsNone(scan.next_tier("frontier", ["local", "local-coder", "frontier"]))
```

Also check for an existing test asserting `acp_model == "sonnet"`: `grep -n sonnet test_agent_fleet_scan.py`. Change it to `opus` if present.

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_agent_fleet_scan.py -k FrontierTier`
Expected: `'sonnet' != 'opus'` and `'local' is not None`.

- [ ] **Step 3: Implement**

In `agent_settings`, change `"acp_model": "sonnet"` to `"acp_model": "opus"`. Update the docstring's "verified 2026-09-11" line to add: `Opus by operator decision 2026-09-20: an issue sent to a frontier model should be finished by it.`

Replace `next_tier`:

```python
FRONTIER_TIERS = tuple(usage.PROVIDERS) + ("frontier",)


def next_tier(current, ladder):
    """The tier above *current*, or None at the top.

    A frontier tier that is not in the project's ladder was set by hand, and a
    hand-tagged issue that the frontier model failed twice has nowhere to go but
    a human: demoting it to local would be a treadmill. Any other unrecognised
    tier starts at the bottom rather than escalating straight to the most
    expensive one.
    """
    if current not in ladder:
        return None if current in FRONTIER_TIERS else ladder[0]
    position = ladder.index(current)
    return ladder[position + 1] if position + 1 < len(ladder) else None
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q .`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add agent-fleet-scan.py test_agent_fleet_scan.py
git commit -m "feat: run Opus for the Claude tier and stop rather than demote a failed frontier issue"
```

---

### Task 8: `ensure_tier_labels` on every enrolled repo

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — new function near `ensure_integration_branch` (~722); call site in `main`'s `sync` phase (~1520).
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`.

**Interfaces:**
- Produces: `ensure_tier_labels(repo, token) -> int` (labels created); `TIER_LABELS = {"tier:claude": "d97706", "tier:codex": "0ea5e9", "tier:frontier": "7c3aed"}`.
- Gitea: `GET /repos/{repo}/labels?limit=100` → list of `{"name", ...}`; `POST /repos/{repo}/labels` with `{"name", "color", "description"}`.

- [ ] **Step 1: Write the failing tests**

```python
class EnsureTierLabelsTests(unittest.TestCase):
    def test_creates_only_the_missing_labels(self):
        created = []

        def fake_gitea(path, token, method="GET", payload=None):
            if path == "/repos/o/r/labels?limit=100":
                return [{"name": "agent"}, {"name": "tier:codex"}]
            if path == "/repos/o/r/labels" and method == "POST":
                created.append(payload["name"])
                return {}
            self.fail(f"unexpected {method} {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            count = scan.ensure_tier_labels("o/r", "t")

        self.assertEqual(count, 2)
        self.assertEqual(sorted(created), ["tier:claude", "tier:frontier"])

    def test_is_a_no_op_when_all_exist(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/labels?limit=100"):
                return [{"name": n} for n in scan.TIER_LABELS]
            self.fail(f"unexpected {method} {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            self.assertEqual(scan.ensure_tier_labels("o/r", "t"), 0)

    def test_each_created_label_carries_its_colour(self):
        payloads = []

        def fake_gitea(path, token, method="GET", payload=None):
            if method == "POST":
                payloads.append(payload)
                return {}
            return []

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            scan.ensure_tier_labels("o/r", "t")
        self.assertEqual({p["name"]: p["color"] for p in payloads}, scan.TIER_LABELS)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_agent_fleet_scan.py -k EnsureTierLabels`
Expected: `AttributeError: ... no attribute 'ensure_tier_labels'`.

- [ ] **Step 3: Implement**

Add after `ensure_integration_branch`:

```python
# Hand-tagging is the way an issue reaches a frontier tier, so the labels have
# to exist before anyone can click them. Created once per repo; the read is one
# call per scan and the writes happen only the first time.
TIER_LABELS = {"tier:claude": "d97706", "tier:codex": "0ea5e9", "tier:frontier": "7c3aed"}


def ensure_tier_labels(repo, token):
    """Create any missing tier:* label on *repo*; return how many were created."""
    existing = {label.get("name") for label in gitea(f"/repos/{repo}/labels?limit=100", token) or []}
    created = 0
    for name, color in TIER_LABELS.items():
        if name in existing:
            continue
        gitea(f"/repos/{repo}/labels", token, "POST", {
            "name": name, "color": color,
            "description": f"Run this issue on the {name.split(':', 1)[1]} tier",
        })
        created += 1
    if created:
        print(f"  {repo}: created {created} tier label(s)")
    return created
```

In `main`, inside the `sync` phase, before `sync_all(...)` is called (find `phase("sync")`), add:

```python
        for repo in sorted(enrolled_repos() & set(repos)):
            try:
                ensure_tier_labels(repo, token)
            except Exception as exc:  # noqa: BLE001 - labels are a convenience, not a gate
                print(f"  {repo}: could not ensure tier labels ({exc})", file=sys.stderr)
```

Note `enrolled_repos()` reads Beads, so this must run where the queue is already known reachable; the sync phase is after `bot-login` and `tracked-repos`, which is fine. If `phase("sync")` runs before any bead exists for a brand-new repo, the labels appear on the scan after the first sync — acceptable.

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q .`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add agent-fleet-scan.py test_agent_fleet_scan.py
git commit -m "feat: create the tier labels on every enrolled repository"
```

---

### Task 9: Sync applies the project's default tier

**Files:**
- Modify: `OpenHands/devhost/fleet/sync.py` — `sync_repo` signature and the create call (~30-58).
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — `sync_all` call site (~762).
- Test: `OpenHands/devhost/test_fleet_sync.py`, `OpenHands/devhost/test_agent_fleet_scan.py`.

**Interfaces:**
- Produces: `sync.sync_repo(repo, issues, blockers_for, existing, default_tier="local")`.

- [ ] **Step 1: Write the failing tests** — in `test_fleet_sync.py`, first extend `_create` to record labels, then add tests

Change `_create` to:

```python
    def _create(self, title, *, body, external_ref, metadata, labels=None):
        self.created.append(external_ref)
        self.labels[external_ref] = labels
        return f"bead-for-{external_ref}"
```

and add `self.labels = {}` in `setUp` beside `self.created = []`.

Add tests:

```python
    def test_a_new_bead_without_a_label_gets_the_project_default_tier(self):
        sync.sync_repo("o/r", [issue(1)], lambda n: [], existing={}, default_tier="frontier")
        self.assertEqual(self.labels["gitea-o/r#1"], ["tier:frontier"])

    def test_a_declared_label_wins_over_the_project_default(self):
        tagged = dict(issue(1), labels=[{"name": "tier:codex"}])
        sync.sync_repo("o/r", [tagged], lambda n: [], existing={}, default_tier="frontier")
        self.assertEqual(self.labels["gitea-o/r#1"], ["tier:codex"])

    def test_the_default_default_is_local(self):
        sync.sync_repo("o/r", [issue(1)], lambda n: [], existing={})
        self.assertEqual(self.labels["gitea-o/r#1"], ["tier:local"])

    def test_an_existing_labelled_bead_is_not_relabelled_by_the_default(self):
        existing = {"gitea-o/r#1": {"id": "b1", "status": "open", "labels": ["tier:local-coder"]}}
        with patch("fleet.sync.beads.set_labels") as set_labels:
            sync.sync_repo("o/r", [issue(1)], lambda n: [], existing=existing, default_tier="frontier")
        set_labels.assert_not_called()
```

In `test_agent_fleet_scan.py`, add:

```python
class SyncDefaultTierTests(unittest.TestCase):
    def test_sync_all_passes_each_projects_default_tier(self):
        seen = {}

        def fake_sync_repo(repo, issues, blockers_for, existing, default_tier="local"):
            seen[repo] = default_tier
            return {}

        with patch.object(scan.beads, "index_by_external_ref", return_value={}), \
                patch.object(scan, "open_issues", return_value=[]), \
                patch.object(scan, "project_settings", side_effect=lambda repo, token: {"tier": "frontier" if repo == "o/hard" else "local"}), \
                patch.object(scan.sync, "sync_repo", side_effect=fake_sync_repo):
            scan.sync_all(["o/hard", "o/easy"], "t")

        self.assertEqual(seen, {"o/hard": "frontier", "o/easy": "local"})
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest -q test_fleet_sync.py test_agent_fleet_scan.py -k "default_tier or DefaultTier"`
Expected: `TypeError: sync_repo() got an unexpected keyword argument 'default_tier'` and `KeyError`/`AssertionError` on labels.

- [ ] **Step 3: Implement**

In `fleet/sync.py`, change the signature and the create call:

```python
def sync_repo(repo, issues, blockers_for, existing, default_tier="local"):
```

```python
        ids[ref] = beads.create(
            issue["title"],
            body=issue.get("body") or "",
            external_ref=ref,
            metadata={"repo": repo, "issue": issue["number"]},
            labels=[declared or f"tier:{default_tier}"],
        )
```

Update the docstring: add `*default_tier* labels a new bead that declares no tier of its own; it comes from the project's .fleet.json. A bead that already carries any tier label is never relabelled here, so escalation survives every scan.`

In `agent-fleet-scan.py` `sync_all`:

```python
    for repo in repos:
        ids.update(sync.sync_repo(
            repo,
            open_issues(repo, token),
            lambda number, r=repo: blockers(r, number, token),
            existing,
            default_tier=project_settings(repo, token)["tier"],
        ))
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m pytest -q .`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add fleet/sync.py test_fleet_sync.py agent-fleet-scan.py test_agent_fleet_scan.py
git commit -m "feat: label new beads with the project's default tier"
```

---

### Task 10: Handoff and design-doc updates

**Files:**
- Modify: `HANDOFF.md` — new top section.
- Modify: `agent-fleet-design.md` — the tiers table (search for `Nemotron 3.5 Lightning` / `sonnet`).

- [ ] **Step 1: Update `agent-fleet-design.md`**

In the tier table change the Claude row to `Claude Code ACP, Opus` and add one line under it: `Frontier tiers are claimable only while weekly usage is under 70%, and for Claude the five-hour window too. Measured directly by the scanner from the fleet's OAuth homes; see docs/superpowers/specs/2026-09-20-frontier-tiers-usage-gate-design.md.`

- [ ] **Step 2: Prepend to `HANDOFF.md`**

```markdown
## Current handoff — YYYY-MM-DD (today's date) frontier tiers gated on real usage

The scanner now measures Claude and Codex usage itself
(`fleet/subscription.py`), refreshing OAuth tokens in
`/home/openhands/.claude/.credentials.json` and `/home/openhands/.codex/auth.json`
inside the container and writing them back. Gate: weekly < 70% for both,
five-hour < 70% for Claude as well (`FLEET_USAGE_THRESHOLD`). Claude tier runs
Opus. `tier:claude`, `tier:codex`, `tier:frontier` labels are created on every
enrolled repo; `.fleet.json` `tier` is the default for new beads. A hand-tagged
frontier issue that fails twice goes `agent-stuck`, never back to local.

The blind-run bootstrap and the Headroom `/stats` dependency are gone. Headroom
still sits in the ACP request path via `ANTHROPIC_BASE_URL` / `OPENAI_BASE_URL`.

Each scan prints one `usage:` line. `unknown (<reason>)` there means the poll
failed and that tier is excluded until it succeeds.
```

- [ ] **Step 3: Commit**

```bash
git add HANDOFF.md agent-fleet-design.md
git commit -m "docs: record the frontier usage gate in the handoff and design"
```

---

### Task 11: Deploy and prove on a real issue

**Files:** none in the repo. Operational.

- [ ] **Step 1: Full suite green**

Run: `cd OpenHands/devhost && python3 -m pytest -q .`
Expected: all pass, `0 failed`.

- [ ] **Step 2: Deploy**

Run: `./deploy.sh`
Expected: every file `ok`, `deploy OK`.

- [ ] **Step 3: Dry run and read the usage line**

```bash
ssh yalt@192.168.1.154 'docker exec -e GITEA_TOKEN="$(cat ~/.config/agent-fleet/gitea-token)" \
  -e CANVAS_API_KEY="$(sudo cat ~/.openhands/agent-canvas/api-key.txt)" \
  openhands-agent-canvas python3 -u /home/openhands/.openhands/agent-fleet-scan.py --dry-run 2>&1 | grep -E "^usage:|\[phase\] done"'
```

Expected: `usage: claude 5h N% / 7d N%; codex 5h N% / 7d N%` with numbers, then `[phase] done`. The first run refreshes both tokens (Claude's expired 2026-09-11). If either says `unknown (...)`, read the reason; a `400` from the token endpoint means the refresh token itself is dead and the operator must log the CLI in again in that home (`claude login` / `codex login` as uid 10001 with `HOME` pointed at the mount). Stop and report; do not proceed to Step 4 with an unknown provider.

- [ ] **Step 4: Confirm the tokens were written back and are still readable by the CLIs**

```bash
ssh yalt@192.168.1.154 'sudo stat -c "%a %U %y" ~/agent-fleet/claude-home/.credentials.json ~/agent-fleet/codex-home/auth.json'
```

Expected: mode `600`, owner uid 10001, mtime within the last minute.

- [ ] **Step 5: Live proof**

On Gitea, in `yalt/agent-testbed` (`.fleet.json` there must not pin the ladder to local-only; check `curl .../raw/master/.fleet.json`), open one small, self-contained issue with the `agent` label and the `tier:claude` label. Example: "Add a `--version` flag to the CLI that prints the package version; add a unit test." Watch:

```bash
ssh yalt@192.168.1.154 'docker exec openhands-agent-canvas /home/openhands/.openhands/agent-tools/bd -C /home/openhands/.openhands/beads/fleet list --all --json' | python3 -c 'import sys,json;[print(b["id"],b["status"],(b.get("metadata") or {}).get("phase"),b.get("labels")) for b in json.load(sys.stdin) if "agent-testbed" in (b.get("external_ref") or "")]'
```

Expected sequence over ~3 scans: bead created with `tier:claude`; claimed with `worker_tier: claude`; conversation `agent_kind: acp`, `acp_model: opus`; candidate verified, PR opened, CI green, merged, bead closed. Also check Headroom saw traffic: `curl -s http://172.17.0.1:8787/stats | python3 -c 'import sys,json;print(json.load(sys.stdin)["subscription_window"]["poll_count"])'` from devhost should be > 0 after the run.

- [ ] **Step 6: Headroom (spec §5)**

On devhost: `sudo chmod 640 ~/agent-fleet/claude-home/.credentials.json` (group is already `yalt`), then restart Headroom with `CLAUDE_CONFIG_DIR=/home/user/agent-fleet/claude-home` in its environment (find how it is started: `ps -o args= -p $(pgrep -f "headroom proxy")` and its unit/launcher). Confirm `poll_count` climbs on its own within 10 minutes.

- [ ] **Step 7: Record the result in `HANDOFF.md`** under the section from Task 10 — the issue number, the conversation id, which provider ran it, and the first usage figures observed — and commit.

```bash
git add HANDOFF.md
git commit -m "docs: record the first frontier run and usage figures"
```
