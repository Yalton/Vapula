"""Piece readiness for team jobs (spec: Pieces)."""

ACTIVE = {"building", "reviewing", "publishing", "awaiting-ci"}


def active(pieces):
    return [p for p in pieces if p["state"] in ACTIVE]


def ready(pieces, free_slots):
    """Pending pieces whose dependencies all merged, in creation order, at most *free_slots*."""
    merged = {p["id"] for p in pieces if p["state"] == "merged"}
    found = [p for p in pieces if p["state"] == "pending" and all(d in merged for d in p["depends_on"])]
    return found[:max(0, free_slots)]


def finished(pieces):
    live = [p for p in pieces if p["state"] != "cancelled"]
    return bool(live) and all(p["state"] == "merged" for p in live)


def idle(pieces):
    return not active(pieces) and not ready(pieces, len(pieces))
