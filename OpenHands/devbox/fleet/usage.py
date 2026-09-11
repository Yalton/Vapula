"""Choosing a frontier provider by how much of its subscription window is left.

Headroom republishes both vendors' windows in one payload, so a single call
answers "which of these has more room". A provider that has never been polled is
unknown, never zero: treating "no evidence" as "completely free" would send
every frontier issue at a window that might already be spent.
"""

from __future__ import annotations

import os
from pathlib import Path

PROVIDERS = ("claude", "codex")

# Tiers that run on our own hardware. They meter nothing, so the usage gate has
# no opinion about them and must never exclude them from a claim.
LOCAL_TIERS = ("local", "local-coder")

# Refuse to start frontier work once this share of a window is gone.
THRESHOLD = float(os.environ.get("FLEET_USAGE_THRESHOLD", "75"))

# Headroom only polls a provider's window once traffic has flowed through it, so
# an unknown provider cannot become known without spending one run on it.
# Excluding unknown providers outright deadlocks: escalation promotes work to a
# tier that can never be claimed and the chain stops with no error anywhere. One
# blind run per provider buys the first figure, and the marker makes it once.
STATE_DIR = Path(os.environ.get("FLEET_STATE_DIR")
                 or "/home/openhands/.openhands/agent-fleet-state")


def _blind_run_marker(provider, state_dir):
    return (state_dir or STATE_DIR) / f"blind-run-{provider}"


def blind_run_available(provider, state_dir=None):
    return not _blind_run_marker(provider, state_dir).exists()


def record_blind_run(provider, state_dir=None):
    """Remember that a provider's one unmetered run has been spent."""
    marker = _blind_run_marker(provider, state_dir)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(provider)


def percent_used(stats):
    """Percent of each provider's window consumed, or None where unpolled."""
    latest = (stats.get("subscription_window") or {}).get("latest") or {}
    seven_day = latest.get("seven_day") or {}
    primary = (latest.get("rate_limit") or {}).get("primary_window") or {}
    return {
        "claude": seven_day.get("utilization_pct"),
        "codex": primary.get("used_percent"),
    }


def choose_provider(used, allowed=PROVIDERS, threshold=None, state_dir=None):
    """The allowed provider with the most window left, or None if none qualify.

    A measured provider always wins over an unmeasured one. Only when nothing is
    measured does a provider with an unspent blind run get picked, which is what
    produces the first reading. Ties break on provider name so the choice is
    deterministic; with equal headroom either is equally good, and an
    arbitrary-but-stable answer is easier to read in a log than a random one.
    """
    threshold = THRESHOLD if threshold is None else threshold
    candidates = [
        (100.0 - percent, name)
        for name, percent in used.items()
        if name in allowed and percent is not None and percent < threshold
    ]
    if candidates:
        return max(candidates)[1]
    if any(percent is not None for name, percent in used.items() if name in allowed):
        return None  # measured and spent; a blind run is not a way around that
    blind = sorted(
        name for name in PROVIDERS
        if name in allowed and used.get(name) is None
        and blind_run_available(name, state_dir)
    )
    return blind[0] if blind else None


def unavailable_tiers(used, threshold=None, state_dir=None):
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
        if choose_provider(used, allowed=(name,), threshold=threshold,
                           state_dir=state_dir) is None
    ]
    if choose_provider(used, threshold=threshold, state_dir=state_dir) is None:
        excluded.append("tier:frontier")
    return excluded
