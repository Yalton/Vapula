import json
import unittest
from pathlib import Path

from team_fixture import TEAM, TeamCase, piece


class FinalTests(TeamCase):
    def merged_one(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()  # merged: the lead wakes

    def test_the_lead_asks_for_a_final_review_over_every_repository(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "final-review")
        attempt = self.live("final-review")
        kwargs = self.launch.call_args.kwargs
        self.assertEqual(kwargs["writable"], (".fleet-final-review.json",))
        prompt = self.launch.call_args.args[1]
        bases = json.loads(self.thread()["bases_json"])
        self.assertIn(f"git diff {bases['o/r']}", prompt)
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__kit" / ".git").is_dir())

    def test_approval_lets_the_lead_finish_the_job(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.assertTrue(self.woke("final-review-done"))
        self.tick()
        self.lead_says({"done": "Co-op is in."})
        self.assertEqual(self.thread()["state"], "merged")

    def test_gaps_go_to_the_lead_and_the_round_limit_needs_you(self):
        self.merged_one()
        for _ in range(2):
            self.lead_says({"final_review": True})
            self.finish("final-review", files={".fleet-final-review.json": {"verdict": "gaps", "gaps": ["no lobby"]}})
            self.tick()
            self.assertTrue(self.woke("final-review-done"))
            self.tick()
        self.assertEqual([r["notes"] for r in self.store.reviews(self.job) if r["kind"] == "final"],
                         [["no lobby"], ["no lobby"]])
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("final review", self.thread()["reason"])

    def test_done_after_a_refused_final_review_leaves_the_job_needing_you(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.tick()
        self.store.set_state(self.job, self.thread()["state"], "", final_rounds=self.cfg.limit("final_rounds"))
        self.lead_says({"final_review": True}, {"done": "Co-op is in."})
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("final review", self.thread()["reason"])

    def test_a_finished_job_stops_its_workers_and_closes_open_pull_requests(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.finish("builder", "p2")
        self.tick()
        self.review("p2", "approve")
        self.git.pull.return_value = {"state": "open", "merged": False}
        live = self.live("builder", "p1")
        attempt = self.finish("lead") if self.live("lead") else self.store.attempts(self.job)[0]
        # validate refuses this batch; _apply is the second line of defence.
        self.eng.team._apply(self.thread(), TEAM, self.cfg.settings(), attempt, [{"done": "all in"}])
        self.assertEqual(self.thread()["state"], "merged")
        self.assertIsNotNone(self.store.attempt(live["id"])["finished_at"])
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))

    def test_an_unavailable_final_reviewer_wakes_the_lead(self):
        self.merged_one()
        self.cap.decide.side_effect = lambda c: (None, "no capacity")
        self.lead_says({"final_review": True})
        self.assertIsNone(self.live("final-review"))
        self.assertTrue(self.woke("final-review-failed: the reviewer is unavailable (no capacity)"))

    def test_removed_builder_returns_unstarted_pieces_to_the_lead(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", builder="codex", deps=["p1"])]})
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "codex")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        p2 = self.store.piece(self.job, "p2")
        self.assertIn("left the team", p2["note"])
        self.assertTrue(self.woke("builder-removed:codex:p2"))

    def test_a_builder_that_stops_taking_direct_tasks_returns_its_pieces_to_the_lead(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", builder="codex", deps=["p1"])]})
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "codex")["modes"] = ["tickets"]
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        self.assertIn("left the team", self.store.piece(self.job, "p2")["note"])
        self.assertTrue(self.woke("builder-removed:codex:p2"))

    def test_a_removed_reviewer_needs_you_and_change_team_resumes(self):
        self.tick()
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "claude")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.store.set_team(self.job, {**TEAM, "piece_reviewer": "local"}, ["o/r", "o/kit"])
        self.store.add_checkpoint(self.job, "team-changed")
        self.eng.team.tick()
        self.assertEqual(self.thread()["state"], "leading")

    def test_retry_resumes_a_job_that_needs_you(self):
        self.store.set_state(self.job, "needs-you", "limit", lead_runs=25)
        self.eng.retry(self.job)
        self.eng.team.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("leading", 1))


if __name__ == "__main__":
    unittest.main()
