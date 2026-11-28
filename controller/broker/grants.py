"""In-memory worker grants for the fleet credential broker.

A grant lets exactly one worker spend one provider's subscription until its
budget or deadline runs out. Grants live only in memory, so a broker restart
revokes all of them; usage records on disk outlive the grant for the scanner.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import secrets
import threading
import time
from pathlib import Path

from fleet.subscription import write_json_atomically

WORKER_NAME = re.compile(
    r"(?:fleet-worker-[0-9a-f]{16}|fleet-direct-[0-9a-f]{16})"
)
PROVIDERS = ("claude", "codex")
MAX_CONCURRENT = 4
# Fraction of a grant's token budget at which the broker injects a one-time
# wrap-up notice so the worker can save work and summarize before 429 (vap-w0w9).
SOFT_LIMIT_FRACTION = 0.85
# How long revoke() waits for the grant's in-flight requests to settle, so a
# drained response's charge is in the record it returns. It stays well under
# the admin client's 10 s socket timeout.
REVOKE_WAIT = 5.0


class Refused(Exception):
    """A request the broker will not forward, with its HTTP status."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


@dataclass
class Grant:
    worker: str
    provider: str
    budget: int | None  # None: no token cap, only the deadline
    deadline: float
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0
    denied: int = 0
    active: int = 0
    # Tokens held by admitted, still-open requests: each one's worst case
    # (input floor plus its output limit) until it settles.
    reserved: int = 0
    soft_warned: bool = False
    revoked: bool = False


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class GrantTable:
    def __init__(self, usage_dir: Path, clock=time.time):
        self.usage_dir, self.clock = Path(usage_dir), clock
        self._lock = threading.Lock()
        # Held from taking a record to writing it, so usage files are written
        # in the order their records were taken: a slower writer holding an
        # older record cannot overwrite a newer one.
        self._save_lock = threading.Lock()
        self._settled = threading.Condition(self._lock)
        self._by_digest: dict[str, Grant] = {}
        self._by_worker: dict[str, str] = {}

    def register(self, worker, provider, token_budget, deadline_seconds) -> str:
        if not isinstance(worker, str) or not WORKER_NAME.fullmatch(worker):
            raise ValueError("invalid worker name")
        if provider not in PROVIDERS:
            raise ValueError("unknown provider")
        if not ((token_budget is None or _positive_int(token_budget)) and _positive_int(deadline_seconds)):
            raise ValueError("budget must be null or a positive integer; deadline a positive integer")
        token = secrets.token_urlsafe(32)
        grant = Grant(worker, provider, token_budget, self.clock() + deadline_seconds)
        with self._lock:
            old = self._by_worker.pop(worker, None)
            if old:
                self._by_digest.pop(old, None)
            self._by_digest[_digest(token)] = grant
            self._by_worker[worker] = _digest(token)
        return token

    def check(self, token) -> Grant:
        grant = self._by_digest.get(_digest(token)) if token else None
        if grant is None:
            raise Refused(401, "unknown token")
        if self.clock() >= grant.deadline:
            raise Refused(401, "deadline passed")
        if grant.budget is not None and grant.input_tokens + grant.output_tokens >= grant.budget:
            raise Refused(429, "budget exhausted")
        return grant

    def admit(self, grant: Grant, reservation: int) -> None:
        """Admit one request, reserving its worst-case spend against the budget.

        check() alone compares only what has been charged, so a worker just
        under budget could otherwise open several huge requests at once. The
        reservation is held until finish() releases it.
        """
        self.acquire(grant)
        try:
            self.reserve(grant, reservation)
        except Refused:
            self.finish(grant, 0)
            raise

    def acquire(self, grant: Grant) -> None:
        """Take one of the grant's concurrency slots; finish() frees it.

        The proxy takes the slot before it reads a request body, so a worker
        cannot hold more than MAX_CONCURRENT connections mid-upload.
        """
        with self._lock:
            if grant.active >= MAX_CONCURRENT:
                raise Refused(403, "too many concurrent requests")
            grant.active += 1

    def reserve(self, grant: Grant, reservation: int) -> None:
        """Reserve an acquired request's worst case and count it as a request."""
        reservation = max(0, int(reservation))
        with self._lock:
            if grant.revoked:
                # A request still uploading when its grant was revoked.
                raise Refused(401, "grant revoked")
            spent = grant.input_tokens + grant.output_tokens
            if grant.budget is not None and spent + grant.reserved + reservation > grant.budget:
                raise Refused(429, "budget exhausted")
            grant.reserved += reservation
            grant.requests += 1

    def finish(self, grant: Grant, reservation: int) -> None:
        """Settle an admitted request: free its slot and release its reservation.

        Once a grant is revoked its on-disk record counts the requests still
        open, so each one settling rewrites it.
        """
        with self._save_lock:
            with self._lock:
                grant.active = max(0, grant.active - 1)
                grant.reserved = max(0, grant.reserved - max(0, int(reservation)))
                self._settled.notify_all()
                record = self._record(grant) if grant.revoked else None
            if record is not None:
                self._save(record)

    def charge(self, grant: Grant, input_tokens: int, output_tokens: int) -> None:
        with self._save_lock:
            with self._lock:
                grant.input_tokens += max(0, int(input_tokens))
                grant.output_tokens += max(0, int(output_tokens))
                record = self._record(grant)
            self._save(record)

    def deny(self, grant: Grant) -> None:
        with self._save_lock:
            with self._lock:
                grant.denied += 1
                record = self._record(grant)
            self._save(record)

    def usage(self, grant: Grant) -> dict:
        return {"worker": grant.worker, "provider": grant.provider,
                "input_tokens": grant.input_tokens, "output_tokens": grant.output_tokens,
                "requests": grant.requests, "denied": grant.denied}

    def _record(self, grant: Grant) -> dict:
        """The on-disk usage record; a revoked grant's lists requests still open."""
        record = self.usage(grant)
        if grant.revoked and grant.active:
            record["pending_requests"] = grant.active
        return record

    def consume_soft_warning(self, grant: Grant) -> tuple[int, int] | None:
        """Return (spent, budget) once when *grant* crosses the soft budget threshold."""
        if grant.budget is None:
            return None
        threshold = int(grant.budget * SOFT_LIMIT_FRACTION)
        with self._lock:
            if grant.soft_warned:
                return None
            spent = grant.input_tokens + grant.output_tokens
            if spent < threshold:
                return None
            grant.soft_warned = True
            return spent, grant.budget

    def live(self) -> dict[str, dict]:
        """Every live grant's usage so far, by worker (read-only)."""
        with self._lock:
            return {grant.worker: {**self.usage(grant), "budget": grant.budget,
                                   "active": grant.active, "soft_warned": grant.soft_warned}
                    for grant in self._by_digest.values()}

    def revoke(self, worker, wait: float | None = None) -> dict:
        """Kill a worker's token and return its usage record.

        Stopping a worker's container makes the proxy drain its open
        responses, whose charges land only when each request settles. So
        revoke waits (up to REVOKE_WAIT) for in-flight requests before taking
        the record; any still open after that are counted in
        ``pending_requests``, and finish() rewrites the on-disk record as each
        one settles.
        """
        if not isinstance(worker, str) or not WORKER_NAME.fullmatch(worker):
            return {}
        wait = REVOKE_WAIT if wait is None else wait
        with self._lock:
            digest = self._by_worker.pop(worker, None)
            grant = self._by_digest.pop(digest, None) if digest else None
            if grant is not None:
                grant.revoked = True
                end = time.monotonic() + wait
                while grant.active and (left := end - time.monotonic()) > 0:
                    self._settled.wait(left)
        if grant is not None:
            # Taken again under the save lock, which must come before _lock:
            # a request settling in between is then either in this record or
            # written after it.
            with self._save_lock:
                with self._lock:
                    record = self._record(grant)
                self._save(record)
            return record
        path = self.usage_dir / f"{worker}.json"
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, record: dict) -> None:
        write_json_atomically(self.usage_dir / f"{record['worker']}.json", record)
