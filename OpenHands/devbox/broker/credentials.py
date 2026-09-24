"""The broker's single copy of each provider's OAuth login.

Only this process reads or refreshes these files. Refreshes are single-flight
per provider because a vendor may invalidate the old refresh token when it
issues a new one; two refreshers racing would log the fleet out.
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


class CredentialStore:
    def __init__(self, root: Path, http=subscription.urllib_http, clock=time.time):
        self.root, self.http, self.clock = Path(root), http, clock
        self._locks = {name: threading.Lock() for name in PROVIDERS}
        self._state = {name: "ok" for name in PROVIDERS}

    def home(self, provider: str) -> Path:
        return self.root / provider

    def state(self, provider: str) -> str:
        if not (self.home(provider) / FILES[provider]).is_file():
            return "needs-login"
        return self._state[provider]

    def _read(self, provider: str) -> dict:
        try:
            return json.loads((self.home(provider) / FILES[provider]).read_text())
        except FileNotFoundError:
            self._state[provider] = "needs-login"
            raise NeedsLogin(provider) from None
        except (OSError, ValueError):
            self._state[provider] = "needs-login"
            raise NeedsLogin(provider) from None

    def _claude_expiring(self) -> bool:
        oauth = self._read("claude").get("claudeAiOauth") or {}
        return float(oauth.get("expiresAt") or 0) / 1000 - self.clock() < subscription.EXPIRY_BUFFER_S

    def headers(self, provider: str) -> dict[str, str]:
        if provider == "claude":
            if self._claude_expiring():
                with self._locks["claude"]:
                    if self._claude_expiring():  # another thread may have refreshed
                        self._refresh_locked("claude")
            oauth = self._read("claude").get("claudeAiOauth") or {}
            if not oauth.get("accessToken"):
                self._state["claude"] = "needs-login"
                raise NeedsLogin("claude")
            return {"Authorization": f"Bearer {oauth['accessToken']}"}
        tokens = self._read("codex").get("tokens") or {}
        if not tokens.get("access_token"):
            self._state["codex"] = "needs-login"
            raise NeedsLogin("codex")
        return {"Authorization": f"Bearer {tokens['access_token']}",
                "ChatGPT-Account-Id": tokens.get("account_id") or ""}

    def refresh(self, provider: str) -> None:
        with self._locks[provider]:
            self._refresh_locked(provider)

    def _refresh_locked(self, provider: str) -> None:
        refresh = subscription.refresh_claude if provider == "claude" else subscription.refresh_codex
        try:
            refresh(self.home(provider), self.http, self.clock())
        except subscription.PollError:
            self._state[provider] = "needs-login"
            raise NeedsLogin(provider) from None
        self._state[provider] = "ok"

    def status(self) -> dict:
        report = {}
        for provider in PROVIDERS:
            if self.state(provider) == "needs-login":
                report[provider] = {"state": "needs-login", "window": None, "detail": "no usable login"}
                continue
            reader = subscription.claude_window if provider == "claude" else subscription.codex_window
            try:
                with self._locks[provider]:
                    window = reader(self.home(provider), self.http, self.clock())
            except subscription.CredentialMissing as exc:
                detail = subscription.redact(exc)
                self._state[provider] = "needs-login"
                report[provider] = {"state": "needs-login", "window": None, "detail": detail}
                continue
            except subscription.PollError as exc:
                detail = subscription.redact(exc)
                self._state[provider] = "error"
                report[provider] = {"state": "error", "window": None, "detail": detail}
                continue
            self._state[provider] = "ok"
            report[provider] = {"state": "ok", "window": window, "detail": ""}
        return report
