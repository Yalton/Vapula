"""Vapula SQLite store."""

from __future__ import annotations

import inspect
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from vapula import config
from vapula import store as store_module
from vapula.store import Store

SCHEMA_WITHOUT_BEADS = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
INSERT OR IGNORE INTO meta VALUES ('version', 0);
CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, tier TEXT, repo TEXT NOT NULL,
  instruction TEXT, title TEXT, issue INTEGER, container TEXT,
  state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', retries_used INTEGER NOT NULL DEFAULT 0,
  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,
  repo_created INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, branch TEXT NOT NULL,
  workspace TEXT NOT NULL, provider TEXT NOT NULL, container TEXT NOT NULL DEFAULT '',
  endpoint TEXT NOT NULL DEFAULT '', key TEXT NOT NULL DEFAULT '', conversation TEXT NOT NULL DEFAULT '',
  starting_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  finished_at TEXT);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, text TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt_id INTEGER);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, event_id TEXT NOT NULL,
  timestamp TEXT, body TEXT NOT NULL, UNIQUE (thread_id, event_id));
CREATE INDEX IF NOT EXISTS events_thread ON events (thread_id, seq);
"""
SCHEMA_WITHOUT_REPO_CREATED = SCHEMA_WITHOUT_BEADS.replace(
    "  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,\n"
    "  repo_created INTEGER NOT NULL DEFAULT 0,\n",
    "  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,\n")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")

    def tearDown(self):
        self.dir.cleanup()

    def test_plan_round_trip_and_bead_updates(self):
        tid = self.store.create_direct("local", "o/r", "make a calculator")
        beads = [{"title": "Core", "description": "add()", "acceptance": "tests pass"},
                 {"title": "CLI", "description": "argv", "acceptance": "cli test"}]
        mark = self.store.thread(tid)["version"]
        self.store.set_plan(tid, 0, beads, "claude")
        plan = self.store.plan(tid, 0)
        self.assertEqual([(b["seq"], b["title"], b["state"]) for b in plan], [(1, "Core", "pending"), (2, "CLI", "pending")])
        self.assertEqual(self.store.thread(tid)["planner"], "claude")
        self.assertGreater(self.store.thread(tid)["version"], mark)
        self.store.update_bead(tid, 0, 1, state="done", commit_sha="abc", bd_id="msg-1")
        self.assertEqual(self.store.plan(tid, 0)[0]["commit_sha"], "abc")
        self.store.set_plan(tid, 0, beads[:1], "local")  # replanning a series replaces it
        self.assertEqual(len(self.store.plan(tid, 0)), 1)
        self.assertEqual(self.store.plan(tid, 1), [])
        with self.assertRaises(KeyError):
            self.store.update_bead(tid, 0, 9, state="done")
        with self.assertRaises(ValueError):
            self.store.update_bead(tid, 0, 1, title="x")

    def test_bead_seq_on_threads_attempts_and_events(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_state(tid, "running", bead_seq=2)
        self.assertEqual(self.store.thread(tid)["bead_seq"], 2)
        aid = self.store.new_attempt(tid, "b", "/w", "local", bead_seq=2)
        self.assertEqual(self.store.attempt(aid)["bead_seq"], 2)
        self.store.add_events(tid, [{"id": "e1"}], bead_seq=2)
        self.assertEqual(self.store.events(tid)[0]["bead_seq"], 2)

    def test_events_keep_the_plan_series_where_they_were_recorded(self):
        tid = self.store.create_direct("local", "o/r", "x")
        first_attempt = self.store.new_attempt(tid, "b", "/w1", "local", bead_seq=1)
        self.store.set_state(tid, "running", followups=1)
        second_attempt = self.store.new_attempt(tid, "b", "/w2", "local", bead_seq=1)
        self.assertEqual((self.store.attempt(first_attempt)["series"],
                          self.store.attempt(second_attempt)["series"]), (0, 1))
        self.store.add_events(tid, [{"id": "first"}], bead_seq=1, series=0)
        self.store.add_events(tid, [{"id": "second"}], bead_seq=1, series=1)
        self.assertEqual([(e["event"]["id"], e["series"]) for e in self.store.events(tid)],
                         [("first", 0), ("second", 1)])

    def test_existing_database_gains_bead_columns(self):
        import sqlite3
        path = Path(self.dir.name) / "old2.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_BEADS)
        db.execute("INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)"
                   " VALUES ('d-old', 'direct', 'o/r', 'merged', 't', 't', 1)")
        db.commit(); db.close()
        store = Store(path)
        self.assertEqual((store.thread("d-old")["bead_seq"], store.thread("d-old")["planner"]), (0, ""))
        self.assertEqual(store.plan("d-old", 0), [])
        store.add_events("d-old", [{"id": "old"}])
        self.assertEqual(store.events("d-old")[0]["series"], 0)

    def test_existing_pieces_gain_state_changed_at_from_their_thread(self):
        path = Path(self.dir.name) / "old-pieces.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_BEADS)
        db.executescript("""
CREATE TABLE pieces (
  thread_id TEXT NOT NULL, piece_id TEXT NOT NULL, repo TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT NOT NULL, acceptance TEXT NOT NULL, builder TEXT NOT NULL,
  depends_on_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'pending',
  branch TEXT NOT NULL DEFAULT '', starting_sha TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '', pr_number INTEGER, pr_url TEXT NOT NULL DEFAULT '',
  review_rounds INTEGER NOT NULL DEFAULT 0, rebases INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', bd_id TEXT NOT NULL DEFAULT '',
  created_seq INTEGER NOT NULL, PRIMARY KEY (thread_id, piece_id));
INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)
  VALUES ('j-old', 'team', 'o/r', 'running', '2026-10-01T00:00:00+00:00', '2026-10-02T12:00:00+00:00', 1);
INSERT INTO pieces (thread_id, piece_id, repo, title, description, acceptance, builder, state, created_seq)
  VALUES ('j-old', 'p1', 'o/r', 'a', 'd', 't', 'local', 'building', 1),
         ('j-gone', 'p1', 'o/r', 'a', 'd', 't', 'local', 'pending', 1);
""")
        db.commit(); db.close()
        store = Store(path)
        check = sqlite3.connect(path)
        self.assertIn("state_changed_at", {row[1] for row in check.execute("PRAGMA table_info(pieces)")})
        check.close()
        self.assertEqual([p["state_changed_at"] for p in store.pieces("j-old")], ["2026-10-02T12:00:00+00:00"])
        self.assertEqual([p["state_changed_at"] for p in store.pieces("j-gone")], [""])  # no thread to read
        store.update_piece("j-old", "p1", state="review")
        changed = store.pieces("j-old")[0]["state_changed_at"]
        self.assertNotEqual(changed, "2026-10-02T12:00:00+00:00")
        Store(path)  # reopening leaves recorded times alone
        self.assertEqual(store.pieces("j-old")[0]["state_changed_at"], changed)

    def test_plan_keeps_each_beads_tier(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_plan(tid, 0, [{"title": "a", "description": "d", "acceptance": "t", "tier": "local-small"},
                                     {"title": "b", "description": "d", "acceptance": "t"}], "claude")
        self.assertEqual([b["tier"] for b in self.store.plan(tid, 0)], ["local-small", ""])

    def test_existing_beads_table_gains_tier(self):
        import sqlite3
        path = Path(self.dir.name) / "old3.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_BEADS)
        db.executescript("""
CREATE TABLE beads (
  thread_id TEXT NOT NULL, series INTEGER NOT NULL, seq INTEGER NOT NULL, bd_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL, description TEXT NOT NULL, acceptance TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending', commit_sha TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, series, seq));
INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)
  VALUES ('d-old', 'direct', 'o/r', 'queued', 't', 't', 1);
INSERT INTO beads (thread_id, series, seq, title, description, acceptance) VALUES ('d-old', 0, 1, 'a', 'd', 't');
""")
        db.commit(); db.close()
        store = Store(path)
        self.assertEqual(store.plan("d-old", 0)[0]["tier"], "")

    def test_direct_thread_lifecycle(self):
        tid = self.store.create_direct("claude", "acme/lab", "add a flag")
        self.assertRegex(tid, r"^d-[0-9a-f]{12}$")
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        self.assertEqual([t["id"] for t in self.store.open_direct()], [tid])
        self.store.set_state(tid, "merged", pr_number=4)
        self.assertEqual(self.store.thread(tid)["pr_number"], 4)
        self.assertEqual(self.store.open_direct(), [])

    def test_attempts_and_live_containers(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        aid = self.store.new_attempt(tid, f"direct/{tid}", "/w", "local")
        self.store.update_attempt(aid, container="fleet-direct-a", key="k")
        self.assertEqual(self.store.live_containers(), {"fleet-direct-a"})
        self.assertEqual(self.store.current_attempt(tid)["id"], aid)
        self.assertEqual(self.store.finished_containers(), set())
        self.store.update_attempt(aid, finished_at="now")
        self.assertEqual(self.store.live_containers(), set())
        self.assertEqual(self.store.finished_containers(), {"fleet-direct-a"})

    def test_publication_review_attempt_does_not_replace_direct_builder(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        builder = self.store.new_attempt(tid, "direct/x", "/builder", "local")
        reviewer = self.store.new_attempt(tid, "direct/x", "/review", "local",
                                          role="publication-review", continuation_of=builder)
        self.assertEqual(self.store.current_attempt(tid)["id"], builder)
        self.assertEqual(self.store.attempt_count(tid, 0), 1)
        self.assertEqual(self.store.attempt(reviewer)["continuation_of"], builder)

    def test_a_stage_change_bumps_the_thread_version_and_other_fields_do_not(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        other = self.store.create_direct("local", "acme/lab", "y")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        version, other_version = self.store.thread(tid)["version"], self.store.thread(other)["version"]
        self.store.update_attempt(aid, container="c")
        self.assertEqual(self.store.thread(tid)["version"], version)
        self.store.update_attempt(aid, stage="committed", commit_sha="abc")
        self.assertGreater(self.store.thread(tid)["version"], version)  # the UI sees publishing progress
        self.assertEqual(self.store.thread(other)["version"], other_version)

    def test_messages_pending_until_delivered(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        mid = self.store.add_message(tid, "use pytest")
        self.assertEqual([m["text"] for m in self.store.pending_messages(tid)], ["use pytest"])
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        version = self.store.thread(tid)["version"]
        self.store.mark_delivered(mid, aid)
        self.assertGreater(self.store.thread(tid)["version"], version)  # the UI sees delivery
        self.assertEqual(self.store.pending_messages(tid), [])
        self.assertEqual(len(self.store.messages(tid)), 1)

    def test_events_are_deduplicated_and_ordered(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        new = self.store.add_events(tid, [{"id": "a", "timestamp": "t1"}, {"id": "b", "timestamp": "t2"},
                                          {"no": "id"}])
        self.assertEqual(new, 2)
        self.assertEqual(self.store.add_events(tid, [{"id": "b", "timestamp": "t2"}]), 0)
        rows = self.store.events(tid)
        self.assertEqual([r["event"]["id"] for r in rows], ["a", "b"])
        self.assertEqual([r["event"]["id"] for r in self.store.events(tid, after=rows[0]["seq"])], ["b"])
        self.assertEqual(self.store.last_event_timestamp(tid), "t2")

    def test_threads_for_contact_mixes_direct_and_tickets(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        self.store.upsert_ticket("t-fleet-worker-1", contact_tier="local", repo="acme/lab", title="Fix",
                                 issue=3, container="fleet-worker-1", started_at="s", stopped_at=None)
        self.store.upsert_ticket("t-fleet-worker-2", contact_tier="frontier", repo="acme/lab", title="F2",
                                 issue=4, container="fleet-worker-2", started_at="s", stopped_at=None)
        ids = {t["id"] for t in self.store.threads_for("local", {"local"})}
        self.assertEqual(ids, {tid, "t-fleet-worker-1"})
        ticket = self.store.thread("t-fleet-worker-1")
        self.assertEqual((ticket["kind"], ticket["state"]), ("ticket", "running"))
        self.store.upsert_ticket("t-fleet-worker-1", contact_tier="local", repo="acme/lab", title="Fix",
                                 issue=3, container="fleet-worker-1", started_at="s", stopped_at="e")
        self.assertEqual(self.store.thread("t-fleet-worker-1")["state"], "finished")

    def test_ticket_identity_survives_missing_same_run_identity_but_not_container_reuse(self):
        args = dict(contact_tier="frontier", repo="acme/lab", title="Fix", issue=3,
                    container="fleet-worker-1", stopped_at=None)
        self.store.upsert_ticket("t-fleet-worker-1", started_at="first", contact_id="codex", **args)
        first = self.store.thread("t-fleet-worker-1")
        self.assertFalse(self.store.upsert_ticket("t-fleet-worker-1", started_at="first", **args))
        self.assertEqual(self.store.thread("t-fleet-worker-1")["contact"], "codex")
        self.assertEqual(self.store.thread("t-fleet-worker-1")["version"], first["version"])
        self.assertTrue(self.store.upsert_ticket("t-fleet-worker-1", started_at="second", **args))
        self.assertIsNone(self.store.thread("t-fleet-worker-1")["contact"])

    def test_a_contacts_list_brings_the_other_agents_runs_of_its_beads(self):
        """vap-z0az: MarketingStack #7 ran on local, then frontier; each list shows the whole ticket."""
        run = dict(repo="o/r", title="Stay share", issue=7, started_at="s", stopped_at="e")
        self.store.upsert_ticket("t-a", contact_tier="local", contact_id="local", container="a",
                                 bead="fleet-89zx", attempt="normal", **run)
        self.store.upsert_ticket("t-b", contact_tier="frontier", contact_id="frontier", container="b",
                                 bead="fleet-89zx", attempt="review", **run)
        self.store.upsert_ticket("t-c", contact_tier="frontier", contact_id="frontier", container="c",
                                 bead="fleet-other", attempt="normal", **run)
        self.store.upsert_ticket("t-old", contact_tier="frontier", contact_id="frontier", container="d", **run)
        self.assertEqual({r["id"] for r in self.store.threads_for("local", {"local"}, ticket_siblings=True)},
                         {"t-a", "t-b"})
        self.assertEqual({r["id"] for r in self.store.threads_for("local", {"local"})}, {"t-a"})
        self.assertEqual({r["id"] for r in self.store.threads_for("frontier", set(), ticket_siblings=True)},
                         {"t-a", "t-b", "t-c", "t-old"})

    def test_unknown_ticket_identity_does_not_fall_back_to_tier_contact(self):
        self.store.upsert_ticket("t-unknown", contact_tier="frontier", contact_id="removed-agent",
                                 repo="acme/lab", title="Fix", issue=3, container="worker-1",
                                 started_at="first", stopped_at=None)
        self.assertEqual(self.store.threads_for("frontier", {"frontier"}), [])
        self.assertEqual([r["id"] for r in self.store.threads_for("removed-agent", set())], ["t-unknown"])

    def test_changes_since_tracks_versions(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        mark = self.store.thread(tid)["version"]
        self.assertEqual(self.store.changes_since(mark), [])
        self.store.set_state(tid, "starting")
        self.assertEqual([t["id"] for t in self.store.changes_since(mark)], [tid])

    def test_open_direct_orders_deterministically(self):
        # Create 5 threads in tight loop with same created_at second
        tids = [self.store.create_direct("local", "acme/lab", f"task {i}") for i in range(5)]
        # open_direct should return them in creation order (rowid order)
        result_ids = [t["id"] for t in self.store.open_direct()]
        self.assertEqual(result_ids, tids)

    def test_request_retry_marks_only_a_stalled_direct_thread(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertFalse(self.store.request_retry(tid, "retry requested"))
        self.store.set_state(tid, "stalled", "CI failed")
        version = self.store.thread(tid)["version"]
        self.assertTrue(self.store.request_retry(tid, "retry requested"))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("stalled", "retry requested"))
        self.assertGreater(thread["version"], version)
        self.assertFalse(self.store.request_retry("missing", "retry requested"))

    def test_set_state_raises_on_unknown_thread(self):
        with self.assertRaises(KeyError) as ctx:
            self.store.set_state("nonexistent", "started")
        self.assertEqual(ctx.exception.args[0], "nonexistent")
        # Verify version was not bumped (no orphan state)
        result = self.store.thread("nonexistent")
        self.assertIsNone(result)

    def test_add_message_raises_on_unknown_thread(self):
        with self.assertRaises(KeyError) as ctx:
            self.store.add_message("unknown", "test message")
        self.assertEqual(ctx.exception.args[0], "unknown")
        # Verify no orphan message was inserted
        # (we can't query messages directly without a thread, but verify nothing exists)

    def test_late_poller_and_message_cannot_recreate_deleted_chat_records(self):
        tid = self.store.create_direct("local", "o/r", "task")
        self.store.set_state(tid, "stopped")
        self.store.delete_thread(tid)
        self.assertEqual(self.store.add_events(tid, [{"id": "late", "type": "text"}]), 0)
        with self.assertRaises(KeyError):
            self.store.add_message(tid, "late message")
        with sqlite3.connect(self.store.path) as db:
            for table in ("events", "messages"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?", (tid,))
                                 .fetchone()[0], 0)

    def test_delete_chat_removes_its_screenshots_and_epics(self):
        tid = self.store.create_direct("local", "o/r", "task")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.add_screenshot(aid, b"\x89PNG", 1, 1)
        self.store.add_epics(tid, [{"id": "e1", "title": "t", "description": "d", "acceptance": "a"}])
        self.store.update_attempt(aid, finished_at="now")
        self.store.set_state(tid, "stopped")
        with sqlite3.connect(self.store.path) as db:
            for table in ("screenshots", "epics"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?", (tid,))
                                 .fetchone()[0], 1)
        self.store.delete_thread(tid)
        with sqlite3.connect(self.store.path) as db:
            for table in ("screenshots", "epics"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?", (tid,))
                                 .fetchone()[0], 0, table)

    def test_poller_fetch_started_before_delete_cannot_restore_events(self):
        from vapula import worker_events
        tid = self.store.create_direct("local", "o/r", "task")
        entered, release = threading.Event(), threading.Event()
        worker = mock.Mock(container="fleet-direct-test")

        def fetch(_worker, _since):
            entered.set()
            self.assertTrue(release.wait(5))
            return [{"id": "late", "type": "text"}]

        with mock.patch("vapula.worker_events.fetch_events", side_effect=fetch):
            poll = threading.Thread(target=worker_events.poll_once,
                                    args=(self.store, [(tid, worker, 0)]))
            poll.start()
            self.assertTrue(entered.wait(5))
            self.store.set_state(tid, "stopped")
            self.store.delete_thread(tid)
            release.set()
            poll.join(5)
        self.assertFalse(poll.is_alive())
        self.assertEqual(self.store.events(tid), [])

    def test_database_file_mode_is_0600(self):
        import stat
        mode = stat.S_IMODE(self.store.path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_direct_threads_in_states(self):
        a = self.store.create_direct("local", "o/r", "a")
        b = self.store.create_direct("local", "o/r", "b")
        self.store.set_state(b, "merged")
        self.assertEqual([t["id"] for t in self.store.direct_threads_in({"merged"})], [b])
        self.assertEqual({t["id"] for t in self.store.direct_threads_in({"merged", "queued"})}, {a, b})

    def test_new_repo_thread_then_set_repo(self):
        tid = self.store.create_direct("local", "", "make a calculator")
        thread = self.store.thread(tid)
        self.assertEqual((thread["repo"], thread["repo_created"]), ("", 0))
        mark = thread["version"]
        self.store.set_repo(tid, "fleet/calc-ab12", created=True)
        thread = self.store.thread(tid)
        self.assertEqual((thread["repo"], thread["repo_created"]), ("fleet/calc-ab12", 1))
        self.assertGreater(thread["version"], mark)
        self.store.set_repo(tid, "fleet/py-calculator", created=False)
        self.assertEqual(self.store.thread(tid)["repo_created"], 1)
        with self.assertRaises(KeyError):
            self.store.set_repo("d-missing", "x/y", created=True)

    def test_existing_database_gains_repo_created(self):
        import sqlite3
        path = Path(self.dir.name) / "old.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_REPO_CREATED)
        db.commit()
        db.close()
        store = store_module.Store(path)
        tid = store.create_direct("local", "", "x")
        self.assertEqual(store.thread(tid)["repo_created"], 0)

    def test_has_pushed_attempt(self):
        tid = self.store.create_direct("local", "fleet/calc", "make a calculator")
        self.assertFalse(self.store.has_pushed_attempt(tid))
        first = self.store.new_attempt(tid, "main", "/w1", "local")
        self.store.update_attempt(first, stage="committed")
        self.assertFalse(self.store.has_pushed_attempt(tid))
        self.store.new_attempt(tid, "main", "/w2", "local")
        self.store.update_attempt(first, stage="pushed")
        self.assertTrue(self.store.has_pushed_attempt(tid))
        self.assertFalse(self.store.has_pushed_attempt(self.store.create_direct("local", "o/r", "x")))

    def test_has_rejected_push(self):
        tid = self.store.create_direct("local", "fleet/calc", "make a calculator")
        first = self.store.new_attempt(tid, "main", "/w1", "local")
        self.store.update_attempt(first, stage="committed")
        self.assertFalse(self.store.has_rejected_push(tid))
        self.store.update_attempt(first, stage="push-rejected")
        self.store.new_attempt(tid, "main", "/w2", "local")
        self.assertTrue(self.store.has_rejected_push(tid))
        self.assertFalse(self.store.has_pushed_attempt(tid))

    def test_old_row_survives_migration_as_not_created(self):
        import sqlite3
        path = Path(self.dir.name) / "old-row.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_REPO_CREATED)
        db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, created_at,"
                   " updated_at, version) VALUES ('d-old', 'direct', 'local', 'o/r', 'x', 'merged',"
                   " 't', 't', 1)")
        db.commit()
        db.close()
        thread = store_module.Store(path).thread("d-old")
        self.assertEqual((thread["repo"], thread["state"], thread["repo_created"]), ("o/r", "merged", 0))

    def test_a_direct_thread_keeps_its_usage_gate_override(self):
        default = self.store.create_direct("local", "o/r", "x")
        self.assertEqual(self.store.thread(default)["past_gate"], "inherit")
        on = self.store.create_direct("local", "o/r", "x", past_gate="on")
        self.assertEqual(self.store.thread(on)["past_gate"], "on")
        job, _ = self.store.create_job("svc", "ref-1", "local", "o/r", "x", past_gate="off")
        self.assertEqual(self.store.thread(job)["past_gate"], "off")
        before = self.store.thread(default)["version"]
        self.store.set_past_gate(default, "off")
        self.assertEqual(self.store.thread(default)["past_gate"], "off")
        self.assertGreater(self.store.thread(default)["version"], before)
        with self.assertRaises(ValueError):
            self.store.set_past_gate(default, "maybe")

    def test_old_rows_inherit_the_usage_gate(self):
        import sqlite3
        path = Path(self.dir.name) / "old-gate.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_REPO_CREATED)
        db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, created_at,"
                   " updated_at, version) VALUES ('d-old', 'direct', 'local', 'o/r', 'x', 'merged',"
                   " 't', 't', 1)")
        db.commit()
        db.close()
        self.assertEqual(store_module.Store(path).thread("d-old")["past_gate"], "inherit")

    def test_attempts_record_their_model_and_agent(self):
        tid = self.store.create_direct("local", "acme/lab", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local", model="test-coder-model:30b", agent="forge")
        self.assertEqual((self.store.attempt(aid)["model"], self.store.attempt(aid)["agent"]),
                         ("test-coder-model:30b", "forge"))
        other = self.store.new_attempt(tid, "b", "/w", "local")
        self.assertEqual((self.store.attempt(other)["model"], self.store.attempt(other)["agent"]), ("", ""))
        self.store.update_attempt(other, model="m2")
        self.assertEqual(self.store.attempt(other)["model"], "m2")

    def test_existing_database_gains_the_model_column(self):
        import sqlite3
        path = Path(self.dir.name) / "old-model.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_BEADS)
        db.execute("INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)"
                   " VALUES ('d-old', 'direct', 'o/r', 'merged', 't', 't', 1)")
        db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at)"
                   " VALUES ('d-old', 'b', '/w', 'local', 't')")
        db.commit(); db.close()
        store = Store(path)
        self.assertEqual((store.current_attempt("d-old")["model"], store.current_attempt("d-old")["agent"]),
                         ("", ""))


TEAM = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}


class TeamStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid = self.store.create_team("o/r", "Add co-op", TEAM, ["o/r", "o/kit"])

    def test_a_team_job_is_its_own_kind_and_keeps_its_team(self):
        row = self.store.thread(self.tid)
        self.assertRegex(self.tid, r"^j-[0-9a-f]{12}$")
        self.assertEqual((row["kind"], row["state"], row["contact"]), ("team", "queued", "frontier"))
        self.assertEqual((Store.team(row), Store.repos(row)), (TEAM, ["o/r", "o/kit"]))
        self.assertEqual([t["id"] for t in self.store.open_team()], [self.tid])
        self.assertEqual(self.store.open_direct(), [])

    def test_needs_you_and_final_states_are_not_ticked(self):
        self.store.set_state(self.tid, "needs-you", "lead ran out of runs")
        self.assertEqual(self.store.open_team(), [])
        self.assertEqual([t["id"] for t in self.store.team_threads_in({"needs-you"})], [self.tid])

    def test_pieces_round_trip_and_update(self):
        self.store.add_pieces(self.tid, [
            {"id": "p1", "repo": "o/r", "title": "Sync", "description": "d", "acceptance": "a",
             "builder": "local", "depends_on": []},
            {"id": "p2", "repo": "o/kit", "title": "Lobby", "description": "d", "acceptance": "a",
             "builder": "local", "depends_on": ["p1"]}])
        self.store.update_piece(self.tid, "p2", state="building", branch="team/x-p2")
        pieces = self.store.pieces(self.tid)
        self.assertEqual([(p["id"], p["state"], p["depends_on"]) for p in pieces],
                         [("p1", "pending", []), ("p2", "building", ["p1"])])
        self.assertEqual(self.store.piece(self.tid, "p2")["branch"], "team/x-p2")
        self.assertIsNone(self.store.piece(self.tid, "p9"))
        with self.assertRaises(ValueError):
            self.store.update_piece(self.tid, "p1", title="no")

    def test_team_writes_for_a_missing_job_raise_and_leave_nothing(self):
        piece = {"id": "p1", "repo": "o/r", "title": "t", "description": "d", "acceptance": "a",
                 "builder": "local", "depends_on": []}
        for write in (lambda: self.store.add_pieces("j-missing", [piece]),
                      lambda: self.store.add_review("j-missing", "p1", "piece", 1, "a", "m", "approve", []),
                      lambda: self.store.record_pull("j-missing", 0, 7, "u", repo="o/r")):
            with self.subTest(write=write), self.assertRaises(KeyError):
                write()
        self.assertEqual((self.store.pieces("j-missing"), self.store.reviews("j-missing"),
                          self.store.pulls("j-missing")), ([], [], []))

    def test_piece_counts_group_pieces_by_job(self):
        other = self.store.create_team("o/r", "Other", TEAM, ["o/r"])
        empty = self.store.create_team("o/r", "Empty", TEAM, ["o/r"])
        piece = {"repo": "o/r", "title": "t", "description": "d", "acceptance": "a", "builder": "local",
                 "depends_on": []}
        self.store.add_pieces(self.tid, [dict(piece, id="p1"), dict(piece, id="p2"), dict(piece, id="p3")])
        self.store.add_pieces(other, [dict(piece, id="p1")])
        self.store.update_piece(self.tid, "p1", state="merged")
        self.store.update_piece(self.tid, "p3", state="merged")
        self.assertEqual(self.store.piece_counts([self.tid, other, empty]), {self.tid: (3, 2), other: (1, 0)})
        self.assertEqual(self.store.piece_counts([other]), {other: (1, 0)})
        self.assertEqual(self.store.piece_counts([]), {})

    def test_a_piece_records_when_its_state_last_changed(self):
        with mock.patch.object(store_module, "now", return_value="2026-10-07T10:00:00+00:00"):
            self.store.add_pieces(self.tid, [
                {"id": "p1", "repo": "o/r", "title": "Sync", "description": "d", "acceptance": "a",
                 "builder": "local", "depends_on": []}])
        self.assertEqual(self.store.piece(self.tid, "p1")["state_changed_at"], "2026-10-07T10:00:00+00:00")
        with mock.patch.object(store_module, "now", return_value="2026-10-07T10:05:00+00:00"):
            self.store.update_piece(self.tid, "p1", state="building")
        self.assertEqual(self.store.piece(self.tid, "p1")["state_changed_at"], "2026-10-07T10:05:00+00:00")
        # Other fields, or the same state again, leave the time alone.
        with mock.patch.object(store_module, "now", return_value="2026-10-07T10:09:00+00:00"):
            self.store.update_piece(self.tid, "p1", branch="team/p1")
            self.store.update_piece(self.tid, "p1", state="building", note="again")
        self.assertEqual(self.store.piece(self.tid, "p1")["state_changed_at"], "2026-10-07T10:05:00+00:00")

    def test_checkpoints_are_taken_once(self):
        self.store.add_checkpoint(self.tid, "start")
        self.store.add_checkpoint(self.tid, "piece-merged:p1")
        self.assertEqual(self.store.checkpoints(self.tid), ["start", "piece-merged:p1"])
        self.assertEqual(self.store.take_checkpoints(self.tid), ["start", "piece-merged:p1"])
        self.assertEqual(self.store.take_checkpoints(self.tid), [])

    def test_taking_checkpoints_changes_the_thread_version(self):
        self.store.add_checkpoint(self.tid, "start")
        version = self.store.thread(self.tid)["version"]
        self.store.take_checkpoints(self.tid)
        self.assertGreater(self.store.thread(self.tid)["version"], version)

    def test_attempts_and_events_carry_piece_and_role(self):
        aid = self.store.new_attempt(self.tid, "team/x-p1", "/w", "local", piece_id="p1", role="builder")
        self.assertEqual([a["id"] for a in self.store.live_attempts(self.tid)], [aid])
        self.assertEqual([(a["piece_id"], a["role"]) for a in self.store.attempts(self.tid)], [("p1", "builder")])
        self.store.add_events(self.tid, [{"id": "e1", "timestamp": "2026-10-07T10:00:00Z"}],
                              piece_id="p1", role="builder")
        self.store.add_events(self.tid, [{"id": "e2", "timestamp": "2026-10-07T11:00:00Z"}], role="lead")
        events = self.store.events(self.tid)
        self.assertEqual([(e["piece_id"], e["role"]) for e in events], [("p1", "builder"), ("", "lead")])
        self.assertEqual(self.store.last_event_timestamp(self.tid, piece_id="p1", role="builder"),
                         "2026-10-07T10:00:00Z")
        self.assertEqual(self.store.last_event_timestamp(self.tid), "2026-10-07T11:00:00Z")

    def test_reviews_and_pulls(self):
        self.store.add_review(self.tid, "p1", "piece", 1, "local", "qwen", "changes", ["add a test"],
                              risk="medium", risk_reasons=["Touches two modules"])
        saved = self.store.reviews(self.tid)[0]
        self.assertEqual(saved["notes"], ["add a test"])
        self.assertEqual((saved["risk"], saved["risk_reasons"]),
                         ("medium", ["Touches two modules"]))
        self.store.record_pull(self.tid, 1, 7, "https://g/o/r/pulls/7")
        self.assertEqual(self.store.pulls(self.tid)[0]["pr_number"], 7)

    def test_old_reviews_survive_risk_column_migration(self):
        path = Path(self.dir.name) / "old-reviews.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE reviews (id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, "
                       "piece_id TEXT NOT NULL, kind TEXT NOT NULL, round INTEGER NOT NULL, "
                       "agent TEXT NOT NULL, model TEXT NOT NULL, verdict TEXT NOT NULL, "
                       "notes_json TEXT NOT NULL, merged INTEGER NOT NULL, "
                       "scope_hash TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("INSERT INTO reviews VALUES (1, 'old', 'p1', 'piece', 1, 'a', 'm', "
                       "'approve', '[]', 0, '', 't')")
        old = Store(path).reviews("old")[0]
        self.assertEqual((old["verdict"], old["risk"], old["risk_reasons"]),
                         ("approve", "high", []))

    def test_a_team_job_is_retried_by_checkpoint_not_request_retry(self):
        self.store.set_state(self.tid, "needs-you", "limit")
        self.assertFalse(self.store.request_retry(self.tid, "retry requested"))
        self.assertEqual(self.store.thread(self.tid)["reason"], "limit")

    def test_an_old_database_gains_the_new_columns(self):
        path = Path(self.dir.name) / "old.db"
        with sqlite3.connect(path) as db:
            db.executescript("CREATE TABLE threads (id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, "
                             "tier TEXT, repo TEXT NOT NULL, instruction TEXT, title TEXT, issue INTEGER, "
                             "container TEXT, state TEXT NOT NULL, created_at TEXT NOT NULL, "
                             "updated_at TEXT NOT NULL, version INTEGER NOT NULL, followups INTEGER "
                             "NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT, reason TEXT NOT NULL "
                             "DEFAULT '', retries_used INTEGER NOT NULL DEFAULT 0);")
            db.execute("INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version) "
                       "VALUES ('old-team', 'team', 'o/r', 'merged', '2026-10-01', '2026-10-01', 1)")
        Store(path)
        with sqlite3.connect(path) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            review_fields = db.execute("SELECT review_pull FROM threads "
                                       "WHERE id = 'old-team'").fetchone()
        self.assertTrue({"team_json", "repos_json", "checkpoints_json", "lead_runs", "stop_message_id",
                         "review_pull"} <= columns)
        self.assertEqual(review_fields, ("",))


NO_PAIR_LIMIT = {"pair_exchanges": 99}


class AgentMessageStoreTests(unittest.TestCase):
    """Messages between the agents of one team job (spec 2026-10-12: Store, Limits, Auth and isolation)."""

    def setUp(self):
        # The limits compare stored times, so every write, the pieces' included, reads this clock.
        self.clock = datetime(2026, 10, 12, 10, 0, 0, tzinfo=timezone.utc)
        patcher = mock.patch.object(store_module, "now", side_effect=lambda: self.clock.isoformat(timespec="seconds"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid = self.store.create_team("o/r", "Add co-op", TEAM, ["o/r"])
        piece = {"repo": "o/r", "title": "t", "description": "d", "acceptance": "a", "builder": "local",
                 "depends_on": []}
        self.store.add_pieces(self.tid, [dict(piece, id="p1"), dict(piece, id="p2"), dict(piece, id="p3")])
        self.lead = self.store.new_attempt(self.tid, "main", "/w", "frontier", role="lead")
        self.p1 = self.store.new_attempt(self.tid, "team/p1", "/w", "local", piece_id="p1", role="builder")
        self.p2 = self.store.new_attempt(self.tid, "team/p2", "/w", "local", piece_id="p2", role="builder")

    def tick(self, seconds=11):
        self.clock += timedelta(seconds=seconds)

    def send(self, attempt, to_role, to_piece, text, **options):
        """Send 11 seconds after the last one, past the per-attempt spacing."""
        self.tick()
        return self.store.add_agent_message(self.tid, attempt, to_role, to_piece, text, **options)

    def refused(self, limit, attempt, to_role, to_piece, text, **options):
        with self.assertRaises(store_module.AgentMessageRefused) as caught:
            self.send(attempt, to_role, to_piece, text, **options)
        self.assertEqual(caught.exception.limit, limit)
        return caught.exception

    def test_push_reservation_excludes_inbox_until_acceptance_or_refusal(self):
        message_id = self.send(0, "builder", "p1", "urgent", urgent=True)["id"]
        self.assertTrue(self.store.reserve_agent_push(message_id, self.p1, "msg_reserved"))
        self.assertFalse(self.store.reserve_agent_push(message_id, self.p1, "msg_other"))
        self.assertEqual(self.store.inbox(self.tid, "builder", "p1", self.p1)["messages"], [])
        self.assertEqual(self.store.mark_agent_delivered([message_id], self.p1, "inbox"), [])
        self.assertTrue(self.store.finish_agent_push(message_id, self.p1, "msg_reserved", accepted=False))
        self.assertEqual([m["id"] for m in self.store.inbox(self.tid, "builder", "p1", self.p1)["messages"]],
                         [message_id])
        self.assertTrue(self.store.reserve_agent_push(message_id, self.p1, "msg_retry"))
        self.assertTrue(self.store.finish_agent_push(message_id, self.p1, "msg_retry", accepted=True))
        self.assertEqual(self.store.inbox(self.tid, "builder", "p1", self.p1)["messages"], [])
        row = self.store.agent_messages(self.tid)[0]
        self.assertEqual((row["delivered_attempt"], row["delivered_by"], row["push_attempt"]),
                         (self.p1, "steered", None))

    def test_inbox_claim_winning_after_runner_snapshot_refuses_push(self):
        message_id = self.send(0, "builder", "p1", "urgent", urgent=True)["id"]
        snapshot = self.store.agent_messages(self.tid)
        self.assertEqual([row["id"] for row in snapshot], [message_id])
        inbox = self.store.inbox(self.tid, "builder", "p1", self.p1)
        self.assertEqual(self.store.mark_agent_delivered([m["id"] for m in inbox["messages"]],
                                                         self.p1, "inbox"), [message_id])
        self.assertFalse(self.store.reserve_agent_push(snapshot[0]["id"], self.p1, "msg_late"))
        self.assertEqual(self.store.agent_messages(self.tid)[0]["delivered_by"], "inbox")

    def agent_events(self):
        return [e for e in self.store.events(self.tid) if e["event"]["type"] == "fleet.agent-message"]

    def test_an_urgent_message_to_the_lead_stores_its_row_event_and_checkpoint_together(self):
        self.store.take_checkpoints(self.tid)
        version = self.store.thread(self.tid)["version"]
        result = self.send(self.p2, "lead", "", "Is the port 8080?", urgent=True)
        self.assertEqual(result, {"id": result["id"], "woke": True, "left": 11, "wakes_left": 3, "held": False})
        self.assertEqual(self.store.checkpoints(self.tid), ["agent-message:p2"])
        self.assertGreater(self.store.thread(self.tid)["version"], version)
        row, = self.store.agent_messages(self.tid)
        self.assertEqual((row["from_role"], row["from_piece"], row["from_attempt"], row["to_role"], row["to_piece"],
                          row["urgent"], row["delivered_attempt"]), ("builder", "p2", self.p2, "lead", "", 1, None))
        event, = self.agent_events()
        self.assertEqual((event["piece_id"], event["role"]), ("p2", "builder"))
        self.assertEqual({k: event["event"][k] for k in ("from", "to", "text", "urgent", "message_id")},
                         {"from": "p2", "to": "lead", "text": "Is the port 8080?", "urgent": True,
                          "message_id": result["id"]})

    def test_only_an_agents_urgent_message_to_the_lead_wakes_it(self):
        self.store.take_checkpoints(self.tid)
        self.assertFalse(self.send(self.p2, "lead", "", "fyi")["woke"])
        self.assertFalse(self.send(self.p1, "builder", "p2", "use v2", urgent=True)["woke"])
        self.assertFalse(self.send(self.lead, "builder", "p2", "stop", urgent=True)["woke"])
        # The owner's message box reaches the lead; an owner message here never does.
        self.assertEqual(str(self.refused("address", 0, "lead", "", "owner here", urgent=True)), "no such address")
        owner = self.send(0, "builder", "p1", "rename it", urgent=True)
        self.assertEqual((owner["woke"], owner["left"]), (False, None))
        self.assertEqual(self.store.checkpoints(self.tid), [])  # owner messages never wake the lead
        owner_row = self.store.agent_messages(self.tid)[-1]
        self.assertEqual((owner_row["from_role"], owner_row["from_attempt"]), ("owner", 0))
        last = self.agent_events()[-1]
        self.assertEqual((last["piece_id"], last["role"], last["event"]["from"], last["event"]["to"]),
                         ("", "", "owner", "p1"))

    def test_nothing_is_stored_once_the_job_is_stopping(self):
        self.store.set_state(self.tid, "stopping", "owner stopped it")
        before = len(self.store.events(self.tid))
        with self.assertRaises(PermissionError):
            self.send(self.p2, "lead", "", "hello", urgent=True)
        self.assertEqual((self.store.agent_messages(self.tid), len(self.store.events(self.tid))), ([], before))
        with self.assertRaises(KeyError):
            self.store.add_agent_message("j-missing", 0, "builder", "p1", "hi")

    def test_a_failure_after_the_insert_leaves_neither_row_nor_event(self):
        with mock.patch.object(Store, "_append_checkpoint", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                self.send(self.p2, "lead", "", "hello", urgent=True)
        self.assertEqual((self.store.agent_messages(self.tid), self.agent_events()), ([], []))

    def test_a_sender_of_another_job_or_a_bad_address_is_refused(self):
        other = self.store.create_team("o/r", "Other", TEAM, ["o/r"])
        stranger = self.store.new_attempt(other, "b", "/w", "local", piece_id="p1", role="builder")
        with self.assertRaises(KeyError):
            self.send(stranger, "lead", "", "hi")
        for to_role, to_piece in (("builder", ""), ("lead", "p1"), ("owner", ""), ("builders", "")):
            with self.subTest(to=(to_role, to_piece)), self.assertRaises(ValueError):
                self.send(self.p1, to_role, to_piece, "hi")
        with self.assertRaises(ValueError):
            self.send(self.p1, "lead", "", "   ")
        self.store.update_piece(self.tid, "p3", state="merged")
        self.store.update_piece(self.tid, "p2", state="cancelled")
        for piece in ("p2", "p3", "p9"):
            with self.subTest(piece=piece):
                self.assertEqual(str(self.refused("address", self.lead, "builder", piece, "hi")), "no such address")
        self.store.update_piece(self.tid, "p1", state="stuck")
        self.send(self.lead, "builder", "p1", "kept for the next builder")
        self.assertEqual(len(self.store.agent_messages(self.tid)), 1)

    def test_a_finished_worker_cannot_send_but_the_newest_lead_run_can(self):
        self.store.update_attempt(self.p1, finished_at="2026-10-12T10:00:00+00:00")
        with self.assertRaises(KeyError):
            self.send(self.p1, "lead", "", "too late")
        # The controller applies a lead run's batch after finishing the run.
        self.store.update_attempt(self.lead, finished_at="2026-10-12T10:00:00+00:00")
        self.send(self.lead, "builder", "p2", "from the finished run")
        newer = self.store.new_attempt(self.tid, "main", "/w", "frontier", role="lead")
        with self.assertRaises(KeyError):  # an older run's batch is long applied
            self.send(self.lead, "builder", "p2", "from an old run")
        self.send(newer, "builder", "p2", "from the newest run")
        self.assertEqual([m["text"] for m in self.store.agent_messages(self.tid)],
                         ["from the finished run", "from the newest run"])

    def test_no_message_is_bigger_than_one_inbox_read(self):
        error = self.refused("message_bytes", self.lead, "builder", "p1", "é" * 9000, limits={"message_chars": 16000})
        self.assertEqual((error.count, error.cap), (18000, store_module.INBOX_BYTES))
        self.send(self.lead, "builder", "p1", "x" * 16000, limits={"message_chars": 16000})

    def test_limits_may_come_from_the_config(self):
        values = dict(config.TEAM_LIMITS, messages_per_job=1)
        cfg = mock.Mock(limit=lambda name: values[name])
        self.send(self.p1, "lead", "", "first", limits=cfg)
        self.refused("messages_per_job", self.p2, "lead", "", "second", limits=cfg)

    def test_message_size_and_the_per_attempt_count_and_spacing(self):
        error = self.refused("message_chars", self.p1, "lead", "", "x" * 4001)
        self.assertEqual((error.count, error.cap), (4001, 4000))
        self.send(self.p1, "lead", "", "x" * 4000)
        self.tick(3)
        with self.assertRaises(store_module.AgentMessageRefused) as caught:
            self.store.add_agent_message(self.tid, self.p1, "lead", "", "too soon")
        self.assertEqual((caught.exception.limit, caught.exception.retry_after), ("message_interval_seconds", 7))
        for n in range(2, 13):
            self.send(self.p1, *(("builder", "p2") if n % 2 else ("lead", "")), f"m{n}", limits=NO_PAIR_LIMIT)
        error = self.refused("messages_per_attempt", self.p1, "lead", "", "m13", limits=NO_PAIR_LIMIT)
        self.assertEqual((error.count, error.cap), (12, 12))
        # The count is the attempt's: p1's next builder may send again.
        rebuilt = self.store.new_attempt(self.tid, "team/p1", "/w", "local", piece_id="p1", role="builder")
        self.assertEqual(self.send(rebuilt, "lead", "", "m13", limits=NO_PAIR_LIMIT)["left"], 11)
        # The lead's batch, sent once its run has finished, is held to neither the count nor the
        # spacing; a running lead's tool sends stop at lead_tool_messages (team_messages tests).
        self.store.update_attempt(self.lead, finished_at=self.clock.isoformat())
        for n in range(15):
            self.tick(-10)
            self.assertIsNone(self.send(self.lead, "builder", "p3", f"lead {n}", limits=NO_PAIR_LIMIT)["left"])

    def test_the_job_total_counts_everyone_including_the_owner(self):
        limits = {"messages_per_job": 3}
        self.send(0, "builder", "p1", "owner 1", limits=limits)
        self.send(self.lead, "builder", "p2", "lead 1", limits=limits)
        self.send(self.p1, "lead", "", "p1 1", limits=limits)
        for sender, to in ((0, ("builder", "p1")), (self.lead, ("builder", "p1")), (self.p2, ("lead", ""))):
            with self.subTest(sender=sender):
                error = self.refused("messages_per_job", sender, *to, "one more", limits=limits)
                self.assertEqual((error.count, error.cap), (3, 3))

    def test_the_time_is_taken_once_the_write_lock_is_held(self):
        blocker = sqlite3.connect(self.store.path, timeout=30)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        sender = threading.Thread(target=self.store.add_agent_message, args=(self.tid, 0, "builder", "p1", "hi"))
        sender.start()
        time.sleep(0.3)  # the sender now waits for the lock
        self.tick(100)
        blocker.rollback()
        sender.join(10)
        self.assertEqual(self.store.agent_messages(self.tid)[0]["created_at"], self.clock.isoformat(timespec="seconds"))

    def test_concurrent_senders_cannot_both_take_the_last_place(self):
        outcomes, start = [], threading.Barrier(8)

        def send(n):
            start.wait()
            try:
                self.store.add_agent_message(self.tid, 0, "builder", "p1", f"owner {n}", limits={"messages_per_job": 1})
                outcomes.append("stored")
            except store_module.AgentMessageRefused as error:
                outcomes.append(error.limit)

        workers = [threading.Thread(target=send, args=(n,)) for n in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(sorted(outcomes), ["messages_per_job"] * 7 + ["stored"])
        self.assertEqual((len(self.store.agent_messages(self.tid)), len(self.agent_events())), (1, 1))

    def test_the_same_text_to_the_same_address_is_a_repeat_for_ten_minutes(self):
        self.send(self.p1, "lead", "", "blocked on p2")
        self.refused("repeat", self.p1, "lead", "", "blocked on p2")
        self.send(self.p1, "builder", "p2", "blocked on p2")  # another address
        self.tick(600)
        self.send(self.p1, "lead", "", "blocked on p2")
        self.send(self.lead, "builder", "p1", "go ahead")
        self.send(self.lead, "builder", "p2", "go ahead")  # a broadcast is one row per builder
        self.send(0, "builder", "p1", "owner says hi")
        self.refused("repeat", 0, "builder", "p1", "owner says hi")  # the owner is held to it too
        self.assertEqual(len(self.store.agent_messages(self.tid)), 6)

    def test_a_broadcast_stores_one_row_and_event_per_unfinished_piece(self):
        self.store.update_piece(self.tid, "p2", state="merged")
        self.store.update_piece(self.tid, "p3", state="stuck")
        self.tick()
        result = self.store.add_agent_broadcast(self.tid, self.lead, "use v2", urgent=True)
        self.assertEqual((result["to"], result["held"], result["skipped"], result["woke"], result["left"]),
                         (["p1", "p3"], ["p3"], [], False, None))
        rows = self.store.agent_messages(self.tid)
        self.assertEqual([(r["id"], r["to_role"], r["to_piece"], r["from_role"], r["urgent"]) for r in rows],
                         [(result["ids"][0], "builder", "p1", "lead", 1), (result["ids"][1], "builder", "p3", "lead", 1)])
        self.assertEqual([e["event"]["to"] for e in self.agent_events()], ["p1", "p3"])
        self.assertEqual(self.store.checkpoints(self.tid), [])
        self.store.update_piece(self.tid, "p1", state="cancelled")
        self.store.update_piece(self.tid, "p3", state="merged")
        with self.assertRaises(store_module.AgentMessageRefused) as caught:
            self.store.add_agent_broadcast(self.tid, 0, "anyone?")
        self.assertEqual(caught.exception.limit, "address")

    def test_a_broadcast_is_all_or_nothing(self):
        self.send(self.lead, "builder", "p3", "first")
        with self.assertRaises(store_module.AgentMessageRefused) as caught:  # the third row would be the job's fourth
            self.store.add_agent_broadcast(self.tid, self.lead, "all", limits={"messages_per_job": 3})
        self.assertEqual(caught.exception.limit, "messages_per_job")
        self.assertEqual(self.store.agent_messages(self.tid)[-1]["text"], "first")
        calls = []

        def fail_on_the_second(db, thread_id):
            calls.append(thread_id)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk")
            return real(self.store, db, thread_id)

        real = Store._bump_thread
        with mock.patch.object(Store, "_bump_thread", autospec=True,
                               side_effect=lambda s, db, tid: fail_on_the_second(db, tid)):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.add_agent_broadcast(self.tid, self.lead, "half")
        self.assertEqual([m["text"] for m in self.store.agent_messages(self.tid)], ["first"])
        self.assertEqual(len(self.agent_events()), 1)
        self.store.set_state(self.tid, "stopping", "owner stopped it")
        with self.assertRaises(PermissionError):
            self.store.add_agent_broadcast(self.tid, self.lead, "stopped")

    def test_a_broadcast_skips_the_builders_it_would_repeat_to(self):
        self.send(self.lead, "builder", "p2", "use v2")
        result = self.store.add_agent_broadcast(self.tid, self.lead, "use v2")
        self.assertEqual((result["to"], result["skipped"]), (["p1", "p3"], ["p2"]))
        self.assertEqual([m["to_piece"] for m in self.store.agent_messages(self.tid)], ["p2", "p1", "p3"])
        with self.assertRaises(store_module.AgentMessageRefused) as caught:  # every builder has it now
            self.store.add_agent_broadcast(self.tid, self.lead, "use v2")
        self.assertEqual(caught.exception.limit, "repeat")
        self.assertEqual(len(self.store.agent_messages(self.tid)), 3)
        # The owner's "use v2" is another sender's, so no repeat.
        self.assertEqual(self.store.add_agent_broadcast(self.tid, 0, "use v2")["skipped"], [])

    def test_permit_is_asked_about_the_sender_the_transaction_reads(self):
        asked = []

        def permit(*args):
            asked.append(args)
            return "no" if args[0] == "piece-review" else None

        reviewer = self.store.new_attempt(self.tid, "b", "/w", "local", piece_id="p1", role="piece-review")
        with self.assertRaises(store_module.AgentMessageRefused) as caught:
            self.store.add_agent_message(self.tid, reviewer, "builder", "p1", "hi", permit=permit)
        self.assertEqual((caught.exception.limit, str(caught.exception)), ("not-allowed", "no"))
        self.store.add_agent_message(self.tid, self.p1, "builder", "p2", "hi", permit=permit)
        with self.assertRaises(store_module.AgentMessageRefused):
            self.store.add_agent_broadcast(self.tid, reviewer, "all", permit=permit)
        self.store.add_agent_broadcast(self.tid, 0, "all", permit=permit)
        self.assertEqual(asked, [("piece-review", "p1", "builder", "p1"), ("builder", "p1", "builder", "p2"),
                                 ("piece-review", "p1", "builders", ""), ("owner", "", "builders", "")])
        self.assertEqual(len(self.store.agent_messages(self.tid)), 4)

    def test_ping_pong_between_two_addresses_stops_until_a_piece_moves(self):
        for n in range(3):
            self.send(self.p1, "builder", "p2", f"p1 says {n}")
            self.send(self.p2, "builder", "p1", f"p2 says {n}")
        self.send(0, "builder", "p2", "the owner is outside the count")
        error = self.refused("pair_exchanges", self.p2, "builder", "p1", "p2 says 3")
        self.assertEqual((error.count, error.cap), (6, 6))
        self.refused("pair_exchanges", self.p1, "builder", "p2", "p1 says 3")
        self.send(self.p1, "lead", "", "another pair is fine")
        self.tick()
        self.store.update_piece(self.tid, "p3", state="building")
        self.send(self.p1, "builder", "p2", "p1 says 3")

    def test_urgent_wakes_have_a_budget_that_a_merge_resets(self):
        results = [self.send(sender, "lead", "", f"help {n}", urgent=True)
                   for n, sender in enumerate((self.p1, self.p2, self.p1, self.p2, self.p1))]
        self.assertEqual([(r["woke"], r["wakes_left"]) for r in results],
                         [(True, 3), (True, 2), (True, 1), (True, 0), (False, 0)])
        self.assertEqual(self.store.checkpoints(self.tid).count("agent-message:p1"), 2)
        self.assertEqual(len(self.store.agent_messages(self.tid)), 5)  # stored, even with no wake
        self.tick()
        self.store.update_piece(self.tid, "p3", state="merged")
        self.assertEqual(self.send(self.p2, "lead", "", "help again", urgent=True)["wakes_left"], 3)

    def test_the_inbox_is_oldest_first_and_capped_at_twenty(self):
        reviewer = self.store.new_attempt(self.tid, "team/p2", "/w", "local", piece_id="p2", role="piece-review")
        self.store.update_attempt(self.lead, finished_at=self.clock.isoformat())  # its batch: no tool-send cap
        for n in range(22):
            self.send(self.lead if n % 2 else 0, "builder", "p2", f"note {n}", limits=NO_PAIR_LIMIT)
        self.send(self.lead, "builder", "p1", "for p1")
        self.send(self.lead, "piece-review", "p2", "for the reviewer")
        inbox = self.store.inbox(self.tid, "builder", "p2", self.p2)
        self.assertEqual([m["text"] for m in inbox["messages"]], [f"note {n}" for n in range(20)])
        self.assertEqual((inbox["more"], inbox["earlier"]), (True, []))
        self.assertEqual([{k: m[k] for k in ("from", "to", "urgent")} for m in inbox["messages"][:2]],
                         [{"from": "owner", "to": "p2", "urgent": False}, {"from": "lead", "to": "p2", "urgent": False}])
        review = self.store.inbox(self.tid, "piece-review", "p2", reviewer)
        self.assertEqual(([m["text"] for m in review["messages"]], review["more"]), (["for the reviewer"], False))
        self.assertEqual(review["messages"][0]["to"], "reviewer:p2")
        with self.assertRaises(KeyError):  # the attempt must hold the address it reads
            self.store.inbox(self.tid, "builder", "p2", self.p1)

    def test_the_inbox_holds_back_past_sixteen_kilobytes(self):
        for n in range(5):
            self.send(self.lead, "builder", "p2", f"{n}" + "é" * 1999)  # 3,999 bytes each
        inbox = self.store.inbox(self.tid, "builder", "p2", self.p2)
        self.assertEqual((len(inbox["messages"]), inbox["more"]), (4, True))

    def test_delivery_is_marked_once_and_only_for_the_attempts_own_address(self):
        ids = [self.send(self.lead, "builder", "p2", f"note {n}")["id"] for n in range(3)]
        to_p1 = self.send(self.lead, "builder", "p1", "for p1")["id"]
        self.assertEqual(self.store.mark_agent_delivered([*ids[:2], to_p1], self.p2, "inbox"), ids[:2])
        self.assertEqual(self.store.mark_agent_delivered(ids[:2], self.p2, "inbox"), [])
        rebuilt = self.store.new_attempt(self.tid, "team/p2", "/w", "local", piece_id="p2", role="builder")
        self.assertEqual(self.store.mark_agent_delivered(ids, rebuilt, "prompt"), ids[2:])
        rows = {r["id"]: r for r in self.store.agent_messages(self.tid)}
        self.assertEqual([(rows[i]["delivered_attempt"], rows[i]["delivered_by"]) for i in ids],
                         [(self.p2, "inbox"), (self.p2, "inbox"), (rebuilt, "prompt")])
        self.assertIsNone(rows[to_p1]["delivered_attempt"])
        self.assertEqual(self.store.mark_agent_delivered([], rebuilt, "inbox"), [])
        with self.assertRaises(ValueError):
            self.store.mark_agent_delivered(ids, rebuilt, "carrier-pigeon")
        self.store.update_attempt(self.p1, finished_at="2026-10-12T10:00:00+00:00")
        with self.assertRaises(KeyError):  # a finished attempt takes no delivery
            self.store.mark_agent_delivered([to_p1], self.p1, "inbox")
        self.assertIsNone(self.store.agent_messages(self.tid)[3]["delivered_attempt"])
        # A later attempt reads only what no attempt has had, plus the earlier ones on request.
        newer = self.store.new_attempt(self.tid, "team/p2", "/w", "local", piece_id="p2", role="builder")
        inbox = self.store.inbox(self.tid, "builder", "p2", newer, earlier=2)
        self.assertEqual(([m["text"] for m in inbox["messages"]], [m["text"] for m in inbox["earlier"]]),
                         ([], ["note 1", "note 2"]))
        self.assertEqual([m["text"] for m in self.store.inbox(self.tid, "builder", "p2", rebuilt, earlier=5)["earlier"]],
                         ["note 0", "note 1"])

    def test_a_team_token_is_kept_as_its_hash_and_works_only_while_the_attempt_and_job_are_open(self):
        token = "t" * 43
        digest = store_module.hash_team_token(token)
        with self.assertRaises(ValueError):
            self.store.set_team_token(self.p1, token)  # never the token itself
        with self.assertRaises(KeyError):
            self.store.set_team_token(999, digest)
        self.store.set_team_token(self.p1, digest)
        self.assertEqual(self.store.attempt(self.p1)["team_token_hash"], digest)
        self.assertEqual(self.store.attempt_for_team_token(digest)["id"], self.p1)
        for bad in ("", token, None, digest.upper()):
            self.assertIsNone(self.store.attempt_for_team_token(bad))
        self.store.update_attempt(self.p1, finished_at="2026-10-12T10:00:00+00:00")
        self.assertIsNone(self.store.attempt_for_team_token(digest))  # a missed clear cannot keep it working
        self.store.set_team_token(self.p2, digest)
        self.assertEqual(self.store.attempt_for_team_token(digest)["id"], self.p2)
        self.store.set_team_token(self.p2, "")
        self.assertIsNone(self.store.attempt_for_team_token(digest))
        self.store.set_team_token(self.p2, digest)
        for state in ("stopping", "stopped", "merged", "failed"):
            with self.subTest(state=state):
                self.store.set_state(self.tid, state)
                self.assertIsNone(self.store.attempt_for_team_token(digest))
        self.store.set_state(self.tid, "running")
        self.assertEqual(self.store.attempt_for_team_token(digest)["id"], self.p2)
        direct = self.store.create_direct("local", "o/r", "x")
        other = self.store.new_attempt(direct, "b", "/w", "local", role="builder", piece_id="p2")
        self.store.set_team_token(self.p2, "")
        self.store.set_team_token(other, digest)
        self.assertIsNone(self.store.attempt_for_team_token(digest))  # not a team job

    def test_an_old_database_gains_the_agent_messages_table_and_token_column(self):
        path = Path(self.dir.name) / "old-team.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA_WITHOUT_BEADS)
            db.execute("INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)"
                       " VALUES ('j-old', 'team', 'o/r', 'running', 't', 't', 1)")
            db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at)"
                       " VALUES ('j-old', 'b', '/w', 'local', 't')")
        Store(path)
        store = Store(path)  # opening it again changes nothing
        with closing(sqlite3.connect(path)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(agent_messages)")}
            indexes = {row[1] for row in db.execute("PRAGMA index_list(agent_messages)")}
        self.assertTrue({"from_role", "from_attempt", "to_piece", "delivered_by"} <= columns)
        self.assertTrue({"agent_messages_to", "agent_messages_from"} <= indexes)
        self.assertTrue({"push_attempt", "push_id"} <= columns)
        old = store.attempts("j-old")[0]
        self.assertEqual(old["team_token_hash"], "")
        store.set_team_token(old["id"], store_module.hash_team_token("x"))
        store.add_pieces("j-old", [{"id": "p1", "repo": "o/r", "title": "t", "description": "d", "acceptance": "a",
                                    "builder": "local", "depends_on": []}])
        store.add_agent_message("j-old", 0, "builder", "p1", "migrated")
        self.assertEqual([m["text"] for m in store.agent_messages("j-old")], ["migrated"])


class ConnectionPoolTests(unittest.TestCase):
    """Store reuses its sqlite connections (see store._Pool) instead of opening one per call."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "m.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def test_wal_file_outlives_each_call(self):
        # Closing the last connection deletes the -wal file; recreating it per call was the ctrlhost write churn.
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertTrue(Path(f"{self.path}-wal").exists())
        self.store.thread(tid)
        self.assertTrue(Path(f"{self.path}-wal").exists())

    def test_pooled_connection_uses_synchronous_normal(self):
        # Under pytest, conftest wraps _connect to turn fsync off for test stores; check the real one.
        connect = inspect.unwrap(Store._connect)
        while (idle := self.store._pool.take()) is not None:  # drop connections the wrapper made
            idle.pool = None
            idle.close()
        for _ in range(2):  # a new connection, then the same one back from the pool
            with closing(connect(self.store)) as db:
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_nested_call_gets_its_own_connection_outside_the_outer_transaction(self):
        self.store.create_direct("local", "o/r", "x")  # leaves one idle connection in the pool
        with closing(self.store._connect()) as outer, outer:
            outer.execute("BEGIN IMMEDIATE")
            outer.execute("INSERT INTO meta VALUES ('outer-only', 1)")
            with closing(self.store._connect()) as inner:
                self.assertIsNot(inner, outer)
                self.assertFalse(inner.in_transaction)
                self.assertIsNone(inner.execute("SELECT v FROM meta WHERE k = 'outer-only'").fetchone())
            self.assertTrue(outer.in_transaction)
        self.assertEqual(self.store._rows("SELECT v FROM meta WHERE k = 'outer-only'"), [{"v": 1}])

    def test_open_transaction_is_rolled_back_when_handed_back(self):
        db = self.store._connect()
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO meta VALUES ('leftover', 1)")
        db.bumped = True
        db.close()
        again = self.store._connect()
        try:
            self.assertIs(again, db)
            self.assertFalse(again.in_transaction)
            self.assertFalse(again.bumped)
            self.assertIsNone(again.execute("SELECT v FROM meta WHERE k = 'leftover'").fetchone())
        finally:
            again.close()
        # The write lock went with the rollback: another connection can take it at once.
        with closing(sqlite3.connect(self.path, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()

    def test_concurrent_writes_from_many_threads_all_land(self):
        errors, threads = [], []

        def write():
            try:
                for i in range(20):
                    self.store.create_direct("local", "o/r", f"x{i}")
            except Exception as exc:  # reported below
                errors.append(exc)

        for _ in range(6):
            threads.append(threading.Thread(target=write))
            threads[-1].start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.store._rows("SELECT COUNT(*) AS n FROM threads WHERE kind = 'direct'"), [{"n": 120}])
        self.assertLessEqual(len(self.store._pool.idle), store_module._Pool.KEEP)

    def test_close_closes_idle_connections_and_later_returns(self):
        busy = self.store._connect()
        idle = self.store._connect()
        idle.close()  # back to the pool
        self.store.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            idle.execute("SELECT 1")
        busy.execute("SELECT 1")  # still the caller's until handed back
        busy.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            busy.execute("SELECT 1")
        self.assertFalse(Path(f"{self.path}-wal").exists())  # the last connection closed
        with closing(self.store._connect()) as db:  # a closed Store still answers, one connection per call
            db.execute("SELECT 1")
        self.assertFalse(Path(f"{self.path}-wal").exists())


class ProjectStoreTests(unittest.TestCase):
    """Projects (vap-a2dx.6 slice C): the owner's choices; bead state is never stored."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")

    def create(self, epics=("w-1",), **kwargs):
        return self.store.create_project(**{"repo": "o/r", "database": "watch", "epics": list(epics),
                                            "agent": "claude", "past_gate": "inherit", **kwargs})

    def test_a_project_keeps_the_owners_choices(self):
        row = self.create(["w-1", "w-2"], past_gate="on")
        self.assertRegex(row["id"], r"^p-[0-9a-f]{12}$")
        self.assertEqual({k: row[k] for k in ("repo", "database", "epics", "agent", "past_gate", "needs_approval",
                                              "source", "state", "labels", "labels_failed", "epic_labels")},
                         {"repo": "o/r", "database": "watch", "epics": ["w-1", "w-2"], "agent": "claude",
                          "past_gate": "on", "needs_approval": False, "source": "beads", "state": "active",
                          "labels": "pending", "labels_failed": [],
                          "epic_labels": {"w-1": {"replace": None, "agent": False, "usage": None, "pin": None},
                                          "w-2": {"replace": None, "agent": False, "usage": None, "pin": None}}})
        taken = self.create(["w-9"], replace={"w-9": "local"})
        self.assertEqual(taken["epic_labels"]["w-9"]["replace"], "local")
        self.assertEqual(self.store.project(row["id"]), row)
        self.assertIsNone(self.store.project("p-nope"))

    def test_projects_list_newest_first_and_by_repository(self):
        first = self.create(["w-1"])
        second = self.create(["w-2"], repo="o/s")
        self.assertEqual([p["id"] for p in self.store.projects()], [second["id"], first["id"]])
        self.assertEqual([p["id"] for p in self.store.projects(repo="o/r")], [first["id"]])

    def test_an_epic_belongs_to_one_live_project(self):
        first = self.create(["w-1", "w-2"])
        with self.assertRaises(store_module.ProjectEpicTaken) as refused:
            self.create(["w-3", "w-2"])
        self.assertEqual((refused.exception.epic, refused.exception.project_id), ("w-2", first["id"]))
        self.assertEqual(len(self.store.projects()), 1)  # nothing half-written
        self.create(["w-2"], database="other")  # another database's w-2 is another bead
        releasing = self.store.release_project(first["id"])
        self.assertEqual((releasing["state"], releasing["labels"]), ("releasing", "pending"))
        with self.assertRaises(store_module.ProjectEpicTaken):
            self.create(["w-2"])  # held until its labels are off the epics
        self.assertTrue(self.store.set_project_labels(first["id"], [], wrote=("releasing", "inherit")))
        self.assertEqual(self.store.project(first["id"])["state"], "released")
        self.create(["w-2"])  # a released project's epics are free again
        self.assertIsNone(self.store.release_project("p-000000000000"))

    def test_label_results_and_usage_gate_are_recorded(self):
        row = self.create(["w-1", "w-2"])
        self.store.set_project_labels(row["id"], [{"epic": "w-2", "error": "bd timed out"}])
        got = self.store.project(row["id"])
        self.assertEqual((got["labels"], got["labels_failed"]), ("partial", [{"epic": "w-2", "error": "bd timed out"}]))
        self.store.set_project_labels(row["id"], [])
        self.assertEqual(self.store.project(row["id"])["labels"], "applied")
        self.assertTrue(self.store.set_project_past_gate(row["id"], "off"))
        got = self.store.project(row["id"])
        self.assertEqual((got["past_gate"], got["labels"]), ("off", "pending"))
        self.store.release_project(row["id"])
        self.assertFalse(self.store.set_project_past_gate(row["id"], "on"))  # only an active project
        self.assertEqual(self.store.project(row["id"])["past_gate"], "off")
        with self.assertRaises(ValueError):
            self.store.set_project_past_gate(row["id"], "maybe")

    def test_a_label_write_is_recorded_only_for_the_choices_it_wrote(self):
        row = self.create(["w-1"])
        self.store.set_project_past_gate(row["id"], "on")  # changed while an inherit write ran
        self.assertFalse(self.store.set_project_labels(row["id"], [], wrote=("active", "inherit")))
        self.assertEqual(self.store.project(row["id"])["labels"], "pending")
        self.assertTrue(self.store.set_project_labels(row["id"], [], wrote=("active", "on")))
        self.assertEqual(self.store.project(row["id"])["labels"], "applied")
        self.store.release_project(row["id"])
        self.assertFalse(self.store.set_project_labels(row["id"], [], wrote=("active", "on")))
        self.assertTrue(self.store.set_project_labels(row["id"], [{"epic": "w-1", "error": "x"}],
                                                      wrote=("releasing", "on")))
        self.assertEqual(self.store.project(row["id"])["state"], "releasing")  # still holds its epics

    def test_a_hand_off_moves_an_active_project_to_another_agent(self):
        row = self.create(["w-1", "w-2"], replace={"w-2": "local"})
        self.store.set_project_labels(row["id"], [])
        self.assertTrue(self.store.hand_off_project(row["id"], "codex"))
        got = self.store.project(row["id"])
        self.assertEqual((got["agent"], got["labels"]), ("codex", "pending"))
        # Each epic may still carry any agent the project had: the write takes it over.
        self.assertEqual({epic: mark["replace"] for epic, mark in got["epic_labels"].items()},
                         {"w-1": "claude", "w-2": "local claude"})
        self.assertFalse(self.store.set_project_labels(row["id"], [], wrote=("active", "inherit", "claude")))
        self.assertTrue(self.store.set_project_labels(row["id"], [], wrote=("active", "inherit", "codex")))
        self.store.hand_off_project(row["id"], "claude")
        self.assertEqual(self.store.project(row["id"])["epic_labels"]["w-1"]["replace"], "claude codex")
        self.store.release_project(row["id"])
        self.assertFalse(self.store.hand_off_project(row["id"], "local"))
        self.assertFalse(self.store.hand_off_project("p-000000000000", "local"))

    def test_held_beads_are_given_back_once_per_start_or_hand_off(self):
        row = self.create(["w-1"])
        self.assertEqual((row["unhold_pending"], row["unheld"], row["previous_agents"]), (True, [], []))
        self.store.record_project_unheld(row["id"], ["w-1.1"])
        got = self.store.project(row["id"])
        self.assertEqual((got["unhold_pending"], got["unheld"]), (False, ["w-1.1"]))
        self.store.hand_off_project(row["id"], "codex")
        got = self.store.project(row["id"])
        self.assertEqual((got["unhold_pending"], got["previous_agents"]), (True, ["claude"]))
        self.store.record_project_unheld(row["id"], ["w-1.1", "w-1.2"])
        self.assertEqual(self.store.project(row["id"])["unheld"], ["w-1.1", "w-1.2"])

    def test_existing_projects_owe_no_unhold_after_the_upgrade(self):
        import sqlite3
        path = Path(self.dir.name) / "old-projects.db"
        db = sqlite3.connect(path)
        db.executescript("""CREATE TABLE projects (
  id TEXT PRIMARY KEY, repo TEXT NOT NULL, database_name TEXT NOT NULL, agent TEXT NOT NULL,
  past_gate TEXT NOT NULL DEFAULT 'inherit', needs_approval INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'beads', state TEXT NOT NULL,
  labels TEXT NOT NULL DEFAULT 'pending', labels_failed_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE project_epics (
  project_id TEXT NOT NULL, database_name TEXT NOT NULL, epic_id TEXT NOT NULL, position INTEGER NOT NULL,
  replace_from TEXT, wrote_agent INTEGER NOT NULL DEFAULT 0, wrote_usage TEXT,
  PRIMARY KEY (project_id, epic_id));
INSERT INTO projects (id, repo, database_name, agent, state, created_at, updated_at)
  VALUES ('p-0123456789ab', 'o/r', 'watch', 'claude', 'active', 't', 't');
INSERT INTO project_epics (project_id, database_name, epic_id, position, wrote_agent) VALUES ('p-0123456789ab', 'watch', 'w-1', 0, 1);""")
        db.commit()
        db.close()
        upgraded = store_module.Store(path)
        old = upgraded.project("p-0123456789ab")
        self.assertEqual((old["unhold_pending"], old["unheld"], old["previous_agents"]), (False, [], []))
        self.assertEqual(old["epic_labels"]["w-1"]["pin"], None)  # written before pins were named: the agent's
        self.assertTrue(upgraded.create_project(repo="o/r", database="watch", epics=["w-2"], agent="claude",
                                                past_gate="inherit")["unhold_pending"])

    def test_a_planned_project_starts_with_its_planning_chat(self):
        row = self.store.create_planning_project(repo="o/r", database="watch", agent="claude", past_gate="on",
                                                 needs_approval=True, kind="concept", brief="A calculator")
        self.assertEqual({k: row[k] for k in ("source", "state", "epics", "brief", "spec", "breakdown",
                                              "plan_replies", "needs_approval", "past_gate")},
                         {"source": "concept", "state": "planning", "epics": [], "brief": "A calculator",
                          "spec": "", "breakdown": None, "plan_replies": [], "needs_approval": True,
                          "past_gate": "on"})
        thread = self.store.thread(row["planning_thread"])
        self.assertEqual({k: thread[k] for k in ("kind", "contact", "repo", "instruction", "state", "past_gate",
                                                 "project_id")},
                         {"kind": "direct", "contact": "claude", "repo": "o/r", "instruction": "A calculator",
                          "state": "queued", "past_gate": "on", "project_id": row["id"]})
        with self.assertRaises(ValueError):
            self.store.create_planning_project(repo="o/r", database="watch", agent="claude", past_gate="inherit",
                                               needs_approval=False, kind="beads", brief="x")

    def test_each_planning_turn_is_recorded_and_a_refused_breakdown_keeps_the_last_good_one(self):
        row = self.store.create_planning_project(repo="o/r", database="watch", agent="claude",
                                                 past_gate="inherit", needs_approval=False, kind="concept",
                                                 brief="A calculator")
        good = {"summary": "s", "questions": ["Which UI?"], "epics": []}
        self.assertTrue(self.store.record_project_plan(row["id"], breakdown=good, spec="# Spec", note="", turn=1))
        self.store.record_project_plan(row["id"], breakdown=None, spec=None, note="refused: loop", turn=2)
        got = self.store.project(row["id"])
        self.assertEqual((got["breakdown"], got["spec"]), (good, "# Spec"))
        self.assertEqual([(r["turn"], r["summary"], r["questions"], r["note"]) for r in got["plan_replies"]],
                         [(1, "s", ["Which UI?"], ""), (2, "", [], "refused: loop")])
        self.assertTrue(all(r["at"] for r in got["plan_replies"]))
        # A turn finishing after the project was released records nothing.
        self.store.release_project(row["id"])
        self.assertFalse(self.store.record_project_plan(row["id"], breakdown=good, spec=None, note="", turn=3))

    def test_a_planning_project_releases_at_once_and_its_gate_follows_the_chat(self):
        row = self.store.create_planning_project(repo="o/r", database="watch", agent="claude",
                                                 past_gate="inherit", needs_approval=False, kind="spec", brief="b")
        self.assertTrue(self.store.set_project_past_gate(row["id"], "off"))
        self.assertEqual(self.store.thread(row["planning_thread"])["past_gate"], "off")
        self.assertEqual(self.store.project(row["id"])["labels"], "pending")
        self.assertEqual(self.store.release_project(row["id"])["state"], "released")
        self.assertFalse(self.store.set_project_past_gate(row["id"], "on"))

    def planned(self, approval):
        row = self.store.create_planning_project(repo="o/r", database="watch", agent="claude", past_gate="inherit",
                                                 needs_approval=approval, kind="spec", brief="b")
        self.store.record_project_plan(row["id"], breakdown={"summary": "", "questions": [], "epics": [
            {"key": "core", "title": "C", "description": "d", "children": []}]}, spec=None, note="", turn=1)
        return row["id"]

    def test_created_beads_wait_for_approval_then_the_project_runs(self):
        pid = self.planned(True)
        self.assertTrue(self.store.start_creating(pid))
        self.assertFalse(self.store.start_creating(pid))  # already creating
        self.assertEqual(self.store.project(pid)["state"], "creating")
        failed = [{"epic": "lex", "error": "bd timed out"}]
        self.assertTrue(self.store.record_plan_beads(pid, {"beads": {"core": "w-1"}, "failed": failed, "kept": []},
                                                     epics=["w-1"]))
        row = self.store.project(pid)
        self.assertEqual((row["state"], row["labels"], row["labels_failed"], row["plan_beads"], row["epics"]),
                         ("creating", "partial", failed, {"core": "w-1"}, []))
        self.store.record_plan_beads(pid, {"beads": {"core": "w-1", "lex": "w-1.1"}, "failed": [], "kept": []},
                                     epics=["w-1"])
        row = self.store.project(pid)
        self.assertEqual((row["state"], row["labels"], row["epics"], row["plan_pending"], row["approved"]),
                         ("awaiting-approval", "applied", ["w-1"], True, False))
        self.assertTrue(self.store.approve_project(pid))
        row = self.store.project(pid)
        self.assertEqual((row["state"], row["labels"], row["approved"], row["unhold_pending"]),
                         ("active", "pending", True, True))
        self.store.record_plan_pending_cleared(pid)
        self.assertFalse(self.store.project(pid)["plan_pending"])
        self.assertFalse(self.store.approve_project(pid))

    def test_without_approval_the_created_project_runs_at_once(self):
        pid = self.planned(False)
        self.store.start_creating(pid)
        self.store.record_plan_beads(pid, {"beads": {"core": "w-1"}, "failed": [], "kept": []}, epics=["w-1"])
        row = self.store.project(pid)
        self.assertEqual((row["state"], row["labels"], row["plan_pending"], row["approved"]),
                         ("active", "pending", True, True))  # pending until its pins are on

    def test_a_revision_goes_back_to_planning_and_reconciles_its_epics(self):
        pid = self.planned(True)
        self.store.start_creating(pid)
        self.store.record_plan_beads(pid, {"beads": {"core": "w-1", "docs": "w-2"}, "failed": [], "kept": []},
                                     epics=["w-1", "w-2"])
        self.assertTrue(self.store.revise_project(pid))
        self.assertEqual(self.store.project(pid)["state"], "planning")
        self.store.start_creating(pid)
        kept = [{"key": "docs", "id": "w-2", "why": "it is claimed by fleet"}]
        self.store.record_plan_beads(pid, {"beads": {"core": "w-1", "app": "w-3", "docs": "w-2"}, "failed": [],
                                           "kept": kept}, epics=["w-1", "w-3", "w-2"])
        row = self.store.project(pid)
        self.assertEqual((row["epics"], row["plan_kept"]), (["w-1", "w-3", "w-2"], kept))
        self.store.revise_project(pid)
        self.store.start_creating(pid)
        self.store.record_plan_beads(pid, {"beads": {"core": "w-1"}, "failed": [], "kept": []}, epics=["w-1"])
        self.assertEqual(self.store.project(pid)["epics"], ["w-1"])

    def test_a_write_that_finishes_after_a_revise_or_release_still_records_its_beads(self):
        pid = self.planned(True)
        self.store.start_creating(pid)
        self.assertTrue(self.store.project(pid)["plan_pending"])  # beads may carry plan:pending from here on
        self.store.revise_project(pid)
        result = {"beads": {"core": "w-1"}, "failed": [], "kept": []}
        self.assertFalse(self.store.record_plan_beads(pid, result, epics=["w-1"]))
        row = self.store.project(pid)
        self.assertEqual((row["state"], row["plan_beads"], row["epics"]), ("planning", {"core": "w-1"}, []))

    def test_a_planning_project_that_may_have_written_beads_releases_through_releasing(self):
        pid = self.planned(True)
        self.store.start_creating(pid)
        self.store.revise_project(pid)  # before its write recorded anything
        self.assertEqual(self.store.release_project(pid)["state"], "releasing")
        never = self.planned(True)
        self.assertEqual(self.store.release_project(never)["state"], "released")

    def test_an_unapproved_project_releases_through_releasing(self):
        pid = self.planned(True)
        self.store.start_creating(pid)
        self.store.record_plan_beads(pid, {"beads": {"core": "w-1"}, "failed": [], "kept": []}, epics=["w-1"])
        self.assertEqual(self.store.release_project(pid)["state"], "releasing")
        self.assertFalse(self.store.revise_project(pid))

    def test_what_a_write_added_is_recorded_per_epic(self):
        row = self.create(["w-1", "w-2"], replace={"w-2": "local"})
        self.store.record_project_epic_labels(row["id"], {"w-1": {"agent": True, "usage": "usage:gated"}})
        got = self.store.project(row["id"])["epic_labels"]
        self.assertEqual(got, {"w-1": {"replace": None, "agent": True, "usage": "usage:gated", "pin": None},
                               "w-2": {"replace": "local", "agent": False, "usage": None, "pin": None}})


class TrackRecordStoreTests(unittest.TestCase):
    """vap-ec0r.6: each fleet pull request's risk and how the owner treated it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "v.db")

    def report(self, number, **fields):
        return {"repo": "O/R", "number": number, "merged": True, "owner_commits": False,
                "changes_requested": False, "closed_by_fleet": False,
                "opened_at": "2026-10-01T10:00:00Z", "closed_at": "2026-10-01T11:00:00Z",
                "lines_changed": 40, "evidence": True, "risk": "low", **fields}

    def test_vapula_notes_a_pull_and_the_scanner_settles_it(self):
        self.store.note_fleet_pull("O/R", 7, source="vapula-direct", work_ref="t1", risk="medium",
                                   tier="frontier", model="m1", agent="claude", fleet_sha="abc")
        self.assertEqual(self.store.fleet_pulls_to_settle("o/r"),
                         {"settled": [], "open": {7: {"fleet_sha": "abc", "fleet_shas": ["abc"], "source": "vapula-direct"}}})
        # Each push Vapula notes joins the shas it pushed, so a later owner commit is told apart.
        self.store.note_fleet_pull("o/r", 7, source="vapula-direct", work_ref="t1", risk="medium",
                                   tier="frontier", model="m1", agent="claude", fleet_sha="abd")
        self.store.note_fleet_pull("o/r", 7, source="vapula-direct", work_ref="t1", risk="medium",
                                   tier="frontier", model="m1", agent="claude", fleet_sha="abd")
        self.assertEqual(self.store.fleet_pulls_to_settle("o/r")["open"][7],
                         {"fleet_sha": "abd", "fleet_shas": ["abc", "abd"], "source": "vapula-direct"})
        self.assertEqual(self.store.settle_fleet_pull(self.report(7, risk="unrated")), "recorded")
        row = self.store.fleet_pull("o/r", 7)
        self.assertEqual((row["outcome"], row["risk"], row["tier"], row["merge_seconds"], row["evidence"]),
                         ("merged_unchanged", "medium", "frontier", 3600, 1))
        self.assertEqual(self.store.fleet_pulls_to_settle("o/r"), {"settled": [7], "open": {}})
        # Settled once: a later report never rewrites it, and a later note never reopens it.
        self.assertEqual(self.store.settle_fleet_pull(self.report(7, merged=False)), "already")
        self.store.note_fleet_pull("o/r", 7, source="vapula-direct", fleet_sha="def")
        self.assertEqual(self.store.fleet_pull("o/r", 7)["outcome"], "merged_unchanged")

    def test_a_scanner_pull_is_created_from_its_report(self):
        self.assertEqual(self.store.settle_fleet_pull(self.report(8)), "unknown")
        made = self.report(8, source="fleet-bead", work_ref="vap-1", tier="local", model="qwen",
                           agent="local", fleet_sha="c1", owner_commits=True)
        self.assertEqual(self.store.settle_fleet_pull(made), "recorded")
        row = self.store.fleet_pull("o/r", 8)
        self.assertEqual((row["outcome"], row["source"], row["fleet_sha"]), ("merged_owner_commits", "fleet-bead", "c1"))

    def test_outcomes_follow_their_precedence(self):
        cases = {
            1: ({"owner_commits": True, "changes_requested": True}, "merged_owner_commits"),
            2: ({"changes_requested": True}, "changes_requested"),
            3: ({}, "merged_unchanged"),
            4: ({"merged": False, "changes_requested": True}, "closed_unmerged"),
            5: ({"merged": False, "closed_by_fleet": True, "changes_requested": True}, "changes_requested"),
            6: ({"merged": False, "closed_by_fleet": True}, "withdrawn"),
        }
        for number, (fields, outcome) in cases.items():
            self.store.note_fleet_pull("o/r", number, source="vapula-team", fleet_sha="s")
            self.store.settle_fleet_pull(self.report(number, **fields))
            row = self.store.fleet_pull("o/r", number)
            self.assertEqual(row["outcome"], outcome, number)
            self.assertEqual(row["merge_seconds"], 3600 if number <= 3 else None, number)

    def test_bad_reports_are_refused(self):
        for bad in ({"number": 0}, {"risk": "huge"}, {"merged": "yes"}, {"repo": "nope"},
                    {"lines_changed": "many"}, {"closed_at": 5}):
            with self.assertRaises(ValueError, msg=bad):
                self.store.settle_fleet_pull({**self.report(9), **bad})

    def test_summary_counts_and_rates_per_risk_tier_and_model(self):
        rows = [(1, "low", "local", "qwen", {}), (2, "low", "local", "qwen", {"owner_commits": True}),
                (3, "high", "frontier", "opus", {"merged": False}),
                (4, "high", "frontier", "opus", {"merged": False, "closed_by_fleet": True})]
        for number, risk, tier, model, fields in rows:
            self.store.note_fleet_pull("o/r", number, source="vapula-direct", risk=risk, tier=tier,
                                       model=model, fleet_sha="s")
            self.store.settle_fleet_pull(self.report(number, risk="unrated", evidence=number == 1, **fields))
        self.store.note_fleet_pull("o/r", 5, source="vapula-direct", risk="low", fleet_sha="s")
        summary = self.store.track_record()
        self.assertEqual((summary["settled"], summary["open"]), (4, 1))
        low = next(g for g in summary["by_risk"] if g["key"] == "low")
        self.assertEqual((low["total"], low["merged_unchanged"], low["merged_owner_commits"],
                          low["unchanged_rate"], low["evidence_rate"], low["median_merge_seconds"],
                          low["median_lines"]), (2, 1, 1, 0.5, 0.5, 3600, 40))
        high = next(g for g in summary["by_risk"] if g["key"] == "high")
        # A pull request the fleet withdrew is counted but never judged.
        self.assertEqual((high["total"], high["withdrawn"], high["closed_unmerged"], high["unchanged_rate"],
                          high["median_merge_seconds"]), (2, 1, 1, 0.0, None))
        self.assertEqual([g["key"] for g in summary["by_risk"]], ["low", "high"])
        self.assertEqual([g["key"] for g in summary["by_tier"]], ["frontier", "local"])
        self.assertEqual([g["key"] for g in summary["by_model"]], ["opus", "qwen"])

    def test_an_older_database_gains_the_table(self):
        path = Path(self.dir.name) / "old.db"
        with sqlite3.connect(path) as db:
            db.executescript(SCHEMA_WITHOUT_BEADS)
        Store(path).note_fleet_pull("o/r", 1, source="vapula-direct", fleet_sha="s")
        self.assertEqual(Store(path).fleet_pulls_to_settle("o/r")["open"], {1: {"fleet_sha": "s", "fleet_shas": ["s"], "source": "vapula-direct"}})
