import contextlib
import io
import unittest
from unittest.mock import patch

from messenger import engine
from team_fixture import TeamCase, piece


class RecoveryTests(TeamCase):
    def restart(self):
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                 token="T")
        self.eng.recover()

    def test_live_workers_are_found_again_and_merged_pieces_are_never_redone(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.store.update_piece(self.job, "p2", state="merged")
        builder = self.live("builder", "p1")
        self.restart()
        self.assertEqual(self.live("builder", "p1")["id"], builder["id"])
        self.finish("builder", "p1")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p2")), 1)

    def test_a_lead_run_interrupted_before_launch_is_rerun(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], endpoint="", conversation="")
        self.restart()
        self.assertIsNotNone(self.store.attempt(attempt["id"])["finished_at"])
        self.assertIn("restarted", self.store.checkpoints(self.job))
        self.tick()
        self.assertNotEqual(self.live("lead")["id"], attempt["id"])

    def test_an_opencode_builder_is_restarted_because_its_session_died_with_the_process(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.live("builder", "p1")
        self.store.update_attempt(attempt["id"], runtime="opencode")
        # No OpenCode runtime in the fixture: the stop itself is the engine's business.
        with patch.object(engine.Engine, "_stop_attempt") as stop:
            self.restart()
        stop.assert_called_once()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "interrupted")
        self.tick()
        self.assertNotEqual(self.live("builder", "p1")["id"], attempt["id"])

    def test_a_stop_that_fails_during_recovery_does_not_stop_the_messenger(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        first, second = self.live("builder", "p1"), self.live("builder", "p2")
        for attempt in (first, second):
            self.store.update_attempt(attempt["id"], runtime="opencode")
        with patch.object(engine.Engine, "_stop_attempt", side_effect=[RuntimeError("docker down"), None]), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.restart()
        self.assertIn("docker down", err.getvalue())
        self.assertEqual([self.store.attempt(a["id"])["status"] for a in (first, second)],
                         ["interrupted", "interrupted"])

    def test_a_worker_that_never_named_a_container_is_not_stopped(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.live("builder", "p1")
        self.store.update_attempt(attempt["id"], runtime="opencode", container="", endpoint="", conversation="")
        with patch.object(engine.Engine, "_stop_attempt") as stop:
            self.restart()
        stop.assert_not_called()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "interrupted")

    def test_an_interrupted_final_review_wakes_the_lead(self):
        attempt_id = self.store.new_attempt(self.job, "team/final", str(self.root / "ws" / "final1"), "claude",
                                            role="final-review")
        self.restart()
        self.assertEqual(self.store.attempt(attempt_id)["status"], "interrupted")
        self.assertIn("final-review-failed: interrupted by a restart", self.store.checkpoints(self.job))


if __name__ == "__main__":
    unittest.main()
