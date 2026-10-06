"""The messenger's own state: direct threads, attempts, messages, cached events.

Kept out of Beads on purpose: Beads is embedded Dolt, and a second writer
contends with the scanner. Every method opens its own short connection, so
the engine, poller, and HTTP threads never share one.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

FINAL = {"merged", "stalled", "failed"}
# A job thread entering one of these queues a callback to its client.
CALLBACK_EVENTS = {"merged": "job.finished", "failed": "job.finished", "stalled": "job.stalled"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
INSERT OR IGNORE INTO meta VALUES ('version', 0);
CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, tier TEXT, repo TEXT NOT NULL,
  instruction TEXT, title TEXT, issue INTEGER, container TEXT,
  state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', retries_used INTEGER NOT NULL DEFAULT 0,
  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,
  repo_created INTEGER NOT NULL DEFAULT 0,
  planner TEXT NOT NULL DEFAULT '', bead_seq INTEGER NOT NULL DEFAULT 0,
  api_client TEXT NOT NULL DEFAULT '', client_ref TEXT NOT NULL DEFAULT '',
  callback_url TEXT NOT NULL DEFAULT '', held INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, branch TEXT NOT NULL,
  workspace TEXT NOT NULL, provider TEXT NOT NULL, container TEXT NOT NULL DEFAULT '',
  runtime TEXT NOT NULL DEFAULT 'openhands', model TEXT NOT NULL DEFAULT '',
  endpoint TEXT NOT NULL DEFAULT '', key TEXT NOT NULL DEFAULT '', conversation TEXT NOT NULL DEFAULT '',
  starting_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  finished_at TEXT, bead_seq INTEGER NOT NULL DEFAULT 0,
  series INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, text TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt_id INTEGER);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, event_id TEXT NOT NULL,
  timestamp TEXT, body TEXT NOT NULL, bead_seq INTEGER NOT NULL DEFAULT 0,
  series INTEGER NOT NULL DEFAULT 0,
  UNIQUE (thread_id, event_id));
CREATE TABLE IF NOT EXISTS beads (
  thread_id TEXT NOT NULL, series INTEGER NOT NULL, seq INTEGER NOT NULL, bd_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL, description TEXT NOT NULL, acceptance TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending', commit_sha TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  tier TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, series, seq));
CREATE INDEX IF NOT EXISTS events_thread ON events (thread_id, seq);
CREATE TABLE IF NOT EXISTS callbacks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, thread_id TEXT NOT NULL,
  client TEXT NOT NULL, url TEXT NOT NULL, event TEXT NOT NULL, snapshot TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL, first_at REAL NOT NULL, last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, delivered_at TEXT);
CREATE INDEX IF NOT EXISTS callbacks_due ON callbacks (status, next_at);
-- Every pull request a thread has opened, one series each; threads.pr_* is only
-- the current series' and is cleared when a follow-up starts. state: open,
-- merged, or closed (unmerged, or superseded by a new series).
CREATE TABLE IF NOT EXISTS pulls (
  thread_id TEXT NOT NULL, series INTEGER NOT NULL, pr_number INTEGER NOT NULL,
  pr_url TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open',
  PRIMARY KEY (thread_id, pr_number));
"""
ATTEMPT_FIELDS = {"container", "endpoint", "key", "conversation", "starting_sha", "stage",
                  "commit_sha", "status", "detail", "finished_at", "runtime", "model"}
THREAD_FIELDS = {"retries_used", "pr_number", "pr_url", "followups", "planner", "bead_seq"}
BEAD_FIELDS = {"bd_id", "state", "commit_sha", "note"}
MIGRATIONS = {
    "threads": {"repo_created": "INTEGER NOT NULL DEFAULT 0", "planner": "TEXT NOT NULL DEFAULT ''",
                "bead_seq": "INTEGER NOT NULL DEFAULT 0",
                # Job API: which client asked, its own reference, where to report back.
                "api_client": "TEXT NOT NULL DEFAULT ''", "client_ref": "TEXT NOT NULL DEFAULT ''",
                "callback_url": "TEXT NOT NULL DEFAULT ''",
                # 1 while a queued thread waits for room (usage gate, worker limit, cleanup).
                "held": "INTEGER NOT NULL DEFAULT 0"},
    "attempts": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0",
                 "runtime": "TEXT NOT NULL DEFAULT 'openhands'",
                 # The model the attempt launched with; steering and resumes keep it.
                 "model": "TEXT NOT NULL DEFAULT ''"},
    "events": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0"},
    # The planner's tier for the bead: 'local-small', or '' for the thread's own agent.
    "beads": {"tier": "TEXT NOT NULL DEFAULT ''"},
}
# After MIGRATIONS: an upgraded database has no api_client column until then.
INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS threads_client_ref ON threads (api_client, client_ref)
  WHERE api_client != '' AND client_ref != '';
-- A database from before the pulls table: keep the current PR of each thread.
INSERT OR IGNORE INTO pulls (thread_id, series, pr_number, pr_url, state)
  SELECT id, followups, pr_number, COALESCE(pr_url, ''),
         CASE WHEN state = 'merged' THEN 'merged' ELSE 'open' END
  FROM threads WHERE pr_number IS NOT NULL;
"""


class JobLimit(Exception):
    """An API client already has as many open jobs as it may."""

    def __init__(self, open_jobs, limit):
        super().__init__(f"{open_jobs} open jobs, limit {limit}")
        self.open_jobs, self.limit = open_jobs, limit


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            for table, columns in MIGRATIONS.items():
                have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, decl in columns.items():
                    if name not in have:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            db.executescript(INDEXES)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def _bump(self, db) -> int:
        db.execute("UPDATE meta SET v = v + 1 WHERE k = 'version'")
        return db.execute("SELECT v FROM meta WHERE k = 'version'").fetchone()[0]

    def _rows(self, sql, args=()):
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def create_direct(self, contact, repo, instruction, *, api_client="", client_ref="", callback_url=""):
        with closing(self._connect()) as db, db:
            return self._insert_direct(db, contact, repo, instruction, api_client, client_ref, callback_url)

    def _insert_direct(self, db, contact, repo, instruction, api_client, client_ref, callback_url):
        tid = f"d-{secrets.token_hex(6)}"
        v, at = self._bump(db), now()
        db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, api_client,"
                   " client_ref, callback_url, created_at, updated_at, version)"
                   " VALUES (?, 'direct', ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)",
                   (tid, contact, repo, instruction, api_client, client_ref, callback_url, at, at, v))
        return tid

    def create_job(self, api_client, client_ref, contact, repo, instruction, callback_url="", max_open=None):
        """A direct thread for an API client: (id, True), or (existing id, False) when
        the client already has a job under *client_ref*. Raises JobLimit when the
        client already has *max_open* jobs that are not done.

        One write transaction, taken before anything is read, holds the
        client_ref lookup, the count and the insert, so neither a duplicate nor a
        job past the cap can slip in between two concurrent submissions."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if client_ref:
                existing = db.execute("SELECT id FROM threads WHERE api_client = ? AND client_ref = ?",
                                      (api_client, client_ref)).fetchone()
                if existing is not None:
                    return existing["id"], False
            if max_open is not None:
                marks = ",".join("?" for _ in FINAL)
                open_jobs = db.execute(f"SELECT COUNT(*) FROM threads WHERE kind = 'direct' AND api_client = ?"
                                       f" AND state NOT IN ({marks})", (api_client, *sorted(FINAL))).fetchone()[0]
                if open_jobs >= max_open:
                    raise JobLimit(open_jobs, max_open)
            return self._insert_direct(db, contact, repo, instruction, api_client, client_ref, callback_url), True

    def job_for(self, api_client, client_ref):
        rows = self._rows("SELECT * FROM threads WHERE api_client = ? AND client_ref = ?",
                          (api_client, client_ref))
        return rows[0] if rows else None

    def upsert_ticket(self, thread_id, *, contact_tier, repo, title, issue, container,
                      started_at, stopped_at):
        state = "finished" if stopped_at else "running"
        with closing(self._connect()) as db, db:
            current = db.execute("SELECT state FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if current and current["state"] == state:
                return
            v = self._bump(db)
            db.execute("INSERT INTO threads (id, kind, tier, repo, title, issue, container, state,"
                       " created_at, updated_at, version) VALUES (?, 'ticket', ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                       " ON CONFLICT(id) DO UPDATE SET state = excluded.state,"
                       " updated_at = excluded.updated_at, version = excluded.version",
                       (thread_id, contact_tier, repo, title, issue, container, state,
                        started_at, stopped_at or started_at, v))

    def thread(self, thread_id):
        rows = self._rows("SELECT * FROM threads WHERE id = ?", (thread_id,))
        return rows[0] if rows else None

    def ticket_for(self, repo, issue):
        """The newest ticket thread for *repo*#*issue*, or None."""
        rows = self._rows("SELECT * FROM threads WHERE kind = 'ticket' AND repo = ? AND issue = ?"
                          " ORDER BY updated_at DESC, version DESC LIMIT 1", (repo, issue))
        return rows[0] if rows else None

    def threads_for(self, contact_id, ticket_tiers):
        tiers = sorted(ticket_tiers)
        marks = ",".join("?" for _ in tiers) or "NULL"
        return self._rows(f"SELECT * FROM threads WHERE (kind = 'direct' AND contact = ?)"
                          f" OR (kind = 'ticket' AND tier IN ({marks}))"
                          f" ORDER BY updated_at DESC, version DESC", (contact_id, *tiers))

    def open_direct(self):
        return self._rows("SELECT * FROM threads WHERE kind = 'direct' AND state NOT IN"
                          " ('merged', 'stalled', 'failed') ORDER BY created_at, rowid")

    def direct_threads_in(self, states):
        states = sorted(states)
        marks = ",".join("?" for _ in states)
        return self._rows(f"SELECT * FROM threads WHERE kind = 'direct' AND state IN ({marks})"
                          f" ORDER BY created_at, id", tuple(states))

    def set_state(self, thread_id, state, reason="", held=False, pr_closed=False, **fields):
        """Move a thread; *held* marks a queued thread waiting for room, and any
        other change clears it. A job thread that enters a callback state queues
        its callback in the same transaction, so a change is reported exactly
        once and survives a restart.

        The pulls history follows along: a new pr_number is recorded under the
        current series, merging marks it merged, and *pr_closed* or clearing
        pr_number (a new series) marks a still-open one closed."""
        unknown = set(fields) - THREAD_FIELDS
        if unknown:
            raise ValueError(f"unknown thread fields: {sorted(unknown)}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            before = db.execute("SELECT state, callback_url, pr_number FROM threads WHERE id = ?",
                                (thread_id,)).fetchone()
            if not before:
                raise KeyError(thread_id)
            v = self._bump(db)
            db.execute(f"UPDATE threads SET state = ?, reason = ?, held = ?, updated_at = ?, version = ?"
                       f"{', ' + sets if sets else ''} WHERE id = ?",
                       (state, reason, 1 if held else 0, now(), v, *fields.values(), thread_id))
            self._track_pull(db, thread_id, state, before["pr_number"], pr_closed)
            if before["callback_url"] and state in CALLBACK_EVENTS and before["state"] != state:
                row = dict(db.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone())
                row["prs"] = self._pulls(db, thread_id)
                at = time.time()
                db.execute("INSERT INTO callbacks (event_id, thread_id, client, url, event, snapshot,"
                           " next_at, first_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (f"{thread_id}.{v}", thread_id, row["api_client"], row["callback_url"],
                            CALLBACK_EVENTS[state], json.dumps(row), at, at, now()))

    @staticmethod
    def _track_pull(db, thread_id, state, old_number, closed):
        after = db.execute("SELECT followups, pr_number, pr_url FROM threads WHERE id = ?", (thread_id,)).fetchone()
        number = after["pr_number"]
        if old_number is not None and old_number != number:
            db.execute("UPDATE pulls SET state = 'closed' WHERE thread_id = ? AND pr_number = ? AND state = 'open'",
                       (thread_id, old_number))
        if number is None:
            return
        db.execute("INSERT INTO pulls (thread_id, series, pr_number, pr_url) VALUES (?, ?, ?, ?)"
                   " ON CONFLICT (thread_id, pr_number) DO UPDATE SET pr_url = excluded.pr_url",
                   (thread_id, after["followups"], number, after["pr_url"] or ""))
        if state == "merged" or closed:
            db.execute("UPDATE pulls SET state = ? WHERE thread_id = ? AND pr_number = ?",
                       ("merged" if state == "merged" else "closed", thread_id, number))

    @staticmethod
    def _pulls(db, thread_id):
        return [dict(r) for r in db.execute("SELECT series, pr_number, pr_url, state FROM pulls"
                                            " WHERE thread_id = ? ORDER BY series, pr_number", (thread_id,))]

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
        """Mark a stalled direct thread for retry, atomically; False if not stalled."""
        with closing(self._connect()) as db, db:
            if not db.execute("SELECT 1 FROM threads WHERE id = ? AND kind = 'direct' AND state = 'stalled'",
                              (thread_id,)).fetchone():
                return False
            v = self._bump(db)
            db.execute("UPDATE threads SET reason = ?, updated_at = ?, version = ? WHERE id = ?"
                       " AND state = 'stalled'", (reason, now(), v, thread_id))
            return True

    def set_repo(self, thread_id, repo, *, created):
        with closing(self._connect()) as db, db:
            if db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone() is None:
                raise KeyError(thread_id)
            v = self._bump(db)
            db.execute("UPDATE threads SET repo = ?, repo_created = MAX(repo_created, ?),"
                       " updated_at = ?, version = ? WHERE id = ?",
                       (repo, 1 if created else 0, now(), v, thread_id))

    def new_attempt(self, thread_id, branch, workspace, provider, bead_seq=0, runtime="openhands", model=""):
        with closing(self._connect()) as db, db:
            cur = db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at,"
                             " bead_seq, series, runtime, model)"
                             " SELECT ?, ?, ?, ?, ?, ?, followups, ?, ? FROM threads WHERE id = ?",
                             (thread_id, branch, workspace, provider, now(), bead_seq, runtime, model, thread_id))
            if cur.rowcount != 1:
                raise KeyError(thread_id)
            return cur.lastrowid

    def attempt_count(self, thread_id, bead_seq):
        """How many attempts the thread has made at *bead_seq*, in any series."""
        return self._rows("SELECT COUNT(*) AS n FROM attempts WHERE thread_id = ? AND bead_seq = ?",
                          (thread_id, bead_seq))[0]["n"]

    def bead_providers(self, thread_id, series, bead_seq):
        """The providers the thread's attempts at bead *bead_seq* of *series* ran on."""
        return {r["provider"] for r in self._rows(
            "SELECT DISTINCT provider FROM attempts WHERE thread_id = ? AND series = ? AND bead_seq = ?",
            (thread_id, series, bead_seq))}

    def attempt(self, attempt_id):
        rows = self._rows("SELECT * FROM attempts WHERE id = ?", (attempt_id,))
        return rows[0] if rows else None

    def current_attempt(self, thread_id):
        rows = self._rows("SELECT * FROM attempts WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                          (thread_id,))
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
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            db.execute(f"UPDATE attempts SET {sets} WHERE id = ?", (*fields.values(), attempt_id))
            if "stage" in fields:  # a version bump tells streaming clients how far publishing got
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = (SELECT thread_id FROM attempts"
                           " WHERE id = ?)", (v, attempt_id))

    def live_containers(self):
        return {r["container"] for r in self._rows(
            "SELECT container FROM attempts WHERE finished_at IS NULL AND container != ''")}

    def finished_containers(self):
        """Containers this store started for attempts that are over; any still running is ours to stop."""
        return {r["container"] for r in self._rows(
            "SELECT container FROM attempts WHERE finished_at IS NOT NULL AND container != ''")} - self.live_containers()

    def add_message(self, thread_id, text):
        with closing(self._connect()) as db, db:
            if not db.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone():
                raise KeyError(thread_id)
            cur = db.execute("INSERT INTO messages (thread_id, text, created_at) VALUES (?, ?, ?)",
                             (thread_id, text, now()))
            v = self._bump(db)
            db.execute("UPDATE threads SET updated_at = ?, version = ? WHERE id = ?", (now(), v, thread_id))
            return cur.lastrowid

    def pending_messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? AND attempt_id IS NULL ORDER BY id",
                          (thread_id,))

    def mark_delivered(self, message_id, attempt_id):
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT thread_id FROM messages WHERE id = ?", (message_id,)).fetchone()
            db.execute("UPDATE messages SET attempt_id = ? WHERE id = ?", (attempt_id, message_id))
            if row:  # a version bump tells streaming clients the message was delivered
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, row["thread_id"]))

    def messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))

    def add_events(self, thread_id, events, bead_seq=0, series=0):
        added = 0
        with closing(self._connect()) as db, db:
            for event in events:
                if not isinstance(event, dict) or not isinstance(event.get("id"), str):
                    continue
                cur = db.execute("INSERT OR IGNORE INTO events (thread_id, event_id, timestamp, body,"
                                 " bead_seq, series) VALUES (?, ?, ?, ?, ?, ?)",
                                 (thread_id, event["id"], event.get("timestamp"), json.dumps(event),
                                  bead_seq, series))
                added += cur.rowcount
            if added:
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return added

    def settle_opencode_attempt(self, attempt_id, thread_id, event, status, *, bead_seq=0, series=0):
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
            db.execute("INSERT OR IGNORE INTO events (thread_id, event_id, timestamp, body, bead_seq, series)"
                       " VALUES (?, ?, ?, ?, ?, ?)",
                       (thread_id, event["id"], event.get("timestamp"), json.dumps(event), bead_seq, series))
            db.execute("UPDATE attempts SET status = ? WHERE id = ?", (status, attempt_id))
            v = self._bump(db)
            db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return True

    def events(self, thread_id, after=0, limit=500):
        return [{"seq": r["seq"], "event": json.loads(r["body"]),
                 "bead_seq": r["bead_seq"], "series": r["series"]}
                for r in self._rows(
                    "SELECT seq, body, bead_seq, series FROM events WHERE thread_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (thread_id, after, limit))]

    def last_event_timestamp(self, thread_id):
        rows = self._rows("SELECT MAX(timestamp) AS t FROM events WHERE thread_id = ?", (thread_id,))
        return rows[0]["t"] if rows else None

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
