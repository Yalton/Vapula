"""Ticket threads: read-only views of the scanner's workers.

The scanner records every worker it launches in fleet/view_registry (0600,
controller-only). Vapula mirrors those entries into its own store and
polls the live ones for events.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone

from fleet import isolation, view_registry
from vapula import worker_events

REQUIRED = ("container", "endpoint", "key", "conversation", "tier", "repo", "started_at")
DEAD_GRACE_SECONDS = 10
REVIEW_TITLE = "Review: "  # after the bead id in a reviewer run's title
# How the scanner's publication review repair prompt starts. Runs recorded before the scanner
# told review repairs apart (vap-z0az) say "repair"; their prompt shows which they were.
REVIEW_REPAIR_PROMPT = "Repair this verified candidate in /workspace. Fresh-context review findings"
VERDICT_WORDS = {"approve": "approved", "changes": "asked for changes",
                 "invalid": "verdict unreadable; reviewer ran again"}
_missing_since = {}


def sync(store, gitea_token=""):
    """Mirror the registry into *store*; *gitea_token* is redacted from every prompt shown."""
    live = []
    entries = view_registry.load()
    stages = run_stages(entries)
    for entry in entries.values():
        if not isinstance(entry, dict) or any(not entry.get(k) for k in REQUIRED):
            continue
        attempt, verdict = stages.get(entry["container"], ("", ""))
        thread_id = f"t-{entry['container']}"
        title = entry.get("title") or ""
        if entry.get("issue") is None and entry.get("source_bead"):
            # A repo bead run has no issue number; its bead id labels it instead.
            title = f"{entry['source_bead']} {title}".strip()
            if entry.get("attempt") == "review":
                # The read-only reviewer of the bead's candidate (vap-86bm): linked to the bead as its
                # live run while it works, never in place of the run that built the candidate.
                title = f"{entry['source_bead']} {REVIEW_TITLE}{entry.get('title') or ''}".strip()
        try:
            store.upsert_ticket(thread_id, contact_tier=entry["tier"], contact_id=entry.get("agent_id"), repo=entry["repo"],
                                title=title, issue=entry.get("issue"),
                                container=entry["container"], started_at=entry["started_at"],
                                stopped_at=entry.get("stopped_at"),
                                bead=entry.get("bead") if isinstance(entry.get("bead"), str) else "",
                                attempt=attempt, outcome=run_outcome(entry, verdict), tokens=run_tokens(entry))
            prompt_id = f"prompt-{entry['container']}"
            # Checked on every sync, not only when the ticket changed, so a
            # failed write is retried; the fixed id keeps it to one event.
            if (isinstance(entry.get("prompt"), str) and entry["prompt"]
                    and not store.has_event(thread_id, prompt_id)):
                # The registry stored it redacted; redacting again keeps a hand-edited entry safe.
                store.add_events(thread_id, [worker_events.prompt_event(
                    prompt_id, entry["prompt"], entry.get("prompt_at") or entry["started_at"],
                    (entry.get("broker_token"), entry.get("key"), gitea_token))])
            if entry.get("result"):
                # A transport error may have raced a controller stop before
                # its intent was recorded. The verified outcome supersedes it.
                store.remove_event(thread_id, f"worker-stopped-{entry['container']}")
                store.add_events(thread_id, [{"id": f"controller-result-{entry['container']}",
                                              "type": "error" if entry.get("result_failed") else "fleet.say",
                                              "timestamp": entry.get("result_at"),
                                              "error" if entry.get("result_failed") else "text":
                                              entry["result"] if entry.get("result_failed")
                                              else f"Controller: {entry['result']}"}])
        except Exception as exc:  # noqa: BLE001 - one bad entry must not hide the rest
            print(f"vapula: could not mirror {entry['container']} ({exc})", file=sys.stderr)
            continue
        if not entry.get("stopped_at"):
            live.append((thread_id, isolation.Worker(entry["container"], entry["endpoint"],
                                                     entry["key"], entry["conversation"],
                                                     entry.get("runtime") or isolation.LEGACY), 0))
    return live


def run_stages(entries):
    """Each registry entry's stage and, for a review, its verdict: {container: (attempt, verdict)}.

    Entries recorded before the scanner kept them are read from what else is known: a
    "repair" started on the review repair prompt was a review repair, and a review whose
    bead's next run was a review repair asked for changes.
    """
    runs = [e for e in (entries or {}).values()
            if isinstance(e, dict) and isinstance(e.get("container"), str)]
    stages = {}
    for entry in runs:
        attempt = entry.get("attempt") if isinstance(entry.get("attempt"), str) else ""
        prompt = entry.get("prompt") if isinstance(entry.get("prompt"), str) else ""
        if attempt == "repair" and prompt.startswith(REVIEW_REPAIR_PROMPT):
            attempt = "review-repair"
        verdict = entry.get("review_verdict") if entry.get("review_verdict") in VERDICT_WORDS else ""
        stages[entry["container"]] = (attempt, verdict)
    by_bead = {}
    for entry in runs:
        if isinstance(entry.get("bead"), str) and entry["bead"] and isinstance(entry.get("started_at"), str):
            by_bead.setdefault(entry["bead"], []).append(entry)
    for bead_runs in by_bead.values():
        bead_runs.sort(key=lambda e: e["started_at"])
        for run, after in zip(bead_runs, bead_runs[1:]):
            attempt, verdict = stages[run["container"]]
            if attempt == "review" and not verdict and stages[after["container"]][0] == "review-repair":
                stages[run["container"]] = (attempt, "changes")
    return stages


def run_outcome(entry, verdict=""):
    """How a stopped run ended, in a few words: its worker's status, a review's *verdict*,
    then the controller's verdict when that failed ("" while it runs or when nothing was
    recorded)."""
    if not entry.get("stopped_at"):
        return ""
    status = entry.get("terminal_status") if isinstance(entry.get("terminal_status"), str) else ""
    usage = entry.get("broker_usage") if isinstance(entry.get("broker_usage"), dict) else {}
    parts = [status.lower()] if status else []
    if verdict in VERDICT_WORDS:
        parts.append(VERDICT_WORDS[verdict])
    if status == "ERROR" and isinstance(usage.get("denied"), int) and usage["denied"] > 0:
        parts.append(f"broker refused {usage['denied']} request{'s' if usage['denied'] != 1 else ''}")
    if entry.get("result_failed") and isinstance(entry.get("result"), str) and entry["result"]:
        parts.append(entry["result"].split(":", 1)[0][:80])
    return "; ".join(parts)


def run_tokens(entry):
    """Broker-charged input plus output tokens; None when the run was not metered."""
    usage = entry.get("broker_usage")
    if not isinstance(usage, dict):
        return None
    counts = [usage.get("input_tokens"), usage.get("output_tokens")]
    if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in counts):
        return None
    return sum(counts)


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
        print(f"vapula: could not inspect {worker.container} ({exc})", file=sys.stderr)
        return False
    if state in {"running", "created", "restarting", "paused"}:
        _missing_since.pop(worker.container, None)
        return False
    if state not in {"", "exited", "dead"}:
        return False
    entry = view_registry.load().get(worker.container)
    if isinstance(entry, dict) and (entry.get("stopped_at") or entry.get("stop_requested_at")):
        _missing_since.pop(worker.container, None)
        return True
    first = _missing_since.setdefault(worker.container, time.monotonic())
    if time.monotonic() - first < DEAD_GRACE_SECONDS:
        return False
    _missing_since.pop(worker.container, None)
    if not view_registry.mark_unexpected_stop(worker.container):
        return True
    store.add_events(thread_id, [{"id": f"worker-stopped-{worker.container}",
                                  "type": "error", "timestamp": view_registry.now(),
                                  "error": "Worker stopped before its final events could be read."}])
    return True


def poll_succeeded(thread_id, worker):
    if thread_id == f"t-{worker.container}":
        _missing_since.pop(worker.container, None)


def prune(days=7):
    view_registry.prune(datetime.now(timezone.utc) - timedelta(days=days))


def ticket_tiers(contact):
    return {contact.tier} if "tickets" in contact.modes and contact.provider is None else set()


def ticket_contact(row, contacts):
    """Resolve a scanner ticket's recorded agent, with tier fallback for legacy runs only."""
    contact_id = row.get("contact")
    if contact_id:
        return next((contact.id for contact in contacts if contact.id == contact_id), None)
    listing = [contact for contact in contacts if row.get("tier") in ticket_tiers(contact)]
    listing.sort(key=lambda contact: bool(getattr(contact, "archived", False)))
    return listing[0].id if listing else None
