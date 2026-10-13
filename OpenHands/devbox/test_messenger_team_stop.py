"""Owner cancellation of team jobs through the real Store and TeamRunner."""

from __future__ import annotations

import unittest
import sqlite3
from threading import Event, Thread
from unittest.mock import patch

from messenger.store import Store, now
from team_fixture import TeamCase, piece


class StopTests(TeamCase):
    def setUp(self):
        super().setUp()
        state = patch("fleet.isolation.container_state", return_value="")
        state.start()
        self.addCleanup(state.stop)

    def test_queued_stop_is_terminal_and_idempotent(self):
        self.eng.stop(self.job)
        self.eng.stop(self.job)
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.attempts(self.job), [])
        self.assertEqual(self.store.checkpoints(self.job), [])
        self.assertEqual(self.launch.call_count, 0)
        self.assertEqual(self.store.open_team(), [])

    def test_running_lead_and_builders_stop_without_relaunch(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        active = self.store.live_attempts(self.job)
        self.assertEqual({a["role"] for a in active}, {"builder"})
        names = {a["container"] for a in active}
        launched = self.launch.call_count
        with patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.stop(self.job)
        self.assertTrue(names <= {c.args[0] for c in stop.call_args_list})
        self.assertTrue(all(c.kwargs.get("require_revoke") for c in stop.call_args_list))
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.assertEqual({p["state"] for p in self.store.pieces(self.job)}, {"cancelled"})
        self.assertEqual(self.thread()["state"], "stopped")
        self.eng.tick()
        self.assertEqual(self.launch.call_count, launched)

    def test_every_live_team_role_is_stopped(self):
        names = set()
        for role in ("lead", "builder", "piece-review", "final-review"):
            name = f"fleet-direct-{role}"
            names.add(name)
            aid = self.store.new_attempt(self.job, "team/x", str(self.root / role), "codex",
                                         role=role, piece_id="p1" if role in {"builder", "piece-review"} else "")
            self.store.update_attempt(aid, container=name, runtime="openhands", status="RUNNING")
        self.store.set_state(self.job, "running")
        with patch("fleet.launch.stop_and_revoke") as stopped:
            self.eng.stop(self.job)
        self.assertEqual({c.args[0] for c in stopped.call_args_list}, names)
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.assertEqual(self.thread()["state"], "stopped")

    def test_needs_you_stop_drains_parked_lead_and_cannot_resume(self):
        self.tick()
        lead = self.live("lead")
        self.store.set_state(self.job, "needs-you", "waiting for owner")
        with patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.stop(self.job)
        self.assertIn(lead["container"], [c.args[0] for c in stop.call_args_list])
        self.eng.retry(self.job)
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.live_attempts(self.job), [])
        with self.assertRaisesRegex(PermissionError, "finished"):
            self.eng.post_message(self.job, "continue")

    def test_open_piece_pull_is_closed_and_history_is_retained(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        before = self.store.piece(self.job, "p1")
        self.assertEqual(before["state"], "awaiting-ci")
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": False}]
        self.eng.stop(self.job)
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "cancelled")
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "closed")
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.piece(self.job, "p1")["pr_number"], before["pr_number"])

    def test_piece_merged_during_stop_is_preserved(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "closed", "merged": True}
        self.eng.stop(self.job)
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "merged")
        self.git.close_pull.assert_not_called()

    def test_failed_pr_closure_fences_job_until_retry_succeeds(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": False}
        self.git.close_pull.side_effect = RuntimeError("Gitea down")
        with self.assertRaisesRegex(RuntimeError, "Gitea down"):
            self.eng.stop(self.job)
        self.assertEqual(self.thread()["state"], "stopping")
        launched = self.launch.call_count
        self.git.close_pull.side_effect = None
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": False}]
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "closed")
        self.assertEqual(self.launch.call_count, launched)

    def test_failed_worker_cleanup_is_fenced_and_retried_by_tick(self):
        self.tick()
        lead = self.live("lead")
        with patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("Docker down")):
            with self.assertRaisesRegex(RuntimeError, "Docker down"):
                self.eng.stop(self.job)
        self.assertEqual(self.thread()["state"], "stopping")
        self.assertIsNone(self.store.attempt(lead["id"])["finished_at"])
        launched = self.launch.call_count
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.launch.call_count, launched)

    def test_stop_revokes_every_team_token(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        hashes = [a["team_token_hash"] for a in self.store.live_attempts(self.job)]
        self.assertEqual(len(hashes), 2)
        self.assertTrue(all(hashes))
        self.eng.stop(self.job)
        self.assertEqual({a["team_token_hash"] for a in self.store.attempts(self.job)}, {""})

    def test_a_stop_whose_cleanup_fails_still_revokes_the_token(self):
        self.tick()
        lead = self.live("lead")
        with patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("Docker down")):
            with self.assertRaisesRegex(RuntimeError, "Docker down"):
                self.eng.stop(self.job)
        live = self.store.attempt(lead["id"])
        self.assertIsNone(live["finished_at"])  # the worker may still run, but its token is gone
        self.assertEqual(live["team_token_hash"], "")
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")

    def test_a_cancelled_piece_whose_stop_fails_still_revokes_the_token(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        self.assertNotEqual(builder["team_token_hash"], "")
        with patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("Docker down")):
            with self.assertRaisesRegex(RuntimeError, "Docker down"):
                self.eng.team._stop_live(self.thread(), lambda a: a["id"] == builder["id"], "not needed")
        live = self.store.attempt(builder["id"])
        self.assertIsNone(live["finished_at"])
        self.assertEqual(live["team_token_hash"], "")

    def test_a_job_that_ended_winds_its_workers_down_and_revokes_their_tokens(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        builder = self.live("builder", "p1")
        self.store.set_state(self.job, "failed", "gave up")
        self.eng.tick()
        self.assertIsNotNone(self.store.attempt(builder["id"])["finished_at"])
        self.assertEqual(self.store.attempt(builder["id"])["team_token_hash"], "")

    def test_failed_launch_leftover_is_stopped_before_completion(self):
        attempt = self.store.new_attempt(self.job, "team/x", str(self.root / "leftover"), "codex",
                                         role="builder", piece_id="p1")
        self.store.update_attempt(attempt, container="fleet-direct-leftover", status="launch-failed",
                                  finished_at=now())
        with patch("fleet.isolation.container_state", return_value="running"), \
             patch("fleet.launch.stop_and_revoke", side_effect=RuntimeError("Docker down")):
            with self.assertRaisesRegex(RuntimeError, "Docker down"):
                self.eng.stop(self.job)
        self.assertEqual(self.thread()["state"], "stopping")
        self.assertEqual(self.store.attempt(attempt)["cleanup_done"], 0)
        with patch("fleet.isolation.container_state", return_value="running"):
            self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.attempt(attempt)["cleanup_done"], 1)

    def test_failed_old_worker_does_not_block_other_workers_or_pulls(self):
        old = self.store.new_attempt(self.job, "team/old", str(self.root / "old"), "codex", role="lead")
        live = self.store.new_attempt(self.job, "team/live", str(self.root / "live"), "codex", role="builder")
        self.store.update_attempt(old, container="fleet-direct-old", finished_at=now())
        self.store.update_attempt(live, container="fleet-direct-live")
        self.store.add_pieces(self.job, [piece("p1")])
        self.store.update_piece(self.job, "p1", state="awaiting-ci", pr_number=1,
                                pr_url="https://g/o/r/pulls/1")
        self.store.record_pull(self.job, 0, 1, "https://g/o/r/pulls/1", repo="o/r")
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": False}]

        def stop(name, **kwargs):
            if name == "fleet-direct-old":
                raise RuntimeError("grant unavailable")

        with patch("fleet.launch.stop_and_revoke", side_effect=stop) as stopped:
            with self.assertRaisesRegex(RuntimeError, "grant unavailable"):
                self.eng.stop(self.job)
        self.assertEqual([call.args[0] for call in stopped.call_args_list],
                         ["fleet-direct-old", "fleet-direct-live"])
        self.assertEqual(self.store.attempt(live)["cleanup_done"], 1)
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "cancelled")
        self.assertEqual(self.thread()["state"], "stopping")
        self.git.pull.side_effect = None
        self.git.pull.return_value = {"state": "closed", "merged": False}
        self.eng.tick()
        self.assertEqual(self.thread()["state"], "stopped")

    def test_owner_message_and_retry_cannot_cross_stop_fence(self):
        self.store.set_state(self.job, "needs-you")
        entered, proceed = Event(), Event()
        original = self.store.add_team_message

        def delayed(tid, text):
            entered.set()
            proceed.wait(5)
            return original(tid, text)

        result = []
        with patch.object(self.store, "add_team_message", side_effect=delayed):
            sender = Thread(target=lambda: result.append(self._post_after_stop()))
            sender.start()
            self.assertTrue(entered.wait(5))
            self.eng.stop(self.job)
            proceed.set()
            sender.join(5)
        self.assertEqual(result, ["rejected"])
        self.assertEqual(self.store.messages(self.job), [])
        self.assertFalse(self.store.request_team_retry(self.job))
        self.assertEqual(self.store.checkpoints(self.job), [])

    def _post_after_stop(self):
        try:
            self.eng.post_message(self.job, "continue")
        except PermissionError:
            return "rejected"
        return "accepted"

    def test_same_pr_number_in_two_repositories_keeps_both_histories(self):
        self.store.add_pieces(self.job, [piece("a", "o/r"), piece("b", "o/kit")])
        self.store.update_piece(self.job, "a", state="merged", pr_number=1, pr_url="https://g/o/r/pulls/1")
        self.store.update_piece(self.job, "b", state="awaiting-ci", pr_number=1,
                                pr_url="https://g/o/kit/pulls/1")
        self.store.record_pull(self.job, 0, 1, "https://g/o/r/pulls/1", state="merged", repo="o/r")
        self.store.record_pull(self.job, 0, 1, "https://g/o/kit/pulls/1", repo="o/kit")
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": False}]
        self.eng.stop(self.job)
        history = {p["pr_url"]: p["state"] for p in self.store.pulls(self.job)}
        self.assertEqual(history, {"https://g/o/r/pulls/1": "merged",
                                   "https://g/o/kit/pulls/1": "closed"})

    def test_merge_between_pull_reads_preserves_piece(self):
        self.store.add_pieces(self.job, [piece("p1")])
        self.store.update_piece(self.job, "p1", state="awaiting-ci", pr_number=1,
                                pr_url="https://g/o/r/pulls/1")
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": True}]
        self.eng.stop(self.job)
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "merged")

    def test_legacy_pull_history_survives_repository_key_migration(self):
        url = "https://g/o/kit/pulls/7"
        self.store.add_pieces(self.job, [piece("p1", "o/kit")])
        self.store.update_piece(self.job, "p1", state="awaiting-ci", pr_number=8,
                                pr_url="https://g/o/kit/pulls/8")
        self.store.record_pull(self.job, 0, 7, url, state="closed", repo="o/kit")
        with sqlite3.connect(self.store.path) as db:
            db.execute("ALTER TABLE pulls RENAME TO pulls_new")
            db.execute("CREATE TABLE pulls (thread_id TEXT NOT NULL, series INTEGER NOT NULL, "
                       "pr_number INTEGER NOT NULL, pr_url TEXT NOT NULL DEFAULT '', "
                       "state TEXT NOT NULL DEFAULT 'open', PRIMARY KEY (thread_id, pr_number))")
            db.execute("INSERT INTO pulls SELECT thread_id, series, pr_number, pr_url, state FROM pulls_new")
            db.execute("DROP TABLE pulls_new")
        upgraded = Store(self.store.path)
        with sqlite3.connect(self.store.path) as db:
            self.assertEqual(db.execute("SELECT repo, state FROM pulls WHERE thread_id=?", (self.job,)).fetchone(),
                             ("o/kit", "closed"))
        upgraded.record_pull(self.job, 0, 7, "https://g/o/r/pulls/7", repo="o/r")
        self.assertEqual({p["pr_url"]: p["state"] for p in upgraded.pulls(self.job)},
                         {url: "closed", "https://g/o/r/pulls/7": "open"})
        Store(self.store.path)
        self.assertEqual(len(upgraded.pulls(self.job)), 2)

    def test_change_team_guard_rejects_mutation_after_stop(self):
        self.eng.stop(self.job)
        with self.assertRaisesRegex(PermissionError, "finished"):
            self.store.change_team(self.job, {"lead": "local"}, ["o/kit"])
        self.assertEqual(self.store.checkpoints(self.job), [])


if __name__ == "__main__":
    unittest.main()
