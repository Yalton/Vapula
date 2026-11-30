"""Vapula's own state: direct threads, attempts, messages, cached events.

Kept out of Beads on purpose: Beads is embedded Dolt, and a second writer
contends with the scanner. Every method checks a connection out of the
Store's pool for its own use and returns it, so the engine, poller, and HTTP
threads never use one at the same time.
"""

from __future__ import annotations

import json
import math
import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
import weakref
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fleet.opencode_config import TEAM_MCP_NAME, TEAM_TOOLS
from vapula import pieces as pieces_mod, store_schema, track_record
from vapula.approvals import ApprovalsMixin
from vapula.config import PAST_GATE, TEAM_LIMITS

FINAL = {"done", "merged", "stalled", "failed", "stopped"}
TEAM_FINISHED = {"done", "merged", "failed", "stopping", "stopped"}  # rejects new owner work
# A job in one of these waits on nobody but its owner, so it no longer counts against its client's limit.
JOB_DONE = FINAL | {"needs-you"}
# A job thread entering one of these queues a callback to its client.
CALLBACK_EVENTS = {"done": "job.finished", "merged": "job.finished", "failed": "job.finished", "stalled": "job.stalled",
                  "stopped": "job.stalled", "needs-you": "job.stalled"}
TEAM_STATES = {"queued", "leading", "running", "final-review", "epic-final-pending", "needs-you", "stopping", "stopped",
               "done", "merged", "failed"}
ATTEMPT_FIELDS = {"cleanup_done", "review_scope_hash", "container", "endpoint", "key", "conversation",
                  "opencode_turn_id", "opencode_user_id", "opencode_started_ms", "starting_sha", "stage",
                  "commit_sha", "status", "detail", "finished_at", "runtime", "model", "agent", "repo_shas_json",
                  "wip_sha", "token_budget", "tokens_spent", "review_contracts"}
THREAD_FIELDS = {"retries_used", "pr_number", "pr_url", "followups", "planner", "bead_seq",
                 "lead_runs", "invalid_batches", "final_rounds", "readable_repos_json", "bases_json", "bd_parent", "bd_closed",
                 "stop_message_id", "completion_summary", "review_pull", "reviewed_shas_json", "merged_at",
                 "resume_at", "usage_pauses", "released_branch", "contact", "goal_outcome", "inbox_dismissed_at"}
STALLED_INBOX_TTL_SECONDS = 7 * 86400  # Stalled failure notices auto-expire from Inbox after 7 days (vap-btmj).
BEAD_FIELDS = {"bd_id", "state", "commit_sha", "note"}
PIECE_FIELDS = {"builder", "state", "branch", "starting_sha", "commit_sha", "pr_number", "pr_url",
                "review_rounds", "rebases", "failures", "note", "checkout", "bd_id", "bd_closed", "last_failure"}
# Team roles that send and receive agent messages, as attempts.role names them; "owner" only sends.
AGENT_ROLES = {"lead", "builder", "piece-review", "final-review"}
AGENT_MESSAGE_LIMITS = ("message_chars", "messages_per_attempt", "message_interval_seconds", "messages_per_job",
                        "pair_exchanges", "agent_wakes", "repeat_window_seconds", "lead_tool_messages")
INBOX_MESSAGES, INBOX_BYTES = 20, 16 * 1024  # the most one inbox read returns
TOKEN_HASH = re.compile(r"[0-9a-f]{64}")
# The team MCP tools as each runtime names them: OpenCode team_<tool>, Claude Code mcp__team__<tool>.
TEAM_TOOL_NAMES = frozenset(name for tool in TEAM_TOOLS
                            for name in (f"{TEAM_MCP_NAME}_{tool}", f"mcp__{TEAM_MCP_NAME}__{tool}"))
TEAM_TOOL_ERROR = '{"error": '  # how a /team-mcp refusal's JSON starts (mcp.TeamServer.call)


def _team_refusal(output):
    """Whether a tool result *output* is /team-mcp's refusal: the JSON object mcp.TeamServer.call
    returns for a ToolError, {"error": <text>, ..., "unread": <count>}. A transport failure, the
    endpoint's 401 (no "unread") or a runtime's own error text is not one. OpenCode and Claude Code
    give the result as text (the refusal's reason, then the JSON); a dict or a list of content
    parts is read too."""
    if isinstance(output, dict):
        if isinstance(output.get("error"), str) and isinstance(output.get("unread"), int):
            return True
        output = output.get("text", output.get("content"))
    if isinstance(output, list):
        output = "\n".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in output)
    if not isinstance(output, str):
        return False
    start = output.find(TEAM_TOOL_ERROR)
    while start >= 0:
        try:
            data, _ = json.JSONDecoder().raw_decode(output, start)
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("unread"), int) and not isinstance(data["unread"], bool):
            return True
        start = output.find(TEAM_TOOL_ERROR, start + 1)
    return False
# Attempt statuses recorded once the worker's session has ended, before the attempt itself may finish.
SESSION_ENDED = {"FINISHED", "ERROR", "TIMED_OUT"}


def agent_address(role, piece=""):
    """The address *role* answers to: lead, p3 (its builder), reviewer:p3, final-reviewer, or owner."""
    return {"builder": piece, "piece-review": f"reviewer:{piece}",
            "final-review": "final-reviewer"}.get(role, role)


def hash_team_token(token):
    """What attempts.team_token_hash keeps. The token is 256 random bits, so SHA-256 needs no salt."""
    return hashlib.sha256(token.encode()).hexdigest()


class AgentMessageRefused(Exception):
    """Store.add_agent_message stored nothing. *limit* names the check that refused: "address" (no
    such recipient), "not-allowed" (the caller's permit refused the sender), "repeat" (the same text to the same address within repeat_window_seconds),
    "message_bytes" (more than one inbox read holds, INBOX_BYTES), or the TEAM_LIMITS key reached. *count* is how far the sender or job already got, *cap* the limit,
    and *retry_after* the seconds to wait (message_interval_seconds only)."""

    def __init__(self, limit, reason, *, count=None, cap=None, retry_after=None):
        super().__init__(reason)
        self.limit, self.count, self.cap, self.retry_after = limit, count, cap, retry_after


class JobLimit(Exception):
    """An API client already has as many open jobs as it may."""

    def __init__(self, open_jobs, limit):
        super().__init__(f"{open_jobs} open jobs, limit {limit}")
        self.open_jobs, self.limit = open_jobs, limit


class ComputeDisabled(RuntimeError):
    """A compute method was called on a Store opened without compute (compute.enabled is false)."""


class ComputeLimit(Exception):
    """An API client is at one of its compute caps. *limit* names it: 'concurrent', 'hourly', or
    'attempts' (requests in the last minute that ended without a host)."""

    def __init__(self, limit, count, cap):
        super().__init__(f"{count} runs, {limit} limit {cap}")
        self.limit, self.count, self.cap = limit, count, cap


# compute_runs.state: a run is live until it finishes, fails or is cancelled.
COMPUTE_LIVE = ("queued", "running")
COMPUTE_ENDED = ("finished", "failed", "cancelled")
COMPUTE_HOUR_SECONDS = 3600
# Requests that ended without ever having a host (no host free, no host can take the run, stopped
# or abandoned while queued) do not count towards a client's runs per hour. They are held to this
# many in any COMPUTE_ATTEMPT_SECONDS instead, so a client asking in a loop cannot fill the table.
COMPUTE_ATTEMPT_SECONDS = 60
COMPUTE_ATTEMPTS_PER_WINDOW = 10

# How often Store.wait looks again with no write seen: a write from another
# process (another Store on the same file) wakes nobody here.
WAIT_RECHECK_SECONDS = 5


class _Connection(sqlite3.Connection):
    """Calls on_write when a `with db:` block that changed a thread ends, after
    its commit, so a waiter that wakes reads the change instead of the state
    before it. Store._bump marks the change: every thread write bumps the
    version, and writes that touch no thread (callbacks, attempts) wake nobody."""

    on_write = None  # a WeakMethod: a pooled connection must not keep its Store alive
    bumped = False
    pool = None  # the _Pool close() hands this connection back to, if any

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            wrote = self.on_write() if self.bumped and self.on_write is not None else None
            if wrote is not None:
                wrote()
            self.bumped = False

    def close(self):
        """Back to the pool when it has room, else really closed. Callers keep
        writing `with closing(store._connect()) as db, db:` as before."""
        if self.pool is None or not self.pool.give_back(self):
            super().close()


class _Pool:
    """Idle connections a Store reuses, so the WAL file stays open between calls.

    Before this, each call opened a connection and closed it; the last close of
    a WAL database checkpoints and deletes the -wal and -shm files, so every
    call recreated, wrote, fsynced and deleted them again (~20 MB/min of
    mostly-cancelled writes on a busy host). Now a connection goes back to the pool
    and the WAL persists for the Store's life.

    A connection is checked out by one thread at a time and handed back only
    after its `with db:` commit or rollback, so no two threads ever share a
    transaction, and a call nested inside another's transaction on the same
    thread gets a different connection, exactly as when each call opened its
    own. check_same_thread=False is needed only because the thread that hands
    a connection back is not always the one that takes it next; the pool lock
    guards the idle list, not the connection. One locked shared connection
    would have serialised every reader behind every writer's BEGIN IMMEDIATE
    and broken nested calls; a threading.local connection would still open and
    close one per ThreadingHTTPServer request thread.
    """

    KEEP = 8  # idle connections kept; more than that are closed on return

    def __init__(self):
        self.lock = threading.Lock()
        self.idle = []
        self.closed = False

    def take(self):
        with self.lock:
            return self.idle.pop() if self.idle else None

    def give_back(self, db):
        """Whether *db* went back to the idle list. A transaction the caller
        left open is rolled back first, as closing the connection would have."""
        try:
            if db.in_transaction:
                db.rollback()
        except sqlite3.Error:
            return False
        db.bumped = False
        with self.lock:
            if self.closed or len(self.idle) >= self.KEEP:
                return False
            self.idle.append(db)
            return True

    def close(self):
        with self.lock:
            self.closed, idle, self.idle = True, self.idle, []
        for db in idle:
            db.pool = None
            db.close()


class ProjectEpicTaken(ValueError):
    """An epic is already in another project that has not been released."""

    def __init__(self, epic, project_id):
        super().__init__(f"{epic} is already in project {project_id}")
        self.epic, self.project_id = epic, project_id


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store(ApprovalsMixin):
    @staticmethod
    def _team_key(api_client, team_id):
        return f"client:{api_client}:{team_id}" if api_client else f"owner:{team_id}"

    def __init__(self, path: Path, *, compute=False):
        """*compute*: config.json's compute.enabled. Only then do the compute tables exist and the
        compute_* methods work; otherwise the database is exactly as it was before the feature."""
        self.path = Path(path)
        self.compute = bool(compute)
        self.writes, self.written = 0, threading.Condition()  # Store.wait sleeps on these
        self._pool = _Pool()
        # Close the idle connections when the Store is dropped without close() (tests make many).
        self._closer = weakref.finalize(self, self._pool.close)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        store_schema.ensure_schema(self._connect)
        if self.compute:
            store_schema.ensure_compute_schema(self._connect)

    def _connect(self):
        """A connection for this caller alone until it closes it: an idle one from
        the pool, else a new one. Closing hands it back (see _Pool)."""
        db = self._pool.take()
        if db is not None:
            return db
        db = sqlite3.connect(self.path, timeout=30, factory=_Connection, check_same_thread=False)
        db.on_write = weakref.WeakMethod(self._wrote)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        # NORMAL in WAL mode: a commit survives Vapula crashing or being
        # killed, and the database never corrupts; only the last transactions
        # before a power loss or kernel crash may be lost. FULL would fsync the
        # WAL on every commit, on a disk where each sync costs ~30-50 ms.
        db.execute("PRAGMA synchronous=NORMAL")
        db.pool = self._pool
        return db

    def close(self):
        """Close the idle connections; one still checked out closes when handed back."""
        self._closer()

    def _wrote(self):
        with self.written:
            self.writes += 1
            self.written.notify_all()

    def wait(self, check, timeout, recheck=WAIT_RECHECK_SECONDS):
        """check()'s first truthy result, calling it now and after each write
        transaction until *timeout* seconds pass; then its last result.

        The caller's thread sleeps between writes (an HTTP request's, never the
        engine's). The write count is read before each check, so a write that
        lands during one is never slept through.
        """
        deadline = time.monotonic() + timeout
        while True:
            with self.written:
                seen = self.writes
            result = check()
            left = deadline - time.monotonic()
            if result or left <= 0:
                return result
            with self.written:
                if self.writes == seen:
                    self.written.wait(min(left, recheck))

    def _bump(self, db) -> int:
        db.bumped = True  # a thread changed: wake Store.wait once this commits
        db.execute("UPDATE meta SET v = v + 1 WHERE k = 'version'")
        return db.execute("SELECT v FROM meta WHERE k = 'version'").fetchone()[0]

    def _rows(self, sql, args=()):
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def coordination_register(self, principal_id, credential_hash, instance_id, runtime, model_provider,
                              model_id, repo, capabilities, *, clock, lease, beads_database=""):
        """Replace this runtime instance's old connection and issue a fresh fenced session."""
        session_id = f"cs-{secrets.token_hex(12)}"
        token = f"vcs_{secrets.token_urlsafe(32)}"
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()  # sample only after the write lock: contention must not backdate a lease
            generation = db.execute("SELECT COALESCE(MAX(generation), 0) + 1 FROM coordination_sessions "
                                    "WHERE principal_id = ? AND instance_id = ?",
                                    (principal_id, instance_id)).fetchone()[0]
            db.execute("UPDATE coordination_sessions SET ended_at = ? WHERE principal_id = ? AND instance_id = ? "
                       "AND ended_at IS NULL", (at, principal_id, instance_id))
            db.execute("INSERT INTO coordination_sessions (id, principal_id, instance_id, generation, token_hash, "
                       "credential_hash, runtime, model_provider, model_id, repo, capabilities_json, "
                       "started_at, last_heartbeat_at, expires_at, beads_database) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (session_id, principal_id, instance_id, generation, digest, credential_hash, runtime,
                        model_provider, model_id, repo, json.dumps(capabilities), at, at, at + lease,
                        beads_database))
        return {"sessionId": session_id, "sessionToken": token, "generation": generation}

    def coordination_session(self, token_hash, *, at):
        rows = self._rows("SELECT * FROM coordination_sessions WHERE token_hash = ? AND ended_at IS NULL "
                          "AND expires_at > ?", (token_hash, at))
        return rows[0] if rows else None

    def coordination_heartbeat(self, session_id, token_hash, generation, status, repo, bead_id, *, clock, lease,
                               model=None):
        """An expired, replaced or disconnected session cannot become live again.

        *model* is a (provider, id) pair that replaces the registered one, or None to keep it.
        """
        provider, model_id = model or (None, None)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            changed = db.execute("UPDATE coordination_sessions SET status = COALESCE(?, status), "
                                 "repo = COALESCE(?, repo), bead_id = COALESCE(?, bead_id), "
                                 "model_provider = COALESCE(?, model_provider), model_id = COALESCE(?, model_id), "
                                 "last_heartbeat_at = ?, expires_at = ? WHERE id = ? AND token_hash = ? "
                                 "AND generation = ? AND ended_at IS NULL AND expires_at > ?",
                                 (status, repo, bead_id, provider, model_id, at, at + lease, session_id,
                                  token_hash, generation, at))
            self._coordination_mail_prune(db, at)
            return changed.rowcount == 1

    def coordination_disconnect(self, session_id, token_hash, *, clock):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            changed = db.execute("UPDATE coordination_sessions SET ended_at = ? WHERE id = ? AND token_hash = ? "
                                 "AND ended_at IS NULL AND expires_at > ?", (at, session_id, token_hash, at))
            return changed.rowcount == 1

    def coordination_offline(self, *, at, since):
        """Sessions that ended or lapsed after *since* and before *at*, newest first (vap-z4yi)."""
        return self._rows("SELECT * FROM coordination_sessions WHERE (ended_at IS NOT NULL OR expires_at <= ?) "
                          "AND COALESCE(ended_at, expires_at) > ? ORDER BY COALESCE(ended_at, expires_at) DESC, id",
                          (at, since))

    def coordination_session_by_id(self, session_id):
        """One coordination session row in any state, or None."""
        rows = self._rows("SELECT * FROM coordination_sessions WHERE id = ?", (session_id,))
        return rows[0] if rows else None

    def coordination_live(self, *, at):
        return self._rows("SELECT * FROM coordination_sessions WHERE ended_at IS NULL AND expires_at > ? "
                          "ORDER BY repo, started_at, id", (at,))

    @contextmanager
    def _durable_claim_transaction(self):
        """Sync claim ledger commits before/after a separate Beads mutation."""
        with closing(self._connect()) as db:
            db.execute("PRAGMA synchronous=FULL")
            if db.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise RuntimeError("durable claim ledger unavailable")
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
            finally:
                db.execute("PRAGMA synchronous=NORMAL")

    @staticmethod
    def _coordination_claim_decision(db, session, repo, actor, client_ref, at):
        old = db.execute("SELECT * FROM coordination_claims WHERE principal_id = ? AND client_ref = ?",
                         (session["principal_id"], client_ref)).fetchone()
        if old:
            row = dict(old)
            return ("replayed" if row["repo"] == repo and row["actor"] == actor else "conflict"), row
        live = db.execute("SELECT 1 FROM coordination_sessions WHERE id = ? AND credential_hash = ? "
                          "AND ended_at IS NULL AND expires_at > ? AND repo = ?",
                          (session["id"], session["credential_hash"], at, repo)).fetchone()
        if not live:
            return "session_expired", None
        pending = db.execute("SELECT 1 FROM coordination_claims WHERE principal_id = ? AND state = 'pending'",
                             (session["principal_id"],)).fetchone()
        return ("pending" if pending else "eligible"), None

    def coordination_claim_inspect(self, session, repo, actor, client_ref, *, clock):
        """Read replay and pending state without reserving a new Beads mutation."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            return self._coordination_claim_decision(db, session, repo, actor, client_ref, clock())

    def coordination_claim_begin(self, session, repo, actor, client_ref, database, *, clock):
        """Reserve one external Beads claim attempt before invoking bd.

        A pending row is intentionally not retried after a crash or lost bd
        reply: the claim may already have committed in the other database.
        """
        with self._durable_claim_transaction() as db:
            at = clock()
            result, prior = self._coordination_claim_decision(db, session, repo, actor, client_ref, at)
            if result != "eligible":
                return result, prior
            try:
                db.execute("INSERT INTO coordination_claims (principal_id, client_ref, repo, session_id, actor, "
                           "state, database_name, request_token, created_at, updated_at) "
                           "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                           (session["principal_id"], client_ref, repo, session["id"], actor,
                            database, secrets.token_hex(16), at, at))
            except sqlite3.IntegrityError:
                return "pending", None
            return "created", None

    def coordination_claim_finish(self, principal_id, client_ref, state, bead_id, *, clock):
        assert state in {"claimed", "empty"}
        with self._durable_claim_transaction() as db:
            changed = db.execute("UPDATE coordination_claims SET state = ?, bead_id = ?, updated_at = ? "
                                 "WHERE principal_id = ? AND client_ref = ? AND state = 'pending'",
                                 (state, bead_id, clock(), principal_id, client_ref))
            if changed.rowcount != 1:
                prior = db.execute("SELECT state, bead_id FROM coordination_claims "
                                   "WHERE principal_id = ? AND client_ref = ?",
                                   (principal_id, client_ref)).fetchone()
                if not prior or (prior["state"], prior["bead_id"]) != (state, bead_id):
                    raise RuntimeError("claim reservation changed before result was recorded")

    def coordination_claim(self, principal_id, client_ref):
        rows = self._rows("SELECT * FROM coordination_claims WHERE principal_id = ? AND client_ref = ?",
                          (principal_id, client_ref))
        return rows[0] if rows else None

    def coordination_delegation(self, delegation_id, *, clock=None):
        if clock is not None:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                at = clock()
                db.execute("UPDATE coordination_delegations SET state = 'expired', updated_at = ? "
                           "WHERE id = ? AND state = 'proposed' AND expires_at <= ?",
                           (at, delegation_id, at))
        rows = self._rows("SELECT * FROM coordination_delegations WHERE id = ?", (delegation_id,))
        return rows[0] if rows else None

    def coordination_delegation_existing(self, principal_id, client_ref, *, clock=None):
        if clock is not None:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                at = clock()
                db.execute("UPDATE coordination_delegations SET state = 'expired', updated_at = ? "
                           "WHERE sender_principal = ? AND client_ref = ? AND state = 'proposed' "
                           "AND expires_at <= ?", (at, principal_id, client_ref, at))
        rows = self._rows("SELECT * FROM coordination_delegations WHERE sender_principal = ? "
                          "AND client_ref = ?", (principal_id, client_ref))
        return rows[0] if rows else None

    def coordination_delegation_offer(self, sender, receiver, *, repo, bead_id, sender_actor,
                                      receiver_actor, client_ref, fingerprint, reason, clock):
        """Reserve one live offer per origin Bead; references replay their original result."""
        with self._durable_claim_transaction() as db:
            at = clock()
            db.execute("UPDATE coordination_delegations SET state = 'expired', updated_at = ? "
                       "WHERE state = 'proposed' AND expires_at <= ?", (at, at))
            old = db.execute("SELECT * FROM coordination_delegations WHERE sender_principal = ? "
                             "AND client_ref = ?", (sender["principal_id"], client_ref)).fetchone()
            if old:
                return ("replayed" if old["fingerprint"] == fingerprint else "conflict"), dict(old)
            for role, participant in (("sender", sender), ("receiver", receiver)):
                live = db.execute("SELECT id FROM coordination_sessions WHERE id = ? "
                                  "AND credential_hash = ? AND ended_at IS NULL AND expires_at > ?",
                                  (participant["id"], participant["credential_hash"], at)).fetchone()
                if not live:
                    return f"{role}_expired", None
            try:
                delegation_id = f"cd-{secrets.token_hex(12)}"
                db.execute("INSERT INTO coordination_delegations (id, repo, bead_id, sender_principal, "
                           "sender_session, sender_actor, receiver_principal, receiver_session, receiver_actor, "
                           "client_ref, fingerprint, reason, created_at, expires_at, updated_at) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (delegation_id, repo, bead_id, sender["principal_id"], sender["id"],
                            sender_actor, receiver["principal_id"], receiver["id"], receiver_actor,
                            client_ref, fingerprint, reason, at, at + 900, at))
            except sqlite3.IntegrityError:
                return "busy", None
            return "created", dict(db.execute("SELECT * FROM coordination_delegations WHERE id = ?",
                                              (delegation_id,)).fetchone())

    def coordination_delegation_transition(self, delegation_id, receiver_session, action, *, clock):
        """A recipient can decline, or acknowledge an offer without changing Beads."""
        assert action in ("accepted", "declined")
        with self._durable_claim_transaction() as db:
            at = clock()
            row = db.execute("SELECT * FROM coordination_delegations WHERE id = ?",
                             (delegation_id,)).fetchone()
            if row is None or row["receiver_session"] != receiver_session:
                return "missing", None
            live = db.execute("SELECT id FROM coordination_sessions WHERE id = ? AND ended_at IS NULL "
                              "AND expires_at > ?", (receiver_session, at)).fetchone()
            if not live:
                return "receiver_expired", None
            if row["state"] == action:
                return "replayed", dict(row)
            if row["state"] != "proposed":
                return "conflict", dict(row)
            if row["expires_at"] <= at:
                db.execute("UPDATE coordination_delegations SET state = 'expired', updated_at = ? "
                           "WHERE id = ?", (at, delegation_id))
                return "expired", None
            db.execute("UPDATE coordination_delegations SET state = ?, updated_at = ? WHERE id = ?",
                       (action, at, delegation_id))
            return "changed", dict(db.execute("SELECT * FROM coordination_delegations WHERE id = ?",
                                              (delegation_id,)).fetchone())

    def coordination_handoff_bind(self, session, *, bead_id, database, gate_id, opencode_session,
                                  workspace, source_branch="", starting_sha="", clock):
        """Only the host runtime calls this after inspecting its gate and OpenCode session."""
        with self._durable_claim_transaction() as db:
            at = clock()
            live = db.execute("SELECT 1 FROM coordination_sessions WHERE id = ? AND credential_hash = ? "
                              "AND principal_id = ? AND repo = ? AND ended_at IS NULL AND expires_at > ?",
                              (session["id"], session["credential_hash"], session["principal_id"],
                               session["repo"], at)).fetchone()
            if not live:
                raise ValueError("coordination session is not live")
            old = db.execute("SELECT * FROM coordination_handoff_senders WHERE session_id = ?",
                             (session["id"],)).fetchone()
            identity = (session["credential_hash"], session["principal_id"], session["repo"],
                        bead_id, database, gate_id, opencode_session, workspace,
                        source_branch, starting_sha)
            if old:
                if tuple(old[key] for key in ("credential_hash", "principal_id", "repo", "bead_id",
                                               "database_name", "gate_id", "opencode_session", "workspace",
                                               "source_branch", "starting_sha")) != identity:
                    raise ValueError("coordination session is bound to another sender")
            else:
                db.execute("INSERT INTO coordination_handoff_senders "
                           "(session_id, credential_hash, principal_id, repo, bead_id, database_name, "
                           "gate_id, opencode_session, workspace, source_branch, starting_sha, created_at) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (session["id"], *identity, at))

    def coordination_handoff_bound(self, session_ids):
        """The subset of *session_ids* bound as OpenCode handoff senders (container sessions)."""
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        return {row["session_id"] for row in self._rows(
            f"SELECT session_id FROM coordination_handoff_senders WHERE session_id IN ({placeholders})", ids)}

    def coordination_handoff_sender(self, session_id):
        rows = self._rows("SELECT * FROM coordination_handoff_senders WHERE session_id = ?", (session_id,))
        return rows[0] if rows else None

    def coordination_handoff_publication(self, delegation_id):
        rows = self._rows("SELECT * FROM coordination_handoff_publications WHERE delegation_id = ?",
                          (delegation_id,))
        return rows[0] if rows else None

    def coordination_handoff_publications_pending(self):
        return self._rows("SELECT p.* FROM coordination_handoff_publications p "
                          "WHERE p.stage NOT IN ('passed', 'failed') ORDER BY p.created_at")

    def coordination_handoff_publication_request(self, delegation_id, *, source_branch,
                                                 starting_sha, clock):
        with self._durable_claim_transaction() as db:
            old = db.execute("SELECT * FROM coordination_handoff_publications WHERE delegation_id = ?",
                             (delegation_id,)).fetchone()
            if old:
                return dict(old)
            row = db.execute("SELECT state FROM coordination_delegations WHERE id = ?",
                             (delegation_id,)).fetchone()
            receipt = db.execute("SELECT prompt_state FROM coordination_handoff_receivers "
                                 "WHERE delegation_id = ?", (delegation_id,)).fetchone()
            if not row or row["state"] != "released" or not receipt or receipt["prompt_state"] != "submitted":
                raise ValueError("recipient handoff is not ready for publication")
            at = clock()
            db.execute("INSERT INTO coordination_handoff_publications "
                       "(delegation_id, branch, base_sha, source_branch, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?)",
                       (delegation_id, "delegation/" + delegation_id, starting_sha, source_branch, at, at))
            return dict(db.execute("SELECT * FROM coordination_handoff_publications "
                                   "WHERE delegation_id = ?", (delegation_id,)).fetchone())

    def coordination_handoff_publication_stage(self, delegation_id, expected, stage, *,
                                               commit_sha=None, pr_number=None, pr_url=None,
                                               ci_state=None, error_code="", error_detail="", clock):
        with self._durable_claim_transaction() as db:
            fields = ["stage = ?", "error_code = ?", "error_detail = ?", "updated_at = ?"]
            values = [stage, error_code, error_detail[:400], clock()]
            for name, value in (("commit_sha", commit_sha), ("pr_number", pr_number),
                                ("pr_url", pr_url), ("ci_state", ci_state)):
                if value is not None:
                    fields.append(name + " = ?")
                    values.append(value)
            changed = db.execute("UPDATE coordination_handoff_publications SET " + ", ".join(fields) +
                                 " WHERE delegation_id = ? AND stage = ?", (*values, delegation_id, expected))
            if changed.rowcount != 1:
                raise ValueError("publication state changed")

    def coordination_delegations_pending(self):
        return self._rows("SELECT * FROM coordination_delegations "
                          "WHERE state IN ('accepted', 'preparing', 'committed') ORDER BY created_at")

    def coordination_delegations_released(self):
        return self._rows("SELECT * FROM coordination_delegations WHERE state = 'released'")

    def coordination_delegation_stage(self, delegation_id, expected, state, *, workspace=None,
                                      error_code="", error_detail="", clock):
        with self._durable_claim_transaction() as db:
            at = clock()
            fields = ["state = ?", "error_code = ?", "error_detail = ?", "updated_at = ?"]
            values = [state, error_code, error_detail[:400], at]
            if workspace is not None:
                fields.append("workspace = ?")
                values.append(workspace)
            changed = db.execute("UPDATE coordination_delegations SET " + ", ".join(fields) +
                                 " WHERE id = ? AND state = ?", (*values, delegation_id, expected))
            if changed.rowcount != 1:
                raise ValueError("delegation state changed during handoff")

    def coordination_handoff_receiver_reserve(self, delegation_id, *, gate_id, container_name,
                                               password, clock):
        with self._durable_claim_transaction() as db:
            old = db.execute("SELECT * FROM coordination_handoff_receivers WHERE delegation_id = ?",
                             (delegation_id,)).fetchone()
            if old:
                return dict(old)
            db.execute("INSERT INTO coordination_handoff_receivers "
                       "(delegation_id, gate_id, container_name, password, created_at) VALUES (?, ?, ?, ?, ?)",
                       (delegation_id, gate_id, container_name, password, clock()))
            return dict(db.execute("SELECT * FROM coordination_handoff_receivers WHERE delegation_id = ?",
                                   (delegation_id,)).fetchone())

    def coordination_handoff_receiver_started(self, delegation_id, opencode_session, endpoint):
        with self._durable_claim_transaction() as db:
            row = db.execute("SELECT * FROM coordination_handoff_receivers WHERE delegation_id = ?",
                             (delegation_id,)).fetchone()
            if row is None or row["opencode_session"] not in ("", opencode_session):
                raise ValueError("recipient worker identity changed")
            db.execute("UPDATE coordination_handoff_receivers SET opencode_session = ?, endpoint = ? "
                       "WHERE delegation_id = ?", (opencode_session, endpoint, delegation_id))

    def coordination_handoff_receivers_finished(self):
        """Recipients whose publication passed or failed and whose container is still to go."""
        return self._rows("SELECT r.* FROM coordination_handoff_receivers r "
                          "JOIN coordination_handoff_publications p ON p.delegation_id = r.delegation_id "
                          "WHERE p.stage IN ('passed', 'failed') AND r.retired_at IS NULL "
                          "ORDER BY r.created_at")

    def coordination_handoff_receiver_retired(self, delegation_id, *, clock):
        with self._durable_claim_transaction() as db:
            db.execute("UPDATE coordination_handoff_receivers SET retired_at = ? "
                       "WHERE delegation_id = ? AND retired_at IS NULL", (clock(), delegation_id))

    def coordination_handoff_receiver(self, delegation_id):
        rows = self._rows("SELECT * FROM coordination_handoff_receivers WHERE delegation_id = ?",
                          (delegation_id,))
        return rows[0] if rows else None

    def coordination_handoff_prompt_transition(self, delegation_id, expected, state, *, prompt_id=None):
        if (expected, state) == ("pending", "submitting") and not prompt_id:
            raise ValueError("recipient prompt needs a durable input ID before submission")
        if state == "submitted" and not prompt_id:
            raise ValueError("recipient prompt needs a verified input ID")
        with self._durable_claim_transaction() as db:
            if (expected, state) == ("pending", "submitting"):
                changed = db.execute("UPDATE coordination_handoff_receivers "
                                     "SET prompt_state = ?, prompt_input_id = ? "
                                     "WHERE delegation_id = ? AND prompt_state = ? AND prompt_input_id = ''",
                                     (state, prompt_id, delegation_id, expected))
            elif state == "submitted":
                changed = db.execute("UPDATE coordination_handoff_receivers "
                                     "SET prompt_state = ?, prompt_input_id = ? "
                                     "WHERE delegation_id = ? AND prompt_state = ? "
                                     "AND prompt_input_id IN ('', ?)",
                                     (state, prompt_id, delegation_id, expected, prompt_id))
            else:
                changed = db.execute("UPDATE coordination_handoff_receivers SET prompt_state = ? "
                                     "WHERE delegation_id = ? AND prompt_state = ?",
                                     (state, delegation_id, expected))
            if changed.rowcount == 1 and state == "submitted":
                db.execute("UPDATE coordination_delegations SET error_code = '', error_detail = '' "
                           "WHERE id = ? AND state = 'released' "
                           "AND error_code = 'RECIPIENT_PROMPT_UNCERTAIN'", (delegation_id,))
            return changed.rowcount == 1

    def coordination_handoff_prompt_uncertain(self, delegation_id, *, clock):
        """Expose an indeterminate POST atomically with its durable prompt marker."""
        with self._durable_claim_transaction() as db:
            row = db.execute("SELECT prompt_state FROM coordination_handoff_receivers "
                             "WHERE delegation_id = ?", (delegation_id,)).fetchone()
            if row is None or row["prompt_state"] not in ("submitting", "uncertain"):
                return False
            changed = db.execute("UPDATE coordination_delegations SET error_code = ?, "
                                 "error_detail = ?, updated_at = ? WHERE id = ? AND state = 'released'",
                                 ("RECIPIENT_PROMPT_UNCERTAIN",
                                  "recipient prompt result could not be confirmed; inspect session before retry",
                                  clock(), delegation_id))
            if changed.rowcount != 1:
                raise ValueError("released delegation unavailable for uncertain prompt")
            db.execute("UPDATE coordination_handoff_receivers SET prompt_state = 'uncertain' "
                       "WHERE delegation_id = ? AND prompt_state = 'submitting'", (delegation_id,))
            return True

    def coordination_mail_send(self, sender, recipient_key, body, priority, client_ref, thread_id, *,
                               clock, recipient_session=None, recipient_repo=None, metadata=None):
        """Commit a message and its recipient event together; retrying client_ref is safe.

        The message keeps the sender's repository ('' for a session with none). An exact-session
        recipient must still be live and, unless *recipient_repo* is None (mail between the owner's
        sessions, any repository), registered in *recipient_repo*.
        """
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            live = db.execute("SELECT id, repo, credential_hash FROM coordination_sessions "
                              "WHERE id = ? AND ended_at IS NULL "
                              "AND expires_at > ?", (sender["id"], at)).fetchone()
            if live is None or live["repo"] != sender["repo"] or live["credential_hash"] != sender["credential_hash"]:
                return "expired", None
            old = db.execute("SELECT * FROM coordination_mail WHERE sender_principal = ? AND client_ref = ?",
                             (sender["principal_id"], client_ref)).fetchone()
            if old is not None:
                receipt = db.execute("SELECT recipient_key FROM coordination_mail_recipients WHERE message_id = ?",
                                     (old["id"],)).fetchone()
                old_metadata = json.loads(old["metadata_json"]) if old["metadata_json"] else {}
                # A retry can have a new signature, timestamp or nonce. Keep the original envelope.
                if (old["repo"], old["body"], old["priority"], old["thread_id"],
                        receipt["recipient_key"], old_metadata.get("keyId")) != (
                        sender["repo"], body, priority, thread_id, recipient_key, (metadata or {}).get("keyId")):
                    return "conflict", None
                return "existing", old["id"]
            if recipient_session is not None:
                target = db.execute("SELECT id FROM coordination_sessions WHERE id = ? "
                                    "AND (? IS NULL OR repo = ?) AND ended_at IS NULL AND expires_at > ?",
                                    (recipient_session, recipient_repo, recipient_repo, at)).fetchone()
                if target is None:
                    return "unavailable", None
            recent = db.execute("SELECT COUNT(*) FROM coordination_mail WHERE sender_principal = ? "
                                "AND created_at > ?", (sender["principal_id"], at - 3600)).fetchone()[0]
            backlog = db.execute("SELECT COUNT(*) FROM coordination_mail_recipients WHERE recipient_key = ? "
                                 "AND state = 'queued'", (recipient_key,)).fetchone()[0]
            if recent >= 60 or backlog >= 500:
                return "quota", None
            if thread_id:
                thread_count = db.execute("SELECT COUNT(*) FROM coordination_mail WHERE sender_principal = ? "
                                          "AND thread_id = ?", (sender["principal_id"], thread_id)).fetchone()[0]
                if thread_count >= 200:
                    return "quota", None
            message_id = f"cm-{secrets.token_hex(12)}"
            db.execute("INSERT INTO coordination_mail (id, sender_session, sender_principal, repo, body, "
                       "priority, client_ref, thread_id, created_at, expires_at, metadata_json) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (message_id, sender["id"], sender["principal_id"], sender["repo"], body,
                        priority, client_ref, thread_id, at, at + 30 * 86400,
                        json.dumps(metadata, separators=(",", ":")) if metadata is not None else ""))
            db.execute("INSERT INTO coordination_mail_recipients (message_id, recipient_key) VALUES (?, ?)",
                       (message_id, recipient_key))
            db.execute("INSERT OR IGNORE INTO coordination_mail_cursors (recipient_key) VALUES (?)",
                       (recipient_key,))
            return "created", message_id

    def coordination_mail_existing(self, principal_id, client_ref):
        rows = self._rows("SELECT id FROM coordination_mail WHERE sender_principal = ? AND client_ref = ?",
                          (principal_id, client_ref))
        return rows[0]["id"] if rows else None

    def coordination_mail_recipient(self, message_id):
        """The recipient key one message was sent to, or None."""
        rows = self._rows("SELECT recipient_key FROM coordination_mail_recipients WHERE message_id = ? "
                          "ORDER BY event_seq LIMIT 1", (message_id,))
        return rows[0]["recipient_key"] if rows else None

    def coordination_mail_inbox(self, session, recipient_keys, *, clock, limit=50, after=None,
                                any_repo=False):
        """Queued (or, with *after*, replayed) mail for these keys. Without *any_repo* only mail sent
        from the session's current repository is shown; the owner's sessions see all of theirs.

        A read takes the write lock only when some message has expired and needs pruning first, so
        watchers polling an inbox with nothing to prune do not queue behind writers or each other."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            at = clock()
            if not self._coordination_mail_live(db, session, at):
                return None
            if not self._coordination_mail_prunable(db, at):
                return self._coordination_mail_rows(db, session, recipient_keys, limit, after, any_repo)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            if not self._coordination_mail_live(db, session, at):
                return None
            self._coordination_mail_prune(db, at)
            return self._coordination_mail_rows(db, session, recipient_keys, limit, after, any_repo)

    def coordination_mail_summary(self, recipient_keys, repo, *, any_repo=False):
        """{"unread": queued messages for these keys, "latestSeq": the highest of their event_seq, or 0},
        with the inbox's repository filter: a cheap read that changes whenever mail arrives or is acked."""
        placeholders = ",".join("?" for _ in recipient_keys)
        row = self._rows(
            "SELECT COUNT(*) AS unread, COALESCE(MAX(r.event_seq), 0) AS latest "
            "FROM coordination_mail_recipients r JOIN coordination_mail m ON m.id = r.message_id "
            f"WHERE r.recipient_key IN ({placeholders}) AND r.state = 'queued' AND m.body IS NOT NULL "
            "AND (? OR m.repo = ?)", (*recipient_keys, bool(any_repo), repo or ""))[0]
        return {"unread": row["unread"], "latestSeq": row["latest"]}

    @staticmethod
    def _coordination_mail_live(db, session, at):
        return db.execute("SELECT id FROM coordination_sessions WHERE id = ? AND credential_hash = ? "
                          "AND repo = ? AND ended_at IS NULL AND expires_at > ?",
                          (session["id"], session["credential_hash"], session["repo"], at)).fetchone() is not None

    @staticmethod
    def _coordination_mail_prunable(db, at):
        """Whether _coordination_mail_prune would change anything: it marks recipients expired only
        for bodies it clears in the same transaction, so an expired body still present is the test."""
        return db.execute("SELECT 1 FROM coordination_mail WHERE expires_at <= ? AND body IS NOT NULL "
                          "LIMIT 1", (at,)).fetchone() is not None

    @staticmethod
    def _coordination_mail_rows(db, session, recipient_keys, limit, after, any_repo):
        placeholders = ",".join("?" for _ in recipient_keys)
        rows = db.execute(
            "SELECT r.event_seq, r.recipient_key, r.state, m.id, m.sender_session, "
            "m.sender_principal, m.repo, m.body, m.priority, m.thread_id, m.created_at, m.expires_at, m.metadata_json "
            "FROM coordination_mail_recipients r JOIN coordination_mail m ON m.id = r.message_id "
            f"WHERE r.recipient_key IN ({placeholders}) AND (? OR m.repo = ?) AND "
            + ("r.state = 'queued' " if after is None else "r.event_seq > ? AND r.state != 'expired' ")
            + "ORDER BY r.event_seq LIMIT ?",
            (*recipient_keys, bool(any_repo), session["repo"], *((after,) if after is not None else ()),
             limit)).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _coordination_mail_prune(db, at):
        db.execute("UPDATE coordination_mail SET body = NULL, metadata_json = '' "
                   "WHERE expires_at <= ? AND body IS NOT NULL", (at,))
        db.execute("UPDATE coordination_mail_recipients SET state = 'expired' WHERE state = 'queued' "
                   "AND message_id IN (SELECT id FROM coordination_mail WHERE body IS NULL)")

    def coordination_mail_prune(self, *, clock):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._coordination_mail_prune(db, clock())

    def coordination_mail_ack(self, session, recipient_keys, message_id, state, *, clock, any_repo=False):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            live = db.execute("SELECT id FROM coordination_sessions WHERE id = ? AND credential_hash = ? "
                              "AND repo = ? AND ended_at IS NULL AND expires_at > ?",
                              (session["id"], session["credential_hash"], session["repo"], at)).fetchone()
            if live is None:
                return "expired"
            placeholders = ",".join("?" for _ in recipient_keys)
            row = db.execute("SELECT r.event_seq, r.recipient_key, r.state "
                             "FROM coordination_mail_recipients r JOIN coordination_mail m ON m.id = r.message_id "
                             f"WHERE r.message_id = ? AND r.recipient_key IN ({placeholders}) "
                             "AND (? OR m.repo = ?)",
                             (message_id, *recipient_keys, bool(any_repo), session["repo"])).fetchone()
            if row is None:
                return None
            if state == "surfaced" and row["state"] == "queued":
                db.execute("UPDATE coordination_mail_recipients SET state = 'surfaced', surfaced_at = ? "
                           "WHERE event_seq = ?", (at, row["event_seq"]))
            elif state == "read":
                db.execute("UPDATE coordination_mail_recipients SET state = 'read', "
                           "surfaced_at = COALESCE(surfaced_at, ?), read_at = ? WHERE event_seq = ?",
                           (at, at, row["event_seq"]))
            pending = db.execute("SELECT MIN(event_seq) FROM coordination_mail_recipients "
                                 "WHERE recipient_key = ? AND state = 'queued'",
                                 (row["recipient_key"],)).fetchone()[0]
            contiguous = db.execute("SELECT COALESCE(MAX(event_seq), 0) FROM coordination_mail_recipients "
                                    "WHERE recipient_key = ? AND state IN ('surfaced', 'read', 'expired') "
                                    "AND (? IS NULL OR event_seq < ?)",
                                    (row["recipient_key"], pending, pending)).fetchone()[0]
            db.execute("UPDATE coordination_mail_cursors SET event_seq = MAX(event_seq, ?) "
                       "WHERE recipient_key = ?", (contiguous, row["recipient_key"]))
            actual = db.execute("SELECT state FROM coordination_mail_recipients WHERE event_seq = ?",
                                (row["event_seq"],)).fetchone()[0]
            return {"messageId": message_id, "state": actual, "eventSeq": row["event_seq"]}

    @staticmethod
    def _help_reconcile(db, at):
        for row in db.execute(
                "SELECT r.thread_id FROM coordination_help_reservations r JOIN threads t ON t.id = r.thread_id "
                "WHERE r.released_at IS NULL AND r.expires_at <= ? AND t.state = 'queued'", (at,)).fetchall():
            db.execute("UPDATE threads SET state = 'failed', reason = 'help reservation expired', "
                       "updated_at = ?, version = (SELECT v + 1 FROM meta WHERE k = 'version') "
                       "WHERE id = ?", (now(), row["thread_id"]))
            db.execute("UPDATE meta SET v = v + 1 WHERE k = 'version'")
        db.execute("UPDATE coordination_help_reservations SET released_at = ? WHERE released_at IS NULL "
                   "AND thread_id IN (SELECT id FROM threads WHERE state IN "
                   "('merged', 'done', 'stalled', 'failed', 'stopped', 'needs-you'))", (at,))

    def coordination_help_reconcile(self, *, clock):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._help_reconcile(db, clock())

    def coordination_help_existing(self, principal_id, client_ref):
        rows = self._rows("SELECT * FROM coordination_help_reservations "
                          "WHERE principal_id = ? AND client_ref = ?", (principal_id, client_ref))
        return rows[0] if rows else None

    def coordination_help_reservation(self, thread_id):
        rows = self._rows("SELECT * FROM coordination_help_reservations WHERE thread_id = ?", (thread_id,))
        return rows[0] if rows else None

    def coordination_help_answer(self, thread_id, after_seq):
        rows = self._rows("SELECT body FROM events WHERE thread_id = ? AND seq > ? ORDER BY seq",
                          (thread_id, after_seq))
        return "".join(str(event.get("content", "")) for row in rows
                       if (event := json.loads(row["body"])).get("type") == "token")[-8000:].strip()

    def coordination_help_create(self, session, principal_id, client_ref, fingerprint, contact, repo, instruction,
                                 provider, slot_key, *, running_count, worker_limit, local_free, clock):
        """Reserve capacity and insert the direct job under one SQLite write lock."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            self._help_reconcile(db, at)
            live = db.execute("SELECT id FROM coordination_sessions WHERE id = ? AND credential_hash = ? "
                              "AND repo = ? AND ended_at IS NULL AND expires_at > ?",
                              (session["id"], session["credential_hash"], repo, at)).fetchone()
            if live is None:
                return "session_expired", None
            old = db.execute("SELECT * FROM coordination_help_reservations "
                             "WHERE principal_id = ? AND client_ref = ?", (principal_id, client_ref)).fetchone()
            if old:
                return ("existing", old["thread_id"]) if old["fingerprint"] == fingerprint else ("conflict", None)
            queued = db.execute("SELECT COUNT(*) FROM coordination_help_reservations r "
                                "JOIN threads t ON t.id = r.thread_id "
                                "WHERE r.released_at IS NULL AND r.expires_at > ? AND t.state = 'queued' "
                                "AND t.contact = ?", (at, contact)).fetchone()[0]
            if running_count + queued >= worker_limit:
                return "workers_busy", None
            if local_free is not None:
                # A running helper may be idle between model calls, so /slots alone
                # cannot prove that its reserved slot is free for another helper.
                # Count all active reservations conservatively until completion.
                reserved = db.execute("SELECT COUNT(*) FROM coordination_help_reservations r "
                                      "JOIN threads t ON t.id = r.thread_id "
                                      "WHERE r.released_at IS NULL "
                                      "AND r.slot_key = ? AND t.state IN ('queued', 'starting', 'running')",
                                      (slot_key,)).fetchone()[0]
                if reserved >= local_free:
                    return "local_busy", None
            scope = f"coord:{principal_id}"
            self._claim_job(db, scope, client_ref, 4)
            thread_id = self._insert_direct(db, contact, repo, instruction, scope, client_ref, "")
            reservation_id = f"cr-{secrets.token_hex(12)}"
            db.execute("INSERT INTO coordination_help_reservations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                       (reservation_id, principal_id, client_ref, fingerprint, thread_id, provider, slot_key,
                        at, at + 120))
            return "created", thread_id

    def create_direct(self, contact, repo, instruction, *, api_client="", client_ref="", callback_url="",
                      past_gate="inherit", goal=None, base_branch=""):
        """*goal*: a goal job's validated spec (vapula.goals.parse); its past_gate is always off."""
        with closing(self._connect()) as db, db:
            return self._insert_direct(db, contact, repo, instruction, api_client, client_ref, callback_url,
                                       past_gate, goal, base_branch)

    def _insert_direct(self, db, contact, repo, instruction, api_client, client_ref, callback_url,
                       past_gate="inherit", goal=None, base_branch="", handoff=False):
        if past_gate not in PAST_GATE:
            raise ValueError(f"past_gate must be one of {', '.join(PAST_GATE)}")
        if goal is not None:
            past_gate = "off"  # a goal loop never runs a subscription past the usage gate
        tid = f"d-{secrets.token_hex(6)}"
        v, at = self._bump(db), now()
        db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, api_client,"
                   " client_ref, callback_url, past_gate, goal_json, base_branch, handoff, created_at, updated_at, version)"
                   " VALUES (?, 'direct', ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (tid, contact, repo, instruction, api_client, client_ref, callback_url, past_gate,
                    json.dumps(goal) if goal is not None else "", base_branch, int(bool(handoff)), at, at, v))
        return tid

    def set_past_gate(self, thread_id, value):
        """A job's usage gate override. A job waiting for usage checks again on the next tick."""
        if value not in PAST_GATE:
            raise ValueError(f"past_gate must be one of {', '.join(PAST_GATE)}")
        self._touch(thread_id, "past_gate = ?, resume_at = CASE WHEN state = 'usage-wait' THEN '' ELSE resume_at END",
                    (value,))

    def create_job(self, api_client, client_ref, contact, repo, instruction, callback_url="", max_open=None,
                   past_gate="inherit", goal=None, base_branch="", handoff=False, retire_id=None):
        """A direct thread for an API client: (id, True), or (existing id, False) when
        the client already has a job under *client_ref*. Raises JobLimit when the
        client already has *max_open* jobs that are not done.

        One write transaction, taken before anything is read, holds the
        client_ref lookup, the count and the insert, so neither a duplicate nor a
        job past the cap can slip in between two concurrent submissions."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._claim_job(db, api_client, client_ref, max_open, retire_id=retire_id)
            if existing is not None:
                return existing, False
            return self._insert_direct(db, contact, repo, instruction, api_client, client_ref, callback_url,
                                       past_gate, goal, base_branch, handoff=handoff), True

    @staticmethod
    def _claim_job(db, api_client, client_ref, max_open, retire_id=None):
        """Inside a BEGIN IMMEDIATE: the id already filed under *client_ref*, else None
        once JobLimit is ruled out. Direct and team jobs share one open-job limit.
        If *retire_id* matches the existing terminal row, retires its client_ref only
        after JobLimit passes so a 429 leaves the dead job's client_ref untouched."""
        existing_id = None
        if client_ref:
            existing = db.execute("SELECT id FROM threads WHERE api_client = ? AND client_ref = ?",
                                  (api_client, client_ref)).fetchone()
            if existing is not None:
                if retire_id and existing["id"] == retire_id:
                    existing_id = existing["id"]
                else:
                    return existing["id"]
        if max_open is not None:
            marks = ",".join("?" for _ in JOB_DONE)
            open_jobs = db.execute(f"SELECT COUNT(*) FROM threads WHERE kind IN ('direct', 'team')"
                                   f" AND api_client = ? AND state NOT IN ({marks})",
                                   (api_client, *sorted(JOB_DONE))).fetchone()[0]
            if open_jobs >= max_open:
                raise JobLimit(open_jobs, max_open)
        if existing_id is not None:
            db.execute("UPDATE threads SET client_ref = '' WHERE id = ?", (existing_id,))
        return None

    def client_jobs(self, api_client, *, done=None, limit=20):
        """The client's direct and team jobs, newest first; *done* True or False
        keeps only those that are (or are not) in JOB_DONE."""
        marks = ",".join("?" for _ in JOB_DONE)
        where = "" if done is None else f" AND state {'' if done else 'NOT '}IN ({marks})"
        return self._rows(f"SELECT * FROM threads WHERE kind IN ('direct', 'team') AND api_client = ?{where}"
                          f" ORDER BY created_at DESC, rowid DESC LIMIT ?",
                          (api_client, *(() if done is None else sorted(JOB_DONE)), limit))

    def job_for(self, api_client, client_ref):
        rows = self._rows("SELECT * FROM threads WHERE api_client = ? AND client_ref = ?",
                          (api_client, client_ref))
        return rows[0] if rows else None

    def retire_client_ref(self, thread_id):
        """Clear client_ref on a terminal job so a re-issued handoff with a new approval_id can reuse work_id."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE threads SET client_ref = '' WHERE id = ?", (thread_id,))

    def handoff_threads(self, *, since: str = ""):
        """Orchestrator-tracked (handoff=1) direct and team threads, oldest update first.

        When *since* (ISO timestamp) is given, limits the scan to threads updated at or after *since*.
        """
        if since:
            return self._rows(
                "SELECT * FROM threads WHERE handoff = 1 AND kind IN ('direct', 'team') "
                "AND updated_at >= ? ORDER BY updated_at, id",
                (since,),
            )
        return self._rows(
            "SELECT * FROM threads WHERE handoff = 1 AND kind IN ('direct', 'team') ORDER BY updated_at, id",
        )

    def upsert_ticket(self, thread_id, *, contact_tier, repo, title, issue, container,
                      started_at, stopped_at, contact_id=None, bead="", attempt="", outcome="",
                      tokens=None):
        """Mirror one scanner worker; update existing runs when their agent becomes known.

        *bead*, *attempt*, *outcome* and *tokens* describe the run as one stage of its
        ticket (vap-z0az); outcome and tokens arrive after the run stops, so they update too.
        """
        state = "finished" if stopped_at else "running"
        bead, attempt, outcome = bead or "", attempt or "", outcome or ""
        with closing(self._connect()) as db, db:
            # The owner deleted this run; the registry keeps it for days, so it must not come back.
            # A later run in the same container name starts at another time and still shows.
            if db.execute("SELECT 1 FROM deleted_tickets WHERE thread_id = ? AND started_at = ?",
                          (thread_id, started_at)).fetchone():
                return False
            current = db.execute("SELECT state, contact, created_at, ticket_bead, ticket_attempt,"
                                 " ticket_outcome, ticket_tokens FROM threads WHERE id = ?",
                                 (thread_id,)).fetchone()
            contact_id = contact_id if isinstance(contact_id, str) and contact_id else None
            # A same-run registry entry with no identity must not erase a known agent.
            # A reused container name starts a new run and must not inherit it.
            if current and current["created_at"] == started_at and contact_id is None:
                contact_id = current["contact"] or None
            if (current and current["state"] == state and current["contact"] == contact_id
                    and current["created_at"] == started_at
                    and (current["ticket_bead"], current["ticket_attempt"], current["ticket_outcome"],
                         current["ticket_tokens"]) == (bead, attempt, outcome, tokens)):
                return False
            v = self._bump(db)
            db.execute("INSERT INTO threads (id, kind, contact, tier, repo, title, issue, container, state,"
                       " ticket_bead, ticket_attempt, ticket_outcome, ticket_tokens,"
                       " created_at, updated_at, version)"
                       " VALUES (?, 'ticket', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                       # A container name can run again; created_at is the current run's start,
                       # which is what a deleted run's tombstone records.
                       " ON CONFLICT(id) DO UPDATE SET contact = excluded.contact, state = excluded.state,"
                       " created_at = excluded.created_at, ticket_bead = excluded.ticket_bead,"
                       " ticket_attempt = excluded.ticket_attempt, ticket_outcome = excluded.ticket_outcome,"
                       " ticket_tokens = excluded.ticket_tokens,"
                       " updated_at = excluded.updated_at, version = excluded.version",
                       (thread_id, contact_id, contact_tier, repo, title, issue, container, state,
                        bead, attempt, outcome, tokens, started_at, stopped_at or started_at, v))
        return True

    def thread(self, thread_id):
        rows = self._rows("SELECT * FROM threads WHERE id = ?", (thread_id,))
        return rows[0] if rows else None

    # -- projects (vap-a2dx.6): the owner's choices only; bead state is read live
    def create_project(self, *, repo, database, epics, agent, past_gate, needs_approval=False, source="beads",
                       state="active", replace=None):
        """Store a new project; ProjectEpicTaken (and nothing stored) when one of *epics* is
        already in a project of the same database that is not released (a releasing one
        still holds them). *replace*: {epic: agent} pins the owner agreed to take over."""
        replace = replace or {}
        if past_gate not in PAST_GATE:
            raise ValueError(f"past_gate must be one of {PAST_GATE}")
        project_id = f"p-{secrets.token_hex(6)}"
        at = now()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for epic in epics:
                taken = db.execute("SELECT p.id FROM project_epics e JOIN projects p ON p.id = e.project_id "
                                   "WHERE e.database_name = ? AND e.epic_id = ? AND p.state != 'released' LIMIT 1",
                                   (database, epic)).fetchone()
                if taken:
                    raise ProjectEpicTaken(epic, taken[0])
            db.execute("INSERT INTO projects (id, repo, database_name, agent, past_gate, needs_approval, "
                       "source, state, created_at, updated_at, unhold_pending) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                       (project_id, repo, database, agent, past_gate, int(bool(needs_approval)), source, state,
                        at, at))
            db.executemany("INSERT INTO project_epics (project_id, database_name, epic_id, position, replace_from) "
                           "VALUES (?, ?, ?, ?, ?)",
                           [(project_id, database, epic, i, replace.get(epic)) for i, epic in enumerate(epics)])
        return self.project(project_id)

    PLAN_SOURCES = ("spec", "concept")

    def create_planning_project(self, *, repo, database, agent, past_gate, needs_approval, kind, brief):
        """A project planned from the owner's spec or concept (*kind*), with its planning chat:
        a direct thread on *agent* whose turns plan and never build. Both in one transaction.
        The project holds no epics until its breakdown is written as beads."""
        if kind not in self.PLAN_SOURCES:
            raise ValueError(f"kind must be one of {self.PLAN_SOURCES}")
        if past_gate not in PAST_GATE:
            raise ValueError(f"past_gate must be one of {PAST_GATE}")
        project_id = f"p-{secrets.token_hex(6)}"
        at = now()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            thread_id = self._insert_direct(db, agent, repo, brief, "", "", "", past_gate)
            db.execute("UPDATE threads SET project_id = ? WHERE id = ?", (project_id, thread_id))
            db.execute("INSERT INTO projects (id, repo, database_name, agent, past_gate, needs_approval, source, "
                       "state, created_at, updated_at, brief, planning_thread) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, 'planning', ?, ?, ?, ?)",
                       (project_id, repo, database, agent, past_gate, int(bool(needs_approval)), kind, at, at,
                        brief, thread_id))
        return self.project(project_id)

    def record_project_plan(self, project_id, *, breakdown, spec, note, turn):
        """One planning turn's outcome: its reply is kept, and *breakdown* / *spec* replace the
        stored ones unless None (a refused or missing file keeps the last good one). False when
        the project is no longer planning."""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT plan_replies_json FROM projects WHERE id = ? AND state = 'planning'",
                             (project_id,)).fetchone()
            if row is None:
                return False
            replies = json.loads(row[0] or "[]")
            replies.append({"turn": turn, "at": now(), "summary": (breakdown or {}).get("summary", ""),
                            "questions": (breakdown or {}).get("questions", []), "note": note,
                            "new_breakdown": breakdown is not None})
            sets, args = ["plan_replies_json = ?", "updated_at = ?"], [json.dumps(replies), now()]
            if breakdown is not None:
                sets.append("breakdown_json = ?")
                args.append(json.dumps(breakdown))
            if spec is not None:
                sets.append("spec = ?")
                args.append(spec)
            db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ?", (*args, project_id))
        return True

    def start_creating(self, project_id):
        """A planning project's breakdown is to be written as beads: False unless it is planning."""
        with closing(self._connect()) as db, db:
            # plan_pending from here: beads labelled plan:pending may exist until a release drops them
            # or an approval's pins land.
            return db.execute("UPDATE projects SET state = 'creating', labels = 'pending', labels_failed_json = '[]', "
                              "plan_pending = 1, updated_at = ? WHERE id = ? AND state = 'planning'",
                              (now(), project_id)).rowcount > 0

    def record_plan_beads(self, project_id, result, *, epics):
        """Record a write of the breakdown (projects.write_breakdown's *result*). With failures it
        stays creating, labels 'partial' with them, for a retry. Without, its epics become
        *epics* (the written ones, in order) and it waits for approval, or with no approval
        asked runs at once. Its beads carry plan:pending either way until its pins are on
        (plan_pending), so a repository's default agent never claims them first. False when
        the project is no longer creating: its beads are still recorded, its state left as it is,
        so a revise or release that came mid-write still finds them."""
        failed = list(result["failed"])
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE projects SET plan_beads_json = ?, plan_kept_json = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(result["beads"]), json.dumps(result["kept"]), now(), project_id))
            row = db.execute("SELECT database_name, needs_approval FROM projects WHERE id = ? AND state = 'creating'",
                             (project_id,)).fetchone()
            if row is None:
                return False
            if failed:
                db.execute("UPDATE projects SET labels = 'partial', labels_failed_json = ? WHERE id = ?",
                           (json.dumps(failed), project_id))
                return True
            database, approval = row[0], bool(row[1])
            db.execute(f"DELETE FROM project_epics WHERE project_id = ? AND epic_id NOT IN "
                       f"({','.join('?' for _ in epics) or 'NULL'})", (project_id, *epics))
            for position, epic in enumerate(epics):
                db.execute("INSERT INTO project_epics (project_id, database_name, epic_id, position) VALUES "
                           "(?, ?, ?, ?) ON CONFLICT (project_id, epic_id) DO UPDATE SET position = excluded.position",
                           (project_id, database, epic, position))
            db.execute("UPDATE projects SET state = ?, labels = ?, labels_failed_json = '[]', plan_pending = ?, "
                       "approved = ?, unhold_pending = 1 WHERE id = ?",
                       ("awaiting-approval" if approval else "active", "applied" if approval else "pending",
                        1, int(not approval), project_id))
        return True

    def approve_project(self, project_id):
        """The owner approves the written plan: it runs, its labels pending until written."""
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE projects SET state = 'active', approved = 1, labels = 'pending', "
                              "unhold_pending = 1, updated_at = ? WHERE id = ? AND state = 'awaiting-approval'",
                              (now(), project_id)).rowcount > 0

    def revise_project(self, project_id):
        """Back to the planning chat from a plan awaiting approval (or a write that failed part
        way); the next create reconciles the beads by external ref."""
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE projects SET state = 'planning', labels = 'pending', labels_failed_json = '[]', "
                              "updated_at = ? WHERE id = ? AND state IN ('awaiting-approval', 'creating')",
                              (now(), project_id)).rowcount > 0

    def record_plan_pending_cleared(self, project_id):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE projects SET plan_pending = 0 WHERE id = ?", (project_id,))

    def record_plan_dropped(self, project_id, kept):
        """A released, never approved plan's beads were closed; *kept* the ones that could not be."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE projects SET plan_kept_json = ?, plan_pending = CASE WHEN ? THEN plan_pending ELSE 0 END "
                       "WHERE id = ?", (json.dumps(kept), int(bool(kept)), project_id))

    @staticmethod
    def _project_lifecycle_stage(row):
        state = row["state"]
        if state == "released":
            return "released"
        if row.get("accepted_at"):
            return "accepted"
        if state == "idea":
            return "idea"
        if state == "planning":
            return "needs_clarification"
        if state in ("creating", "awaiting-approval"):
            return "ready_for_approval"
        if state == "releasing":
            return "releasing"
        return "working"

    def _project_rows(self, where, args):
        rows = self._rows(f"SELECT * FROM projects {where} ORDER BY created_at DESC, rowid DESC", args)
        if not rows:
            return []
        marks = ",".join("?" for _ in rows)
        epics, labels = {}, {}
        for row in self._rows(f"SELECT * FROM project_epics WHERE project_id IN ({marks}) "
                              "ORDER BY position", [row["id"] for row in rows]):
            epics.setdefault(row["project_id"], []).append(row["epic_id"])
            labels.setdefault(row["project_id"], {})[row["epic_id"]] = {
                "replace": row["replace_from"], "agent": bool(row["wrote_agent"]), "usage": row["wrote_usage"],
                "pin": row["wrote_pin"]}
        return [{"id": row["id"], "repo": row["repo"], "database": row["database_name"],
                 "epics": epics.get(row["id"], []), "agent": row["agent"], "past_gate": row["past_gate"],
                 "needs_approval": bool(row["needs_approval"]), "source": row["source"], "state": row["state"],
                 "lifecycle_stage": self._project_lifecycle_stage(row),
                 "labels": row["labels"], "labels_failed": json.loads(row["labels_failed_json"] or "[]"),
                 "epic_labels": labels.get(row["id"], {}), "unhold_pending": bool(row["unhold_pending"]),
                 "unheld": json.loads(row["unheld_json"] or "[]"), "previous_agents": row["previous_agents"].split(),
                 "brief": row["brief"], "spec": row["spec"],
                 "breakdown": json.loads(row["breakdown_json"]) if row["breakdown_json"] else None,
                 "plan_replies": json.loads(row["plan_replies_json"] or "[]"),
                 "planning_thread": row["planning_thread"],
                 "plan_beads": json.loads(row["plan_beads_json"] or "{}"),
                 "plan_kept": json.loads(row["plan_kept_json"] or "[]"),
                 "plan_pending": bool(row["plan_pending"]), "approved": bool(row["approved"]),
                 "bead_pins": json.loads(row["bead_pins_json"] or "{}"),
                 "title": row["title"], "priority": row["priority"],
                 "why": row["why"], "increment": row["increment"],
                 "acceptance": json.loads(row["acceptance_json"] or "[]"),
                 "decisions": json.loads(row["decisions_json"] or "[]"),
                 "effort": json.loads(row["effort_json"] or "{}"),
                 "repo_target": json.loads(row["repo_target_json"] or "{}"),
                 "evidence": json.loads(row["evidence_json"] or "{}"),
                 "next_action": row["next_action"],
                 "accepted_at": row["accepted_at"] or None,
                 "acceptance_note": row["acceptance_note"],
                 "client_ref": row["client_ref"] or None,
                 "weekly_budget_pct": row["weekly_budget_pct"],
                 "daily_pace_pct": row["daily_pace_pct"],
                 "created_at": row["created_at"], "updated_at": row["updated_at"]} for row in rows]

    def set_project_usage_budget(self, project_id: str, *, weekly_budget_pct: float | None,
                                 daily_pace_pct: float | None) -> bool:
        """Set or clear a project's weekly usage cap (%) and daily pace (%) (vap-fqnz)."""
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "UPDATE projects SET weekly_budget_pct = ?, daily_pace_pct = ?, updated_at = ? "
                "WHERE id = ? AND state != 'released'",
                (weekly_budget_pct, daily_pace_pct, now(), project_id),
            )
            return cur.rowcount > 0

    def delete_project(self, project_id: str) -> bool:
        """Delete a single-agent project record and its epic/usage rows (vap-tg5h)."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM project_epics WHERE project_id = ?", (project_id,))
            db.execute("DELETE FROM project_usage_burns WHERE project_id = ?", (project_id,))
            cur = db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            return cur.rowcount > 0

    def record_project_usage_burn(self, project_id: str, provider: str, burned_pct: float, *,
                                  day: str, at: float | None = None, source: str = "") -> None:
        """Record a positive frontier weekly-window burn delta attributed to *project_id* (vap-fqnz)."""
        if burned_pct <= 0:
            return
        ts = time.time() if at is None else float(at)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO project_usage_burns (project_id, provider, burned_pct, day, recorded_at, source) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, provider, float(burned_pct), day, ts, source),
            )

    def project_usage_summary(self, project_id: str, *, day: str | None = None,
                              now_ts: float | None = None) -> dict:
        """Rolling 7-day and daily frontier usage burn vs configured budget for *project_id* (vap-fqnz)."""
        ts = time.time() if now_ts is None else float(now_ts)
        day_str = day or datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        week_cutoff = ts - 7 * 86400
        with closing(self._connect()) as db:
            proj = db.execute(
                "SELECT weekly_budget_pct, daily_pace_pct FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            weekly_cap = proj["weekly_budget_pct"] if proj else None
            daily_cap = proj["daily_pace_pct"] if proj else None
            weekly_used = float(db.execute(
                "SELECT COALESCE(SUM(burned_pct), 0.0) FROM project_usage_burns "
                "WHERE project_id = ? AND recorded_at >= ?",
                (project_id, week_cutoff),
            ).fetchone()[0])
            daily_used = float(db.execute(
                "SELECT COALESCE(SUM(burned_pct), 0.0) FROM project_usage_burns "
                "WHERE project_id = ? AND day = ?",
                (project_id, day_str),
            ).fetchone()[0])
        weekly_used = round(weekly_used, 2)
        daily_used = round(daily_used, 2)
        paused, reason = False, ""
        if weekly_cap is not None and weekly_used >= weekly_cap:
            paused = True
            reason = f"project reached {weekly_used:.1f}% / {weekly_cap:g}% weekly usage budget"
        elif daily_cap is not None and daily_used >= daily_cap:
            paused = True
            reason = f"project reached {daily_used:.1f}% / {daily_cap:g}% daily usage pace"
        return {
            "weekly_budget_pct": weekly_cap,
            "daily_pace_pct": daily_cap,
            "weekly_used_pct": weekly_used,
            "daily_used_pct": daily_used,
            "paused": paused,
            "reason": reason,
        }

    def create_idea_project(self, *, title="", brief="", why="", priority=2, agent="", past_gate="inherit",
                            repo="", database="", increment="", acceptance=(), decisions=(), effort=None,
                            repo_target=None, evidence=None, next_action="", client_ref=""):
        """Create a durable idea-stage project (which may precede repository creation/enrollment).

        Idempotent on non-empty *client_ref* across non-released projects.
        """
        if past_gate not in PAST_GATE:
            raise ValueError(f"past_gate must be one of {PAST_GATE}")
        if not isinstance(priority, int) or isinstance(priority, bool) or not 0 <= priority <= 4:
            raise ValueError("priority must be an integer 0..4")
        project_id = f"p-{secrets.token_hex(6)}"
        at = now()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if client_ref:
                existing = db.execute("SELECT id FROM projects WHERE client_ref = ? AND state != 'released' LIMIT 1",
                                      (client_ref,)).fetchone()
                if existing:
                    return self.project(existing[0])
            db.execute(
                "INSERT INTO projects (id, repo, database_name, agent, past_gate, needs_approval, source, state, "
                "labels, created_at, updated_at, brief, title, priority, why, increment, acceptance_json, "
                "decisions_json, effort_json, repo_target_json, evidence_json, next_action, client_ref) "
                "VALUES (?, ?, ?, ?, ?, 1, 'idea', 'idea', 'applied', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project_id, repo, database, agent, past_gate, at, at, brief, title, priority, why, increment,
                 json.dumps(list(acceptance)), json.dumps(list(decisions)), json.dumps(effort or {}),
                 json.dumps(repo_target or {}), json.dumps(evidence or {}), next_action, client_ref),
            )
        return self.project(project_id)

    _META_COLUMNS = {
        "title": "title", "brief": "brief", "why": "why", "priority": "priority", "increment": "increment",
        "next_action": "next_action", "repo": "repo", "database": "database_name", "agent": "agent",
        "past_gate": "past_gate",
    }
    _META_JSON_COLUMNS = {
        "acceptance": "acceptance_json", "decisions": "decisions_json", "effort": "effort_json",
        "repo_target": "repo_target_json", "evidence": "evidence_json",
    }

    def update_project_plan_meta(self, project_id, **fields):
        """Update planning/lifecycle metadata on a non-released project."""
        sets, args = ["updated_at = ?"], [now()]
        for key, value in fields.items():
            if key in self._META_COLUMNS:
                if key == "past_gate" and value not in PAST_GATE:
                    raise ValueError(f"past_gate must be one of {PAST_GATE}")
                if key == "priority" and (not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 4):
                    raise ValueError("priority must be an integer 0..4")
                sets.append(f"{self._META_COLUMNS[key]} = ?")
                args.append(value)
            elif key in self._META_JSON_COLUMNS:
                sets.append(f"{self._META_JSON_COLUMNS[key]} = ?")
                args.append(json.dumps(value))
            else:
                raise ValueError(f"unknown project metadata field: {key}")
        with closing(self._connect()) as db, db:
            changed = db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ? AND state != 'released'",
                                 (*args, project_id)).rowcount
        return self.project(project_id) if changed else None

    def accept_project(self, project_id, *, note="", evidence=None):
        """Record explicit operator acceptance of a project (distinct from tasks merely merging)."""
        at = now()
        sets = ["accepted_at = ?", "acceptance_note = ?", "updated_at = ?"]
        args = [at, note, at]
        if evidence is not None:
            sets.append("evidence_json = ?")
            args.append(json.dumps(evidence))
        with closing(self._connect()) as db, db:
            changed = db.execute(f"UPDATE projects SET {', '.join(sets)} WHERE id = ? AND state != 'released'",
                                 (*args, project_id)).rowcount
        return self.project(project_id) if changed else None

    def project(self, project_id):
        rows = self._project_rows("WHERE id = ?", (project_id,))
        return rows[0] if rows else None

    def projects(self, repo=None):
        """Every project, newest first; only *repo*'s when given."""
        return self._project_rows("WHERE repo = ?", (repo,)) if repo else self._project_rows("", ())

    def set_project_labels(self, project_id, failed, *, wrote=None):
        """Record a label write: 'applied' when no epic failed, else 'partial' with *failed*.

        *wrote*: the (state, past_gate[, agent]) the write was for. When the project changed since,
        nothing is recorded (False): its labels stay pending for the write that follows.
        A releasing project whose labels all came off is released: its epics are free.
        """
        where, args = "WHERE id = ?", [project_id]
        if wrote is not None:
            where += " AND state = ? AND past_gate = ?" + (" AND agent = ?" if len(wrote) > 2 else "")
            args += list(wrote)
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE projects SET labels = ?, labels_failed_json = ?, updated_at = ?, "
                              "state = CASE WHEN state = 'releasing' AND ? THEN 'released' ELSE state END "
                              f"{where}", ("partial" if failed else "applied", json.dumps(list(failed)), now(),
                                           int(not failed), *args)).rowcount > 0

    def record_project_epic_labels(self, project_id, wrote):
        """Record which labels Vapula itself put on each epic: *wrote* is {epic: {agent: bool,
        usage: label or None}}. A cancel takes off only these."""
        with closing(self._connect()) as db, db:
            db.executemany("UPDATE project_epics SET wrote_agent = ?, wrote_usage = ?, wrote_pin = ? "
                           "WHERE project_id = ? AND epic_id = ?",
                           [(int(bool(mark["agent"])), mark["usage"], mark.get("pin"), project_id, epic)
                            for epic, mark in wrote.items()])

    def release_project(self, project_id):
        """Start releasing an active project: it keeps holding its epics until Vapula has taken
        its labels off them (set_project_labels then marks it released). A project still
        planning holds no epics and is released at once, unless it ever began writing its beads
        (plan_pending, or beads recorded): those are closed first (releasing). None when there
        is no such project; a releasing or released one is returned unchanged."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE projects SET state = 'released', updated_at = ? WHERE id = ? AND state = 'planning' "
                       "AND plan_pending = 0 AND plan_beads_json = '{}'", (now(), project_id))
            db.execute("UPDATE projects SET state = 'releasing', labels = 'pending', labels_failed_json = '[]', "
                       "updated_at = ? WHERE id = ? AND state IN ('active', 'awaiting-approval', 'creating', 'planning')",
                       (now(), project_id))
        return self.project(project_id)

    def hand_off_project(self, project_id, agent):
        """Move an active project to *agent*; its labels are pending until written again.
        Each epic's agreed takeover gains the agent handed off from, so the write may
        replace whichever pin of the project an epic still carries. False when the
        project is not active or missing."""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT agent FROM projects WHERE id = ? AND state = 'active'", (project_id,)).fetchone()
            if row is None:
                return False
            old = row[0]
            db.execute("UPDATE projects SET agent = ?, labels = 'pending', unhold_pending = 1, updated_at = ?, "
                       "previous_agents = TRIM(previous_agents || ' ' || ?) WHERE id = ?",
                       (agent, now(), old, project_id))
            for epic, replace in db.execute("SELECT epic_id, replace_from FROM project_epics WHERE project_id = ?",
                                            (project_id,)).fetchall():
                agents = (replace or "").split()
                if old not in agents:
                    db.execute("UPDATE project_epics SET replace_from = ? WHERE project_id = ? AND epic_id = ?",
                               (" ".join([*agents, old]), project_id, epic))
        return True

    def set_project_bead_pin(self, project_id, bead_id, agent):
        """Record that Vapula pinned *bead_id* to *agent* for a project, or with *agent* None that
        its pin is off. Recorded while the project is active or releasing: a release that began
        during the write reads it and holds the bead too. False when released or missing."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT bead_pins_json FROM projects WHERE id = ? AND state IN ('active', 'releasing')",
                             (project_id,)).fetchone()
            if row is None:
                return False
            pins = json.loads(row[0] or "{}")
            if agent is None:
                pins.pop(bead_id, None)
            else:
                pins[bead_id] = agent
            db.execute("UPDATE projects SET bead_pins_json = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(pins, sort_keys=True), now(), project_id))
            return True

    def record_project_bead_pins_cleared(self, project_id, bead_ids):
        """A release took Vapula's pins off *bead_ids*: they are no longer the project's."""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT bead_pins_json FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None:
                return
            pins = {bead: agent for bead, agent in json.loads(row[0] or "{}").items() if bead not in bead_ids}
            db.execute("UPDATE projects SET bead_pins_json = ? WHERE id = ?", (json.dumps(pins, sort_keys=True), project_id))

    def record_project_unheld(self, project_id, bead_ids):
        """fleet:held is off *bead_ids*, the held work under the project's epics: recorded,
        and not taken off again until the next start or hand-off."""
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT unheld_json FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None:
                return
            unheld = json.loads(row[0] or "[]")
            unheld += [bead_id for bead_id in bead_ids if bead_id not in unheld]
            db.execute("UPDATE projects SET unhold_pending = 0, unheld_json = ? WHERE id = ?",
                       (json.dumps(unheld), project_id))

    def set_project_past_gate(self, project_id, past_gate):
        """Change an active or planning project's usage override; its labels are pending until
        written again. A planning project's chat takes the same override (a turn waiting for
        usage checks again). False when the project is releasing, released or missing."""
        if past_gate not in PAST_GATE:
            raise ValueError(f"past_gate must be one of {PAST_GATE}")
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE projects SET past_gate = ?, labels = 'pending', updated_at = ? "
                                 "WHERE id = ? AND state IN ('active', 'planning', 'awaiting-approval', 'creating')",
                                 (past_gate, now(), project_id)).rowcount > 0
            if changed:
                db.execute("UPDATE threads SET past_gate = ?, resume_at = CASE WHEN state = 'usage-wait' "
                           "THEN '' ELSE resume_at END, version = ?, updated_at = ? "
                           "WHERE project_id = ? AND kind = 'direct'",
                           (past_gate, self._bump(db), now(), project_id))
            return changed

    def ticket_threads(self, repo):
        """*repo*'s scanner runs (ticket threads), newest first."""
        return self._rows("SELECT id, title, issue, contact, tier, state FROM threads WHERE kind = 'ticket' AND repo = ?"
                          " ORDER BY created_at DESC, version DESC", (repo,))

    def waiting_on_owner(self, *, now_ts=None, stalled_ttl=STALLED_INBOX_TTL_SECONDS):
        """Chats that need the owner or recently stalled, and team jobs that need the owner,
        newest change first (vap-7al4, vap-btmj). Dismissed threads and stalled threads older
        than *stalled_ttl* seconds are excluded."""
        cutoff = datetime.fromtimestamp(
            (time.time() if now_ts is None else now_ts) - stalled_ttl, tz=timezone.utc
        ).isoformat(timespec="seconds")
        return self._rows(
            "SELECT * FROM threads WHERE inbox_dismissed_at = '' AND ("
            "(kind = 'direct' AND state = 'needs-you')"
            " OR (kind = 'direct' AND state = 'stalled' AND updated_at >= ?)"
            " OR (kind = 'team' AND state = 'needs-you')"
            ") ORDER BY updated_at DESC, version DESC",
            (cutoff,),
        )

    def dismiss_inbox(self, thread_id: str) -> bool:
        """Mark *thread_id* dismissed from the Inbox (vap-btmj). Returns False if not found."""
        with closing(self._connect()) as db, db:
            v = self._bump(db)
            cur = db.execute("UPDATE threads SET inbox_dismissed_at = ?, version = ? WHERE id = ?",
                             (now(), v, thread_id))
            return cur.rowcount > 0

    def bead_ticket_threads(self, limit=500):
        """The newest scanner runs of repo beads (ticket threads with no issue), newest change first."""
        return self._rows("SELECT * FROM threads WHERE kind = 'ticket' AND issue IS NULL AND repo IS NOT NULL"
                          " ORDER BY updated_at DESC, version DESC LIMIT ?", (limit,))

    def ticket_for(self, repo, issue):
        """The newest ticket thread for *repo*#*issue*, or None."""
        rows = self._rows("SELECT * FROM threads WHERE kind = 'ticket' AND repo = ? AND issue = ?"
                          " ORDER BY updated_at DESC, version DESC LIMIT 1", (repo, issue))
        return rows[0] if rows else None

    def threads_for(self, contact_id, ticket_tiers, *, ticket_siblings=False):
        """The contact's chats and ticket runs, newest first.

        With *ticket_siblings*, every run of a fleet bead the contact worked on comes too,
        whichever agent ran it, so its list can show the whole ticket (vap-z0az).
        """
        tiers = sorted(ticket_tiers)
        marks = ",".join("?" for _ in tiers) or "NULL"
        own = (f"(kind = 'ticket' AND (contact = ? OR"
               f" ((contact IS NULL OR contact = '') AND tier IN ({marks}))))")
        siblings = (f" OR (kind = 'ticket' AND ticket_bead != '' AND ticket_bead IN"
                    f" (SELECT ticket_bead FROM threads WHERE ticket_bead != '' AND {own}))"
                    if ticket_siblings else "")
        params = (contact_id, contact_id, *tiers, *((contact_id, *tiers) if ticket_siblings else ()))
        return self._rows(f"SELECT * FROM threads WHERE (kind = 'direct' AND contact = ?)"
                          f" OR {own}{siblings}"
                          f" ORDER BY updated_at DESC, version DESC", params)

    def open_direct(self):
        return self._rows("SELECT * FROM threads WHERE kind = 'direct' AND state NOT IN"
                          " ('done', 'merged', 'stalled', 'failed', 'stopped', 'planned') "
                          "ORDER BY CASE WHEN state = 'queued' AND EXISTS "
                          "(SELECT 1 FROM coordination_help_reservations r WHERE r.thread_id = threads.id "
                          "AND r.released_at IS NULL) THEN 0 ELSE 1 END, created_at, rowid")

    def direct_threads_in(self, states):
        states = sorted(states)
        marks = ",".join("?" for _ in states)
        return self._rows(f"SELECT * FROM threads WHERE kind = 'direct' AND state IN ({marks})"
                          f" ORDER BY created_at, id", tuple(states))

    def ended_threads(self, states, before=None):
        """Chats and team jobs in *states* last changed before *before* (an ISO timestamp from now()).

        When *before* is None, return all matching threads oldest-first (used under disk pressure)."""
        states = sorted(states)
        marks = ",".join("?" for _ in states)
        if before is None:
            return self._rows(f"SELECT * FROM threads WHERE kind IN ('direct', 'team') AND state IN ({marks})"
                              f" ORDER BY updated_at, id", tuple(states))
        return self._rows(f"SELECT * FROM threads WHERE kind IN ('direct', 'team') AND state IN ({marks})"
                          f" AND updated_at < ? ORDER BY updated_at, id", (*states, before))

    def set_state(self, thread_id, state, reason="", held=False, pr_closed=False,
                  require_review=False, **fields):
        """Move a thread; *held* marks a queued thread waiting for room, and any
        other change clears it. A job thread that enters a callback state queues
        its callback in the same transaction, so a change is reported exactly
        once and survives a restart.

        The pulls history follows along: a new pr_number is recorded under the
        current series, merging marks it merged, and *pr_closed* or clearing
        pr_number (a new series) marks a still-open one closed. Leaving
        usage-wait clears resume_at unless the caller sets it."""
        unknown = set(fields) - THREAD_FIELDS
        if unknown:
            raise ValueError(f"unknown thread fields: {sorted(unknown)}")
        with closing(self._connect()) as db, db:
            if require_review:
                db.execute("BEGIN IMMEDIATE")
                if not self._review_approved_db(db, thread_id):
                    raise ValueError("final review is stale")
            before = db.execute("SELECT kind, state, callback_url, pr_number FROM threads WHERE id = ?",
                                (thread_id,)).fetchone()
            if not before:
                raise KeyError(thread_id)
            if before["state"] == "usage-wait" and state != "usage-wait":
                fields.setdefault("resume_at", "")  # leaving usage-wait drops its reset time
            if state in ("needs-you", "stalled") and before["state"] != state:
                fields.setdefault("inbox_dismissed_at", "")  # a new stall or question reappears in Inbox
            sets = ", ".join(f"{k} = ?" for k in fields)
            v = self._bump(db)
            db.execute(f"UPDATE threads SET state = ?, reason = ?, held = ?, updated_at = ?, version = ?"
                       f"{', ' + sets if sets else ''} WHERE id = ?",
                       (state, reason, 1 if held else 0, now(), v, *fields.values(), thread_id))
            if state in JOB_DONE:
                db.execute("UPDATE coordination_help_reservations SET released_at = COALESCE(released_at, ?) "
                           "WHERE thread_id = ?", (time.time(), thread_id))
            self._track_pull(db, thread_id, state, before["pr_number"], pr_closed)
            if before["callback_url"] and state in CALLBACK_EVENTS and before["state"] != state:
                row = dict(db.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone())
                row["prs"] = self._pulls(db, thread_id)
                row["branch"] = self._job_branch(db, thread_id)
                if before["kind"] == "team":
                    # What jobs.view needs for the callback's "branches", as of this change.
                    row["pieces"] = [{"id": p["id"], "branch": p["branch"], "pr_url": p["pr_url"],
                                      "state": p["state"]}
                                     for p in self._pieces_of(db, [thread_id]).get(thread_id, [])]
                at = time.time()
                db.execute("INSERT INTO callbacks (event_id, thread_id, client, url, event, snapshot,"
                           " next_at, first_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (f"{thread_id}.{v}", thread_id, row["api_client"], row["callback_url"],
                            "job.finished" if before["kind"] == "team" and state == "stopped"
                            else CALLBACK_EVENTS[state], json.dumps(row), at, at, now()))

    @staticmethod
    def _track_pull(db, thread_id, state, old_number, closed):
        after = db.execute("SELECT repo, followups, pr_number, pr_url FROM threads WHERE id = ?", (thread_id,)).fetchone()
        number = after["pr_number"]
        if old_number is not None and old_number != number:
            db.execute("UPDATE pulls SET state = 'closed' WHERE thread_id = ? AND repo = ? "
                       "AND pr_number = ? AND state = 'open'", (thread_id, after["repo"], old_number))
        if number is None:
            return
        db.execute("INSERT INTO pulls (thread_id, repo, series, pr_number, pr_url) VALUES (?, ?, ?, ?, ?)"
                   " ON CONFLICT (thread_id, repo, pr_number) DO UPDATE SET pr_url = excluded.pr_url",
                   (thread_id, after["repo"], after["followups"], number, after["pr_url"] or ""))
        if state == "merged" or closed:
            if state == "merged":
                db.execute(
                    "UPDATE pulls SET state = 'merged', merged_at = CASE WHEN merged_at = '' THEN ? ELSE merged_at END "
                    "WHERE thread_id = ? AND repo = ? AND pr_number = ?",
                    (now(), thread_id, after["repo"], number),
                )
            else:
                db.execute("UPDATE pulls SET state = 'closed' WHERE thread_id = ? AND repo = ? AND pr_number = ?",
                           (thread_id, after["repo"], number))

    @staticmethod
    def _pulls(db, thread_id):
        rows = db.execute("SELECT series, pr_number, pr_url, state, merged_at FROM pulls"
                          " WHERE thread_id = ? ORDER BY series, pr_number, repo", (thread_id,))
        return [{
            "series": r["series"],
            "pr_number": r["pr_number"],
            "pr_url": r["pr_url"],
            "state": r["state"],
            **({"merged_at": r["merged_at"]} if r["merged_at"] else {}),
        } for r in rows]

    def open_pulls_for_finished_threads(self):
        """Open PRs on finished threads so post-completion merges/closes on Gitea can be recorded (map-kmtf.10)."""
        return self._rows(
            "SELECT p.thread_id, p.repo, p.series, p.pr_number, p.pr_url, t.state AS thread_state "
            "FROM pulls p JOIN threads t ON t.id = p.thread_id "
            "WHERE p.state = 'open' AND p.repo != '' AND t.state IN ('done', 'stalled', 'stopped') "
            "ORDER BY t.updated_at DESC"
        )

    def record_pull_state(self, thread_id, repo, pr_number, state, *, merged_at=""):
        """Update an open pull row after a forge refresh; record merged_at on both pulls and threads."""
        if state not in {"merged", "closed"}:
            return False
        ts = merged_at or (now() if state == "merged" else "")
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "UPDATE pulls SET state = ?, merged_at = CASE WHEN ? != '' THEN ? ELSE merged_at END "
                "WHERE thread_id = ? AND repo = ? AND pr_number = ? AND state = 'open'",
                (state, ts, ts, thread_id, repo, int(pr_number)),
            )
            if cur.rowcount == 0:
                return False
            if state == "merged":
                db.execute(
                    "UPDATE threads SET merged_at = CASE WHEN merged_at = '' THEN ? ELSE merged_at END, "
                    "updated_at = ?, version = version + 1 WHERE id = ?",
                    (ts, now(), thread_id),
                )
            return True

    @staticmethod
    def _job_branch(db, thread_id):
        """The branch a direct thread's current series pushes to, from its latest
        attempt in that series; "" before one launches. A team job has none of its
        own: each piece has a branch (Store.pieces)."""
        row = db.execute("SELECT a.branch FROM attempts a JOIN threads t ON t.id = a.thread_id"
                         " WHERE a.thread_id = ? AND t.kind = 'direct' AND a.series = t.followups"
                         " ORDER BY a.id DESC LIMIT 1", (thread_id,)).fetchone()
        return row["branch"] if row else ""

    def job_details(self, rows):
        """*rows* (threads) with the "prs" and "branch" jobs.view reads, over one connection for all of them;
        a goal job's also with its current series' "goal_iterations"."""
        with closing(self._connect()) as db:
            return [{**row, "prs": self._pulls(db, row["id"]), "branch": self._job_branch(db, row["id"]),
                     **({"goal_iterations": [dict(r) for r in db.execute(
                         "SELECT * FROM goal_iterations WHERE thread_id = ? AND series = ? ORDER BY seq",
                         (row["id"], row.get("followups") or 0))]} if row.get("goal_json") else {})}
                    for row in rows]

    def pulls(self, thread_id):
        """Every pull request the thread has opened, oldest series first."""
        with closing(self._connect()) as db:
            return self._pulls(db, thread_id)

    def set_plan(self, thread_id, series, beads, planner):
        with closing(self._connect()) as db, db:
            if not db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone():
                raise KeyError(thread_id)
            db.execute("DELETE FROM beads WHERE thread_id = ? AND series = ?", (thread_id, series))
            for seq, bead in enumerate(beads, 1):
                db.execute("INSERT INTO beads (thread_id, series, seq, title, description, acceptance, tier)"
                           " VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (thread_id, series, seq, bead["title"], bead["description"], bead["acceptance"],
                            bead.get("tier", "")))
            v = self._bump(db)
            db.execute("UPDATE threads SET planner = ?, updated_at = ?, version = ? WHERE id = ?",
                       (planner, now(), v, thread_id))

    # -- goal jobs (vap-ec0r.9): one row per iteration, keyed by its number, so a restart never adds one
    def goal_iteration_start(self, thread_id, series, seq, attempt_id):
        """Record that iteration *seq* runs in *attempt_id*; a relaunch of the same iteration keeps its row."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO goal_iterations (thread_id, series, seq, attempt_id, created_at)"
                       " VALUES (?, ?, ?, ?, ?) ON CONFLICT (thread_id, series, seq) DO UPDATE SET"
                       " attempt_id = excluded.attempt_id WHERE goal_iterations.outcome = 'running'",
                       (thread_id, series, seq, attempt_id, now()))
            v = self._bump(db)
            db.execute("UPDATE threads SET updated_at = ?, version = ? WHERE id = ?", (now(), v, thread_id))

    def goal_iteration_finish(self, thread_id, series, seq, outcome, *, commit_sha="", check_result="",
                              metric=None, detail=""):
        """Settle iteration *seq*: outcome 'committed' or 'failed'. Repeating it rewrites the same row."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO goal_iterations (thread_id, series, seq, created_at) VALUES (?, ?, ?, ?)"
                       " ON CONFLICT (thread_id, series, seq) DO NOTHING", (thread_id, series, seq, now()))
            db.execute("UPDATE goal_iterations SET outcome = ?, commit_sha = ?, check_result = ?, metric = ?,"
                       " detail = ?, finished_at = ? WHERE thread_id = ? AND series = ? AND seq = ?",
                       (outcome, commit_sha, check_result, metric, detail[:2000], now(), thread_id, series, seq))
            v = self._bump(db)
            db.execute("UPDATE threads SET updated_at = ?, version = ? WHERE id = ?", (now(), v, thread_id))

    def goal_iterations(self, thread_id, series):
        return self._rows("SELECT * FROM goal_iterations WHERE thread_id = ? AND series = ? ORDER BY seq",
                          (thread_id, series))

    def goal_tokens_charged(self, thread_id, series):
        """Frontier tokens a goal series spent: its iteration workers' and its publication reviewer's
        and repair's (vap-me3k), each what the broker reported at revoke, or the whole grant when it
        never did. A local worker has no grant and reports nothing, so it is charged 0."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT COALESCE(SUM(CASE WHEN tokens_spent >= 0 THEN tokens_spent"
                             " ELSE token_budget END), 0) FROM attempts WHERE thread_id = ? AND series = ?"
                             " AND role IN ('', 'publication-review', 'publication-repair') AND bead_seq >= 1",
                             (thread_id, series)).fetchone()
        return int(row[0])

    def plan(self, thread_id, series):
        return self._rows("SELECT * FROM beads WHERE thread_id = ? AND series = ? ORDER BY seq",
                          (thread_id, series))

    def update_bead(self, thread_id, series, seq, **fields):
        unknown = set(fields) - BEAD_FIELDS
        if unknown:
            raise ValueError(f"unknown bead fields: {sorted(unknown)}")
        with closing(self._connect()) as db, db:
            if not fields:
                found = db.execute("SELECT 1 FROM beads WHERE thread_id = ? AND series = ? AND seq = ?",
                                   (thread_id, series, seq)).fetchone() is not None
            else:
                sets = ", ".join(f"{k} = ?" for k in fields)
                found = db.execute(f"UPDATE beads SET {sets} WHERE thread_id = ? AND series = ? AND seq = ?",
                                   (*fields.values(), thread_id, series, seq)).rowcount > 0
            if not found:
                raise KeyError((thread_id, series, seq))
            v = self._bump(db)
            db.execute("UPDATE threads SET updated_at = ?, version = ? WHERE id = ?", (now(), v, thread_id))

    def request_retry(self, thread_id, reason):
        """Mark a stalled or stopped direct thread for retry, atomically.

        A thread in usage-wait instead re-checks usage on its next step: its resume_at is cleared."""
        with closing(self._connect()) as db, db:
            if db.execute("SELECT 1 FROM threads WHERE id = ? AND kind = 'direct' AND state = 'usage-wait'",
                          (thread_id,)).fetchone():
                v = self._bump(db)
                db.execute("UPDATE threads SET resume_at = '', updated_at = ?, version = ? WHERE id = ?"
                           " AND state = 'usage-wait'", (now(), v, thread_id))
                return True
            if not db.execute("SELECT 1 FROM threads WHERE id = ? AND kind = 'direct'"
                              " AND state IN ('stalled', 'stopped') AND released_branch = ''",
                              (thread_id,)).fetchone():
                return False
            v = self._bump(db)
            db.execute("UPDATE threads SET reason = ?, updated_at = ?, version = ? WHERE id = ?"
                       " AND state IN ('stalled', 'stopped')", (reason, now(), v, thread_id))
            return True

    @staticmethod
    def deletable_problem(db, thread):
        """Why *thread* (a threads row) cannot be deleted yet, or None when it can."""
        kind, state = thread["kind"], thread["state"]
        if kind == "ticket":
            if state != "finished":
                return "this ticket is still running; delete it once it finishes"
        elif kind == "team":
            if state not in {"done", "merged", "failed", "stopped"}:
                return "stop this team job before deleting it"
            # Follow-through the controller still owes an ended job (TeamRunner.tick).
            if thread["review_pull"] == "pending":
                return "its review pull requests are still being opened; delete it when that finishes"
            if thread["bd_parent"] and not thread["bd_closed"]:
                return "its beads are still being closed; try again in a minute"
        elif kind != "direct" or state not in FINAL | {"planned"}:
            return "stop this chat before deleting it"
        elif thread["project_id"] and db.execute(
                "SELECT 1 FROM projects WHERE id = ? AND state IN ('planning', 'creating', 'awaiting-approval')",
                (thread["project_id"],)).fetchone():
            return "this is a project's planning chat; stop planning the project, then delete it"
        if db.execute("SELECT 1 FROM attempts WHERE thread_id = ? AND finished_at IS NULL",
                      (thread["id"],)).fetchone():
            return "a worker is still running; stop it first"
        if db.execute("SELECT 1 FROM callbacks WHERE thread_id = ? AND status = 'pending'",
                      (thread["id"],)).fetchone():
            return "its API callback is still being delivered; try again later"
        active = tuple(pieces_mod.ACTIVE)
        if kind == "team" and db.execute(
                f"SELECT 1 FROM pieces WHERE thread_id = ? AND state IN ({','.join('?' * len(active))})",
                (thread["id"], *active)).fetchone():
            return "the team job is still winding down; delete it when that finishes"
        return None

    def delete_problem(self, thread_id):
        """Why the thread cannot be deleted yet, or None when it can (KeyError when it is unknown)."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            return self.deletable_problem(db, row)

    def delete_thread(self, thread_id):
        """Forget a finished chat, ticket thread or team job and all of its local records.

        A deleted ticket is remembered (deleted_tickets) so the scanner registry, which keeps a
        finished run for days, does not mirror it back."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            problem = self.deletable_problem(db, row)
            if problem:
                raise ValueError(problem)
            for table in ("attempts", "messages", "events", "beads", "callbacks", "pulls", "pieces", "reviews",
                          "agent_messages", "team_tool_calls", "screenshots", "epics", "team_specs",
                          "goal_iterations"):
                db.execute(f"DELETE FROM {table} WHERE thread_id = ?", (thread_id,))
            if row["kind"] == "ticket":
                db.execute("INSERT OR IGNORE INTO deleted_tickets (thread_id, started_at, deleted_at)"
                           " VALUES (?, ?, ?)", (thread_id, row["created_at"], now()))
            db.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
            self._bump(db)

    def attempts(self, thread_id):
        """Every attempt of the thread, oldest first."""
        return self._rows("SELECT * FROM attempts WHERE thread_id = ? ORDER BY id", (thread_id,))

    def continuation_source(self, thread_id, series, bead_seq=0, role="", piece_id=""):
        """Newest unfinished quota lineage; a launched successor supersedes older markers."""
        rows = self._rows("SELECT * FROM attempts WHERE thread_id = ? AND series = ? AND bead_seq = ?"
                          " AND role = ? AND piece_id = ? ORDER BY id DESC",
                          (thread_id, series, bead_seq, role, piece_id))
        for attempt in rows:
            if attempt["status"] in {"quota-switch", "quota-resume", "usage-wait"}:
                return attempt
            if attempt["status"] == "launch-failed" and attempt["continuation_of"]:
                continue
            return None
        return None

    def live_attempts(self, thread_id):
        return self._rows("SELECT * FROM attempts WHERE thread_id = ? AND finished_at IS NULL ORDER BY id",
                          (thread_id,))

    def unfinished_opencode_attempts(self):
        """Attempts whose already-submitted turns a new controller must observe."""
        return self._rows("SELECT * FROM attempts WHERE runtime = 'opencode' AND finished_at IS NULL"
                          " AND container != '' AND endpoint != '' AND conversation != '' ORDER BY id")

    def running_by_agent(self):
        """Slots occupied by live direct threads and team or publication workers."""
        rows = self._rows("""
            SELECT agent, COUNT(*) AS n FROM (
                SELECT COALESCE(NULLIF(a.agent, ''), t.contact) AS agent
                FROM threads t LEFT JOIN attempts a ON a.id = (
                    SELECT id FROM attempts
                    WHERE thread_id = t.id AND role = '' AND finished_at IS NULL
                    ORDER BY id DESC LIMIT 1
                )
                WHERE t.kind = 'direct' AND t.state IN ('starting', 'planning', 'running')
                UNION ALL
                SELECT COALESCE(NULLIF(a.agent, ''), t.contact) AS agent
                FROM attempts a JOIN threads t ON t.id = a.thread_id
                WHERE a.finished_at IS NULL AND (
                    t.kind = 'team' OR (t.kind = 'direct'
                    AND a.role IN ('publication-review', 'publication-repair'))
                )
            ) GROUP BY agent
        """)
        return {row["agent"]: row["n"] for row in rows}

    # -- team jobs
    def record_review_pull(self, thread_id, repo, number, url, *, primary):
        """An open integration -> default-branch pull request of a finished team job.

        The pulls row stays open: the owner merges it, never the fleet. *primary* (the job's own
        repository) also shows it as the thread's pull request, without the merged-state
        bookkeeping set_state would apply to it.
        """
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO pulls (thread_id, repo, series, pr_number, pr_url, state) "
                       "VALUES (?, ?, 0, ?, ?, 'open') ON CONFLICT (thread_id, repo, pr_number) "
                       "DO UPDATE SET pr_url = excluded.pr_url", (thread_id, repo, number, url))
            if primary:
                db.execute("UPDATE threads SET pr_number = ?, pr_url = ? WHERE id = ?", (number, url, thread_id))
            self._bump_thread(db, thread_id)

    def set_review_pull(self, thread_id, value):
        self._touch(thread_id, "review_pull = ?", (value,))

    def set_reviewed_shas(self, thread_id, shas_json):
        """The integration commits, by repository, the job's latest final review checked out."""
        self._touch(thread_id, "reviewed_shas_json = ?", (shas_json or "{}",))

    def _bump_thread(self, db, thread_id):
        """Raises KeyError for a missing thread, rolling back the caller's writes with it."""
        if db.execute("UPDATE threads SET version = ?, updated_at = ? WHERE id = ?",
                      (self._bump(db), now(), thread_id)).rowcount != 1:
            raise KeyError(thread_id)

    def _touch(self, thread_id, assignments, params):
        with closing(self._connect()) as db, db:
            v = self._bump(db)
            cursor = db.execute(f"UPDATE threads SET {assignments}, version = ?, updated_at = ? WHERE id = ?",
                                (*params, v, now(), thread_id))
            if cursor.rowcount != 1:
                raise KeyError(thread_id)

    def create_team(self, repo, instruction, team, repos, **options):
        """A team job's id; create_team_job without the created flag."""
        return self.create_team_job(repo, instruction, team, repos, **options)[0]

    def create_team_job(self, repo, instruction, team, repos, *, api_client="", client_ref="", callback_url="",
                        max_open=None, epic_mode=False, standing_team_id="", spec_uploads_json="",
                        spec_upload_note="", merge_review=False, handoff=False, retire_id=None):
        """(id, True) for a new team job. For an API client: (existing id, False) when
        it already has a job under *client_ref*; JobLimit when it has *max_open* jobs
        that are not done."""
        tid = f"j-{secrets.token_hex(6)}"
        stamp = now()
        with closing(self._connect()) as db, db:
            if api_client:
                db.execute("BEGIN IMMEDIATE")
                existing = self._claim_job(db, api_client, client_ref, max_open, retire_id=retire_id)
                if existing is not None:
                    return existing, False
            version = self._bump(db)
            context = []
            if standing_team_id:
                team_key = self._team_key(api_client, standing_team_id)
                saved = db.execute("SELECT context_json FROM standing_teams WHERE id = ?",
                                   (team_key,)).fetchone()
                if saved:
                    context = json.loads(saved["context_json"])
                db.execute("INSERT INTO standing_teams (id, team_json, context_json, updated_at) "
                           "VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                           "team_json = excluded.team_json, updated_at = excluded.updated_at",
                           (team_key, json.dumps(team), json.dumps(context), stamp))
            db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, team_json, "
                       "repos_json, api_client, client_ref, callback_url, epic_mode, standing_team_id, "
                       "merge_review, handoff, context_json, created_at, updated_at, version) "
                       "VALUES (?, 'team', ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (tid, team["lead"], repo, instruction, json.dumps(team), json.dumps(repos),
                        api_client, client_ref, callback_url, int(epic_mode), standing_team_id, int(merge_review),
                        int(bool(handoff)), json.dumps(context), stamp, stamp, version))
            if spec_uploads_json:
                db.execute("INSERT INTO team_specs (thread_id, docs_json, note) VALUES (?, ?, ?)",
                           (tid, spec_uploads_json, spec_upload_note))
        return tid, True

    def team_specs(self, thread_id):
        rows = self._rows("SELECT docs_json, note, commit_sha FROM team_specs WHERE thread_id = ?", (thread_id,))
        return rows[0] if rows else None

    def has_team_specs(self, thread_id):
        return bool(self._rows("SELECT 1 FROM team_specs WHERE thread_id = ?", (thread_id,)))

    def set_team_specs_commit(self, thread_id, sha):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE team_specs SET commit_sha = ? WHERE thread_id = ? AND commit_sha = ''",
                       (sha, thread_id))

    def standing_teams(self, api_client=""):
        prefix = self._team_key(api_client, "")
        rows = self._rows("SELECT * FROM standing_teams WHERE id LIKE ? ORDER BY id", (prefix + "%",))
        return [dict(row, id=row["id"].removeprefix(prefix)) for row in rows]

    def record_team_outcome(self, thread_id, summary):
        """Append one successful job summary exactly once under a named team."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT api_client, standing_team_id, repos_json FROM threads "
                             "WHERE id = ? AND state = 'merged'",
                             (thread_id,)).fetchone()
            if not row or not row["standing_team_id"]:
                return
            team_id = self._team_key(row["api_client"], row["standing_team_id"])
            saved = db.execute("SELECT context_json FROM standing_teams WHERE id = ?", (team_id,)).fetchone()
            if saved is None:
                return
            entries = json.loads(saved["context_json"])
            if any(item["job_id"] == thread_id for item in entries):
                return
            entries.append({"job_id": thread_id, "repos": json.loads(row["repos_json"]),
                            "summary": summary[:2000], "at": now()})
            db.execute("UPDATE standing_teams SET context_json = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(entries[-20:]), now(), team_id))
            self._bump(db)

    def reconcile_team_outcomes(self):
        for row in self._rows("SELECT id, completion_summary FROM threads WHERE kind = 'team' AND state = 'merged' "
                              "AND standing_team_id != '' AND completion_summary != ''"):
            self.record_team_outcome(row["id"], row["completion_summary"])

    def add_epics(self, thread_id, epics):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            start = db.execute("SELECT COUNT(*) FROM epics WHERE thread_id = ?", (thread_id,)).fetchone()[0]
            for ordinal, epic in enumerate(epics, start):
                db.execute("INSERT INTO epics (thread_id, epic_id, title, description, acceptance, ordinal) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (thread_id, epic["id"], epic["title"], epic["description"],
                            epic["acceptance"], ordinal))
            self._bump_thread(db, thread_id)

    def epics(self, thread_id):
        return self._rows("SELECT * FROM epics WHERE thread_id = ? ORDER BY ordinal", (thread_id,))

    def active_epic(self, thread_id):
        return next((e for e in self.epics(thread_id) if e["state"] != "merged"), None)

    def update_epic(self, thread_id, epic_id, state=None, bd_id=None, bd_closed=None):
        with closing(self._connect()) as db, db:
            fields = {k: v for k, v in {"state": state, "bd_id": bd_id,
                                        "bd_closed": bd_closed}.items() if v is not None}
            sets = ", ".join(f"{key} = ?" for key in fields)
            if db.execute(f"UPDATE epics SET {sets} WHERE thread_id = ? AND epic_id = ?",
                          (*fields.values(), thread_id, epic_id)).rowcount != 1:
                raise KeyError(epic_id)
            self._bump_thread(db, thread_id)

    def finish_epic(self, thread_id, epic_id):
        """Commit epic approval and the next wake or whole-job-review intent together."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state, checkpoints_json FROM threads WHERE id = ?", (thread_id,)).fetchone()
            current = db.execute("SELECT epic_id FROM epics WHERE thread_id = ? AND state != 'merged' "
                                 "ORDER BY ordinal LIMIT 1", (thread_id,)).fetchone()
            if row is None or current is None or current["epic_id"] != epic_id:
                raise ValueError("epic is no longer active")
            if not self._review_approved_db(db, thread_id, epic_id):
                raise ValueError("epic review is stale")
            db.execute("UPDATE epics SET state = 'merged' WHERE thread_id = ? AND epic_id = ?",
                       (thread_id, epic_id))
            following = db.execute("SELECT epic_id FROM epics WHERE thread_id = ? AND state != 'merged' "
                                   "ORDER BY ordinal LIMIT 1", (thread_id,)).fetchone()
            if following:
                next_id = following["epic_id"]
                db.execute("UPDATE epics SET state = 'active' WHERE thread_id = ? AND epic_id = ?",
                           (thread_id, next_id))
                checkpoints = json.loads(row["checkpoints_json"]) + [f"epic-start:{next_id}"]
                db.execute("UPDATE threads SET checkpoints_json = ?, final_rounds = 0, version = ?, "
                           "updated_at = ? WHERE id = ?", (json.dumps(checkpoints), self._bump(db), now(), thread_id))
            else:
                next_id = None
                db.execute("UPDATE threads SET state = 'epic-final-pending', reason = ?, final_rounds = 0, "
                           "version = ?, updated_at = ? WHERE id = ?",
                           ("Waiting for whole-job review", self._bump(db), now(), thread_id))
            return next_id

    @staticmethod
    def team(row):
        return json.loads(row["team_json"]) if row.get("team_json") else {}

    @staticmethod
    def repos(row):
        return json.loads(row.get("repos_json") or "[]")

    def open_team(self):
        closed = FINAL | {"needs-you", "stopping"}
        return self._rows(f"SELECT * FROM threads WHERE kind = 'team' AND state NOT IN "
                          f"({','.join('?' * len(closed))}) ORDER BY created_at, rowid", tuple(closed))

    def team_threads(self):
        return self._rows("SELECT * FROM threads WHERE kind = 'team' ORDER BY updated_at DESC, rowid DESC", ())

    # Team pieces are mirrored from 78244f9 on; it shipped with team jobs themselves (#53). A team job
    # created before it never had a mirror, so a missing bd_parent there is not a failed first mirror.
    TEAM_MIRROR_SINCE = "2026-10-07T19:46:36+00:00"

    def mirror_pending_jobs(self):
        """Team jobs whose beads mirror may lack something: those with a parent bead, epic jobs with epics,
        and jobs from after TEAM_MIRROR_SINCE with pieces but no parent (their first mirror failed)."""
        return self._rows("SELECT * FROM threads WHERE kind = 'team' AND bd_closed = 0 "
                          "AND (bd_parent != '' OR (epic_mode = 1 AND EXISTS "
                          "(SELECT 1 FROM epics WHERE epics.thread_id = threads.id)) "
                          "OR (created_at >= ? AND EXISTS "
                          "(SELECT 1 FROM pieces WHERE pieces.thread_id = threads.id))) "
                          "ORDER BY updated_at DESC, rowid DESC", (self.TEAM_MIRROR_SINCE,))

    def ended_team_holding_work(self):
        """Ended team jobs that still have a live worker or an unfinished piece."""
        ended, active = ("done", "merged", "failed", "stalled"), tuple(pieces_mod.ACTIVE)
        return self._rows(f"SELECT * FROM threads t WHERE kind = 'team' AND state IN ({','.join('?' * len(ended))})"
                          " AND (EXISTS (SELECT 1 FROM attempts a WHERE a.thread_id = t.id AND a.finished_at IS NULL)"
                          f" OR EXISTS (SELECT 1 FROM pieces p WHERE p.thread_id = t.id AND p.state IN"
                          f" ({','.join('?' * len(active))}))) ORDER BY created_at, rowid", ended + active)

    def team_threads_in(self, states):
        states = tuple(states)
        return self._rows(f"SELECT * FROM threads WHERE kind = 'team' AND state IN "
                          f"({','.join('?' * len(states))}) ORDER BY created_at, rowid", states)

    def set_team(self, thread_id, team, repos):
        self._touch(thread_id, "team_json = ?, repos_json = ?", (json.dumps(team), json.dumps(repos)))
        row = self.thread(thread_id)
        if row and row["standing_team_id"]:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE standing_teams SET team_json = ?, updated_at = ? WHERE id = ?",
                           (json.dumps(team), now(), self._team_key(row["api_client"], row["standing_team_id"])))

    def change_team(self, thread_id, team, repos):
        """Apply an owner change and its wakeup in the same transaction as the Stop guard."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_open_team(db, thread_id)
            v = self._bump(db)
            db.execute("UPDATE threads SET team_json = ?, repos_json = ?, "
                       "checkpoints_json = json_insert(checkpoints_json, '$[#]', 'team-changed'), "
                       "version = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(team), json.dumps(repos), v, now(), thread_id))
            row = db.execute("SELECT api_client, standing_team_id FROM threads WHERE id = ?",
                             (thread_id,)).fetchone()
            if row["standing_team_id"]:
                db.execute("UPDATE standing_teams SET team_json = ?, updated_at = ? WHERE id = ?",
                           (json.dumps(team), now(), self._team_key(row["api_client"], row["standing_team_id"])))

    @staticmethod
    def _check_open_team(db, thread_id):
        row = db.execute("SELECT kind, state FROM threads WHERE id = ?", (thread_id,)).fetchone()
        if row is None:
            raise KeyError(thread_id)
        if row["kind"] != "team" or row["state"] in TEAM_FINISHED:
            raise PermissionError("this job has finished")

    def request_team_retry(self, thread_id):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT kind, state FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None or row["kind"] != "team" or row["state"] != "needs-you":
                return False
            self._append_checkpoint(db, thread_id, "retry")
            return True

    def reset_lead_runs(self, thread_id):
        """A merged pull request is progress: the lead's run count starts again (it caps runs without a merge)."""
        self._touch(thread_id, "lead_runs = 0", ())

    def add_checkpoint(self, thread_id, text):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT checkpoints_json FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            pending = json.loads(row["checkpoints_json"]) + [text]
            version = self._bump(db)
            db.execute("UPDATE threads SET checkpoints_json = ?, version = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(pending), version, now(), thread_id))

    def checkpoints(self, thread_id):
        return json.loads(self.thread(thread_id)["checkpoints_json"])

    def take_checkpoints(self, thread_id):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT checkpoints_json FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            if row["checkpoints_json"] != "[]":  # the UI stream sees the lead take them
                db.execute("UPDATE threads SET checkpoints_json = '[]', version = ?, updated_at = ? WHERE id = ?",
                           (self._bump(db), now(), thread_id))
        return json.loads(row["checkpoints_json"])

    def add_pieces(self, thread_id, pieces):
        with closing(self._connect()) as db, db:
            start = db.execute("SELECT COALESCE(MAX(created_seq), 0) FROM pieces WHERE thread_id = ?",
                               (thread_id,)).fetchone()[0]
            for offset, piece in enumerate(pieces, 1):
                db.execute("INSERT INTO pieces (thread_id, piece_id, repo, title, description, acceptance, "
                           "builder, depends_on_json, epic_id, created_seq, state_changed_at) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (thread_id, piece["id"], piece["repo"], piece["title"], piece["description"],
                            piece["acceptance"], piece["builder"], json.dumps(piece["depends_on"]),
                            piece.get("epic_id", ""),
                            start + offset, now()))
            self._bump_thread(db, thread_id)

    def builder_agents(self, thread_id):
        """{piece_id: agent} from each piece's latest builder attempt that recorded one."""
        return {row["piece_id"]: row["agent"] for row in self._rows(
            "SELECT piece_id, agent FROM attempts WHERE thread_id = ? AND role = 'builder' AND agent != ''"
            " ORDER BY id", (thread_id,))}

    def review_attempts(self, thread_id):
        """{piece_id: [{"event_seq", "agent"}, ...]}: each piece's review attempts that started, oldest first.

        An attempt's own events come after its event_seq, so the UI names each review event's agent
        from the attempt it belongs to. A launch-failed attempt never reviewed, so it is left out.
        """
        found = {}
        for row in self._rows("SELECT piece_id, agent, event_seq FROM attempts WHERE thread_id = ?"
                              " AND role = 'piece-review' AND agent != '' AND status != 'launch-failed'"
                              " ORDER BY id", (thread_id,)):
            found.setdefault(row["piece_id"], []).append({"event_seq": row["event_seq"], "agent": row["agent"]})
        return found

    def pieces(self, thread_id):
        return self.pieces_of([thread_id]).get(thread_id, [])

    def pieces_of(self, thread_ids):
        """{thread id: its pieces, as pieces() gives them} for *thread_ids*, in one query."""
        if not thread_ids:
            return {}
        with closing(self._connect()) as db:
            return self._pieces_of(db, thread_ids)

    @staticmethod
    def _pieces_of(db, thread_ids):
        marks = ",".join("?" for _ in thread_ids)
        found = {}
        for row in db.execute(f"SELECT * FROM pieces WHERE thread_id IN ({marks}) ORDER BY thread_id, created_seq",
                              tuple(thread_ids)):
            row = dict(row)
            row["id"] = row.pop("piece_id")
            row["depends_on"] = json.loads(row.pop("depends_on_json"))
            found.setdefault(row["thread_id"], []).append(row)
        return found

    def piece_counts(self, thread_ids):
        """{thread id: (pieces, merged pieces)} for *thread_ids*, in one query."""
        if not thread_ids:
            return {}
        marks = ",".join("?" for _ in thread_ids)
        rows = self._rows(f"SELECT thread_id, COUNT(*) AS total, SUM(state = 'merged') AS merged FROM pieces"
                          f" WHERE thread_id IN ({marks}) GROUP BY thread_id", tuple(thread_ids))
        return {row["thread_id"]: (row["total"], row["merged"]) for row in rows}

    def piece(self, thread_id, piece_id):
        return next((p for p in self.pieces(thread_id) if p["id"] == piece_id), None)

    def update_piece(self, thread_id, piece_id, **fields):
        unknown = set(fields) - PIECE_FIELDS
        if unknown:
            raise ValueError(f"not piece fields: {sorted(unknown)}")
        if not fields:
            return
        with closing(self._connect()) as db, db:
            sets = ", ".join(f"{name} = ?" for name in fields)
            values = list(fields.values())
            if "state" in fields:
                # Only a real change of state restarts the piece's clock.
                sets += ", state_changed_at = CASE WHEN state = ? THEN state_changed_at ELSE ? END"
                values += [fields["state"], now()]
            cursor = db.execute(f"UPDATE pieces SET {sets} WHERE thread_id = ? AND piece_id = ?",
                                (*values, thread_id, piece_id))
            if cursor.rowcount != 1:
                raise KeyError(piece_id)
            self._bump_thread(db, thread_id)

    def add_review(self, thread_id, piece_id, kind, round_, agent, model, verdict, notes, *, merged=0,
                   scope_hash="", risk="high", risk_reasons=None):
        """*merged*: for a final review, how many pieces were merged when it ran."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO reviews (thread_id, piece_id, kind, round, agent, model, verdict, notes_json, "
                       "risk, risk_reasons_json, merged, scope_hash, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (thread_id, piece_id, kind, round_, agent, model, verdict, json.dumps(notes), risk,
                        json.dumps(risk_reasons or []), merged, scope_hash, now()))
            self._bump_thread(db, thread_id)

    # -- track record (vap-ec0r.6)
    def note_fleet_pull(self, repo, number, *, source, work_ref="", risk="unrated", tier="", model="",
                        agent="", fleet_sha=""):
        """Note a pull request Vapula opened, or refresh what it pushed; a settled row stays as it is.
        Every sha noted joins fleet_shas, the commits that are Vapula's own on that pull request."""
        if risk not in track_record.RISKS or source not in track_record.SOURCES:
            raise ValueError("unknown risk or source")
        repo, number = repo.lower(), int(number)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT outcome, fleet_shas FROM fleet_pulls WHERE repo = ? AND number = ?",
                             (repo, number)).fetchone()
            if row is not None and row["outcome"]:
                return
            shas = (row["fleet_shas"].split(",") if row is not None and row["fleet_shas"] else [])
            shas += [fleet_sha] if fleet_sha and fleet_sha not in shas else []
            db.execute("INSERT INTO fleet_pulls (repo, number, source, work_ref, risk, tier, model, agent, "
                       "fleet_sha, fleet_shas, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                       "ON CONFLICT (repo, number) DO UPDATE SET source = excluded.source, "
                       "work_ref = excluded.work_ref, risk = excluded.risk, tier = excluded.tier, "
                       "model = excluded.model, agent = excluded.agent, fleet_sha = excluded.fleet_sha, "
                       "fleet_shas = excluded.fleet_shas",
                       (repo, number, source, work_ref, risk, tier, model, agent, fleet_sha, ",".join(shas), now()))

    def fleet_pull(self, repo, number):
        rows = self._rows("SELECT * FROM fleet_pulls WHERE repo = ? AND number = ?", (repo.lower(), int(number)))
        return rows[0] if rows else None

    def fleet_pulls_to_settle(self, repo):
        """{settled: numbers no report changes, open: {number: {fleet_sha, fleet_shas, source}} Vapula
        waits to hear about, with its last push, every sha it pushed (for a team review pull request,
        every commit a final review checked) and its source}."""
        rows = self._rows("SELECT number, outcome, fleet_sha, fleet_shas, source FROM fleet_pulls WHERE repo = ? "
                          "ORDER BY number", (repo.lower(),))
        return {"settled": [row["number"] for row in rows if row["outcome"]],
                "open": {row["number"]: {"fleet_sha": row["fleet_sha"], "source": row["source"],
                                         "fleet_shas": [sha for sha in row["fleet_shas"].split(",") if sha]}
                         for row in rows if not row["outcome"]}}

    def fleet_pull_repos_open(self):
        return [row["repo"] for row in
                self._rows("SELECT DISTINCT repo FROM fleet_pulls WHERE outcome = '' ORDER BY repo")]

    def settle_fleet_pull(self, report):
        """Settle one closed pull request from a scanner report: 'recorded', 'already' when it was
        settled before, or 'unknown' when Vapula never noted it and the report cannot create it."""
        report = track_record.validate(report)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT outcome, risk, source FROM fleet_pulls WHERE repo = ? AND number = ?",
                             (report["repo"], report["number"])).fetchone()
            if row is not None and row["outcome"]:
                return "already"
            if (row is not None and row["source"] == "vapula-team-review"
                    and report["rules"] < track_record.TEAM_REVIEW_RULES):
                # Left open: a current scanner settles it on a later scan.
                return "rejected: a team review pull request needs a scanner that reports rules 2 or later"
            if row is None:
                if not (report["source"] and report["fleet_sha"]):
                    return "unknown"
                db.execute("INSERT INTO fleet_pulls (repo, number, source, work_ref, tier, model, agent, "
                           "fleet_sha, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (report["repo"], report["number"], report["source"], report["work_ref"],
                            report["tier"], report["model"], report["agent"], report["fleet_sha"], now()))
            # The label on the closed pull request wins; Vapula's own note stands in when it has none.
            risk = report["risk"] if report["risk"] != "unrated" or row is None else row["risk"]
            db.execute("UPDATE fleet_pulls SET risk = ?, lines_changed = ?, evidence = ?, opened_at = ?, "
                       "outcome = ?, closed_at = ?, merge_seconds = ? WHERE repo = ? AND number = ?",
                       (risk, report["lines_changed"], int(report["evidence"]), report["opened_at"],
                        track_record.outcome(report), report["closed_at"], track_record.merge_seconds(report),
                        report["repo"], report["number"]))
        return "recorded"

    def track_record(self):
        settled = self._rows("SELECT * FROM fleet_pulls WHERE outcome != ''")
        open_count = self._rows("SELECT COUNT(*) AS n FROM fleet_pulls WHERE outcome = ''")[0]["n"]
        return track_record.summarize(settled, open_count)

    # -- compute offload (vap-oq6f; docs/compute-offload.md). Every method refuses unless the Store
    # was opened with compute=True, since the tables exist only then.
    def _compute_on(self):
        if not self.compute:
            raise ComputeDisabled("compute is not enabled (config.json compute.enabled)")

    @staticmethod
    def _compute_host(row):
        row = dict(row)
        row["labels"] = json.loads(row.pop("labels_json"))
        row["running_runs"] = json.loads(row.pop("running_runs_json"))
        row["disk"] = json.loads(row.pop("disk_json"))
        row["slots"] = json.loads(row.pop("slots_json"))
        row["warm_slots"] = bool(row["warm_slots"])
        row["busy"] = bool(row["busy"])
        row["enabled"] = bool(row["enabled"])
        return row

    @staticmethod
    def _compute_run(row):
        row = dict(row)
        row["command"] = json.loads(row.pop("command_json"))
        row["labels"] = json.loads(row.pop("labels_json"))
        row["timings"] = json.loads(row.pop("timings_json"))
        return row

    def compute_register_host(self, name, *, labels, cores, memory_mb, runner_version, data_url,
                              max_runs=None, max_run_cpus=None, max_run_memory_bytes=None, warm_slots=None,
                              busy=None, busy_reason="", host_cores=None, cores_in_use_elsewhere=None,
                              clock=time.time):
        """A runner announces its host: a new row, or its facts replaced. Registering counts as a
        heartbeat. The owner's enabled flag and the first registration time are kept.

        *cores* is what the host gives the pool over all its runs. *max_runs*, *max_run_cpus* and
        *max_run_memory_bytes* are the runs it holds at once and the most one run may ask for;
        None (a runner that does not say) is stored as no limit, also over an earlier value.
        *warm_slots*: whether the runner takes a request with `warm`; None (it does not say) is
        stored as not, also over an earlier value. The slots its heartbeats listed are forgotten:
        a runner that registers has just started, or the controller had lost it.
        *busy*: whether the runner says the host is busy with other work, and *busy_reason* why;
        None (it does not say) is stored as not busy, also over an earlier value.
        *host_cores*: all the cores of the host, and *cores_in_use_elsewhere*: how many of them
        work that is not the runner's own runs is using; None (it does not say) is stored as not
        known, also over an earlier value."""
        self._compute_on()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            db.execute("INSERT INTO compute_hosts (name, labels_json, cores, memory_mb, runner_version, data_url, "
                       "max_runs, max_run_cpus, max_run_memory_bytes, warm_slots, busy, busy_reason, "
                       "host_cores, cores_in_use_elsewhere, "
                       "last_heartbeat_at, registered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                       "ON CONFLICT (name) DO UPDATE SET labels_json = excluded.labels_json, "
                       "cores = excluded.cores, memory_mb = excluded.memory_mb, "
                       "runner_version = excluded.runner_version, data_url = excluded.data_url, "
                       "max_runs = excluded.max_runs, max_run_cpus = excluded.max_run_cpus, "
                       "max_run_memory_bytes = excluded.max_run_memory_bytes, "
                       "warm_slots = excluded.warm_slots, slots_json = '[]', "
                       "busy = excluded.busy, busy_reason = excluded.busy_reason, "
                       "host_cores = excluded.host_cores, "
                       "cores_in_use_elsewhere = excluded.cores_in_use_elsewhere, "
                       "last_heartbeat_at = excluded.last_heartbeat_at",
                       (name, json.dumps(sorted(set(labels))), int(cores), int(memory_mb), runner_version,
                        data_url, None if max_runs is None else int(max_runs),
                        None if max_run_cpus is None else float(max_run_cpus),
                        None if max_run_memory_bytes is None else int(max_run_memory_bytes),
                        1 if warm_slots else None, None if busy is None else int(bool(busy)),
                        busy_reason if busy else "", None if host_cores is None else int(host_cores),
                        None if cores_in_use_elsewhere is None else float(cores_in_use_elsewhere), at, at))

    def compute_heartbeat(self, name, *, pressure, running_runs, disk=None, slots=None, busy=None,
                          busy_reason="", host_cores=None, cores_in_use_elsewhere=None, clock=time.time):
        """Note a host's heartbeat, CPU pressure and the runs it says it is running, its warm
        and cache disk use when *disk* (an object) is given, and the warm slots it holds when
        *slots* (a list) is given. *busy* is whether it says the host is busy with other work
        now, and *busy_reason* why: unlike the disk and the slots it is not kept from an earlier
        heartbeat, so None (a runner that does not say) is not busy. The same holds for
        *host_cores* and *cores_in_use_elsewhere*, all the host's cores and how many of them other
        work is using: None is not known, whatever an earlier heartbeat said. False for a host
        that never registered."""
        self._compute_on()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE compute_hosts SET last_heartbeat_at = ?, pressure = ?, "
                                 "running_runs_json = ?, disk_json = COALESCE(?, disk_json), "
                                 "slots_json = COALESCE(?, slots_json), busy = ?, busy_reason = ?, "
                                 "host_cores = ?, cores_in_use_elsewhere = ? WHERE name = ?",
                                 (clock(), None if pressure is None else float(pressure),
                                  json.dumps(list(running_runs)),
                                  None if disk is None else json.dumps(disk),
                                  None if slots is None else json.dumps(list(slots)),
                                  None if busy is None else int(bool(busy)), busy_reason if busy else "",
                                  None if host_cores is None else int(host_cores),
                                  None if cores_in_use_elsewhere is None else float(cores_in_use_elsewhere),
                                  name)).rowcount
        return changed == 1

    def compute_set_host_enabled(self, name, enabled, reason=""):
        """Take a host out of (or back into) host choice. *reason*: the owner's words for why it
        is out, shown with the pool; forgotten when the host is put back. False for an unknown
        host."""
        self._compute_on()
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE compute_hosts SET enabled = ?, disabled_reason = ? WHERE name = ?",
                                 (int(bool(enabled)), "" if enabled else str(reason), name)).rowcount
        return changed == 1

    def compute_host(self, name):
        self._compute_on()
        rows = self._rows("SELECT * FROM compute_hosts WHERE name = ?", (name,))
        return self._compute_host(rows[0]) if rows else None

    def compute_hosts(self):
        self._compute_on()
        return [self._compute_host(row) for row in self._rows("SELECT * FROM compute_hosts ORDER BY name")]

    def compute_create_run(self, client, command, *, cores, labels=(), repo_hint="", max_concurrent=None,
                           max_per_hour=None, queue_until=None, pinned_host="", cpus=None, memory_bytes=None,
                           warm_key="", queued_at=None, clock=time.time):
        """Queue a run for API client *client* and return its id. *command* is the argv.
        *queue_until*: when it stops waiting for a host (None: no deadline). *pinned_host*: the
        one host it may run on ('' any). *cpus*: the cpus as asked, of which *cores* is the whole
        number counted (None: the same). *memory_bytes*: the memory asked for, when the request
        names one. *warm_key*: the key of its tree's warm slot ('' for a run without one). The id
        is 128 random bits, in the runner's run-id alphabet.

        Raises ComputeLimit when the client already has *max_concurrent* runs queued or running,
        or has created *max_per_hour* runs in the last hour. A run that ended without ever having
        a host is not one of those: what the hour counts is runs given a host and runs still
        queued. With either cap given, the client is also held to COMPUTE_ATTEMPTS_PER_WINDOW
        runs that ended without a host in any COMPUTE_ATTEMPT_SECONDS ('attempts'). One write
        transaction holds the counts and the insert, so two concurrent requests cannot both pass
        a cap."""
        self._compute_on()
        command = list(command)
        if not command or any(not isinstance(part, str) for part in command):
            raise ValueError("command must be a non-empty list of strings")
        run_id = f"r-{secrets.token_hex(16)}"
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            at = clock()
            if max_concurrent is not None:
                marks = ",".join("?" for _ in COMPUTE_LIVE)
                live = db.execute(f"SELECT COUNT(*) FROM compute_runs WHERE client = ? AND state IN ({marks})",
                                  (client, *COMPUTE_LIVE)).fetchone()[0]
                if live >= max_concurrent:
                    raise ComputeLimit("concurrent", live, max_concurrent)
            if max_per_hour is not None:
                recent = db.execute("SELECT COUNT(*) FROM compute_runs WHERE client = ? AND queued_at > ? "
                                    "AND (started_at IS NOT NULL OR state = 'queued')",
                                    (client, at - COMPUTE_HOUR_SECONDS)).fetchone()[0]
                if recent >= max_per_hour:
                    raise ComputeLimit("hourly", recent, max_per_hour)
            if max_concurrent is not None or max_per_hour is not None:
                # By when each ended, not when it was asked: one that waited longer than the
                # window for a host and got none is an attempt all the same.
                unplaced = db.execute("SELECT COUNT(*) FROM compute_runs WHERE client = ? AND finished_at > ? "
                                      "AND started_at IS NULL AND state != 'queued'",
                                      (client, at - COMPUTE_ATTEMPT_SECONDS)).fetchone()[0]
                if unplaced >= COMPUTE_ATTEMPTS_PER_WINDOW:
                    raise ComputeLimit("attempts", unplaced, COMPUTE_ATTEMPTS_PER_WINDOW)
            db.execute("INSERT INTO compute_runs (id, client, repo_hint, command_json, labels_json, cores, "
                       "queued_at, queue_until, pinned_host, cpus, memory_bytes, warm_key) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (run_id, client, repo_hint, json.dumps(command), json.dumps(sorted(set(labels))),
                        int(cores), at if queued_at is None else float(queued_at), queue_until, pinned_host,
                        None if cpus is None else float(cpus),
                        None if memory_bytes is None else int(memory_bytes), warm_key))
        return run_id

    def compute_start_run(self, run_id, host, *, clock=time.time):
        """Give a queued run its host and mark it running. False when it is not queued any more."""
        self._compute_on()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE compute_runs SET host = ?, state = 'running', started_at = ? "
                                 "WHERE id = ? AND state = 'queued'", (host, clock(), run_id)).rowcount
        return changed == 1

    def compute_request_stop(self, run_id, *, clock=time.time):
        """Note that a running run's client asked for it to be stopped; the first request's time is
        kept. False when the run is not running."""
        self._compute_on()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE compute_runs SET stop_requested_at = COALESCE(stop_requested_at, ?) "
                                 "WHERE id = ? AND state = 'running'", (clock(), run_id)).rowcount
        return changed == 1

    def compute_end_run(self, run_id, state, *, exit_status=None, failure_reason="", timings=None,
                        replace_failures=(), clock=time.time):
        """End a live run as finished (with its exit status), failed (with the reason) or cancelled.
        False when it had already ended: the first result stands, except that a run which failed
        with one of the reasons in *replace_failures* is ended again with this result (the router
        passes its own provisional reasons when the run's runner reports). *timings*: an object
        of the runner's timings, kept with the result."""
        self._compute_on()
        if state not in COMPUTE_ENDED:
            raise ValueError(f"state must be one of {', '.join(COMPUTE_ENDED)}")
        if state == "finished" and (not isinstance(exit_status, int) or isinstance(exit_status, bool)):
            raise ValueError("a finished run needs its exit status")
        marks = ",".join("?" for _ in COMPUTE_LIVE)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            replace = tuple(replace_failures)
            again = (f" OR (state = 'failed' AND failure_reason IN ({','.join('?' for _ in replace)}))"
                     if replace else "")
            changed = db.execute(f"UPDATE compute_runs SET state = ?, finished_at = ?, exit_status = ?, "
                                 f"failure_reason = ?, timings_json = ? WHERE id = ? AND (state IN ({marks}){again})",
                                 (state, clock(), exit_status, failure_reason, json.dumps(timings or {}), run_id,
                                  *COMPUTE_LIVE, *replace)).rowcount
        return changed == 1

    def compute_run(self, run_id):
        self._compute_on()
        rows = self._rows("SELECT * FROM compute_runs WHERE id = ?", (run_id,))
        return self._compute_run(rows[0]) if rows else None

    def compute_runs(self, *, client=None, states=None, limit=50):
        """Runs, newest first: one client's with *client*, only those in *states* when given."""
        self._compute_on()
        where, args = [], []
        if client is not None:
            where.append("client = ?")
            args.append(client)
        if states is not None:
            states = tuple(states)
            where.append(f"state IN ({','.join('?' for _ in states)})")
            args.extend(states)
        sql = ("SELECT * FROM compute_runs" + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY queued_at DESC, rowid DESC LIMIT ?")
        return [self._compute_run(row) for row in self._rows(sql, (*args, int(limit)))]

    def compute_queue_position(self, run_id):
        """1-based position of queued *run_id* among all queued runs ordered by (queued_at, rowid), or None."""
        self._compute_on()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id FROM compute_runs WHERE state = 'queued' "
                              "ORDER BY queued_at ASC, rowid ASC").fetchall()
        for index, row in enumerate(rows, 1):
            if row["id"] == run_id:
                return index
        return None

    def compute_prune_runs(self, older_than, *, clock=time.time):
        """Delete ended compute_runs rows older than *older_than* seconds."""
        self._compute_on()
        cutoff = clock() - float(older_than)
        marks = ",".join("?" for _ in COMPUTE_ENDED)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return db.execute(
                f"DELETE FROM compute_runs WHERE state IN ({marks}) AND COALESCE(finished_at, queued_at) < ?",
                (*COMPUTE_ENDED, cutoff),
            ).rowcount

    def reviews(self, thread_id):
        rows = self._rows("SELECT * FROM reviews WHERE thread_id = ? ORDER BY id", (thread_id,))
        for row in rows:
            row["notes"] = json.loads(row.pop("notes_json"))
            row["risk_reasons"] = json.loads(row.pop("risk_reasons_json"))
        return rows

    def review_scope(self, thread_id, epic=None):
        with closing(self._connect()) as db:
            return self._review_scope_db(db, thread_id, epic["epic_id"] if epic else None)

    @staticmethod
    def _review_scope_db(db, thread_id, epic_id=None):
        job = db.execute("SELECT instruction FROM threads WHERE id = ?", (thread_id,)).fetchone()
        epic = (db.execute("SELECT epic_id, title, description, acceptance FROM epics "
                           "WHERE thread_id = ? AND epic_id = ?", (thread_id, epic_id)).fetchone()
                if epic_id else None)
        rows = db.execute("SELECT piece_id AS id, state, commit_sha, pr_number, title, description, acceptance "
                          "FROM pieces WHERE thread_id = ?"
                          + (" AND epic_id = ?" if epic_id else "") + " ORDER BY created_seq",
                          (thread_id, epic_id) if epic_id else (thread_id,)).fetchall()
        messages = db.execute("SELECT text FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))
        evidence = {"request": job["instruction"], "messages": [m["text"] for m in messages],
                    "epic": dict(epic) if epic else None,
                    "pieces": [dict(p) for p in rows]}
        return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()

    def _review_approved_db(self, db, thread_id, epic_id=None):
        kind = "epic" if epic_id else "final"
        row = db.execute("SELECT verdict, scope_hash, merged FROM reviews WHERE thread_id = ? "
                         "AND kind = ? AND piece_id = ? ORDER BY id DESC LIMIT 1",
                         (thread_id, kind, epic_id or "")).fetchone()
        if row is None or row["verdict"] != "approve":
            return False
        if row["scope_hash"]:
            return row["scope_hash"] == self._review_scope_db(db, thread_id, epic_id)
        job = db.execute("SELECT epic_mode FROM threads WHERE id = ?", (thread_id,)).fetchone()
        merged = db.execute("SELECT COUNT(*) FROM pieces WHERE thread_id = ? AND state = 'merged'",
                            (thread_id,)).fetchone()[0]
        return not job["epic_mode"] and row["merged"] == merged

    def review_approved(self, thread_id, epic=None):
        with closing(self._connect()) as db:
            return self._review_approved_db(db, thread_id, epic["epic_id"] if epic else None)

    def record_pull(self, thread_id, series, pr_number, pr_url, state="open", *, repo=None):
        with closing(self._connect()) as db, db:
            if repo is None:
                row = db.execute("SELECT repo FROM threads WHERE id = ?", (thread_id,)).fetchone()
                if row is None:
                    raise KeyError(thread_id)
                repo = row["repo"]
            db.execute("INSERT INTO pulls (thread_id, repo, series, pr_number, pr_url, state) "
                       "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (thread_id, repo, pr_number) "
                       "DO UPDATE SET state = excluded.state",
                       (thread_id, repo, series, pr_number, pr_url, state))
            self._bump_thread(db, thread_id)

    def set_repo(self, thread_id, repo, *, created):
        with closing(self._connect()) as db, db:
            if db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone() is None:
                raise KeyError(thread_id)
            v = self._bump(db)
            db.execute("UPDATE threads SET repo = ?, repo_created = MAX(repo_created, ?),"
                       " updated_at = ?, version = ? WHERE id = ?",
                       (repo, 1 if created else 0, now(), v, thread_id))

    def set_team_repo(self, thread_id, repo):
        """Publish a newly created team repo as its main and only writable repo atomically."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT repo, repos_json FROM threads WHERE id = ? AND kind = 'team'",
                             (thread_id,)).fetchone()
            if row is None or row["repo"] or json.loads(row["repos_json"] or "[]"):
                raise ValueError("team job already has a repository")
            v = self._bump(db)
            db.execute("UPDATE threads SET repo = ?, repos_json = ?, repo_created = 1,"
                       " updated_at = ?, version = ? WHERE id = ?",
                       (repo, json.dumps([repo]), now(), v, thread_id))

    def new_attempt(self, thread_id, branch, workspace, provider, bead_seq=0, runtime="openhands", model="",
                    piece_id="", role="", agent="", continuation_of=0):
        with closing(self._connect()) as db, db:
            cur = db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at,"
                             " bead_seq, series, runtime, model, piece_id, role, agent, event_seq, continuation_of)"
                             " SELECT ?, ?, ?, ?, ?, ?, followups, ?, ?, ?, ?, ?,"
                             " (SELECT COALESCE(MAX(seq), 0) FROM events), ? FROM threads WHERE id = ?",
                             (thread_id, branch, workspace, provider, now(), bead_seq, runtime, model,
                              piece_id, role, agent, continuation_of, thread_id))
            if cur.rowcount != 1:
                raise KeyError(thread_id)
            return cur.lastrowid

    def attempt_count(self, thread_id, bead_seq):
        """How many attempts the thread has made at *bead_seq*, in any series."""
        return self._rows("SELECT COUNT(*) AS n FROM attempts WHERE thread_id = ? AND bead_seq = ?"
                          " AND role = ''",
                          (thread_id, bead_seq))[0]["n"]

    def attempt(self, attempt_id):
        rows = self._rows("SELECT * FROM attempts WHERE id = ?", (attempt_id,))
        return rows[0] if rows else None

    def current_attempt(self, thread_id):
        rows = self._rows("SELECT * FROM attempts WHERE thread_id = ?"
                          " AND (role = '' OR (SELECT kind FROM threads WHERE id = ?) != 'direct')"
                          " ORDER BY id DESC LIMIT 1",
                          (thread_id, thread_id))
        return rows[0] if rows else None

    def has_pushed_attempt(self, thread_id):
        """True once any attempt of the thread pushed its work."""
        return bool(self._rows("SELECT 1 FROM attempts WHERE thread_id = ? AND stage IN ('pushed', 'pr')"
                               " LIMIT 1", (thread_id,)))

    def has_rejected_push(self, thread_id):
        """True once any attempt's push found main moved on: main holds work it did not make."""
        return bool(self._rows("SELECT 1 FROM attempts WHERE thread_id = ? AND stage = 'push-rejected'"
                               " LIMIT 1", (thread_id,)))

    def update_attempt(self, attempt_id, **fields):
        unknown = set(fields) - ATTEMPT_FIELDS
        if unknown:
            raise ValueError(f"unknown attempt fields: {sorted(unknown)}")
        if not fields:
            return
        if fields.get("finished_at") or fields.get("status") in SESSION_ENDED:
            # Every way an attempt ends, or its worker's session is seen to end, revokes its team token.
            fields = {**fields, "team_token_hash": ""}
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            db.execute(f"UPDATE attempts SET {sets} WHERE id = ?", (*fields.values(), attempt_id))
            if fields.get("finished_at") or fields.get("status") in SESSION_ENDED:
                self._release_pushes(db, attempt_id)
            if "stage" in fields:  # a version bump tells streaming clients how far publishing got
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = (SELECT thread_id FROM attempts"
                           " WHERE id = ?)", (v, attempt_id))

    @staticmethod
    def _release_pushes(db, attempt_id):
        """An ended attempt's push reservations that never resolved (an uncertain, cancelled or
        crash-interrupted submission) go back to the inbox, for the address's next attempt."""
        db.execute("UPDATE agent_messages SET push_attempt = NULL, push_id = NULL"
                   " WHERE push_attempt = ? AND delivered_attempt IS NULL", (attempt_id,))

    def release_ended_pushes(self):
        """Release every push reservation still held by an attempt that finished or whose
        session ended (one ended before releasing on settlement existed). Returns how many."""
        marks = ",".join("?" * len(SESSION_ENDED))
        with closing(self._connect()) as db, db:
            return db.execute(f"UPDATE agent_messages SET push_attempt = NULL, push_id = NULL"
                              f" WHERE delivered_attempt IS NULL AND push_attempt IN (SELECT id FROM attempts"
                              f" WHERE finished_at IS NOT NULL OR status IN ({marks}))",
                              sorted(SESSION_ENDED)).rowcount

    def revoke_finished_team_tokens(self):
        """Clear any team token still held by an attempt that finished or whose session ended
        (one ended before revocation existed)."""
        marks = ",".join("?" * len(SESSION_ENDED))
        with closing(self._connect()) as db, db:
            return db.execute(f"UPDATE attempts SET team_token_hash = '' WHERE team_token_hash != ''"
                              f" AND (finished_at IS NOT NULL OR status IN ({marks}))",
                              sorted(SESSION_ENDED)).rowcount

    def live_containers(self):
        return {r["container"] for r in self._rows(
            "SELECT container FROM attempts WHERE finished_at IS NULL AND container != ''")}

    def finished_containers(self):
        """Containers this store started for attempts that are over; any still running is ours to stop."""
        return {r["container"] for r in self._rows(
            "SELECT container FROM attempts WHERE finished_at IS NOT NULL AND container != ''")} - self.live_containers()

    def add_message(self, thread_id, text):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone():
                raise KeyError(thread_id)
            cur = db.execute("INSERT INTO messages (thread_id, text, created_at) VALUES (?, ?, ?)",
                             (thread_id, text, now()))
            v = self._bump(db)
            db.execute("UPDATE threads SET updated_at = ?, version = ? WHERE id = ?", (now(), v, thread_id))
            return cur.lastrowid

    def add_team_message(self, thread_id, text):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_open_team(db, thread_id)
            cur = db.execute("INSERT INTO messages (thread_id, text, created_at) VALUES (?, ?, ?)",
                             (thread_id, text, now()))
            self._append_checkpoint(db, thread_id, "owner-message")
            return cur.lastrowid

    def _append_checkpoint(self, db, thread_id, text):
        v = self._bump(db)
        db.execute("UPDATE threads SET checkpoints_json = json_insert(checkpoints_json, '$[#]', ?), "
                   "version = ?, updated_at = ? WHERE id = ?", (text, v, now(), thread_id))

    def pending_messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? AND attempt_id IS NULL ORDER BY id",
                          (thread_id,))

    def mark_delivered(self, message_id, attempt_id, *, via=""):
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT thread_id FROM messages WHERE id = ?", (message_id,)).fetchone()
            db.execute("UPDATE messages SET attempt_id = ?, delivery_kind = ? WHERE id = ?",
                       (attempt_id, via, message_id))
            if row:  # a version bump tells streaming clients the message was delivered
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, row["thread_id"]))

    def messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))

    def steered_messages(self, attempt_id):
        """Owner messages acknowledged for this attempt, including turns still queued in RAM."""
        return self._rows("SELECT * FROM messages WHERE attempt_id = ? AND delivery_kind = 'steered'"
                          " ORDER BY id", (attempt_id,))

    def release_steered_messages(self, attempt_id, *, from_id=0):
        """Return acknowledged turns that OpenCode never accepted to the pending inbox."""
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE messages SET attempt_id = NULL, delivery_kind = ''"
                              " WHERE attempt_id = ? AND delivery_kind = 'steered' AND id >= ?",
                              (attempt_id, from_id)).rowcount

    def latest_message_id(self, thread_id):
        return self._rows("SELECT COALESCE(MAX(id), 0) AS id FROM messages WHERE thread_id = ?",
                          (thread_id,))[0]["id"]

    # -- messages between a team job's agents
    def add_agent_message(self, thread_id, from_attempt, to_role, to_piece, text, *, urgent=False, limits=None,
                          permit=None, tool=False):
        """Store one message for the address (*to_role*, *to_piece*) of a team job, sent by the
        attempt *from_attempt* or, when it is 0, by the owner. Returns {"id", "woke", "wakes_left",
        "left", "held"}: whether it appended the agent-message:<sender> checkpoint (urgent, to the
        lead, from an agent, wakes left), the urgent wakes left until the next merge, the sending
        worker's remaining messages (None for the lead and the owner, whom that limit does not
        cover), and whether the recipient's piece is stuck, so the message waits for whichever
        builder the lead reassigns it to.

        One BEGIN IMMEDIATE transaction holds the Stop fence, every limit count, the row, its
        fleet.agent-message event and the checkpoint: a message exists with its event or not at all,
        and two senders cannot both take the last place under a limit. Raises AgentMessageRefused
        for a limit, PermissionError once the job has finished, KeyError for an unknown job or a
        sender of another job, a finished worker, or a lead run that is not the job's newest.
        Who may address whom is *permit*'s to say (vapula.team_messages.refusal): it is called
        inside the transaction with the sender's role and piece as stored, then the recipient's,
        and a reason it returns refuses the message as AgentMessageRefused("not-allowed"). The
        owner's messages to the lead are refused whatever *permit* says: the owner's message box
        carries them instead.

        *tool* marks a send_to_agent call (/team-mcp). Its sender must still hold its team token,
        read in this transaction: a call authorized before its run finished but stored after is
        refused as a finished sender (KeyError), so it can neither escape nor outlive the run. A
        lead's tool sends are capped at lead_tool_messages per run; its batch (tool False, applied
        after the run finishes) is not.

        *limits* is the Config (its limit() is read) or a mapping overriding TEAM_LIMITS by name.
        The Store holds no Config, so a caller that passes neither gets the defaults, not the
        owner's config.json values: callers pass their Config."""
        limit = self._agent_limits(limits)
        if to_role not in AGENT_ROLES or bool(to_piece) != (to_role in {"builder", "piece-review"}):
            raise ValueError(f"not an agent address: {to_role!r} {to_piece!r}")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("an agent message needs text")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            stamp = now()  # after the write lock, so stored times follow id order
            self._check_open_team(db, thread_id)
            sender = self._agent_sender(db, thread_id, from_attempt, tool)
            self._permit(permit, sender, to_role, to_piece)
            self._check_tool_sends(db, from_attempt, sender, tool, limit)
            stored = self._insert_agent_message(db, thread_id, from_attempt, sender, to_role, to_piece, text,
                                                urgent, stamp, limit)
            if tool:
                db.execute("UPDATE agent_messages SET tool_send = id WHERE id = ?", (stored["id"],))
            return stored

    def add_agent_broadcast(self, thread_id, from_attempt, text, *, urgent=False, limits=None, permit=None,
                            tool=False):
        """The `builders` address: store the same message for the builder of every unfinished piece
        (not merged or cancelled; pending and stuck ones included), each row checked and counted as
        add_agent_message checks one, in one transaction, so a piece merging meanwhile is either
        messaged or not addressed at all. Returns {"ids", "to", "skipped", "held", "woke",
        "wakes_left", "left"}: *to* the pieces messaged, in the order of *ids*; *skipped* the pieces
        left out because they already had this text from this sender (a repeat); *held* the stuck
        pieces among *to*.

        A repeat skips its piece only; when every piece is one, AgentMessageRefused("repeat"). Any
        other limit reached part way through stores none: it raises out of the transaction, which
        rolls back the rows before it. AgentMessageRefused("address") when no piece is unfinished;
        otherwise raises as add_agent_message does. *permit* is called once, with "builders" as the
        recipient: only the lead and the owner may broadcast (vapula.team_messages). *tool* as
        add_agent_message's: a broadcast is one send, its rows sharing their first id as tool_send."""
        limit = self._agent_limits(limits)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("an agent message needs text")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            stamp = now()
            self._check_open_team(db, thread_id)
            sender = self._agent_sender(db, thread_id, from_attempt, tool)
            self._permit(permit, sender, "builders", "")
            self._check_tool_sends(db, from_attempt, sender, tool, limit)
            pieces = [row[0] for row in db.execute(
                "SELECT piece_id FROM pieces WHERE thread_id = ? AND state NOT IN ('merged', 'cancelled')"
                " ORDER BY created_seq", (thread_id,))]
            if not pieces:
                raise AgentMessageRefused("address", "no such address")
            stored, skipped = [], []
            for piece in pieces:
                try:
                    stored.append((piece, self._insert_agent_message(db, thread_id, from_attempt, sender, "builder",
                                                                     piece, text, urgent, stamp, limit)))
                except AgentMessageRefused as error:
                    if error.limit != "repeat":  # raised before that row's writes, so only a repeat goes on
                        raise
                    skipped.append(piece)
            if not stored:
                raise AgentMessageRefused("repeat", "you sent this message to every builder already",
                                          cap=limit["repeat_window_seconds"])
            if tool:
                ids = [r["id"] for _, r in stored]
                db.execute(f"UPDATE agent_messages SET tool_send = ? WHERE id IN ({','.join('?' * len(ids))})",
                           (ids[0], *ids))
        last = stored[-1][1]
        return {"ids": [r["id"] for _, r in stored], "to": [piece for piece, _ in stored], "skipped": skipped,
                "held": [piece for piece, r in stored if r["held"]], "woke": False,
                "left": last["left"], "wakes_left": last["wakes_left"]}

    @staticmethod
    def _permit(permit, sender, to_role, to_piece):
        """Inside the sending transaction: refuse when *permit* gives a reason for the stored sender."""
        reason = permit(sender["role"], sender["piece_id"], to_role, to_piece) if permit else None
        if reason:
            raise AgentMessageRefused("not-allowed", reason)

    @staticmethod
    def _agent_limits(limits):
        if hasattr(limits, "limit"):
            return {name: limits.limit(name) for name in AGENT_MESSAGE_LIMITS}
        return {name: TEAM_LIMITS[name] for name in AGENT_MESSAGE_LIMITS} | dict(limits or {})

    @staticmethod
    def _agent_sender(db, thread_id, from_attempt, tool=False):
        """Inside the sending transaction: the sender's attempt row, or the owner's when it is 0.
        A *tool* send's attempt must still hold its team token, which every way a run ends revokes."""
        if not from_attempt:
            if tool:
                raise KeyError(from_attempt)
            return {"role": "owner", "piece_id": "", "bead_seq": 0, "series": 0}
        row = db.execute("SELECT role, piece_id, bead_seq, series, finished_at, team_token_hash FROM attempts"
                         " WHERE id = ? AND thread_id = ?", (from_attempt, thread_id)).fetchone()
        if row is None or row["role"] not in AGENT_ROLES or (tool and not row["team_token_hash"]):
            raise KeyError(from_attempt)
        if row["role"] == "lead":
            # The controller applies a lead run's batch after finishing the run, so the
            # lead may send from a finished attempt, but only from the job's newest run.
            newest = db.execute("SELECT MAX(id) FROM attempts WHERE thread_id = ? AND role = 'lead'",
                                (thread_id,)).fetchone()[0]
            if newest != from_attempt:
                raise KeyError(from_attempt)
        elif row["finished_at"] is not None:
            raise KeyError(from_attempt)
        return dict(row)

    def _insert_agent_message(self, db, thread_id, from_attempt, sender, to_role, to_piece, text, urgent, stamp,
                              limit):
        """Inside the sending transaction: check the limits, then store the row, its event and any wake."""
        from_role, from_piece = sender["role"], sender["piece_id"]
        if from_role == "owner" and to_role == "lead":
            raise AgentMessageRefused("address", "no such address")
        sent = self._check_agent_message(db, thread_id, from_attempt, from_role, from_piece, to_role, to_piece,
                                         text, stamp, limit)
        wakes = self._agent_wakes(db, thread_id)
        woke = bool(urgent) and to_role == "lead" and from_role != "owner" and wakes < limit["agent_wakes"]
        cur = db.execute("INSERT INTO agent_messages (thread_id, from_role, from_piece, from_attempt, to_role,"
                         " to_piece, text, urgent, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (thread_id, from_role, from_piece, from_attempt, to_role, to_piece, text,
                          int(bool(urgent)), stamp))
        message_id = cur.lastrowid
        sender_address = agent_address(from_role, from_piece)
        event = {"id": f"agent-message-{message_id}", "type": "fleet.agent-message", "message_id": message_id,
                 "from": sender_address, "to": agent_address(to_role, to_piece), "text": text,
                 "urgent": bool(urgent), "timestamp": stamp}
        # Tagged with the sender's piece and role, so the piece filter finds it; the owner has neither.
        db.execute("INSERT INTO events (thread_id, event_id, timestamp, body, bead_seq, series, piece_id, role)"
                   " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (thread_id, event["id"], stamp, json.dumps(event), sender["bead_seq"], sender["series"],
                    from_piece, "" if from_role == "owner" else from_role))
        if woke:
            self._append_checkpoint(db, thread_id, f"agent-message:{sender_address}")
        else:
            self._bump_thread(db, thread_id)
        left = None if sent is None else limit["messages_per_attempt"] - sent - 1
        held = bool(to_piece) and db.execute("SELECT state FROM pieces WHERE thread_id = ? AND piece_id = ?",
                                             (thread_id, to_piece)).fetchone()[0] == "stuck"
        return {"id": message_id, "woke": woke, "left": left, "held": held,
                "wakes_left": max(0, limit["agent_wakes"] - wakes - woke)}

    @staticmethod
    def _agent_wakes(db, thread_id):
        """Urgent messages to the lead since the last merge; each woke it while the budget lasted, so a
        merge resets the budget with no counter to clear."""
        merged_at = db.execute("SELECT COALESCE(MAX(state_changed_at), '') FROM pieces"
                               " WHERE thread_id = ? AND state = 'merged'", (thread_id,)).fetchone()[0]
        return db.execute("SELECT COUNT(*) FROM agent_messages WHERE thread_id = ? AND to_role = 'lead'"
                          " AND urgent = 1 AND from_role != 'owner' AND created_at >= ?",
                          (thread_id, merged_at)).fetchone()[0]

    def agent_wakes_left(self, thread_id, limits=None):
        """The urgent wakes of the lead left until the next merge; *limits* as add_agent_message's."""
        with closing(self._connect()) as db:
            return max(0, self._agent_limits(limits)["agent_wakes"] - self._agent_wakes(db, thread_id))

    @staticmethod
    def _check_tool_sends(db, from_attempt, sender, tool, limit):
        """Inside the sending transaction, before any row: refuse a lead run's tool send past
        lead_tool_messages (vap-7szr: a lead looped on send_to_agent). Each earlier send counts
        once, by its tool_send id, so a broadcast is one send and identical texts in one second
        are each counted."""
        if not tool or sender["role"] != "lead":
            return
        sends = db.execute("SELECT COUNT(DISTINCT tool_send) FROM agent_messages WHERE from_attempt = ?"
                           " AND tool_send IS NOT NULL", (from_attempt,)).fetchone()[0]
        if sends >= limit["lead_tool_messages"]:
            raise AgentMessageRefused("lead_tool_messages", f"you have sent your {sends} messages this run;"
                                      " stop messaging, and finish your run with your batch",
                                      count=sends, cap=limit["lead_tool_messages"])

    @staticmethod
    def _check_agent_message(db, thread_id, from_attempt, from_role, from_piece, to_role, to_piece, text, stamp,
                             limit):
        """Inside add_agent_message's transaction: raise AgentMessageRefused for the first limit
        the message would pass. Returns how many messages a worker attempt has sent, or None for
        the lead and the owner. The owner's messages count against the job's total and the repeat
        check only.

        The lead counts against neither the per-attempt total nor its spacing: the spec's lead
        protocol says lead messages "count against the job's limit but not the per-attempt limit",
        and one lead run sends its whole batch, `builders` broadcasts included, at once. Its
        send_to_agent calls are capped apart, by _check_tool_sends."""
        if len(text) > limit["message_chars"]:
            raise AgentMessageRefused("message_chars", f"a message is at most {limit['message_chars']} characters",
                                      count=len(text), cap=limit["message_chars"])
        size = len(text.encode())
        if size > INBOX_BYTES:  # whatever the configured length, one message always fits one inbox read
            raise AgentMessageRefused("message_bytes", f"a message is at most {INBOX_BYTES} bytes",
                                      count=size, cap=INBOX_BYTES)
        if to_piece:
            piece = db.execute("SELECT state FROM pieces WHERE thread_id = ? AND piece_id = ?",
                               (thread_id, to_piece)).fetchone()
            if piece is None or piece["state"] in ("merged", "cancelled"):
                raise AgentMessageRefused("address", "no such address")
        total = db.execute("SELECT COUNT(*) FROM agent_messages WHERE thread_id = ?", (thread_id,)).fetchone()[0]
        if total >= limit["messages_per_job"]:
            raise AgentMessageRefused("messages_per_job", f"this job has sent its {limit['messages_per_job']} messages",
                                      count=total, cap=limit["messages_per_job"])
        at = datetime.fromisoformat(stamp)
        since = (at - timedelta(seconds=limit["repeat_window_seconds"])).isoformat(timespec="seconds")
        if db.execute("SELECT 1 FROM agent_messages WHERE thread_id = ? AND from_role = ? AND from_piece = ?"
                      " AND to_role = ? AND to_piece = ? AND text = ? AND created_at >= ? LIMIT 1",
                      (thread_id, from_role, from_piece, to_role, to_piece, text, since)).fetchone():
            raise AgentMessageRefused("repeat", "you sent this message to this address already",
                                      cap=limit["repeat_window_seconds"])
        if from_role == "owner":
            return None
        sent = None
        if from_role != "lead":
            sent, last = db.execute("SELECT COUNT(*), MAX(created_at) FROM agent_messages WHERE from_attempt = ?",
                                    (from_attempt,)).fetchone()
            if sent >= limit["messages_per_attempt"]:
                raise AgentMessageRefused("messages_per_attempt", f"you have sent your {sent} messages",
                                          count=sent, cap=limit["messages_per_attempt"])
            waited = (at - datetime.fromisoformat(last)).total_seconds() if last else None
            if waited is not None and waited < limit["message_interval_seconds"]:
                wait = max(1, math.ceil(limit["message_interval_seconds"] - waited))
                raise AgentMessageRefused("message_interval_seconds", f"wait {wait} seconds before the next message",
                                          retry_after=wait, cap=limit["message_interval_seconds"])
        # Ping-pong: the agents' messages between the two addresses, either way, since a piece last moved.
        moved = db.execute("SELECT COALESCE(MAX(state_changed_at), '') FROM pieces WHERE thread_id = ?",
                           (thread_id,)).fetchone()[0]
        pair = db.execute("SELECT COUNT(*) FROM agent_messages WHERE thread_id = ? AND from_role != 'owner'"
                          " AND created_at >= ? AND ((from_role = ? AND from_piece = ? AND to_role = ? AND to_piece = ?)"
                          " OR (from_role = ? AND from_piece = ? AND to_role = ? AND to_piece = ?))",
                          (thread_id, moved, from_role, from_piece, to_role, to_piece,
                           to_role, to_piece, from_role, from_piece)).fetchone()[0]
        if pair >= limit["pair_exchanges"]:
            raise AgentMessageRefused("pair_exchanges", f"{pair} messages between {agent_address(from_role, from_piece)}"
                                      f" and {agent_address(to_role, to_piece)} since a piece last changed state;"
                                      " wait until one does", count=pair, cap=limit["pair_exchanges"])
        return sent

    @staticmethod
    def _agent_message(row):
        return {"id": row["id"], "from": agent_address(row["from_role"], row["from_piece"]),
                "from_role": row["from_role"], "from_piece": row["from_piece"],
                "to": agent_address(row["to_role"], row["to_piece"]), "text": row["text"],
                "urgent": bool(row["urgent"]), "at": row["created_at"]}

    def inbox(self, thread_id, to_role, to_piece, attempt_id, *, earlier=0):
        """The messages for an address that no attempt has had yet, oldest first, for *attempt_id*,
        which must hold that address: {"messages", "more", "earlier"}. At most INBOX_MESSAGES of them
        and INBOX_BYTES of text (always the first); *more* says some were held back. *earlier* is up
        to that many of the newest messages already delivered to the address's other attempts,
        oldest first, so a rebuilt piece keeps its conversation. Reading marks nothing:
        mark_agent_delivered does."""
        with closing(self._connect()) as db:
            if db.execute("SELECT 1 FROM attempts WHERE id = ? AND thread_id = ? AND role = ? AND piece_id = ?",
                          (attempt_id, thread_id, to_role, to_piece)).fetchone() is None:
                raise KeyError(attempt_id)
            return self._inbox(db, thread_id, to_role, to_piece, attempt_id, earlier)

    def lead_inbox(self, thread_id, *, earlier=0):
        """inbox() for the lead's next run, read before that run's attempt exists: the messages to
        `lead` no run has had yet, and up to *earlier* of the newest any lead run had."""
        with closing(self._connect()) as db:
            return self._inbox(db, thread_id, "lead", "", None, earlier)

    def unread_messages(self, thread_id, to_role, to_piece):
        """The unread messages for an address, as inbox() returns them, read by anyone: a piece's
        reviewer is shown the ones its builder finished without reading. Marks nothing."""
        with closing(self._connect()) as db:
            return self._inbox(db, thread_id, to_role, to_piece, None, 0)

    def _inbox(self, db, thread_id, to_role, to_piece, attempt_id, earlier):
        rows = db.execute("SELECT * FROM agent_messages WHERE thread_id = ? AND to_role = ? AND to_piece = ?"
                          " AND delivered_attempt IS NULL AND push_attempt IS NULL ORDER BY id LIMIT ?",
                          (thread_id, to_role, to_piece, INBOX_MESSAGES + 1)).fetchall()
        old = db.execute("SELECT * FROM agent_messages WHERE thread_id = ? AND to_role = ? AND to_piece = ?"
                         " AND delivered_attempt IS NOT NULL AND delivered_attempt IS NOT ? ORDER BY id DESC LIMIT ?",
                         (thread_id, to_role, to_piece, attempt_id, earlier)).fetchall()
        messages, size = [], 0
        for row in rows[:INBOX_MESSAGES]:
            size += len(row["text"].encode())
            if messages and size > INBOX_BYTES:
                break
            messages.append(self._agent_message(row))
        return {"messages": messages, "more": len(messages) < len(rows),
                "earlier": [self._agent_message(row) for row in reversed(old)]}

    def unread_agent_messages(self, thread_id, to_role, to_piece):
        """How many messages for an address no attempt has had yet: what inbox() would return,
        uncapped."""
        return self._rows("SELECT COUNT(*) AS n FROM agent_messages WHERE thread_id = ? AND to_role = ?"
                          " AND to_piece = ? AND delivered_attempt IS NULL AND push_attempt IS NULL",
                          (thread_id, to_role, to_piece))[0]["n"]

    def mark_agent_delivered(self, ids, attempt_id, how):
        """Record that *attempt_id* had the messages *ids* (*how*: steered, prompt, inbox or
        lead-state). Only messages to the attempt's own address that no attempt has had yet are
        marked, so a second call changes nothing; returns the ids this call marked, in order.
        KeyError for an unknown or finished attempt: only a live one takes delivery, except that a
        lead run takes its state's messages ("lead-state") once it has finished, when the controller
        reads its batch, and only while it is the job's newest lead run."""
        if how not in {"steered", "prompt", "inbox", "lead-state"}:
            raise ValueError(f"unknown delivery: {how}")
        ids = sorted({int(i) for i in ids})
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT thread_id, role, piece_id, finished_at FROM attempts WHERE id = ?",
                                 (attempt_id,)).fetchone()
            if attempt is None:
                raise KeyError(attempt_id)
            if attempt["finished_at"] is not None:
                newest = db.execute("SELECT MAX(id) FROM attempts WHERE thread_id = ? AND role = 'lead'",
                                    (attempt["thread_id"],)).fetchone()[0]
                if how != "lead-state" or attempt["role"] != "lead" or newest != attempt_id:
                    raise KeyError(attempt_id)
            if not ids:
                return []
            where = (f"id IN ({','.join('?' * len(ids))}) AND thread_id = ? AND to_role = ? AND to_piece = ?"
                     " AND delivered_attempt IS NULL AND push_attempt IS NULL")
            args = (*ids, attempt["thread_id"], attempt["role"], attempt["piece_id"])
            marked = [r["id"] for r in db.execute(f"SELECT id FROM agent_messages WHERE {where} ORDER BY id", args)]
            db.execute(f"UPDATE agent_messages SET delivered_attempt = ?, delivered_at = ?, delivered_by = ?"
                       f" WHERE {where}", (attempt_id, now(), how, *args))
        return marked

    def reserve_agent_push(self, message_id, attempt_id, push_id, turn_id=""):
        """Exclusively claim an unread message for one live worker's network submission."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT thread_id, role, piece_id, status FROM attempts WHERE id = ?"
                                 " AND finished_at IS NULL", (attempt_id,)).fetchone()
            if attempt is None or attempt["status"] in SESSION_ENDED:
                return False
            return db.execute("UPDATE agent_messages SET push_attempt = ?, push_id = ?, push_turn_id = ? WHERE id = ?"
                              " AND thread_id = ? AND to_role = ? AND to_piece = ?"
                              " AND delivered_attempt IS NULL AND push_attempt IS NULL",
                              (attempt_id, push_id, turn_id, message_id, attempt["thread_id"],
                               attempt["role"], attempt["piece_id"])).rowcount == 1

    def finish_agent_push(self, message_id, attempt_id, push_id, *, accepted):
        """Commit accepted steering or release a definitely refused reservation."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            fields = ("delivered_attempt = ?, delivered_at = ?, delivered_by = 'steered', "
                      "push_attempt = NULL" if accepted else
                      "push_attempt = NULL, push_id = NULL, push_turn_id = ''")
            values = (attempt_id, now()) if accepted else ()
            return db.execute(f"UPDATE agent_messages SET {fields} WHERE id = ?"
                              " AND push_attempt = ? AND push_id = ? AND delivered_attempt IS NULL",
                              (*values, message_id, attempt_id, push_id)).rowcount == 1

    def unsteer_agent_message(self, message_id, attempt_id):
        """Undo finish_agent_push(accepted=True) for a push OpenCode took but never answered:
        the message is unread again. Returns whether it was."""
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE agent_messages SET delivered_attempt = NULL, delivered_at = NULL,"
                              " delivered_by = NULL, push_id = NULL, push_turn_id = ''"
                              " WHERE id = ? AND delivered_attempt = ?"
                              " AND delivered_by = 'steered'", (message_id, attempt_id)).rowcount == 1

    def attempt_pushes(self, attempt_id, turn_id):
        """Accepted and uncertain urgent pushes; their OpenCode user ID survives acceptance."""
        return self._rows("SELECT * FROM agent_messages WHERE push_id IS NOT NULL AND push_id != ''"
                          " AND push_turn_id = ? AND (delivered_attempt = ? OR push_attempt = ?) ORDER BY id",
                          (turn_id, attempt_id, attempt_id))

    def release_agent_push(self, message_id, attempt_id, push_id):
        """Return a reserved push that never appeared in OpenCode's completed turn."""
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE agent_messages SET push_attempt = NULL, push_id = NULL, push_turn_id = ''"
                              " WHERE id = ? AND push_attempt = ? AND push_id = ?"
                              " AND delivered_attempt IS NULL",
                              (message_id, attempt_id, push_id)).rowcount == 1

    def release_agent_messages(self, attempt_id, how):
        """Undo mark_agent_delivered(*how*) for a finished attempt that never had them: its messages
        are unread again, for the address's next attempt. Returns how many."""
        with closing(self._connect()) as db, db:
            return db.execute("UPDATE agent_messages SET delivered_attempt = NULL, delivered_at = NULL,"
                              " delivered_by = NULL WHERE delivered_attempt = ? AND delivered_by = ?",
                              (attempt_id, how)).rowcount

    def attempt_has_event(self, attempt, types, *, except_status=""):
        """Whether a team attempt's own events hold one of *types* (whose status, if any, is not
        *except_status*). Its events are those of its piece and role after its event_seq, up to the
        next attempt's in that role. Stops at the first match."""
        types = sorted(types)
        row = self._rows(
            "SELECT 1 FROM events WHERE thread_id = ? AND piece_id = ? AND role = ? AND seq > ?"
            " AND seq <= COALESCE((SELECT MIN(event_seq) FROM attempts WHERE thread_id = ? AND piece_id = ?"
            " AND role = ? AND id > ?), 9223372036854775807)"
            f" AND json_extract(body, '$.type') IN ({','.join('?' * len(types))})"
            " AND COALESCE(json_extract(body, '$.status'), '') != ? LIMIT 1",
            (attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["event_seq"],
             attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["id"], *types, except_status))
        return bool(row)

    def lead_message_refusals(self, thread_id, attempt_id):
        """The fleet.message-refused events of lead run *attempt_id*: its message actions the store
        refused when its batch was applied, oldest first."""
        return [json.loads(r["body"]) for r in self._rows(
            "SELECT body FROM events WHERE thread_id = ? AND role = 'lead'"
            " AND json_extract(body, '$.type') = 'fleet.message-refused' AND json_extract(body, '$.attempt') = ?"
            " ORDER BY seq", (thread_id, attempt_id))]

    def agent_messages(self, thread_id):
        """Every agent message of the job, in the order stored, with its delivery."""
        return self._rows("SELECT * FROM agent_messages WHERE thread_id = ? ORDER BY id", (thread_id,))

    def set_team_token(self, attempt_id, token_hash):
        """Keep the SHA-256 (hash_team_token) of a team worker's token; '' revokes it. A plain
        token is refused, so it cannot be stored by mistake."""
        if not isinstance(token_hash, str) or not (token_hash == "" or TOKEN_HASH.fullmatch(token_hash)):
            raise ValueError("team_token_hash takes a SHA-256 hex digest or ''")
        with closing(self._connect()) as db, db:
            if db.execute("UPDATE attempts SET team_token_hash = ? WHERE id = ?",
                          (token_hash, attempt_id)).rowcount != 1:
                raise KeyError(attempt_id)

    def attempt_for_team_token(self, token_hash):
        """The attempt holding the token with *token_hash*, or None. Only while the attempt has not
        finished and its worker's session has not ended (SESSION_ENDED), it holds a team role, and
        its thread is a team job not yet finished (the Stop fence's rule), so a token whose clear
        was missed still stops working."""
        if not isinstance(token_hash, str) or not TOKEN_HASH.fullmatch(token_hash):
            return None
        marks, roles = ",".join("?" * len(TEAM_FINISHED)), ",".join("?" * len(AGENT_ROLES))
        ended = ",".join("?" * len(SESSION_ENDED))
        rows = self._rows(f"SELECT a.* FROM attempts a JOIN threads t ON t.id = a.thread_id"
                          f" WHERE a.team_token_hash = ? AND a.finished_at IS NULL AND a.status NOT IN ({ended})"
                          f" AND t.kind = 'team' AND t.state NOT IN ({marks}) AND a.role IN ({roles})",
                          (token_hash, *sorted(SESSION_ENDED), *sorted(TEAM_FINISHED), *sorted(AGENT_ROLES)))
        return rows[0] if len(rows) == 1 else None

    def add_events(self, thread_id, events, bead_seq=0, series=0, piece_id="", role=""):
        added = 0
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone():
                return 0
            for event in events:
                if not isinstance(event, dict) or not isinstance(event.get("id"), str):
                    continue
                cur = db.execute("INSERT OR IGNORE INTO events (thread_id, event_id, timestamp, body,"
                                 " bead_seq, series, piece_id, role) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (thread_id, event["id"], event.get("timestamp"), json.dumps(event),
                                  bead_seq, series, piece_id, role))
                added += cur.rowcount
                if cur.rowcount and role in AGENT_ROLES and event.get("type") == "tool_call":
                    self._note_team_tool_call(db, thread_id, piece_id, role, event)
            if added:
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return added

    @staticmethod
    def _note_team_tool_call(db, thread_id, piece_id, role, event):
        """Inside add_events: record a team attempt's tool_call event in team_tool_calls when it
        names a team tool or its result is a /team-mcp refusal, for refused_team_tool_calls. The
        attempt is the newest of its piece and role, whose events these are."""
        call_id = event.get("callId")
        if not isinstance(call_id, str) or not call_id or event.get("childSessionId"):
            return
        team = event.get("tool") in TEAM_TOOL_NAMES
        # OpenCode gives a failed call's text as error, with output empty; Claude Code as output.
        refused = event.get("status") in {"completed", "error"} and (
            _team_refusal(event.get("output")) or _team_refusal(event.get("error")))
        if not team and not refused:
            return
        attempt = db.execute("SELECT MAX(id) FROM attempts WHERE thread_id = ? AND piece_id = ? AND role = ?",
                             (thread_id, piece_id, role)).fetchone()[0]
        if attempt is None:
            return
        db.execute("INSERT INTO team_tool_calls (thread_id, call_id, attempt_id, team, refused)"
                   " VALUES (?, ?, ?, ?, ?) ON CONFLICT (thread_id, call_id) DO UPDATE SET"
                   " team = MAX(team, excluded.team), refused = MAX(refused, excluded.refused)",
                   (thread_id, call_id, attempt, int(team), int(refused)))

    def add_screenshot(self, attempt_id, png, width, height):
        """Persist a worker image and its controller event in one transaction."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT thread_id, bead_seq, series, piece_id, role FROM attempts "
                                 "WHERE id = ?", (attempt_id,)).fetchone()
            if attempt is None:
                raise KeyError(attempt_id)
            cur = db.execute("INSERT OR IGNORE INTO screenshots VALUES (?, ?, ?, ?, ?)",
                             (attempt_id, attempt["thread_id"], png, width, height))
            if not cur.rowcount:
                return False
            event = {"id": f"screenshot-{attempt_id}", "type": "fleet.screenshot",
                     "attempt_id": attempt_id, "width": width, "height": height,
                     "timestamp": now()}
            db.execute("INSERT INTO events (thread_id, event_id, timestamp, body, bead_seq, series, "
                       "piece_id, role) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (attempt["thread_id"], event["id"], event["timestamp"], json.dumps(event),
                        attempt["bead_seq"], attempt["series"], attempt["piece_id"], attempt["role"]))
            v = self._bump(db)
            db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, attempt["thread_id"]))
        return True

    def screenshot(self, thread_id, attempt_id):
        rows = self._rows("SELECT png FROM screenshots WHERE thread_id = ? AND attempt_id = ?",
                          (thread_id, attempt_id))
        return rows[0]["png"] if rows else None

    def settle_opencode_attempt(self, attempt_id, thread_id, event, status, *, bead_seq=0, series=0,
                                piece_id="", role="", detail=""):
        """Commit the last turn event and worker outcome before publishing can observe it."""
        if status not in {"FINISHED", "ERROR"}:
            raise ValueError("invalid OpenCode attempt outcome")
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT status, runtime FROM attempts WHERE id = ? AND thread_id = ?",
                             (attempt_id, thread_id)).fetchone()
            if row is None or row["runtime"] != "opencode":
                raise ValueError("not an OpenCode attempt")
            if row["status"] in {"FINISHED", "ERROR"}:
                return False
            db.execute("INSERT OR IGNORE INTO events (thread_id, event_id, timestamp, body, bead_seq, series,"
                       " piece_id, role) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (thread_id, event["id"], event.get("timestamp"), json.dumps(event), bead_seq, series,
                        piece_id, role))
            if detail:
                db.execute("UPDATE attempts SET status = ?, detail = ?, team_token_hash = '' WHERE id = ?",
                           (status, detail, attempt_id))
            else:
                db.execute("UPDATE attempts SET status = ?, team_token_hash = '' WHERE id = ?", (status, attempt_id))
            self._release_pushes(db, attempt_id)
            v = self._bump(db)
            db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return True

    def has_event(self, thread_id, event_id):
        return bool(self._rows("SELECT 1 FROM events WHERE thread_id = ? AND event_id = ?",
                               (thread_id, event_id)))

    def remove_event(self, thread_id, event_id):
        """Remove a superseded ticket transport error and notify thread readers."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            removed = db.execute("DELETE FROM events WHERE thread_id = ? AND event_id = ?",
                                 (thread_id, event_id)).rowcount
            if removed:
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return bool(removed)

    def events(self, thread_id, after=0, limit=500):
        return [{"seq": r["seq"], "event": json.loads(r["body"]),
                 "bead_seq": r["bead_seq"], "series": r["series"],
                 "piece_id": r["piece_id"], "role": r["role"]}
                for r in self._rows(
                    "SELECT seq, body, bead_seq, series, piece_id, role FROM events WHERE thread_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (thread_id, after, limit))]

    def attempt_events_saying(self, attempt, text):
        """A team attempt's own cached events whose body contains *text*, oldest first.

        A piece's attempts in one role run one after another, and each one's events are cached
        by the time it finishes, so the events after the attempt's event_seq are its own.
        """
        return [json.loads(r["body"]) for r in self._rows(
            "SELECT body FROM events WHERE thread_id = ? AND piece_id = ? AND role = ? AND seq > ?"
            " AND instr(lower(body), ?) > 0 ORDER BY seq",
            (attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["event_seq"], text.lower()))]

    def repeated_tool_result(self, attempt, *, threshold=8, window=250):
        """Whether one team attempt repeated an identical completed tool result.

        Each OpenCode tool call sends running and completed updates. Count its
        call ID once, across a bounded window of this attempt's own events.
        This also catches alternating calls that OpenCode's consecutive-call
        doom-loop guard misses. A Claude Code tool_result names neither the tool
        nor its arguments, so it takes them from its tool_use, by call ID; a
        result whose tool_use fell outside the window is not counted.
        """
        rows = self._rows(
            "SELECT body FROM events WHERE thread_id = ? AND piece_id = ? AND role = ? AND seq > ?"
            " ORDER BY seq DESC LIMIT ?",
            (attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["event_seq"], window))
        events = [json.loads(row["body"]) for row in rows]
        named = {e.get("callId"): (e["tool"], e.get("args")) for e in events
                 if e.get("type") == "tool_call" and e.get("tool") and e.get("callId")}
        calls, results = set(), Counter()
        for event in events:
            if (event.get("type") != "tool_call" or event.get("status") not in {"completed", "error"}
                    or event.get("childSessionId")):
                continue
            call_id = event.get("callId")
            if not call_id or call_id in calls:
                continue
            tool, args = (event["tool"], event.get("args")) if event.get("tool") else named.get(call_id, ("", None))
            if not tool:
                continue
            calls.add(call_id)
            key = json.dumps((tool, args, event.get("output")), sort_keys=True, default=str)
            results[key] += 1
            if results[key] >= threshold:
                return True
        return False

    def refused_team_tool_calls(self, attempt):
        """How many of one team attempt's team MCP tool calls (send_to_agent, read_inbox, list_team)
        /team-mcp refused, each call ID counted once; 0 for no attempt.

        add_events records them in team_tool_calls as the events arrive, so this is one indexed
        count, cheap enough for every tick. OpenCode names the tool on every update of a call
        (team_<tool>); Claude Code only on its tool_use (mcp__team__<tool>), its tool_result
        carrying the call ID alone, so the table joins the two by call ID. Only /team-mcp's
        refusal JSON counts (_team_refusal): a transport error, the endpoint's 401 or a runtime's
        own error text does not, so MCP trouble cannot end a healthy worker.
        """
        if not attempt:
            return 0
        return self._rows("SELECT COUNT(*) AS n FROM team_tool_calls WHERE attempt_id = ? AND refused = 1"
                          " AND team = 1", (attempt["id"],))[0]["n"]

    def last_event_timestamp(self, thread_id, piece_id=None, role=None):
        sql, args = "SELECT MAX(timestamp) AS t FROM events WHERE thread_id = ?", [thread_id]
        if piece_id is not None or role is not None:
            sql += " AND piece_id = ? AND role = ?"
            args += [piece_id or "", role or ""]
        rows = self._rows(sql, tuple(args))
        return rows[0]["t"] if rows else None

    def last_team_event_seq(self, attempt):
        """Newest event of this team attempt: its piece and role, after its event_seq.

        Not filtered by series/bead_seq: the event poller tags team events series 0 and
        bead_seq 0, while a follow-up round's attempts carry series = followups."""
        rows = self._rows(
            "SELECT MAX(seq) AS seq FROM events WHERE thread_id = ? AND piece_id = ? AND role = ?"
            " AND seq > ?",
            (attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["event_seq"] or 0),
        )
        return rows[0]["seq"] or 0

    def attempt_tool_running(self, attempt):
        """Whether this team attempt's newest row of any tool call says it is still running."""
        rows = self._rows(
            "SELECT json_extract(body, '$.callId') AS call, json_extract(body, '$.status') AS status"
            " FROM events WHERE thread_id = ? AND piece_id = ? AND role = ? AND seq > ?"
            " AND json_extract(body, '$.type') = 'tool_call' ORDER BY seq DESC LIMIT 100",
            (attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["event_seq"] or 0),
        )
        seen = set()
        for row in rows:
            if row["call"] in seen:
                continue
            seen.add(row["call"])
            if row["status"] in ("running", "pending"):
                return True
        return False

    def activity(self, thread_id):
        """What a working indicator shows: the newest event time and the tool still running, if any.

        Every runtime re-sends a tool call as it progresses, under one callId,
        so the newest row of each call says whether it is still running.
        """
        rows = self._rows(
            "SELECT json_extract(body, '$.callId') AS call, json_extract(body, '$.status') AS status,"
            " json_extract(body, '$.tool') AS tool FROM events WHERE thread_id = ?"
            " AND json_extract(body, '$.type') = 'tool_call' ORDER BY seq DESC LIMIT 100", (thread_id,))
        seen, tool = set(), None
        for row in rows:
            if row["call"] in seen:
                continue
            seen.add(row["call"])
            if row["status"] in ("running", "pending") and row["tool"]:
                tool = row["tool"]
                break
        return {"last_event_at": self.last_event_timestamp(thread_id), "tool": tool}

    def changes_since(self, seq):
        return self._rows("SELECT * FROM threads WHERE version > ? ORDER BY version", (seq,))

    # -- job callbacks (the outbox; only the callback deliverer reads it)
    def due_callbacks(self, at, limit=20):
        return self._rows("SELECT * FROM callbacks WHERE status = 'pending' AND next_at <= ?"
                          " ORDER BY next_at, id LIMIT ?", (at, limit))

    def callbacks(self, thread_id):
        return self._rows("SELECT * FROM callbacks WHERE thread_id = ? ORDER BY id", (thread_id,))

    def callback_tried(self, callback_id, *, status, next_at=None, error=""):
        """Record one delivery attempt: status delivered, pending (retry at *next_at*) or failed."""
        if status not in {"delivered", "pending", "failed"}:
            raise ValueError(f"unknown callback status: {status}")
        with closing(self._connect()) as db, db:
            db.execute("UPDATE callbacks SET status = ?, attempts = attempts + 1, next_at = COALESCE(?, next_at),"
                       " last_error = ?, delivered_at = ? WHERE id = ?",
                       (status, next_at, error, now() if status == "delivered" else None, callback_id))
