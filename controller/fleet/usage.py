"""Pure admission rules for directly measured frontier usage."""
from __future__ import annotations

import os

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
