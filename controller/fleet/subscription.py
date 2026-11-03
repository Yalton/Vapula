"""Direct subscription usage polling for frontier tiers.

The scanner owns the OAuth refreshes because the fleet credential homes are
mounted into its container.  Each vendor can fail independently: ``poll``
returns ``None`` for an unmeasured provider, which the gate treats as unsafe.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from fleet import usage

CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_BETA = "oauth-2025-04-20"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
HTTP_TIMEOUT = 15
# Cloudflare in front of the Claude token endpoint rejects Python's default
# User-Agent with 403 (error 1010) before the request reaches Anthropic.
USER_AGENT = "fleet-broker/1.0"
EXPIRY_BUFFER_S = 60
CODEX_STALE_S = 24 * 60 * 60
PROVIDERS = ("claude", "codex")
# Google's access (ya29.) and refresh (1//) tokens too: an agy error may echo them.
_SECRET = re.compile(r"(sk-ant-[A-Za-z0-9_-]+|Bearer [^\s'\"]+|eyJ[A-Za-z0-9_.-]+|rt-[A-Za-z0-9_-]+"
                     r"|ya29\.[A-Za-z0-9_.-]{20,}|1//0[A-Za-z0-9_-]{30,})")


class PollError(RuntimeError):
    """A usage poll failed; its message never contains an OAuth token."""


class CredentialMissing(PollError):
    """No usable login; an operator must log in again."""


def redact(text):
    return _SECRET.sub("[redacted]", str(text))


def _json(body):
    try:
        return json.loads(body.decode() or "null")
    except (ValueError, UnicodeDecodeError) as exc:
        raise PollError(f"unparseable response body: {exc.__class__.__name__}") from None


def _read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise CredentialMissing(f"{path} missing") from None
    except (OSError, ValueError) as exc:
        raise CredentialMissing(f"could not read {path}: {exc.__class__.__name__}") from None


def write_json_atomically(path, data):
    """Atomically replace credentials with private permissions."""
    path = Path(path)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            # A rotated refresh token that is lost in a crash logs the fleet out.
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise PollError(f"could not write {path}: {exc.__class__.__name__}") from None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


def _post_json(http, url, payload):
    status, body = http("POST", url, {"Content-Type": "application/json"}, json.dumps(payload).encode())
    if status in (400, 401):
        # The vendor rejected the refresh token: only a new login fixes that.
        raise CredentialMissing(f"token endpoint returned {status}")
    if status != 200:
        raise PollError(f"token endpoint returned {status}")
    return _json(body)


def _refresh_claude(path, data, oauth, http, now):
    reply = _post_json(http, CLAUDE_TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": oauth["refreshToken"], "client_id": CLAUDE_CLIENT_ID})
    try:
        new_oauth = dict(oauth)
        new_oauth["accessToken"] = reply["access_token"]
        new_oauth["refreshToken"] = reply.get("refresh_token") or oauth["refreshToken"]
        new_oauth["expiresAt"] = int((now + int(reply["expires_in"])) * 1000)
    except (KeyError, TypeError, ValueError) as exc:
        raise CredentialMissing(f"invalid token response: {exc.__class__.__name__}") from None
    saved = dict(data)
    saved["claudeAiOauth"] = new_oauth
    write_json_atomically(path, saved)
    return new_oauth


def claude_window(home, http, now):
    path = Path(home) / ".credentials.json"
    data = _read_json(path)
    oauth = data.get("claudeAiOauth") or {}
    if not oauth.get("accessToken"):
        raise CredentialMissing(f"{path} has no accessToken")
    if float(oauth.get("expiresAt") or 0) / 1000 - now < EXPIRY_BUFFER_S:
        if not oauth.get("refreshToken"):
            raise CredentialMissing(f"{path} token expired and no refreshToken")
        oauth = _refresh_claude(path, data, oauth, http, now)
    status, body = http("GET", CLAUDE_USAGE_URL, {"Authorization": f"Bearer {oauth['accessToken']}", "anthropic-beta": CLAUDE_BETA}, None)
    if status != 200:
        raise PollError(f"usage endpoint returned {status}")
    values = _json(body)
    try:
        # five_hour is null until the first request of a five-hour window: nothing used yet.
        five = values.get("five_hour")
        windows = {"five_hour": 0.0 if five is None else float(five["utilization"]),
                   "seven_day": float((values.get("seven_day") or {})["utilization"])}
    except (KeyError, TypeError, ValueError) as exc:
        raise PollError(f"invalid usage response: {exc.__class__.__name__}") from None
    resets = {}
    for name in ("five_hour", "seven_day"):
        try:
            stamp = _parse_rfc3339((values.get(name) or {}).get("resets_at"))
        except (AttributeError, TypeError):
            stamp = None  # a reset time is advisory
        if stamp is not None:
            resets[name] = stamp
    if resets:
        windows["resets_at"] = resets
    return windows


def _parse_rfc3339(stamp):
    if not stamp:
        return None
    stamp = stamp.strip().replace("Z", "+00:00")
    head, dot, tail = stamp.partition(".")
    if dot:
        fraction, plus, zone = tail.partition("+")
        stamp = f"{head}.{fraction[:6]}+{zone}" if plus else f"{head}.{fraction[:6]}"
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def _refresh_codex(path, data, tokens, http, now):
    reply = _post_json(http, CODEX_TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": CODEX_CLIENT_ID})
    try:
        refreshed = dict(tokens)
        refreshed["access_token"] = reply["access_token"]
        refreshed["refresh_token"] = reply.get("refresh_token") or tokens["refresh_token"]
    except (KeyError, TypeError) as exc:
        raise CredentialMissing(f"invalid token response: {exc.__class__.__name__}") from None
    if reply.get("id_token"):
        refreshed["id_token"] = reply["id_token"]
    saved = dict(data)
    saved["tokens"] = refreshed
    saved["last_refresh"] = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    write_json_atomically(path, saved)
    return refreshed


def _codex_usage(http, tokens):
    return http("GET", CODEX_USAGE_URL, {"Authorization": f"Bearer {tokens['access_token']}", "ChatGPT-Account-Id": tokens.get("account_id") or ""}, None)


def _codex_reset(window, now):
    """Epoch reset time of a Codex window: ``reset_at`` wins over ``reset_after_seconds``."""
    try:
        if window.get("reset_at") is not None:
            return float(window["reset_at"])
        if window.get("reset_after_seconds") is not None:
            return float(now) + float(window["reset_after_seconds"])
    except (TypeError, ValueError):
        pass  # a reset time is advisory
    return None


def codex_window(home, http, now):
    path = Path(home) / "auth.json"
    data = _read_json(path)
    tokens = data.get("tokens") or {}
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise CredentialMissing(f"{path} has no tokens")
    refreshed = _parse_rfc3339(data.get("last_refresh"))
    if refreshed is None or now - refreshed > CODEX_STALE_S:
        tokens = _refresh_codex(path, data, tokens, http, now)
        status, body = _codex_usage(http, tokens)
    else:
        status, body = _codex_usage(http, tokens)
        if status == 401:
            tokens = _refresh_codex(path, data, tokens, http, now)
            status, body = _codex_usage(http, tokens)
    if status != 200:
        raise PollError(f"usage endpoint returned {status}")
    values = (_json(body).get("rate_limit") or {})
    windows = {}
    resets = {}
    # Codex does not guarantee that “primary” means five hours or that a
    # secondary window exists. The current Pro payload exposes only a
    # 604800-second weekly primary window.
    for field, fallback in (("primary_window", "five_hour"), ("secondary_window", "seven_day")):
        window = values.get(field) or {}
        if not window:
            continue
        try:
            used = float(window["used_percent"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PollError(f"invalid usage response: {exc.__class__.__name__}") from None
        seconds = window.get("limit_window_seconds")
        if seconds == 18_000:
            name = "five_hour"
        elif seconds == 604_800:
            name = "seven_day"
        elif seconds is None:
            name = fallback
        else:
            continue
        windows[name] = used
        reset = _codex_reset(window, now)
        if reset is not None:
            resets[name] = reset
    if "seven_day" not in windows:
        raise PollError("invalid usage response: missing weekly window")
    if resets:
        windows["resets_at"] = resets
    return windows


def refresh_claude(home, http, now):
    """Refresh a Claude login in *home* and return its new OAuth mapping."""
    path = Path(home) / ".credentials.json"
    data = _read_json(path)
    oauth = data.get("claudeAiOauth") or {}
    if not oauth.get("refreshToken"):
        raise CredentialMissing(f"{path} has no refreshToken")
    return _refresh_claude(path, data, oauth, http, now)


def refresh_codex(home, http, now):
    """Refresh a Codex login in *home* and return its new token mapping."""
    path = Path(home) / "auth.json"
    data = _read_json(path)
    tokens = data.get("tokens") or {}
    if not tokens.get("refresh_token"):
        raise CredentialMissing(f"{path} has no refresh_token")
    return _refresh_codex(path, data, tokens, http, now)


def urllib_http(method, url, headers, body):
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def poll(claude_home, codex_home, http=None, now=None):
    http = http or urllib_http
    now = time.time() if now is None else now
    used = {}
    for name, reader, home in (("claude", claude_window, claude_home), ("codex", codex_window, codex_home)):
        try:
            used[name] = reader(home, http, now)
        except Exception as exc:  # one vendor must not hide the other
            used[name] = None
            print(f"usage: {name} unknown ({exc.__class__.__name__}: {redact(exc)})")
    return used


def summary(used):
    """One log line of every gated provider's usage; a provider absent from *used* is left out."""
    parts = []
    for name in usage.PROVIDERS:
        if name not in used:
            continue
        window = used.get(name)
        parts.append(f"{name} unknown" if window is None else f"{name} {usage.describe(window)}")
    return "usage: " + "; ".join(parts)
