"""Choosing a frontier provider by how much of its subscription window is left.

Headroom republishes both vendors' windows in one payload, so a single call
answers "which of these has more room". A provider that has never been polled is
unknown, never zero: treating "no evidence" as "completely free" would send
every frontier issue at a window that might already be spent.
"""

from __future__ import annotations

import os

PROVIDERS = ("claude", "codex")

# Refuse to start frontier work once this share of a window is gone.
THRESHOLD = float(os.environ.get("FLEET_USAGE_THRESHOLD", "75"))


def percent_used(stats):
    """Percent of each provider's window consumed, or None where unpolled."""
    latest = (stats.get("subscription_window") or {}).get("latest") or {}
    seven_day = latest.get("seven_day") or {}
    primary = (latest.get("rate_limit") or {}).get("primary_window") or {}
    return {
        "claude": seven_day.get("utilization_pct"),
        "codex": primary.get("used_percent"),
    }


def choose_provider(used, allowed=PROVIDERS, threshold=None):
    """The allowed provider with the most window left, or None if none qualify.

    Ties break on provider name so the choice is deterministic; with equal
    headroom either is equally good, and an arbitrary-but-stable answer is
    easier to reason about in a log than a random one.
    """
    threshold = THRESHOLD if threshold is None else threshold
    candidates = [
        (100.0 - percent, name)
        for name, percent in used.items()
        if name in allowed and percent is not None and percent < threshold
    ]
    if not candidates:
        return None
    return max(candidates)[1]


def unavailable_tiers(used, threshold=None):
    """Tier labels that must not be claimed this scan.

    Expressed as labels because that is what the claim understands: these go
    straight into `bd ready --claim --exclude-label`, so an issue with no
    capacity is never claimed rather than claimed and then abandoned. `local` is
    never here -- it meters nothing.
    """
    threshold = THRESHOLD if threshold is None else threshold
    excluded = [
        f"tier:{name}"
        for name in PROVIDERS
        if choose_provider(used, allowed=(name,), threshold=threshold) is None
    ]
    if choose_provider(used, threshold=threshold) is None:
        excluded.append("tier:frontier")
    return excluded
