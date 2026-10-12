"""Ticket threads: read-only views of the scanner's workers.

The scanner records every worker it launches in fleet/view_registry (0600,
controller-only). The messenger mirrors those entries into its own store and
polls the live ones for events.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from fleet import isolation, view_registry
from messenger import worker_events

REQUIRED = ("container", "endpoint", "key", "conversation", "tier", "repo", "started_at")


def sync(store, gitea_token=""):
    """Mirror the registry into *store*; *gitea_token* is redacted from every prompt shown."""
    live = []
    for entry in view_registry.load().values():
        if not isinstance(entry, dict) or any(not entry.get(k) for k in REQUIRED):
            continue
        thread_id = f"t-{entry['container']}"
        title = entry.get("title") or ""
        if entry.get("issue") is None and entry.get("source_bead"):
            # A repo bead run has no issue number; its bead id labels it instead.
            title = f"{entry['source_bead']} {title}".strip()
        try:
            store.upsert_ticket(thread_id, contact_tier=entry["tier"], repo=entry["repo"],
                                title=title, issue=entry.get("issue"),
                                container=entry["container"], started_at=entry["started_at"],
                                stopped_at=entry.get("stopped_at"))
            prompt_id = f"prompt-{entry['container']}"
            # Checked on every sync, not only when the ticket changed, so a
            # failed write is retried; the fixed id keeps it to one event.
            if (isinstance(entry.get("prompt"), str) and entry["prompt"]
                    and not store.has_event(thread_id, prompt_id)):
                # The registry stored it redacted; redacting again keeps a hand-edited entry safe.
                store.add_events(thread_id, [worker_events.prompt_event(
                    prompt_id, entry["prompt"], entry.get("prompt_at") or entry["started_at"],
                    (entry.get("broker_token"), entry.get("key"), gitea_token))])
        except Exception as exc:  # noqa: BLE001 - one bad entry must not hide the rest
            print(f"messenger: could not mirror {entry['container']} ({exc})", file=sys.stderr)
            continue
        if not entry.get("stopped_at"):
            live.append((thread_id, isolation.Worker(entry["container"], entry["endpoint"],
                                                     entry["key"], entry["conversation"],
                                                     entry.get("runtime") or isolation.LEGACY), 0))
    return live


def settle_if_dead(store, thread_id, worker, error):
    """Retire a scanner ticket only when Docker confirms its worker is gone.

    A failed event request alone is not evidence of termination: live workers
    can have a temporarily unavailable API. Inspect failures likewise leave
    the registry untouched for the next poll.
    """
    if not thread_id.startswith("t-") or thread_id != f"t-{worker.container}":
        return False
    try:
        state = isolation.container_state(worker.container)
    except Exception as exc:  # noqa: BLE001 - no Docker answer means no terminal proof
        print(f"messenger: could not inspect {worker.container} ({exc})", file=sys.stderr)
        return False
    if state in {"running", "created", "restarting", "paused"}:
        return False
    if state not in {"", "exited", "dead"}:
        return False
    view_registry.stopped(worker.container)
    store.add_events(thread_id, [{"id": f"worker-stopped-{worker.container}",
                                  "type": "error", "timestamp": view_registry.now(),
                                  "error": "Worker stopped before its final events could be read."}])
    return True


def prune(days=7):
    view_registry.prune(datetime.now(timezone.utc) - timedelta(days=days))


def ticket_tiers(contact):
    return {contact.tier} if "tickets" in contact.modes and contact.provider is None else set()
