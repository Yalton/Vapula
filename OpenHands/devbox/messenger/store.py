"""The messenger's own state: direct threads, attempts, messages, cached events.

Kept out of Beads on purpose: Beads is embedded Dolt, and a second writer
contends with the scanner. Every method opens its own short connection, so
the engine, poller, and HTTP threads never share one.
"""

from __future__ import annotations

import json
import hashlib
import os
import secrets
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from messenger import pieces as pieces_mod

FINAL = {"merged", "stalled", "failed", "stopped"}
TEAM_FINISHED = {"merged", "failed", "stopping", "stopped"}  # rejects new owner work
# A job in one of these waits on nobody but its owner, so it no longer counts against its client's limit.
JOB_DONE = FINAL | {"needs-you"}
# A job thread entering one of these queues a callback to its client.
CALLBACK_EVENTS = {"merged": "job.finished", "failed": "job.finished", "stalled": "job.stalled",
                  "stopped": "job.stalled", "needs-you": "job.stalled"}
TEAM_STATES = {"queued", "leading", "running", "final-review", "epic-final-pending", "needs-you", "stopping", "stopped",
               "merged", "failed"}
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
  stop_message_id INTEGER NOT NULL DEFAULT 0,
  team_json TEXT NOT NULL DEFAULT '', repos_json TEXT NOT NULL DEFAULT '[]',
  checkpoints_json TEXT NOT NULL DEFAULT '[]', readable_repos_json TEXT NOT NULL DEFAULT '[]',
  lead_runs INTEGER NOT NULL DEFAULT 0, invalid_batches INTEGER NOT NULL DEFAULT 0,
  final_rounds INTEGER NOT NULL DEFAULT 0, bases_json TEXT NOT NULL DEFAULT '{}',
  bd_parent TEXT NOT NULL DEFAULT '', bd_closed INTEGER NOT NULL DEFAULT 0,
  epic_mode INTEGER NOT NULL DEFAULT 0, standing_team_id TEXT NOT NULL DEFAULT '',
  context_json TEXT NOT NULL DEFAULT '[]', completion_summary TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, branch TEXT NOT NULL,
  workspace TEXT NOT NULL, provider TEXT NOT NULL, container TEXT NOT NULL DEFAULT '',
  runtime TEXT NOT NULL DEFAULT 'openhands', model TEXT NOT NULL DEFAULT '',
  agent TEXT NOT NULL DEFAULT '',
  endpoint TEXT NOT NULL DEFAULT '', key TEXT NOT NULL DEFAULT '', conversation TEXT NOT NULL DEFAULT '',
  starting_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  finished_at TEXT, bead_seq INTEGER NOT NULL DEFAULT 0,
  series INTEGER NOT NULL DEFAULT 0,
  piece_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
  event_seq INTEGER NOT NULL DEFAULT 0, continuation_of INTEGER NOT NULL DEFAULT 0,
  cleanup_done INTEGER NOT NULL DEFAULT 0, review_scope_hash TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, text TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt_id INTEGER);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, event_id TEXT NOT NULL,
  timestamp TEXT, body TEXT NOT NULL, bead_seq INTEGER NOT NULL DEFAULT 0,
  series INTEGER NOT NULL DEFAULT 0,
  piece_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
  UNIQUE (thread_id, event_id));
CREATE TABLE IF NOT EXISTS screenshots (
  attempt_id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, png BLOB NOT NULL,
  width INTEGER NOT NULL, height INTEGER NOT NULL);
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
  thread_id TEXT NOT NULL, repo TEXT NOT NULL DEFAULT '', series INTEGER NOT NULL, pr_number INTEGER NOT NULL,
  pr_url TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open',
  PRIMARY KEY (thread_id, repo, pr_number));
CREATE TABLE IF NOT EXISTS pieces (
  thread_id TEXT NOT NULL, piece_id TEXT NOT NULL, repo TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT NOT NULL, acceptance TEXT NOT NULL, builder TEXT NOT NULL,
  depends_on_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'pending',
  branch TEXT NOT NULL DEFAULT '', starting_sha TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '', pr_number INTEGER, pr_url TEXT NOT NULL DEFAULT '',
  review_rounds INTEGER NOT NULL DEFAULT 0, rebases INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', bd_id TEXT NOT NULL DEFAULT '',
  bd_closed INTEGER NOT NULL DEFAULT 0,
  epic_id TEXT NOT NULL DEFAULT '', created_seq INTEGER NOT NULL, PRIMARY KEY (thread_id, piece_id));
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, piece_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL, round INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
  verdict TEXT NOT NULL, notes_json TEXT NOT NULL DEFAULT '[]', merged INTEGER NOT NULL DEFAULT 0,
  scope_hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS epics (
  thread_id TEXT NOT NULL, epic_id TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT NOT NULL, acceptance TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending', ordinal INTEGER NOT NULL, bd_id TEXT NOT NULL DEFAULT '',
  bd_closed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (thread_id, epic_id));
CREATE TABLE IF NOT EXISTS standing_teams (
  id TEXT PRIMARY KEY, team_json TEXT NOT NULL, context_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL);
"""
ATTEMPT_FIELDS = {"cleanup_done", "review_scope_hash", "container", "endpoint", "key", "conversation", "starting_sha", "stage",
                  "commit_sha", "status", "detail", "finished_at", "runtime", "model", "agent"}
THREAD_FIELDS = {"retries_used", "pr_number", "pr_url", "followups", "planner", "bead_seq",
                 "lead_runs", "invalid_batches", "final_rounds", "readable_repos_json", "bases_json", "bd_parent", "bd_closed",
                 "stop_message_id", "completion_summary"}
BEAD_FIELDS = {"bd_id", "state", "commit_sha", "note"}
PIECE_FIELDS = {"builder", "state", "branch", "starting_sha", "commit_sha", "pr_number", "pr_url",
                "review_rounds", "rebases", "failures", "note", "checkout", "bd_id", "bd_closed", "last_failure"}
MIGRATIONS = {
    "threads": {"repo_created": "INTEGER NOT NULL DEFAULT 0", "planner": "TEXT NOT NULL DEFAULT ''",
                "bead_seq": "INTEGER NOT NULL DEFAULT 0",
                # Job API: which client asked, its own reference, where to report back.
                "api_client": "TEXT NOT NULL DEFAULT ''", "client_ref": "TEXT NOT NULL DEFAULT ''",
                "callback_url": "TEXT NOT NULL DEFAULT ''",
                # 1 while a queued thread waits for room (usage gate, worker limit, cleanup).
                "held": "INTEGER NOT NULL DEFAULT 0",
                "stop_message_id": "INTEGER NOT NULL DEFAULT 0",
                # Team jobs: the team, its repos, queued lead checkpoints, and run counters.
                "team_json": "TEXT NOT NULL DEFAULT ''", "repos_json": "TEXT NOT NULL DEFAULT '[]'",
                "checkpoints_json": "TEXT NOT NULL DEFAULT '[]'",
                "readable_repos_json": "TEXT NOT NULL DEFAULT '[]'",
                "lead_runs": "INTEGER NOT NULL DEFAULT 0", "invalid_batches": "INTEGER NOT NULL DEFAULT 0",
                "final_rounds": "INTEGER NOT NULL DEFAULT 0", "bases_json": "TEXT NOT NULL DEFAULT '{}'",
                "bd_parent": "TEXT NOT NULL DEFAULT ''", "bd_closed": "INTEGER NOT NULL DEFAULT 0",
                "epic_mode": "INTEGER NOT NULL DEFAULT 0", "standing_team_id": "TEXT NOT NULL DEFAULT ''",
                "context_json": "TEXT NOT NULL DEFAULT '[]'", "completion_summary": "TEXT NOT NULL DEFAULT ''"},
    "attempts": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0",
                 "runtime": "TEXT NOT NULL DEFAULT 'openhands'",
                 # The model the attempt launched with; steering and resumes keep it.
                 "model": "TEXT NOT NULL DEFAULT ''",
                 # Actual team worker contact, including a substitute reviewer.
                 "agent": "TEXT NOT NULL DEFAULT ''",
                 # Team jobs: the piece and role (lead, builder, reviewer) the attempt works for.
                 "piece_id": "TEXT NOT NULL DEFAULT ''", "role": "TEXT NOT NULL DEFAULT ''",
                 # The newest event seq when the attempt was created: its own events come after it.
                 "event_seq": "INTEGER NOT NULL DEFAULT 0",
                 "continuation_of": "INTEGER NOT NULL DEFAULT 0",
                 "cleanup_done": "INTEGER NOT NULL DEFAULT 0", "review_scope_hash": "TEXT NOT NULL DEFAULT ''"},
    "events": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0",
               "piece_id": "TEXT NOT NULL DEFAULT ''", "role": "TEXT NOT NULL DEFAULT ''"},
    # The planner's tier for the bead: 'local-small', or '' for the thread's own agent.
    "beads": {"tier": "TEXT NOT NULL DEFAULT ''"},
    # When the piece last changed state (its creation until then); '' for pieces from before the column.
    "pieces": {"state_changed_at": "TEXT NOT NULL DEFAULT ''", "epic_id": "TEXT NOT NULL DEFAULT ''",
               "bd_closed": "INTEGER NOT NULL DEFAULT 0",
               # Why the last build failed, for the rebuild's prompt; the note may since say it waits.
               "last_failure": "TEXT NOT NULL DEFAULT ''"},
    "reviews": {"scope_hash": "TEXT NOT NULL DEFAULT ''"},
    "epics": {"bd_id": "TEXT NOT NULL DEFAULT ''", "bd_closed": "INTEGER NOT NULL DEFAULT 0"},
}
# After MIGRATIONS: an upgraded database has no api_client column until then.
INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS threads_client_ref ON threads (api_client, client_ref)
  WHERE api_client != '' AND client_ref != '';
-- A database from before the pulls table: keep the current PR of each thread.
INSERT OR IGNORE INTO pulls (thread_id, repo, series, pr_number, pr_url, state)
  SELECT id, repo, followups, pr_number, COALESCE(pr_url, ''),
         CASE WHEN state = 'merged' THEN 'merged' ELSE 'open' END
  FROM threads WHERE pr_number IS NOT NULL;
"""


class JobLimit(Exception):
    """An API client already has as many open jobs as it may."""

    def __init__(self, open_jobs, limit):
        super().__init__(f"{open_jobs} open jobs, limit {limit}")
        self.open_jobs, self.limit = open_jobs, limit


# How often Store.wait looks again with no write seen: a write from another
# process (another Store on the same file) wakes nobody here.
WAIT_RECHECK_SECONDS = 5


class _Connection(sqlite3.Connection):
    """Calls on_write when a `with db:` block that changed a thread ends, after
    its commit, so a waiter that wakes reads the change instead of the state
    before it. Store._bump marks the change: every thread write bumps the
    version, and writes that touch no thread (callbacks, attempts) wake nobody."""

    on_write = None
    bumped = False

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            if self.bumped and self.on_write is not None:
                self.on_write()
            self.bumped = False


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    @staticmethod
    def _team_key(api_client, team_id):
        return f"client:{api_client}:{team_id}" if api_client else f"owner:{team_id}"

    def __init__(self, path: Path):
        self.path = Path(path)
        self.writes, self.written = 0, threading.Condition()  # Store.wait sleeps on these
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            if "repo" not in {row[1] for row in db.execute("PRAGMA table_info(pulls)")}:
                # Preserve old history, including closed PRs, while giving team
                # jobs a repository-aware identity. Keep the original table as
                # a rollback copy until the transaction completes.
                db.execute("BEGIN IMMEDIATE")
                db.execute("ALTER TABLE pulls RENAME TO pulls_legacy")
                db.execute("CREATE TABLE pulls (thread_id TEXT NOT NULL, repo TEXT NOT NULL DEFAULT '', "
                           "series INTEGER NOT NULL, pr_number INTEGER NOT NULL, "
                           "pr_url TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open', "
                           "PRIMARY KEY (thread_id, repo, pr_number))")
                for old in db.execute("SELECT * FROM pulls_legacy").fetchall():
                    piece = db.execute("SELECT repo FROM pieces WHERE thread_id = ? AND pr_number = ? "
                                       "AND pr_url = ? LIMIT 1",
                                       (old["thread_id"], old["pr_number"], old["pr_url"])).fetchone()
                    thread = db.execute("SELECT repo FROM threads WHERE id = ?", (old["thread_id"],)).fetchone()
                    repo = (piece["repo"] if piece else self._pull_repo_from_url(old["pr_url"], old["pr_number"])
                            or (thread["repo"] if thread else ""))
                    db.execute("INSERT INTO pulls (thread_id, repo, series, pr_number, pr_url, state) "
                               "VALUES (?, ?, ?, ?, ?, ?)",
                               (old["thread_id"], repo, old["series"], old["pr_number"],
                                old["pr_url"], old["state"]))
                db.execute("DROP TABLE pulls_legacy")
            for table, columns in MIGRATIONS.items():
                have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, decl in columns.items():
                    if name not in have:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            # Pieces from before state_changed_at: their thread's last change is the closest known time.
            db.execute("UPDATE pieces SET state_changed_at = COALESCE((SELECT updated_at FROM threads"
                       " WHERE threads.id = pieces.thread_id), '') WHERE state_changed_at = ''")
            db.executescript(INDEXES)

    @staticmethod
    def _pull_repo_from_url(url, number):
        parsed = urlsplit(url)
        parts = parsed.path.strip("/").split("/")
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or len(parts) < 4:
            return ""
        if parts[-2:] != ["pulls", str(number)]:
            return ""
        return "/".join(parts[-4:-2])

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30, factory=_Connection)
        db.on_write = self._wrote
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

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
            existing = self._claim_job(db, api_client, client_ref, max_open)
            if existing is not None:
                return existing, False
            return self._insert_direct(db, contact, repo, instruction, api_client, client_ref, callback_url), True

    @staticmethod
    def _claim_job(db, api_client, client_ref, max_open):
        """Inside a BEGIN IMMEDIATE: the id already filed under *client_ref*, else None
        once JobLimit is ruled out. Direct and team jobs share one open-job limit."""
        if client_ref:
            existing = db.execute("SELECT id FROM threads WHERE api_client = ? AND client_ref = ?",
                                  (api_client, client_ref)).fetchone()
            if existing is not None:
                return existing["id"]
        if max_open is not None:
            marks = ",".join("?" for _ in JOB_DONE)
            open_jobs = db.execute(f"SELECT COUNT(*) FROM threads WHERE kind IN ('direct', 'team')"
                                   f" AND api_client = ? AND state NOT IN ({marks})",
                                   (api_client, *sorted(JOB_DONE))).fetchone()[0]
            if open_jobs >= max_open:
                raise JobLimit(open_jobs, max_open)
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

    def upsert_ticket(self, thread_id, *, contact_tier, repo, title, issue, container,
                      started_at, stopped_at):
        """Mirror one scanner worker; True when the thread was created or changed state."""
        state = "finished" if stopped_at else "running"
        with closing(self._connect()) as db, db:
            current = db.execute("SELECT state FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if current and current["state"] == state:
                return False
            v = self._bump(db)
            db.execute("INSERT INTO threads (id, kind, tier, repo, title, issue, container, state,"
                       " created_at, updated_at, version) VALUES (?, 'ticket', ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                       " ON CONFLICT(id) DO UPDATE SET state = excluded.state,"
                       " updated_at = excluded.updated_at, version = excluded.version",
                       (thread_id, contact_tier, repo, title, issue, container, state,
                        started_at, stopped_at or started_at, v))
        return True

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
                          " ('merged', 'stalled', 'failed', 'stopped') ORDER BY created_at, rowid")

    def direct_threads_in(self, states):
        states = sorted(states)
        marks = ",".join("?" for _ in states)
        return self._rows(f"SELECT * FROM threads WHERE kind = 'direct' AND state IN ({marks})"
                          f" ORDER BY created_at, id", tuple(states))

    def set_state(self, thread_id, state, reason="", held=False, pr_closed=False,
                  require_review=False, **fields):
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
            if require_review:
                db.execute("BEGIN IMMEDIATE")
                if not self._review_approved_db(db, thread_id):
                    raise ValueError("final review is stale")
            before = db.execute("SELECT kind, state, callback_url, pr_number FROM threads WHERE id = ?",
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
                row["branch"] = self._job_branch(db, thread_id)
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
            db.execute("UPDATE pulls SET state = ? WHERE thread_id = ? AND repo = ? AND pr_number = ?",
                       ("merged" if state == "merged" else "closed", thread_id, after["repo"], number))

    @staticmethod
    def _pulls(db, thread_id):
        return [dict(r) for r in db.execute("SELECT series, pr_number, pr_url, state FROM pulls"
                                            " WHERE thread_id = ? ORDER BY series, pr_number, repo", (thread_id,))]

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
        """*rows* (threads) with the "prs" and "branch" jobs.view reads, over one connection for all of them."""
        with closing(self._connect()) as db:
            return [{**row, "prs": self._pulls(db, row["id"]), "branch": self._job_branch(db, row["id"])}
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
        """Mark a stalled or stopped direct thread for retry, atomically."""
        with closing(self._connect()) as db, db:
            if not db.execute("SELECT 1 FROM threads WHERE id = ? AND kind = 'direct'"
                              " AND state IN ('stalled', 'stopped')",
                              (thread_id,)).fetchone():
                return False
            v = self._bump(db)
            db.execute("UPDATE threads SET reason = ?, updated_at = ?, version = ? WHERE id = ?"
                       " AND state IN ('stalled', 'stopped')", (reason, now(), v, thread_id))
            return True

    def delete_direct(self, thread_id):
        """Forget a stopped or finished direct chat and all of its local records."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT kind, state FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                raise KeyError(thread_id)
            if row["kind"] != "direct" or row["state"] not in FINAL:
                raise ValueError("stop this chat before deleting it")
            if db.execute("SELECT 1 FROM attempts WHERE thread_id = ? AND finished_at IS NULL",
                          (thread_id,)).fetchone():
                raise ValueError("a worker is still running; stop this chat first")
            for table in ("attempts", "messages", "events", "beads", "callbacks", "pulls", "pieces", "reviews"):
                db.execute(f"DELETE FROM {table} WHERE thread_id = ?", (thread_id,))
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
            if attempt["status"] in {"quota-switch", "quota-resume"}:
                return attempt
            if attempt["status"] == "launch-failed" and attempt["continuation_of"]:
                continue
            return None
        return None

    def live_attempts(self, thread_id):
        return self._rows("SELECT * FROM attempts WHERE thread_id = ? AND finished_at IS NULL ORDER BY id",
                          (thread_id,))

    def live_team_attempts(self):
        """Unfinished attempts of team jobs: workers that count against the fleet limit."""
        return self._rows("SELECT COUNT(*) AS n FROM attempts JOIN threads ON threads.id = attempts.thread_id"
                          " WHERE threads.kind = 'team' AND attempts.finished_at IS NULL")[0]["n"]

    # -- team jobs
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
                        max_open=None, epic_mode=False, standing_team_id=""):
        """(id, True) for a new team job. For an API client: (existing id, False) when
        it already has a job under *client_ref*; JobLimit when it has *max_open* jobs
        that are not done."""
        tid = f"j-{secrets.token_hex(6)}"
        stamp = now()
        with closing(self._connect()) as db, db:
            if api_client:
                db.execute("BEGIN IMMEDIATE")
                existing = self._claim_job(db, api_client, client_ref, max_open)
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
                       "context_json, created_at, updated_at, version) "
                       "VALUES (?, 'team', ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (tid, team["lead"], repo, instruction, json.dumps(team), json.dumps(repos),
                        api_client, client_ref, callback_url, int(epic_mode), standing_team_id,
                        json.dumps(context), stamp, stamp, version))
        return tid, True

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

    def mirror_pending_jobs(self):
        return self._rows("SELECT * FROM threads WHERE kind = 'team' AND bd_closed = 0 "
                          "AND (bd_parent != '' OR (epic_mode = 1 AND EXISTS "
                          "(SELECT 1 FROM epics WHERE epics.thread_id = threads.id))) "
                          "ORDER BY updated_at DESC, rowid DESC", ())

    def ended_team_holding_work(self):
        """Merged, failed or stalled team jobs that still have a live worker or an unfinished piece."""
        ended, active = ("merged", "failed", "stalled"), tuple(pieces_mod.ACTIVE)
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

    def pieces(self, thread_id):
        rows = self._rows("SELECT * FROM pieces WHERE thread_id = ? ORDER BY created_seq", (thread_id,))
        for row in rows:
            row["id"] = row.pop("piece_id")
            row["depends_on"] = json.loads(row.pop("depends_on_json"))
        return rows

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
                   scope_hash=""):
        """*merged*: for a final review, how many pieces were merged when it ran."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO reviews (thread_id, piece_id, kind, round, agent, model, verdict, notes_json, "
                       "merged, scope_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (thread_id, piece_id, kind, round_, agent, model, verdict, json.dumps(notes), merged,
                        scope_hash, now()))
            self._bump_thread(db, thread_id)

    def reviews(self, thread_id):
        rows = self._rows("SELECT * FROM reviews WHERE thread_id = ? ORDER BY id", (thread_id,))
        for row in rows:
            row["notes"] = json.loads(row.pop("notes_json"))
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

    def mark_delivered(self, message_id, attempt_id):
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT thread_id FROM messages WHERE id = ?", (message_id,)).fetchone()
            db.execute("UPDATE messages SET attempt_id = ? WHERE id = ?", (attempt_id, message_id))
            if row:  # a version bump tells streaming clients the message was delivered
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, row["thread_id"]))

    def messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))

    def latest_message_id(self, thread_id):
        return self._rows("SELECT COALESCE(MAX(id), 0) AS id FROM messages WHERE thread_id = ?",
                          (thread_id,))[0]["id"]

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
            if added:
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return added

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
                                piece_id="", role=""):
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
            db.execute("UPDATE attempts SET status = ? WHERE id = ?", (status, attempt_id))
            v = self._bump(db)
            db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return True

    def has_event(self, thread_id, event_id):
        return bool(self._rows("SELECT 1 FROM events WHERE thread_id = ? AND event_id = ?",
                               (thread_id, event_id)))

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
        doom-loop guard misses.
        """
        rows = self._rows(
            "SELECT body FROM events WHERE thread_id = ? AND piece_id = ? AND role = ? AND seq > ?"
            " ORDER BY seq DESC LIMIT ?",
            (attempt["thread_id"], attempt["piece_id"], attempt["role"], attempt["event_seq"], window))
        calls, results = set(), Counter()
        for row in rows:
            event = json.loads(row["body"])
            if (event.get("type") != "tool_call" or event.get("status") not in {"completed", "error"}
                    or event.get("childSessionId")):
                continue
            call_id = event.get("callId")
            if not call_id or call_id in calls:
                continue
            calls.add(call_id)
            key = json.dumps((event.get("tool"), event.get("args"), event.get("output")),
                             sort_keys=True, default=str)
            results[key] += 1
            if results[key] >= threshold:
                return True
        return False

    def last_event_timestamp(self, thread_id, piece_id=None, role=None):
        sql, args = "SELECT MAX(timestamp) AS t FROM events WHERE thread_id = ?", [thread_id]
        if piece_id is not None or role is not None:
            sql += " AND piece_id = ? AND role = ?"
            args += [piece_id or "", role or ""]
        rows = self._rows(sql, tuple(args))
        return rows[0]["t"] if rows else None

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
