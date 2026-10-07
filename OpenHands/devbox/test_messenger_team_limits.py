"""Team jobs that run for days: limits count open work and stalls, not a job's lifetime."""

import json
import unittest
from pathlib import Path

from messenger import lead
from team_fixture import TeamCase, piece


class LongJobCase(TeamCase):
    def setUp(self):
        super().setUp()
        self.git.pull.return_value = {"state": "open", "merged": True}  # every published PR merges

    def lead_state(self):
        return json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())

    def merge_all(self):
        """Build, review and merge every unfinished piece; the job must never need you on the way."""
        for _ in range(200):
            rows = self.store.pieces(self.job)
            if all(p["state"] == "merged" for p in rows):
                return
            for p in rows:
                if p["state"] == "building" and self.live("builder", p["id"]):
                    self.finish("builder", p["id"])
                elif p["state"] == "reviewing" and self.live("piece-review", p["id"]):
                    self.finish("piece-review", p["id"], {".fleet-review.json": {"verdict": "approve"}})
            self.tick()
            self.assertNotEqual(self.thread()["state"], "needs-you", self.thread()["reason"])
        self.fail(f"pieces never merged: {[(p['id'], p['state']) for p in self.store.pieces(self.job)]}")

    def wake_lead(self):
        """The merges woke the lead; start it if it is not running already."""
        if self.live("lead") is None:
            self.tick()
        self.assertIsNotNone(self.live("lead"))


class PieceLimitTests(LongJobCase):
    def test_a_job_adds_thirty_pieces_in_batches_without_parking(self):
        self.tick()
        for batch in range(5):
            ids = range(batch * 6 + 1, batch * 6 + 7)
            self.wake_lead()
            self.lead_says({"add_pieces": [piece(f"p{i}") for i in ids]})
            self.assertEqual(len(self.store.pieces(self.job)), batch * 6 + 6, self.thread()["reason"])
            self.merge_all()
        self.assertEqual(sum(p["state"] == "merged" for p in self.store.pieces(self.job)), 30)

    def test_pieces_left_counts_only_unfinished_pieces(self):
        self.tick()
        self.lead_says({"add_pieces": [piece(f"p{i}") for i in range(1, 9)]})
        self.merge_all()
        self.wake_lead()
        self.lead_says({"add_pieces": [piece("p9"), piece("p10", deps=["p9"])]})
        self.tick()  # p9 builds, p10 waits for it
        self.store.add_checkpoint(self.job, "owner-message")
        self.wake_lead()
        self.assertEqual(self.lead_state()["limits"]["pieces_left"], self.cfg.limit("pieces") - 2)

    def test_too_many_unfinished_pieces_are_still_refused(self):
        self.tick()
        self.lead_says({"add_pieces": [piece(f"p{i}") for i in range(1, self.cfg.limit("pieces") + 2)]})
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertIn("unfinished pieces", self.thread()["reason"])


class LeadRunLimitTests(LongJobCase):
    def test_a_merge_resets_the_lead_run_count(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.store.set_state(self.job, self.thread()["state"], "", lead_runs=self.cfg.limit("lead_runs"))
        self.merge_all()  # the merge wakes the lead, which starts counting again from one
        self.wake_lead()
        self.assertEqual((self.thread()["state"], self.thread()["lead_runs"]), ("leading", 1))
        self.assertEqual(self.lead_state()["limits"]["lead_runs_left"], self.cfg.limit("lead_runs") - 1)

    def test_a_job_whose_lead_runs_without_a_merge_parks(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})  # p1 builds and never finishes
        for _ in range(self.cfg.limit("lead_runs") - 1):
            self.eng.post_message(self.job, "how is it going?")
            self.tick()
            self.lead_says({"say": "still building"})
            self.assertNotEqual(self.thread()["state"], "needs-you", self.thread()["reason"])
        self.eng.post_message(self.job, "and now?")
        self.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("needs-you", self.cfg.limit("lead_runs")))
        self.assertIn("without a piece merging", job["reason"])


if __name__ == "__main__":
    unittest.main()
