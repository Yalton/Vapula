"""Whether a contact may start a direct task now, and on which provider.

A pinned contact waits for its own provider; it never switches. The umbrella
Frontier contact takes whichever provider has room. Usage polling is slow
(it calls the vendors), so it is cached.
"""

from __future__ import annotations

import time
import math

from fleet import broker_client, subscription, usage

USAGE_STEP = 5  # a gate reason shows usage to this many percent, so a poll rewrites it only per step


def _shown(percent, gate):
    """Usage to the nearest step, or exact within a step of the gate, so rounding never puts a
    blocked window on the other side of the gate ('~80% (gate 82%)')."""
    if abs(percent - gate) < USAGE_STEP:
        return f"{percent:.0f}%"
    return f"~{USAGE_STEP * round(percent / USAGE_STEP):.0f}%"


class Capacity:
    def __init__(self, status=broker_client.status, ttl=60.0, clock=time.monotonic, threshold=None):
        self._status, self._ttl, self._clock = status, ttl, clock
        self._threshold = threshold  # a callable: the settings' usage gate; None: usage.THRESHOLD
        self._cached, self._at, self._error = None, None, ""

    def _gate(self):
        value = self._threshold() if self._threshold is not None else None
        return usage.THRESHOLD if value is None else float(value)

    def _usage(self):
        if self._at is not None and self._clock() - self._at < self._ttl:
            return self._cached, self._error
        try:
            providers = self._status()
            self._cached = {}
            for name in usage.PROVIDERS:
                report = providers.get(name) or {}
                window = report.get("window") if report.get("state") == "ok" else None
                self._cached[name] = window if self._measured(window, name) else None
            self._error = ""
        except (broker_client.BrokerUnavailable, RuntimeError) as exc:
            self._cached, self._error = {name: None for name in usage.PROVIDERS}, (
                f"broker unavailable ({subscription.redact(exc)[:300]})")
        self._at = self._clock()
        return self._cached, self._error

    def refresh(self):
        """Force the next decision to poll after a genuine provider-capacity refusal."""
        self._at = None

    @staticmethod
    def _measured(window, provider="claude"):
        required = ("seven_day",) if provider == "codex" else ("five_hour", "seven_day")
        return isinstance(window, dict) and all(
            isinstance(window.get(key), (int, float)) and not isinstance(window.get(key), bool)
            and math.isfinite(window[key]) for key in required)

    def decide(self, contact):
        if contact.tier in usage.LOCAL_TIERS:
            return contact.tier, ""
        used, error = self._usage()
        if error:
            return None, error
        gate = self._gate()
        if contact.provider:
            window = used.get(contact.provider)
            if usage.available(contact.provider, window, gate):
                return contact.provider, ""
            if not window:
                return None, f"{contact.provider} usage unknown (needs login?)"
            short = f"5h {_shown(window['five_hour'], gate)} / " if "five_hour" in window else ""
            return None, (f"{contact.provider} at {short}"
                          f"7d {_shown(window['seven_day'], gate)} (gate {gate:.0f}%)")
        chosen = usage.choose_provider(used, threshold=gate)
        if chosen:
            return chosen, ""
        if contact.local_fallback and all(self._measured(used.get(name), name) for name in usage.PROVIDERS):
            return "local", "both frontier providers are above the usage gate; using local fallback"
        return None, "no frontier provider under the usage gate (usage unknown for at least one provider)"


LIVE_FIELDS = ("provider", "input_tokens", "output_tokens", "requests", "denied", "budget", "active")


class LiveUsage:
    """Running workers' broker usage, by container, cached briefly.

    Thread views poll this, so one admin-socket call serves every poll within
    *ttl*. An unreachable broker reads as no usage, never as an error.
    """

    def __init__(self, fetch=lambda: broker_client.usage(timeout=2), ttl=5.0, clock=time.monotonic):
        self._fetch, self._ttl, self._clock = fetch, ttl, clock
        self._cached, self._at = {}, None

    def _grants(self):
        if self._at is None or self._clock() - self._at >= self._ttl:
            try:
                grants = self._fetch()
                self._cached = grants if isinstance(grants, dict) else {}
            except (broker_client.BrokerUnavailable, RuntimeError):
                self._cached = {}
            self._at = self._clock()
        return self._cached

    def get(self, container):
        """The public usage of *container*'s live grant, or None."""
        if not container:
            return None
        grant = self._grants().get(container)
        if not isinstance(grant, dict):
            return None
        return {key: grant.get(key) for key in LIVE_FIELDS}
