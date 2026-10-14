"""Deliver job callbacks from the store's outbox, signed, with retries.

Store.set_state queues a callback when a job thread is merged, fails or
stalls; this runs on its own loop, so a slow or dead receiver never holds up
the engine. Each POST is signed like Ancilla-Suite's Paimon webhooks:

    X-Vapula-Timestamp: <unix seconds>
    X-Vapula-Signature-256: sha256=<hex HMAC-SHA256(secret, "<timestamp>.<body>")>

Delivery is at least once (a crash mid-POST repeats it); X-Vapula-Event-Id
names the state change, so a receiver drops repeats by it. A failed POST is
retried after 30 s, 2 min, 10 min, then hourly, and given up a day after the
change, with a Messenger alert.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from fleet import view_registry
from messenger import jobs

BACKOFF = (30, 120, 600, 3600)  # seconds before each retry; the last repeats
GIVE_UP_SECONDS = 24 * 3600
TIMEOUT = 10
ERROR_LIMIT = 300


def sign(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    """The receiver's check, kept here for tests and as the reference."""
    return hmac.compare_digest(sign(secret, timestamp, body), signature or "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is a failed delivery: following it would leave callback_hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# No proxies from the environment either: the request goes where the URL says.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def post(url, body, headers, timeout=TIMEOUT):
    """POST and return the HTTP status; raises on a network error."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            response.read(4096)  # the reply is never used; read a little so the server can finish
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code


def _error(exc):
    if isinstance(exc, urllib.error.URLError):
        return f"{type(exc).__name__}: {exc.reason}"[:ERROR_LIMIT]
    return f"{type(exc).__name__}: {exc}"[:ERROR_LIMIT]


class Deliverer:
    def __init__(self, store, cfg, *, gitea_url="", clock=time.time, post=post, alert=view_registry.record_alert):
        self.store, self.cfg, self.gitea_url = store, cfg, gitea_url
        self.clock, self.post, self.alert = clock, post, alert

    def run_once(self):
        """Try every due callback once; returns how many were delivered."""
        delivered = 0
        for row in self.store.due_callbacks(self.clock()):
            delivered += self._deliver(row)
        return delivered

    def _client(self, name):
        return next((c for c in self.cfg.api_clients if c.name == name), None)

    def _deliver(self, row):
        client = self._client(row["client"])
        # Checked again here: the client may have been revoked or rescoped since.
        if client is None or not client.callback_secret:
            self._give_up(row, "the client or its callback secret is no longer configured")
            return 0
        if not client.may_call_back(row["url"]):
            self._give_up(row, "the callback URL is outside the client's callback_hosts")
            return 0
        snapshot = json.loads(row["snapshot"])
        pieces = ()
        if snapshot.get("kind") == "team":
            # Store.set_state keeps a team job's pieces in the snapshot, as they were at that
            # state change. A legacy row, queued before snapshots held pieces, has none, so it
            # carries the pieces as they are at delivery, not as they were when it was queued.
            pieces = snapshot["pieces"] if "pieces" in snapshot else self.store.pieces(snapshot["id"])
        body = json.dumps({
            "event": row["event"],
            "job": jobs.view(snapshot, gitea_url=self.gitea_url, public_url=self.cfg.public_url,
                             pieces=pieces),
            "delivered_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }).encode()
        timestamp = str(int(self.clock()))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Vapula-Messenger",
            "X-Vapula-Event": row["event"],
            "X-Vapula-Event-Id": row["event_id"],
            "X-Vapula-Timestamp": timestamp,
            "X-Vapula-Signature-256": sign(client.callback_secret, timestamp, body),
        }
        try:
            status = self.post(row["url"], body, headers)
            error = "" if 200 <= status < 300 else f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001 - any failure is a retry
            error = _error(exc)
        if not error:
            self.store.callback_tried(row["id"], status="delivered")
            return 1
        tries = row["attempts"] + 1
        next_at = self.clock() + BACKOFF[min(tries, len(BACKOFF)) - 1]
        if next_at - row["first_at"] > GIVE_UP_SECONDS:
            self._give_up(row, f"gave up after {tries} attempts: {error}")
        else:
            self.store.callback_tried(row["id"], status="pending", next_at=next_at, error=error)
        return 0

    def _give_up(self, row, error):
        self.store.callback_tried(row["id"], status="failed", error=error[:ERROR_LIMIT])
        self.alert(f"job {row['thread_id']} ({row['client']}): {row['event']} callback not delivered; {error}")
