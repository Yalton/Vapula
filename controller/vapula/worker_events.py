"""Read worker conversation events into Vapula, and send user messages.

Each worker runtime is read through its own interface: the OpenCode server,
or Docker logs for Claude Code. A LEGACY (agent-server) worker has nothing to
read and takes no messages. Each poll asks for events at or after the newest
cached timestamp; the store drops duplicates by event id, so the overlap at
that timestamp is harmless.
"""

from __future__ import annotations

import sys

from fleet import isolation, view_registry

REQUEST_TIMEOUT = 4
# The prompt a worker was started on, shown as the first message of its attempt.
PROMPT_TYPE = "fleet.prompt"


def prompt_event(event_id, prompt, at, secrets=()):
    """The kickoff prompt as a cached event: one per attempt (its id), credentials removed."""
    return {"id": event_id, "type": PROMPT_TYPE, "timestamp": at,
            "text": view_registry.redact_prompt(prompt, secrets)}


def fetch_events(worker, since):
    """Events at or after *since*, oldest first, from the worker's own API."""
    if worker.runtime == isolation.OPENCODE:
        from fleet import opencode_worker
        return opencode_worker.fetch_events(worker, timeout=REQUEST_TIMEOUT)
    if worker.runtime == isolation.CLAUDE_CODE:
        from fleet import claude_worker
        return claude_worker.fetch_events(worker, since, timeout=REQUEST_TIMEOUT)
    if worker.runtime == isolation.ANTIGRAVITY:
        from fleet import antigravity_worker
        return antigravity_worker.fetch_events(worker, since, timeout=REQUEST_TIMEOUT)
    return []


def send_message(worker, text, *, provider="local", model=None):
    """Give a running worker the owner's message; raises if it was not accepted.

    *provider* picks the model an OpenCode prompt names; *model*, when given,
    is the model the attempt launched with. Headless Claude Code takes no
    input mid-turn: the engine queues its messages for a resumed turn.
    """
    if worker.runtime == isolation.OPENCODE:
        from fleet import opencode_worker
        opencode_worker.send_prompt(worker, text, opencode_worker.prompt_model(provider, model),
                                    timeout=REQUEST_TIMEOUT)
        return
    if worker.runtime == isolation.CLAUDE_CODE:
        raise RuntimeError("a Claude Code worker cannot take a message mid-turn")
    if worker.runtime == isolation.ANTIGRAVITY:
        raise RuntimeError("an Antigravity worker cannot take a message mid-turn")
    raise RuntimeError(f"a {worker.runtime} worker cannot take a message")


def poll_once(store, live, *, series_by_thread=None, on_error=None, on_success=None):
    added = 0
    series_by_thread = series_by_thread or {}
    for entry in live:
        thread_id, worker, bead_seq = entry[:3]
        # A team worker's entry adds its piece and role, so its events stay apart from its teammates'.
        tags = {"piece_id": entry[3], "role": entry[4]} if len(entry) == 5 else {}
        try:
            added += store.add_events(thread_id, fetch_events(worker, store.last_event_timestamp(thread_id, **tags)),
                                      bead_seq=bead_seq, series=series_by_thread.get(thread_id, 0), **tags)
            if on_success is not None:
                on_success(thread_id, worker)
        except Exception as exc:  # noqa: BLE001 - one worker must not starve the others
            print(f"vapula: events from {worker.container} failed ({exc})", file=sys.stderr)
            if on_error is not None:
                try:
                    on_error(thread_id, worker, exc)
                except Exception as callback_error:  # noqa: BLE001 - preserve other workers
                    print(f"vapula: could not settle {worker.container} ({callback_error})", file=sys.stderr)
    return added
