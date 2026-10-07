import unittest

from team_fixture import TeamCase, piece


class PublishTests(TeamCase):
    def approved(self, *new):
        self.tick()
        self.lead_says({"add_pieces": list(new)})
        for p in new:
            if not p["depends_on"]:
                self.finish("builder", p["id"])
        self.tick()
        for p in new:
            if not p["depends_on"]:
                self.review(p["id"], "approve")

    def pull(self, **fields):
        self.git.pull.return_value = {"state": "open", "merged": False, "mergeable": True,
                                      "head": {"sha": "h1"}, "created_at": "2026-10-07T10:00:00Z", **fields}

    def test_green_ci_merges_and_wakes_the_lead_and_starts_dependents(self):
        self.approved(piece("p1"), piece("p2", deps=["p1"]))
        self.pull()
        self.git.check_state.return_value = "green"
        self.tick()
        self.git.merge.assert_called_once_with("o/r", 1)
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "merged", "p2": "building"})
        self.assertTrue(self.woke("piece-merged:p1"))
        self.assertEqual(self.store.pulls(self.job)[0]["pr_number"], 1)

    def test_red_ci_sticks_the_piece(self):
        self.approved(piece("p1"))
        self.pull()
        self.git.check_state.return_value = "red"
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_conflict_rebuilds_once_then_sticks(self):
        self.approved(piece("p1"))
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        self.eng.clock = lambda: 0
        self.tick()  # first sighting
        self.eng.clock = lambda: 1000
        self.tick()  # confirmed: close and rebuild from the new integration
        self.git.close_pull.assert_called_once()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["rebases"], p["pr_number"], p["failures"]), ("building", 1, None, 0))
        self.assertEqual(self.live("builder", "p1")["branch"], f"team/{self.job}-p1-2")
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.pull(mergeable=False, head={"sha": "h2"})
        self.eng.clock = lambda: 2000
        self.tick()
        self.eng.clock = lambda: 3000
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_a_closed_pull_request_sticks_the_piece(self):
        self.approved(piece("p1"))
        self.pull(state="closed")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_cancelling_stops_the_worker_and_closes_the_pull_request(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.finish("builder", "p2")
        self.tick()
        self.review("p2", "approve")
        self.pull()
        self.git.check_state.return_value = "pending"
        live = self.live("builder", "p1")
        self.store.add_checkpoint(self.job, "owner-message")
        self.tick()
        self.lead_says({"cancel_pieces": ["p1", "p2"], "why": "not needed"})
        self.assertEqual({p["state"] for p in self.store.pieces(self.job)}, {"cancelled"})
        self.assertIsNotNone(self.store.attempt(live["id"])["finished_at"])
        self.git.close_pull.assert_called_once()


if __name__ == "__main__":
    unittest.main()
