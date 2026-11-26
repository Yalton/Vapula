"""Pure admission rules for directly measured frontier usage."""
from __future__ import annotations

import json
import math
import os
import re

# Subscription providers whose measured usage gates their work. Antigravity (Google's agy CLI) is
# gated like the others but never metered: no broker grant carries its traffic (vap-ysdr).
PROVIDERS = ("claude", "codex", "antigravity")
# The providers the umbrella Frontier tier (an Auto agent, an unpinned frontier ticket) picks
# between, sorted by highest available remaining usage headroom.
AUTO_PROVIDERS = ("claude", "codex", "antigravity")
# The providers whose workers spend through a broker grant, so a goal job's token budget meters
# them. Every other worker (local, antigravity) is charged nothing and bounded by its caps.
METERED = ("claude", "codex")
# The measured windows each provider is admitted on: every one must be under the gate. Codex's
# optional five_hour still blocks clears_at when reported. Antigravity's "quota" is its worst
# per-model bucket (fleet/subscription.antigravity_window).
WINDOWS = {"claude": ("five_hour", "seven_day"), "codex": ("seven_day",), "antigravity": ("quota",)}
PRIMARY_WINDOW = {"claude": "seven_day", "codex": "seven_day", "antigravity": "quota"}
WINDOW_LABELS = {"five_hour": "5h", "seven_day": "7d", "quota": "quota"}
# Ticket tiers (and settings providers) that run OpenCode on a fleet endpoint: never usage-gated.
LOCAL_TIERS = ("local",)
THRESHOLD = float(os.environ.get("FLEET_USAGE_THRESHOLD", "70"))
# Work allowed past the usage gate (an agent's past_usage_gate, or a job's override) runs until the
# vendor itself refuses: a window at 100% blocks it, anything under admits it.
VENDOR_LIMIT = 100.0


def gate(past_gate, threshold=None):
    """The threshold for work that is (or is not) allowed past the usage gate."""
    return VENDOR_LIMIT if past_gate else threshold


# Text a vendor's refusal carries when a subscription window is spent. Vapula's
# engine and the fleet scanner both read worker error events against this list.
LIMIT_SIGNS = ("usage limit", "usage cap", "subscription limit", "quota exhausted", "hit your limit",
               # Antigravity (agy 1.4.x changelog): its plan quota, and the paid AI-credit
               # overage the fleet never enables.
               "individual quota reached", "your ai credits balance is too low to continue")
# Google refusing for its own shared model capacity, or a rate limit (gRPC RESOURCE_EXHAUSTED,
# HTTP 429), not the account's quota: a transient error to retry later, never a usage pause.
# An error that also names a LIMIT_SIGN ("RESOURCE_EXHAUSTED: individual quota reached") is a limit.
CAPACITY_SIGNS = ("model_capacity_exhausted", "resource_exhausted")
# Words an engine searches cached events for before it reads them against LIMIT_SIGNS.
LIMIT_SEARCH = ("limit", "quota", "cap", "exhausted", "credits")
# Text of a refusal that only a new sign-in fixes (agy): the owner must sign in again.
AUTH_SIGNS = ("authentication expired",)


def available(name, window, threshold=None):
    threshold = THRESHOLD if threshold is None else threshold
    # Temporary input compatibility for callers upgraded independently from the
    # scanner; production polling always supplies the two-window mapping.
    if isinstance(window, (float, int)):
        window = {"five_hour": window, "seven_day": window}
    if not window:
        return False
    keys = WINDOWS.get(name, ("seven_day",))
    if not all(key in window for key in keys):
        return False
    return all(window[key] < threshold for key in keys)


# Labels that mark a bead/job as explicitly requiring a frontier model (must wait on frontier
# usage reset instead of falling back to local $0 when all frontier providers are gated).
FRONTIER_REQUIRED_LABELS = frozenset({
    "size:l", "size:xl", "frontier_only", "require_frontier", "frontier",
    "tier:claude", "tier:codex", "tier:antigravity",
})


def requires_frontier_model(work=None, *, pinned_provider=None) -> bool:
    """True when *work* (bead, thread, or work-order mapping) explicitly requires a frontier model."""
    if pinned_provider in PROVIDERS:
        return True
    if work is None:
        return False
    try:
        mapping = work if isinstance(work, dict) else dict(work)
    except (TypeError, ValueError):
        return False
    objects = [mapping]
    meta = mapping.get("metadata")
    if isinstance(meta, dict):
        objects.append(meta)
    ctx_raw = mapping.get("context_json")
    if isinstance(ctx_raw, dict):
        objects.append(ctx_raw)
    elif isinstance(ctx_raw, str) and ctx_raw.strip():
        try:
            parsed = json.loads(ctx_raw)
            if isinstance(parsed, dict):
                objects.append(parsed)
        except ValueError:
            pass
    for obj in objects:
        labels = obj.get("labels")
        if isinstance(labels, (list, tuple, set, frozenset)):
            for label in labels:
                if isinstance(label, str) and label.strip().lower() in FRONTIER_REQUIRED_LABELS:
                    return True
        if obj.get("require_frontier") is True or obj.get("frontier_only") is True:
            return True
        budget_class = obj.get("budget_class")
        if isinstance(budget_class, str) and budget_class.strip().lower() == "frontier":
            if obj.get("allow_local_fallback") is not True:
                return True
    return False


def primary_used(name, window):
    """Primary utilization percentage (0..100) for *name* (seven_day for claude/codex, quota for antigravity)."""
    if isinstance(window, (float, int)) and not isinstance(window, bool):
        return float(window)
    if not isinstance(window, dict):
        return None
    preferred = PRIMARY_WINDOW.get(name, "seven_day")
    for key in (preferred, "seven_day", "quota"):
        if _number(window.get(key)):
            return float(window[key])
    return None


def choose_provider(used, allowed=AUTO_PROVIDERS, threshold=None):
    """The Auto pick: the AUTO_PROVIDERS member with the most remaining headroom under the gate."""
    candidates = []
    for name in AUTO_PROVIDERS:
        if name not in allowed or not available(name, used.get(name), threshold):
            continue
        pct = primary_used(name, used.get(name))
        if pct is not None:
            candidates.append((100.0 - pct, name))
    return sorted(candidates, key=lambda item: (-item[0], item[1]))[0][1] if candidates else None


def unavailable_tiers(used, threshold=None):
    # Providers are an implementation detail of the one public frontier tier.
    return ["tier:frontier"] if choose_provider(used, threshold=threshold) is None else []


def set_threshold(value):
    """Use the fleet settings' usage gate (percent) for the rest of this process."""
    global THRESHOLD
    THRESHOLD = float(value)


def limit_error(text):
    """True when *text* (an error message) names a subscription usage limit."""
    flat = re.sub(r"\s+", " ", str(text or "")).lower()
    return any(sign in flat for sign in LIMIT_SIGNS)


def capacity_error(text):
    """True when *text* (an error message) is Google's transient capacity refusal, not a limit."""
    flat = re.sub(r"\s+", " ", str(text or "")).lower()
    return not limit_error(flat) and any(sign in flat for sign in CAPACITY_SIGNS)


def capacity_hit(events):
    """True when a worker's error events carry a transient capacity refusal (capacity_error)."""
    return any(capacity_error(text) for text in _error_texts(events))


def _error_texts(events):
    return [event.get("error") for event in events or ()
            if isinstance(event, dict) and event.get("type") == "error"]


def auth_expired(events):
    """True when a worker's error events say its sign-in expired: only the owner can fix that."""
    return any(sign in re.sub(r"\s+", " ", str(text or "")).lower()
               for text in _error_texts(events) for sign in AUTH_SIGNS)


def describe(window, shown=None):
    """A window's measured values, such as "5h 12% / 7d 41%" or "quota 64%".

    *shown*(percent) may format each value (capacity's rounding); "N%" otherwise."""
    shown = shown or (lambda value: f"{value:.0f}%")
    return " / ".join(f"{WINDOW_LABELS[key]} {shown(window[key])}"
                      for key in WINDOW_LABELS if _number((window or {}).get(key)))


def limit_hit(events):
    """True when a worker's events carry an error naming a usage limit; assistant text never counts."""
    return any(isinstance(event, dict) and event.get("type") == "error" and limit_error(event.get("error"))
               for event in events or ())


def final_limit_hit(events, matches=None):
    """True when the top-level session's last error names a usage limit and the session
    said nothing after it: a refusal it recovered from, or a child session's, never counts.
    *matches* replaces limit_error as the test of that error (final_capacity_hit)."""
    matches = matches or limit_error
    for event in reversed(list(events or ())):
        if not isinstance(event, dict) or event.get("childSessionId"):
            continue
        if event.get("type") == "token":
            return False
        if event.get("type") == "error":
            return matches(event.get("error"))
    return False


def final_capacity_hit(events):
    """final_limit_hit for a transient capacity refusal (capacity_error)."""
    return final_limit_hit(events, capacity_error)


def _number(value):
    """A finite real int or float (bool is not a number here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def measured(window, provider="claude"):
    """True when *window* holds every utilization *provider* is admitted on."""
    required = WINDOWS.get(provider, ("five_hour", "seven_day"))
    return isinstance(window, dict) and all(_number(window.get(key)) for key in required)


def clears_at(provider, window, threshold=None):
    """Epoch seconds when every window blocking *provider* has reset, or None.

    None when the window is unmeasured, nothing blocks, or a blocking window has
    no reset time. Codex's five_hour is optional and admission ignores it, but a
    full one still makes Codex refuse, so it blocks here whenever it is reported.
    """
    threshold = THRESHOLD if threshold is None else threshold
    if not measured(window, provider):
        return None
    resets = window.get("resets_at")
    resets = resets if isinstance(resets, dict) else {}
    times = []
    for key in WINDOW_LABELS:
        if not _number(window.get(key)) or window[key] < threshold:
            continue
        value = resets.get(key)
        if not _number(value):
            return None
        times.append(float(value))
    return max(times) if times else None
