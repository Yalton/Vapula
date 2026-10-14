"""Owner Stop reaches the team runner through the HTTP API and survives cleanup failures."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from messenger import server
from team_fixture import TeamCase, piece


class TeamStopTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.app = server.App(self.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                              settings_path=self.root / "fleet.json")
        self.app.sessions.add("stop-test")
        self.headers = {"Cookie": "fm_session=stop-test", "Content-Type": "application/json"}

    def stop(self):
        status, _, raw = self.app.handle("POST", f"/api/threads/{self.job}/stop", self.headers, b"{}")
        return status, json.loads(raw)

    def test_stop_a_queued_team_job_is_terminal_and_idempotent(self):
        self.assertEqual(self.stop()[0], 200)
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.stop()[0], 200)
        self.eng.team.tick()
        self.assertEqual(self.store.attempts(self.job), [])
        self.assertEqual(self.app.handle("POST", f"/api/threads/{self.job}/retry", self.headers, b"{}")[0], 409)

    def test_stop_a_live_lead_quiesces_it_and_never_relaunches(self):
        self.tick()
        attempt = self.live("lead")
        self.assertIsNotNone(attempt)
        self.assertEqual(self.stop()[0], 200)
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "cancelled")
        self.assertIsNone(self.live("lead"))
        before = self.launch.call_count
        self.eng.team.tick()
        self.eng.team.recover()
        self.assertEqual(self.launch.call_count, before)

    def test_stop_closes_open_piece_pr_and_preserves_merged_work(self):
        self.store.add_pieces(self.job, [piece("p1"), piece("p2")])
        self.store.update_piece(self.job, "p1", state="merged")
        self.store.update_piece(self.job, "p2", state="awaiting-ci", pr_number=7, pr_url="https://g/o/r/pulls/7")
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": False}]
        self.assertEqual(self.stop()[0], 200)
        self.assertEqual({p["id"]: p["state"] for p in self.store.pieces(self.job)},
                         {"p1": "merged", "p2": "cancelled"})
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.thread()["state"], "stopped")

    def test_stop_discovers_pr_created_before_lost_reply(self):
        self.store.add_pieces(self.job, [piece("p1")])
        self.store.update_piece(self.job, "p1", state="publishing", branch=f"team/{self.job}-p1")
        self.git.pull_for_branch.return_value = {
            "number": 9, "html_url": "https://g/o/r/pulls/9", "state": "open", "merged": False,
            "head": {"ref": f"team/{self.job}-p1"}}
        self.git.pull.side_effect = [{"state": "open", "merged": False},
                                     {"state": "closed", "merged": False}]
        self.assertEqual(self.stop()[0], 200)
        self.git.close_pull.assert_called_once_with(
            "o/r", 9, f"Fleet Messenger job {self.job} was stopped by its owner.")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "cancelled")
        self.assertEqual(self.thread()["state"], "stopped")

    def test_failed_cleanup_stays_stopping_and_retries_after_restart(self):
        self.tick()
        attempt = self.live("lead")
        with patch.object(self.eng, "_quiesce_attempt", side_effect=RuntimeError("Docker unavailable")):
            status, body = self.stop()
        self.assertEqual(status, 503)
        self.assertEqual(self.thread()["state"], "stopping")
        self.assertNotIn("stopped", body.get("state", ""))
        before = self.launch.call_count
        self.eng.team.recover()
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "cancelled")
        self.assertEqual(self.launch.call_count, before)
