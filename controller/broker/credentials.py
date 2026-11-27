"""The broker's single copy of each provider's OAuth login.

Only this process reads or refreshes these files. Refreshes are single-flight
per provider because a vendor may invalidate the old refresh token when it
issues a new one; two refreshers racing would log the fleet out.

Antigravity is the exception: its terms forbid third-party software from using
or refreshing its token, so the broker holds no Antigravity login. status()
only reports what its *antigravity_poll* measures (fleet.antigravity.usage_window,
which runs Google's own agy against the master home), cached for a while since
each poll starts the agy binary.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from fleet import subscription

PROVIDERS = ("claude", "codex")
FILES = {"claude": ".credentials.json", "codex": "auth.json"}


class NeedsLogin(Exception):
    """The provider has no usable login; an operator must run broker.login."""


class _RefreshNeeded(Exception):
    """A usage reader asked for a refresh; status() does it single-flight instead."""


class CredentialStore:
    def __init__(self, root: Path, http=subscription.urllib_http, clock=time.time,
                 antigravity_poll=None, antigravity_ttl=120.0, antigravity_home: Path | None = None):
        self.root, self.http, self.clock = Path(root), http, clock
        # None: Antigravity is off (no poll configured); its status reads "off".
        self._agy_poll, self._agy_ttl = antigravity_poll, float(antigravity_ttl)
        self._agy_home = Path(antigravity_home) if antigravity_home is not None else None
        self._agy_lock = threading.Lock()
        self._agy_report, self._agy_at, self._agy_seen = None, None, None
        self._locks = {name: threading.Lock() for name in PROVIDERS}
        self._state = {name: "ok" for name in PROVIDERS}
        # The credential file's identity when the state was recorded: a
        # needs-login verdict is only kept while the file it judged is unchanged.
        self._seen = {name: None for name in PROVIDERS}

    def home(self, provider: str) -> Path:
        return self.root / provider

    def _path(self, provider: str) -> Path:
        return self.home(provider) / FILES[provider]

    def _signature(self, provider: str):
        try:
            stat = self._path(provider).stat()
        except OSError:
            return None
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _mark(self, provider: str, state: str) -> None:
        self._state[provider] = state
        self._seen[provider] = self._signature(provider)

    def state(self, provider: str) -> str:
        if not self._path(provider).is_file():
            return "needs-login"
        # A fresh broker.login (or any other rewrite) supersedes a stale verdict.
        if self._state[provider] == "needs-login" and self._signature(provider) != self._seen[provider]:
            return "ok"
        return self._state[provider]

    def _read(self, provider: str) -> dict:
        try:
            return json.loads(self._path(provider).read_text())
        except (OSError, ValueError):
            self._mark(provider, "needs-login")
            raise NeedsLogin(provider) from None

    def _access_token(self, provider: str):
        data = self._read(provider)
        if provider == "claude":
            return (data.get("claudeAiOauth") or {}).get("accessToken")
        return (data.get("tokens") or {}).get("access_token")

    def _claude_expiring(self) -> bool:
        oauth = self._read("claude").get("claudeAiOauth") or {}
        return float(oauth.get("expiresAt") or 0) / 1000 - self.clock() < subscription.EXPIRY_BUFFER_S

    def _needs_refresh(self, provider: str) -> bool:
        if provider == "claude":
            return self._claude_expiring()
        refreshed = subscription._parse_rfc3339(self._read("codex").get("last_refresh"))
        return refreshed is None or self.clock() - refreshed > subscription.CODEX_STALE_S

    def _refresh_once(self, provider: str, stale_token=None) -> None:
        """Refresh single-flight: skip it if another thread already did."""
        with self._locks[provider]:
            if stale_token is None:
                if not self._needs_refresh(provider):
                    return
            elif self._access_token(provider) != stale_token:
                return
            self._refresh_locked(provider)

    def headers(self, provider: str) -> dict[str, str]:
        # A successful read proves nothing about the login, so it never marks
        # the provider ok: after a rejected refresh the unchanged file still
        # holds the dead token, and only a refresh, a status poll or a
        # rewritten file (see state()) may clear needs-login.
        if provider == "claude":
            if self._claude_expiring():
                self._refresh_once("claude")
            oauth = self._read("claude").get("claudeAiOauth") or {}
            if not oauth.get("accessToken"):
                self._mark("claude", "needs-login")
                raise NeedsLogin("claude")
            return {"Authorization": f"Bearer {oauth['accessToken']}"}
        tokens = self._read("codex").get("tokens") or {}
        if not tokens.get("access_token"):
            self._mark("codex", "needs-login")
            raise NeedsLogin("codex")
        # Headroom sends a request to chatgpt.com whenever this header is
        # present, even empty; without it /v1/responses would fall through to
        # Headroom's plaintext ollama upstream with the ChatGPT token attached.
        return {"Authorization": f"Bearer {tokens['access_token']}",
                "ChatGPT-Account-Id": tokens.get("account_id") or ""}

    def refresh(self, provider: str, stale_token: str | None = None) -> None:
        """Refresh after the vendor rejected *stale_token* (single-flight).

        Concurrent requests that all got a 401 for the same token refresh
        once: the rest find the file already holds a different token and
        just retry with it.
        """
        with self._locks[provider]:
            if stale_token is not None and self._access_token(provider) != stale_token:
                return
            self._refresh_locked(provider)

    def _refresh_locked(self, provider: str) -> None:
        refresh = subscription.refresh_claude if provider == "claude" else subscription.refresh_codex
        try:
            refresh(self.home(provider), self.http, self.clock())
        except subscription.CredentialMissing as exc:
            # The token endpoint rejected the login (400/401) or the file is
            # unusable: only an operator can fix that.
            self._mark(provider, "needs-login")
            raise NeedsLogin(subscription.redact(exc)) from None
        except subscription.PollError as exc:
            # A 5xx/429 is transient; the next call tries again.
            self._mark(provider, "error")
            raise NeedsLogin(subscription.redact(exc)) from None
        self._mark(provider, "ok")

    def _window(self, provider: str):
        """Read usage without holding the provider lock across HTTP calls.

        Any refresh the read needs goes through the same single-flight path
        as headers(); the usage request itself runs unlocked.
        """
        reader = subscription.claude_window if provider == "claude" else subscription.codex_window
        token_urls = {subscription.CLAUDE_TOKEN_URL, subscription.CODEX_TOKEN_URL}

        def http(method, url, headers, body):
            if url in token_urls:
                raise _RefreshNeeded()
            status, reply = self.http(method, url, headers, body)
            if url == subscription.CLAUDE_USAGE_URL and status == 401:
                # claude_window would call a rejected token a generic error;
                # treat it like Codex's 401: refresh once, then retry.
                raise _RefreshNeeded()
            return status, reply

        if self._needs_refresh(provider):
            self._refresh_once(provider)
        before = self._access_token(provider)
        try:
            return reader(self.home(provider), http, self.clock())
        except _RefreshNeeded:
            self._refresh_once(provider, stale_token=before)
        try:
            return reader(self.home(provider), http, self.clock())
        except _RefreshNeeded:
            # Rejected even after a refresh: only a new login can fix that.
            raise subscription.CredentialMissing("usage endpoint rejected a freshly refreshed token") from None

    def status(self) -> dict:
        report = {}
        for provider in PROVIDERS:
            if not self._path(provider).is_file():
                self._mark(provider, "needs-login")
                report[provider] = {"state": "needs-login", "window": None, "detail": "no usable login"}
                continue
            try:
                window = self._window(provider)
            except subscription.CredentialMissing as exc:
                self._mark(provider, "needs-login")
                report[provider] = {"state": "needs-login", "window": None,
                                    "detail": subscription.redact(exc)}
                continue
            except NeedsLogin as exc:
                # _refresh_locked/_read already recorded needs-login or error.
                report[provider] = {"state": self._state[provider], "window": None,
                                    "detail": subscription.redact(exc)}
                continue
            except subscription.PollError as exc:
                self._mark(provider, "error")
                report[provider] = {"state": "error", "window": None, "detail": subscription.redact(exc)}
                continue
            except Exception as exc:  # noqa: BLE001 - a network error must not kill the reply
                self._mark(provider, "error")
                report[provider] = {"state": "error", "window": None,
                                    "detail": f"{exc.__class__.__name__}: {subscription.redact(exc)}"}
                continue
            self._mark(provider, "ok")
            report[provider] = {"state": "ok", "window": window, "detail": ""}
        report["antigravity"] = self.antigravity_status()
        return report

    def forget_usage(self, provider: str) -> None:
        """Drop *provider*'s cached usage: a worker just reported its limit, so the next
        status polls again instead of reporting usage the vendor already refused."""
        if provider != "antigravity":
            raise ValueError(f"no cached usage for {provider!r}")
        with self._agy_lock:
            self._agy_at = None
            self._agy_report = None
            self._agy_seen = None

    def antigravity_status(self) -> dict:
        """Antigravity's usage as agy reports it, polled at most once per TTL.

        "off" without a sign-in (or without a poll), "needs-login" once agy says
        the sign-in expired, "error" for any other failure: all gate its work.
        While state is "needs-login" and the .gemini credential signature is
        unchanged, skip re-polling agy across TTL expiry so expired auth does
        not repeatedly stall callers.
        """
        if self._agy_poll is None:
            return {"state": "off", "window": None, "detail": "Antigravity is not signed in"}
        from fleet import antigravity
        with self._agy_lock:
            sig = antigravity.credential_signature(self._agy_home)
            if self._agy_report is not None and self._agy_report.get("state") == "needs-login":
                if sig == self._agy_seen:
                    return dict(self._agy_report)
            elif self._agy_at is not None and self.clock() - self._agy_at < self._agy_ttl:
                return dict(self._agy_report)
            try:
                report = {"state": "ok", "window": self._agy_poll(), "detail": ""}
            except antigravity.NotConfigured:
                report = {"state": "off", "window": None, "detail": "Antigravity is not signed in"}
            except subscription.CredentialMissing as exc:
                report = {"state": "needs-login", "window": None, "detail": subscription.redact(exc)}
            except Exception as exc:  # noqa: BLE001 - one provider must not hide the others
                report = {"state": "error", "window": None,
                          "detail": f"{exc.__class__.__name__}: {subscription.redact(exc)}"[:500]}
            self._agy_report, self._agy_at = report, self.clock()
            self._agy_seen = antigravity.credential_signature(self._agy_home)
            return dict(report)
