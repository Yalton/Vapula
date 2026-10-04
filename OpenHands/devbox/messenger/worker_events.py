"""Read worker conversation events into the messenger, and send user messages.

Each worker runtime is read through its own interface: agent-server REST,
the OpenCode server, or Docker logs for Claude Code. Each poll asks for
events at or after the newest cached timestamp; the store drops duplicates by
event id, so the overlap at that timestamp is harmless.
"""

from __future__ import annotations

import sys
from urllib.parse import urlencode

from fleet import isolation

REQUEST_TIMEOUT = 4
PAGE_LIMIT = 50


def fetch_events(worker, since):
    """Events at or after *since*, oldest first, from the worker's own API."""
    if worker.runtime == isolation.OPENCODE:
        from fleet import opencode_worker
        return opencode_worker.fetch_events(worker, timeout=REQUEST_TIMEOUT)
    if worker.runtime == isolation.CLAUDE_CODE:
        from fleet import claude_worker
        return claude_worker.fetch_events(worker, since, timeout=REQUEST_TIMEOUT)
    items, page = [], None
    for _ in range(PAGE_LIMIT):
        query = {"limit": 100, "sort_order": "TIMESTAMP"}
        if since:
            query["timestamp__gte"] = since
        if page:
            query["page_id"] = page
        result = isolation._request(worker.endpoint, worker.key,
                                    f"/api/conversations/{worker.conversation}/events/search?{urlencode(query)}",
                                    timeout=REQUEST_TIMEOUT)
        if not isinstance(result, dict):
            raise ValueError("worker events response is not an object")
        items.extend(item for item in result.get("items") or [] if isinstance(item, dict))
        page = result.get("next_page_id")
        if not page:
            break
    return items


def send_message(worker, text, *, provider="local"):
    """Give a running worker the owner's message; raises if it was not accepted.

    *provider* picks the model an OpenCode prompt names. Headless Claude Code
    takes no input mid-turn: the engine queues its messages for a resumed turn.
    """
    if worker.runtime == isolation.OPENCODE:
        from fleet import opencode_worker
        opencode_worker.send_prompt(worker, text, opencode_worker.prompt_model(provider),
                                    timeout=REQUEST_TIMEOUT)
        return
    if worker.runtime == isolation.CLAUDE_CODE:
        raise RuntimeError("a Claude Code worker cannot take a message mid-turn")
    payload = {"role": "user", "content": [{"type": "text", "text": text}], "run": True}
    try:
        isolation._request(worker.endpoint, worker.key,
                           f"/api/conversations/{worker.conversation}/events", "POST", payload)
    except RuntimeError as exc:
        # 429: the server saved the message but its run capacity is full; it
        # will pick the message up. Resending would duplicate it.
        if "429" not in str(exc):
            raise


def poll_once(store, live, *, series_by_thread=None):
    added = 0
    series_by_thread = series_by_thread or {}
    for thread_id, worker, bead_seq in live:
        try:
            added += store.add_events(thread_id, fetch_events(worker, store.last_event_timestamp(thread_id)),
                                      bead_seq=bead_seq, series=series_by_thread.get(thread_id, 0))
        except Exception as exc:  # noqa: BLE001 - one worker must not starve the others
            print(f"messenger: events from {worker.container} failed ({exc})", file=sys.stderr)
    return added
