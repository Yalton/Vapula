"""Whether a contact may start a direct task now, and on which provider.

A pinned contact waits for its own provider; it never switches. The umbrella
Frontier contact takes whichever provider has room. Usage polling is slow
(it calls the vendors), so it is cached.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
import json
import http.client
import sys
import urllib.parse
import urllib.request

from fleet import broker_client, subscription, usage

USAGE_STEP = 5  # a gate reason shows usage to this many percent, so a poll rewrites it only per step
LOCAL_SLOT_WAIT = "waiting for a free model slot"
USAGE_RECHECK_SECONDS = 900  # how often a usage pause re-reads usage when no reset time is known
_number = usage._number  # a finite real number, as usage.clears_at reads windows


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
        return usage.measured(window, provider)

    def _provider_clears_at(self, provider, window, gate):
        """Epoch seconds when every window blocking *provider* has reset, or None (usage.clears_at)."""
        return usage.clears_at(provider, window, gate)

    def over_fleet_gate(self, provider):
        """True when a measured window of *provider* is at or over the fleet usage gate.

        A contact past the gate is admitted until 100%, so a vendor refusal just under 100
        (rounding, poll lag) reads as available; a window over the fleet gate makes it plausible."""
        used, error = self._usage()
        window = used.get(provider) if not error else None
        if not self._measured(window, provider):
            return False
        gate = self._gate()
        return any(_number(window.get(key)) and window[key] >= gate for key in usage.WINDOW_LABELS)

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
        providers = (contact.provider,) if contact.provider else usage.AUTO_PROVIDERS
        if not contact.provider:
            if usage.choose_provider(used, threshold=gate) is not None:
                return None
            measured = [name for name in providers if self._measured(used.get(name), name)]
            if not measured:
                return None
            times = [self._provider_clears_at(name, used.get(name), gate) for name in measured]
            return None if any(t is None for t in times) else min(times)
        times = [self._provider_clears_at(name, used.get(name), gate) for name in providers]
        return None if any(t is None for t in times) else min(times)

    def decide(self, contact, *, work=None):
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
            return None, (f"{contact.provider} at {usage.describe(window, lambda value: _shown(value, gate))}"
                          f" (gate {gate:.0f}%)")
        chosen = usage.choose_provider(used, threshold=gate)
        if chosen:
            return chosen, ""
        if usage.requires_frontier_model(work, pinned_provider=contact.provider):
            return None, "no frontier provider under the usage gate (frontier model required)"
        if contact.local_fallback and sum(self._measured(used.get(name), name) for name in usage.AUTO_PROVIDERS) >= 2:
            return "local", "frontier providers are above the usage gate; using local fallback"
        return None, "no frontier provider under the usage gate (usage unknown for at least one provider)"

    def _contact_available(self, used, contact, fleet_gate):
        """True when *contact* is currently admissible under *used* and *fleet_gate*."""
        if contact.tier in usage.LOCAL_TIERS:
            return True
        gate = usage.VENDOR_LIMIT if contact.past_gate else fleet_gate
        if contact.provider:
            window = used.get(contact.provider)
            return self._measured(window, contact.provider) and usage.available(contact.provider, window, gate)
        return usage.choose_provider(used, threshold=gate) is not None

    def plan_usage(self, contact, fleet_threshold=None, *, alternatives=()):
        """Current usage, gate, and any over-gate warning for a project handoff plan."""
        if contact.tier in usage.LOCAL_TIERS:
            return {"gated": False, "provider": contact.tier,
                    "past_usage_gate": bool(contact.past_gate), "over_gate": False}, None
        fleet_gate = float(self._gate() if fleet_threshold is None else fleet_threshold)
        effective_gate = usage.VENDOR_LIMIT if contact.past_gate else fleet_gate
        used, error = self._usage()
        if error:
            return {"gated": True, "provider": contact.provider or "auto", "gate": effective_gate,
                    "fleet_gate": fleet_gate, "past_usage_gate": bool(contact.past_gate),
                    "known": False, "over_gate": False, "error": error}, None
        if contact.provider:
            window = used.get(contact.provider)
            is_measured = self._measured(window, contact.provider)
            windows = ({key: window[key] for key in usage.WINDOW_LABELS
                        if key in window and _number(window[key])} if is_measured else {})
            summary = usage.describe(window) if is_measured else None
            available = is_measured and usage.available(contact.provider, window, effective_gate)
            clears = (self._provider_clears_at(contact.provider, window, effective_gate)
                      if is_measured and not available else None)
        else:
            is_measured = any(self._measured(used.get(name), name) for name in usage.AUTO_PROVIDERS)
            windows = {name: {key: used[name][key] for key in usage.WINDOW_LABELS
                              if key in used[name] and _number(used[name][key])}
                       for name in usage.AUTO_PROVIDERS if self._measured(used.get(name), name)}
            summary = ", ".join(f"{name}: {usage.describe(used[name])}"
                                for name in usage.AUTO_PROVIDERS if self._measured(used.get(name), name)) or None
            available = usage.choose_provider(used, threshold=effective_gate) is not None
            if is_measured and not available:
                measured = [name for name in usage.AUTO_PROVIDERS if self._measured(used.get(name), name)]
                times = [self._provider_clears_at(name, used.get(name), effective_gate) for name in measured]
                clears = None if not times or any(t is None for t in times) else min(times)
            else:
                clears = None
        over_gate = bool(is_measured and not available)
        resume_at = datetime.fromtimestamp(clears, timezone.utc).isoformat(timespec="seconds") if clears is not None else None
        info = {
            "gated": True, "provider": contact.provider or "auto", "gate": effective_gate,
            "fleet_gate": fleet_gate, "past_usage_gate": bool(contact.past_gate),
            "known": bool(is_measured), "over_gate": over_gate,
            "windows": windows, "summary": summary, "resume_at": resume_at,
        }
        if not over_gate:
            return info, None
        alt_agents = [alt.id for alt in alternatives
                      if alt.id != contact.id and self._contact_available(used, alt, fleet_gate)]
        can_pass_gate = not contact.past_gate and (
            usage.available(contact.provider, used.get(contact.provider), usage.VENDOR_LIMIT)
            if contact.provider else usage.choose_provider(used, threshold=usage.VENDOR_LIMIT) is not None
        )
        info["alternatives"] = {"agents": alt_agents, "past_usage_gate": can_pass_gate}
        wait_part = f"new work will wait until {resume_at}." if resume_at else "new work will wait until usage resets."
        parts = [f"{contact.id} is over the {effective_gate:.0f}% usage gate ({summary}); {wait_part}"]
        options = []
        if alt_agents:
            options.append(f"use another agent ({', '.join(alt_agents)})")
        if can_pass_gate:
            options.append("set past_usage_gate: 'on'")
        if options:
            parts.append(f"Alternatives: {' or '.join(options)}.")
        return info, " ".join(parts)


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
