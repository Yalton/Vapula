"""The job API's view of a direct thread, shared by the HTTP routes and callbacks.

A job is an ordinary direct thread that an API client created; this is the
only projection of it a client ever sees. Attempt details, messages and the
callback URL stay private.
"""

from __future__ import annotations

from urllib.parse import quote

from messenger.store import FINAL

CLIENT_REF_LIMIT = 200
CALLBACK_URL_LIMIT = 2048


def thread_link(public_url, row):
    """The Messenger UI address that opens *row*; relative when public_url is unset."""
    return (f"{public_url}/?contact={quote(row.get('contact') or '', safe='')}"
            f"&thread={quote(row['id'], safe='')}")


def view(row, *, gitea_url="", public_url=""):
    """The job body: GET /api/v1/jobs/{id} and the callback's "job".

    done: no further progress without help. A merged or failed job is over; a
    stalled one waits for a message or a retry and becomes not-done again if
    it gets one. held: queued and waiting for room (usage gate, worker limit).
    """
    state, repo = row["state"], row.get("repo") or ""
    return {
        "id": row["id"],
        "state": state,
        "reason": row.get("reason") or "",
        "held": state == "queued" and bool(row.get("held")),
        "contact": row.get("contact"),
        "repo": repo or None,
        "repo_url": f"{gitea_url.rstrip('/')}/{repo}" if repo and gitea_url else None,
        "pr_number": row.get("pr_number"),
        "pr_url": row.get("pr_url"),
        "client_ref": row.get("client_ref") or None,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "done": state in FINAL,
        "outcome": state if state in FINAL else None,
        "url": thread_link(public_url, row),
    }
