"""Ticket threads: read-only views of the scanner's workers.

The scanner records every worker it launches in fleet/view_registry (0600,
controller-only). The messenger mirrors those entries into its own store and
polls the live ones for events.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from fleet import isolation, view_registry

REQUIRED = ("container", "endpoint", "key", "conversation", "tier", "repo", "started_at")


def sync(store):
    live = []
    for entry in view_registry.load().values():
        if not isinstance(entry, dict) or any(not entry.get(k) for k in REQUIRED):
            continue
        thread_id = f"t-{entry['container']}"
        try:
            store.upsert_ticket(thread_id, contact_tier=entry["tier"], repo=entry["repo"],
                                title=entry.get("title") or "", issue=entry.get("issue"),
                                container=entry["container"], started_at=entry["started_at"],
                                stopped_at=entry.get("stopped_at"))
        except Exception as exc:  # noqa: BLE001 - one bad entry must not hide the rest
            print(f"messenger: could not mirror {entry['container']} ({exc})", file=sys.stderr)
            continue
        if not entry.get("stopped_at"):
            live.append((thread_id, isolation.Worker(entry["container"], entry["endpoint"],
                                                     entry["key"], entry["conversation"],
                                                     entry.get("runtime") or isolation.AGENT_SERVER), 0))
    return live


def prune(days=7):
    view_registry.prune(datetime.now(timezone.utc) - timedelta(days=days))


def ticket_tiers(contact):
    return {contact.tier} if "tickets" in contact.modes and contact.provider is None else set()
