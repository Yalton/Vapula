"""Whether a contact may start a direct task now, and on which provider.

A pinned contact waits for its own provider; it never switches. The umbrella
Frontier contact takes whichever provider has room. Usage polling is slow
(it calls the vendors), so it is cached.
"""

from __future__ import annotations

import time
import math
import json
import http.client
import sys
import urllib.parse
import urllib.request

from fleet import broker_client, subscription, usage

USAGE_STEP = 5  # a gate reason shows usage to this many percent, so a poll rewrites it only per step
LOCAL_SLOT_WAIT = "waiting for a free model slot"
USAGE_RECHECK_SECONDS = 900  # how often a usage pause re-reads usage when no reset time is known


def _number(value):
    """A finite real int or float (bool is not a number here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class CapacityUnavailable(RuntimeError):
    """Strict managed-help admission cannot prove that a local slot is free."""


def read_slots(model, endpoint):
    """Read llama-server's slots for one local model, bypassing the OpenAI /v1 path."""
    parts = urllib.parse.urlsplit(endpoint)
    url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/slots",
                                   urllib.parse.urlencode({"model": model}), ""))
    with urllib.request.urlopen(url, timeout=2) as response:
        return json.load(response)


def _shown(percent, gate):
    """Usage to the nearest step, or exact within a step of the gate, so rounding never puts a
    blocked window on the other side of the gate ('~80% (gate 82%)')."""
    if abs(percent - gate) < USAGE_STEP:
        return f"{percent:.0f}%"
    return f"~{USAGE_STEP * round(percent / USAGE_STEP):.0f}%"


class Capacity:
    def __init__(self, status=broker_client.status, ttl=60.0, clock=time.monotonic, threshold=None,
                 slots=read_slots):
        self._status, self._ttl, self._clock = status, ttl, clock
        self._threshold = threshold  # a callable: the settings' usage gate; None: usage.THRESHOLD
        self._cached, self._at, self._error = None, None, ""
        self._slots, self._slot_errors, self._slot_reservations = slots, set(), {}

    def begin_tick(self):
        """Forget provisional admissions; live slot state is read again on this tick."""
        self._slot_reservations.clear()

    def strict_local_free(self, model, endpoint):
        """Count free slots; unlike ordinary jobs, invalid or missing data is a refusal."""
        if not model or not endpoint:
            raise CapacityUnavailable("local model endpoint unavailable")
        try:
            slots = self._slots(model, endpoint)
        except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
            raise CapacityUnavailable("local model slot health unavailable") from exc
        if not isinstance(slots, list) or not slots or not all(
                isinstance(slot, dict) and isinstance(slot.get("is_processing"), bool) for slot in slots):
            raise CapacityUnavailable("local model slot health unavailable")
        return sum(not slot["is_processing"] for slot in slots)

    def local_wait(self, model, endpoint):
        """Reserve a free local slot for this tick, or return a visible wait reason.

        An endpoint without a working /slots API cannot veto a launch. Only a
        valid nonempty list where every available slot is occupied may gate it.
        """
        if not model or not endpoint:
            return None
        key = (endpoint, model)
        try:
            slots = self._slots(model, endpoint)
            if not isinstance(slots, list) or not slots or not all(
                    isinstance(slot, dict) and isinstance(slot.get("is_processing"), bool) for slot in slots):
                raise ValueError("invalid /slots response")
        except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
            if endpoint not in self._slot_errors:
                print(f"vapula: local model slots unavailable at {endpoint} ({exc}); allowing launches",
                      file=sys.stderr)
                self._slot_errors.add(endpoint)
            return None
        self._slot_errors.discard(endpoint)
        free = sum(not slot["is_processing"] for slot in slots)
        if free <= self._slot_reservations.get(key, 0):
            return LOCAL_SLOT_WAIT
        self._slot_reservations[key] = self._slot_reservations.get(key, 0) + 1
        return None

    def _gate(self, contact=None):
        """The usage gate for *contact*: the vendor limit when it is allowed past the gate."""
        if contact is not None and contact.past_gate:
            return usage.VENDOR_LIMIT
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
        return isinstance(window, dict) and all(_number(window.get(key)) for key in required)

    def _provider_clears_at(self, provider, window, gate):
        """Epoch seconds when every window blocking *provider* has reset, or None.

        Codex's five_hour is optional and admission ignores it, but a full one still makes Codex
        refuse, so it blocks here whenever it is reported."""
        if not self._measured(window, provider):
            return None
        resets = window.get("resets_at")
        resets = resets if isinstance(resets, dict) else {}
        times = []
        for key in ("five_hour", "seven_day"):  # _measured guarantees each provider's required ones
            if not _number(window.get(key)) or window[key] < gate:
                continue
            value = resets.get(key)
            if not _number(value):
                return None
            times.append(float(value))
        return max(times) if times else None

    def over_fleet_gate(self, provider):
        """True when a measured window of *provider* is at or over the fleet usage gate.

        A contact past the gate is admitted until 100%, so a vendor refusal just under 100
        (rounding, poll lag) reads as available; a window over the fleet gate makes it plausible."""
        used, error = self._usage()
        window = used.get(provider) if not error else None
        if not self._measured(window, provider):
            return False
        gate = self._gate()
        return any(_number(window.get(key)) and window[key] >= gate for key in ("five_hour", "seven_day"))

    def blocked_until(self, contact):
        """Epoch seconds when this frontier contact is no longer blocked by usage, or None.

        None when the contact is local, not blocked, or a blocking window has no reset time.
        A contact without a fixed provider clears when the earlier provider does.
        """
        if contact.tier in usage.LOCAL_TIERS:
            return None
        used, error = self._usage()
        if error:
            return None
        gate = self._gate(contact)
        providers = (contact.provider,) if contact.provider else usage.PROVIDERS
        times = [self._provider_clears_at(name, used.get(name), gate) for name in providers]
        return None if any(t is None for t in times) else min(times)

    def decide(self, contact):
        if contact.tier in usage.LOCAL_TIERS:
            return contact.tier, ""
        used, error = self._usage()
        if error:
            return None, error
        gate = self._gate(contact)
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
