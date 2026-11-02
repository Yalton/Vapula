"""Pure admission rules for directly measured frontier usage."""
from __future__ import annotations

import math
import os
import re

PROVIDERS = ("claude", "codex")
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
LIMIT_SIGNS = ("usage limit", "usage cap", "subscription limit", "quota exhausted", "hit your limit")


def available(name, window, threshold=None):
    threshold = THRESHOLD if threshold is None else threshold
    # Temporary input compatibility for callers upgraded independently from the
    # scanner; production polling always supplies the two-window mapping.
    if isinstance(window, (float, int)):
        window = {"five_hour": window, "seven_day": window}
    if not window or window["seven_day"] >= threshold:
        return False
    return name != "claude" or window["five_hour"] < threshold


def choose_provider(used, allowed=PROVIDERS, threshold=None):
    candidates = [(100.0 - (used[name] if isinstance(used[name], (float, int)) else used[name]["seven_day"]), name) for name in PROVIDERS
                  if name in allowed and available(name, used.get(name), threshold)]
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


def limit_hit(events):
    """True when a worker's events carry an error naming a usage limit; assistant text never counts."""
    return any(isinstance(event, dict) and event.get("type") == "error" and limit_error(event.get("error"))
               for event in events or ())


def final_limit_hit(events):
    """True when the top-level session's last error names a usage limit and the session
    said nothing after it: a refusal it recovered from, or a child session's, never counts."""
    for event in reversed(list(events or ())):
        if not isinstance(event, dict) or event.get("childSessionId"):
            continue
        if event.get("type") == "token":
            return False
        if event.get("type") == "error":
            return limit_error(event.get("error"))
    return False


def _number(value):
    """A finite real int or float (bool is not a number here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def measured(window, provider="claude"):
    """True when *window* holds every utilization *provider* is admitted on."""
    required = ("seven_day",) if provider == "codex" else ("five_hour", "seven_day")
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
    for key in ("five_hour", "seven_day"):
        if not _number(window.get(key)) or window[key] < threshold:
            continue
        value = resets.get(key)
        if not _number(value):
            return None
        times.append(float(value))
    return max(times) if times else None
