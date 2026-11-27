"""Deleting finished ticket threads and team jobs (vap-16so)."""
import sqlite3
from datetime import datetime, timedelta
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vapula.store import Store
from team_fixture import TeamCase, piece

TEAM_TABLES = ("attempts", "messages", "events", "pieces", "reviews", "epics", "agent_messages",
               "team_tool_calls", "team_specs")


def count(store, table, thread_id):
    with sqlite3.connect(store.path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?", (thread_id,)).fetchone()[0]


class TicketDeleteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")

    def upsert(self, started_at="2026-10-14T13:50:00+00:00", stopped_at="2026-10-14T14:10:00+00:00"):
        return self.store.upsert_ticket("t-fleet-a", contact_tier="local", repo="o/r", title="#6 upkeep",
                                        issue=6, container="fleet-a", started_at=started_at,
                                        stopped_at=stopped_at)

    def test_finished_ticket_is_deleted_with_its_events(self):
        self.upsert()
        self.store.add_events("t-fleet-a", [{"id": "e1", "type": "text"}])
        self.store.delete_thread("t-fleet-a")
        self.assertIsNone(self.store.thread("t-fleet-a"))
        self.assertEqual(count(self.store, "events", "t-fleet-a"), 0)

    def test_running_ticket_cannot_be_deleted(self):
        self.upsert(stopped_at=None)
        with self.assertRaisesRegex(ValueError, "still running"):
            self.store.delete_thread("t-fleet-a")
        self.assertIsNotNone(self.store.thread("t-fleet-a"))

    def test_registry_sync_does_not_recreate_a_deleted_ticket(self):
        self.upsert()
        self.store.delete_thread("t-fleet-a")
        self.assertFalse(self.upsert())
        self.assertIsNone(self.store.thread("t-fleet-a"))
        self.assertEqual(self.store.add_events("t-fleet-a", [{"id": "prompt", "type": "text"}]), 0)

    def test_a_rerun_in_the_same_container_stays_deleted(self):
        # The second run reuses the row; its tombstone must carry the second run's start.
        self.upsert()
        second = "2026-10-15T09:00:00+00:00"
        self.upsert(started_at=second, stopped_at=None)
        self.upsert(started_at=second, stopped_at="2026-10-15T09:30:00+00:00")
        self.store.delete_thread("t-fleet-a")
        self.assertFalse(self.upsert(started_at=second, stopped_at="2026-10-15T09:30:00+00:00"))
        self.assertIsNone(self.store.thread("t-fleet-a"))

    def test_a_new_run_in_the_same_container_name_still_shows(self):
        self.upsert()
        self.store.delete_thread("t-fleet-a")
        self.assertTrue(self.upsert(started_at="2026-10-15T09:00:00+00:00", stopped_at=None))
        self.assertEqual(self.store.thread("t-fleet-a")["state"], "running")


class TeamDeleteTests(TeamCase):
    def finish_job(self, state="merged"):
        for attempt in self.store.live_attempts(self.job):
            self.store.update_attempt(attempt["id"], finished_at="2026-10-14T00:00:00+00:00", status="FINISHED")
        self.store.set_state(self.job, state)

    def seed(self):
        self.store.add_pieces(self.job, [piece("p1")])
        aid = self.store.new_attempt(self.job, "team/p1", str(self.root / "ws" / f"{self.job}-p1-build1"),
                                     "local", piece_id="p1", role="builder", agent="local")
        self.store.update_attempt(aid, finished_at="2026-10-14T00:00:00+00:00", status="FINISHED")
        self.store.update_piece(self.job, "p1", state="merged")
        self.store.add_events(self.job, [{"id": "e1", "type": "text"}], piece_id="p1", role="builder")
        with sqlite3.connect(self.store.path) as db:
            db.execute("INSERT INTO team_specs (thread_id, docs_json) VALUES (?, '[]')", (self.job,))

    def test_finished_team_job_is_deleted_with_all_records_and_workspaces(self):
        self.seed()
        self.finish_job()
        ws = self.root / "ws"
        mine = [ws / f"{self.job}-lead1", ws / f"{self.job}-p1-build1", ws / f"{self.job}-p1-build1-controller"]
        for path in mine:
            path.mkdir(parents=True, exist_ok=True)
            (path / "f.txt").write_text("x")
        (ws / f"{self.job}-p1-build1.claude-state").mkdir()
        other = ws / "j-otherjob-lead1"
        other.mkdir()
        self.eng.delete(self.job)
        self.assertIsNone(self.store.thread(self.job))
        for table in TEAM_TABLES:
            self.assertEqual(count(self.store, table, self.job), 0, table)
        for path in mine:
            self.assertFalse(path.exists(), path)
        self.assertFalse((ws / f"{self.job}-p1-build1.claude-state").exists())
        self.assertTrue(other.exists())
        self.git.close_pull.assert_not_called()

    def test_checkouts_of_a_team_job_ended_over_a_week_ago_are_removed_and_the_job_kept(self):
        self.seed()
        self.finish_job()
        ws = self.root / "ws"
        mine = [ws / f"{self.job}-lead1", ws / f"{self.job}-p1-build1", ws / f"{self.job}-p1-build1-controller"]
        for path in mine:
            path.mkdir(parents=True, exist_ok=True)
        other = ws / "j-otherjob-lead1"
        other.mkdir()
        week_later = datetime.fromisoformat(self.store.thread(self.job)["updated_at"]) + timedelta(days=8)
        self.eng.clock = week_later.timestamp
        self.assertEqual(self.eng.prune_workspaces(), [self.job])
        for path in mine:
            self.assertFalse(path.exists(), path)
        self.assertTrue(other.exists())
        self.assertEqual(self.store.thread(self.job)["state"], "merged")
        self.assertEqual(count(self.store, "pieces", self.job), 1)

    def test_a_stopped_team_job_prunes_its_checkouts_after_grace_period(self):
        self.finish_job("stopped")
        lead = self.root / "ws" / f"{self.job}-lead1"
        lead.mkdir(parents=True)
        within = datetime.fromisoformat(self.store.thread(self.job)["updated_at"]) + timedelta(hours=12)
        self.eng.clock = within.timestamp
        self.assertEqual(self.eng.prune_workspaces(), [])
        self.assertTrue(lead.exists())
        later = datetime.fromisoformat(self.store.thread(self.job)["updated_at"]) + timedelta(days=2)
        self.eng.clock = later.timestamp
        self.assertEqual(self.eng.prune_workspaces(), [self.job])
        self.assertFalse(lead.exists())

    def set_thread(self, **fields):
        with sqlite3.connect(self.store.path) as db:
            for key, value in fields.items():
                db.execute(f"UPDATE threads SET {key} = ? WHERE id = ?", (value, self.job))

    def test_pending_follow_through_blocks_delete(self):
        # Work the controller still owes after a job ends must not be dropped silently.
        cases = (("review pull requests", {"review_pull": "pending"}),
                 ("beads", {"bd_parent": "vap-x1", "bd_closed": 0}))
        for word, fields in cases:
            with self.subTest(word=word):
                self.store.set_state(self.job, "merged")
                self.set_thread(**fields)
                with self.assertRaisesRegex(ValueError, word):
                    self.eng.delete(self.job)
                self.set_thread(review_pull="", bd_parent="", bd_closed=0)
        with sqlite3.connect(self.store.path) as db:
            db.execute("INSERT INTO callbacks (event_id, thread_id, client, url, event, snapshot, next_at,"
                       " first_at, created_at) VALUES ('ev1', ?, 'c', 'http://cb', 'done', '{}', 0, 0, 'now')",
                       (self.job,))
        with self.assertRaisesRegex(ValueError, "callback"):
            self.eng.delete(self.job)
        self.assertIsNotNone(self.store.thread(self.job))

    def test_delete_forgets_the_jobs_in_memory_state(self):
        self.store.set_state(self.job, "merged")
        self.eng.team._repeating[self.job] = "boom"
        self.eng.team._status_refusals[(self.job, "p1", "abc")] = 1
        self.eng.team._status_refusals[("j-other", "p1", "abc")] = 1
        self.eng._unmergeable[f"{self.job}/p1"] = ("abc", 0)
        self.eng.delete(self.job)
        self.assertNotIn(self.job, self.eng.team._repeating)
        self.assertEqual(list(self.eng.team._status_refusals), [("j-other", "p1", "abc")])
        self.assertNotIn(f"{self.job}/p1", self.eng._unmergeable)

    def test_a_busy_verification_in_any_job_checkout_blocks_delete(self):
        self.store.set_state(self.job, "merged")
        trusted = self.root / "ws" / f"{self.job}-p1-review1-controller"
        trusted.mkdir(parents=True)
        with patch.object(self.eng.verifications, "busy", side_effect=lambda path: str(path) == str(trusted)):
            with self.assertRaisesRegex(ValueError, "verification"):
                self.eng.delete(self.job)
        self.assertTrue(trusted.exists())

    def test_team_delete_checks_containers_in_one_docker_call(self):
        # A long job has a hundred attempts; one inspect each held the engine lock ~10s.
        for n in range(30):
            aid = self.store.new_attempt(self.job, f"team/p{n}", str(self.root / "ws" / f"{self.job}-p{n}-build1"),
                                         "local", piece_id=f"p{n}", role="builder", agent="local")
            self.store.update_attempt(aid, container=f"fleet-team-{n}", runtime="opencode-worker",
                                      finished_at="2026-10-14T00:00:00+00:00", status="FINISHED")
        self.store.set_state(self.job, "stopped")
        with patch("vapula.engine.isolation.container_states", return_value={}) as states, \
                patch("vapula.engine.isolation.container_state") as one:
            self.eng.delete(self.job)
        self.assertEqual(states.call_count, 1)
        one.assert_not_called()
        self.assertIsNone(self.store.thread(self.job))

    def test_a_running_container_found_by_the_listing_is_still_stopped(self):
        aid = self.store.new_attempt(self.job, "team/p1", str(self.root / "ws" / f"{self.job}-p1-build1"),
                                     "local", piece_id="p1", role="builder", agent="local")
        self.store.update_attempt(aid, container="fleet-team-live", runtime="opencode-worker",
                                  finished_at="2026-10-14T00:00:00+00:00", status="FINISHED")
        self.store.set_state(self.job, "stopped")
        with patch("vapula.engine.isolation.container_states",
                   return_value={"fleet-team-live": "running"}), \
                patch("vapula.engine.isolation.stop_worker") as stop, \
                patch("vapula.engine.launch.stop_and_revoke",
                      side_effect=lambda name, stop, require_revoke: stop(name)):
            self.eng.delete(self.job)
        stop.assert_called_once_with("fleet-team-live")

    def test_every_final_state_is_deletable(self):
        for state in ("merged", "failed", "stopped"):
            with self.subTest(state=state):
                job = self.store.create_team("o/r", f"job {state}", {"lead": "local"}, ["o/r"])
                self.store.set_state(job, state)
                self.eng.delete(job)
                self.assertIsNone(self.store.thread(job))

    def test_open_team_job_cannot_be_deleted(self):
        for state in ("running", "needs-you", "stopping"):
            with self.subTest(state=state):
                self.store.set_state(self.job, state)
                with self.assertRaisesRegex(ValueError, "stop"):
                    self.eng.delete(self.job)
                self.assertIsNotNone(self.store.thread(self.job))

    def test_ended_team_job_still_winding_down_cannot_be_deleted(self):
        self.store.add_pieces(self.job, [piece("p1")])
        self.store.update_piece(self.job, "p1", state="building")
        self.store.set_state(self.job, "failed")
        with self.assertRaisesRegex(ValueError, "still"):
            self.eng.delete(self.job)
        self.assertIsNotNone(self.store.thread(self.job))

    def test_team_job_with_a_live_worker_cannot_be_deleted(self):
        self.store.new_attempt(self.job, "team/lead", str(self.root / "ws" / f"{self.job}-lead1"), "local",
                               role="lead", agent="local")
        self.store.set_state(self.job, "stopped")
        with self.assertRaisesRegex(ValueError, "still running"):
            self.eng.delete(self.job)
        self.assertIsNotNone(self.store.thread(self.job))


class TicketEngineDeleteTests(TeamCase):
    def test_engine_deletes_a_finished_ticket_without_touching_workspaces(self):
        self.store.upsert_ticket("t-fleet-a", contact_tier="local", repo="o/r", title="t", issue=1,
                                 container="fleet-a", started_at="2026-10-14T13:50:00+00:00",
                                 stopped_at="2026-10-14T14:10:00+00:00")
        keep = self.root / "ws" / "t-fleet-a-something"
        keep.mkdir(parents=True)
        self.eng.delete("t-fleet-a")
        self.assertIsNone(self.store.thread("t-fleet-a"))
        self.assertTrue(keep.exists())


if __name__ == "__main__":
    unittest.main()
