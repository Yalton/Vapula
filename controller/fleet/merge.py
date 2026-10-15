"""Deciding whether a pull request may be merged without a human.

The gate fails closed. Every outcome other than an explicit, complete success
leaves the pull request alone, including the case where the repository publishes
no checks at all -- that is a project which has not earned unattended merges,
not a project that passes.
"""

from __future__ import annotations

RED = {"failure", "error"}
PENDING = {"pending", "running"}


def check_state(statuses):
    """Summarise commit statuses as green, red, pending or none."""
    if not statuses:
        return "none"
    states = [(s.get("status") or "").lower() for s in statuses]
    if any(s in RED for s in states):
        return "red"
    if any(s in PENDING for s in states):
        return "pending"
    # Gitea reports jobs excluded by an intentional workflow condition as
    # skipped.  They are neutral, but a skipped-only run proves no code check.
    if "success" in states and all(s in {"success", "skipped"} for s in states):
        return "green"
    return "pending"
