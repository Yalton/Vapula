import json
import unittest
from pathlib import Path

from messenger import lead
from team_fixture import TeamCase, piece


class StartTests(TeamCase):
    def test_a_new_job_starts_its_lead_read_only_with_every_repository(self):
        self.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("leading", 1))
        attempt = self.live("lead")
        args, kwargs = self.launch.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-lead.json",)))
        self.assertLessEqual(kwargs["settings"]["broker_budget"], 200_000)
        state = json.loads((Path(attempt["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual(state["request"], "Add co-op mode")
        self.assertTrue(self.woke("start"))
        self.assertEqual([b["agent"] for b in state["builders"]], ["local", "codex"])
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__kit" / ".git").is_dir())
        self.assertEqual(set(json.loads(job["bases_json"])), {"o/r", "o/kit"})

    def test_a_team_with_an_archived_lead_needs_you_before_anything_starts(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        job = self.thread()
        self.assertEqual(job["state"], "needs-you")
        self.assertIn("archived", job["reason"])
        self.assertIsNone(self.live("lead"))


class ActionTests(TeamCase):
    @unittest.expectedFailure  # pieces start once Task 9 replaces the _startable stub
    def test_add_pieces_starts_the_ready_ones_and_say_reaches_the_timeline(self):
        self.tick()
        self.lead_says({"say": "Two pieces."},
                       {"add_pieces": [piece("p1"), piece("p2", deps=["p1"]), piece("p3", "o/kit", "codex")]})
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "building", "p2": "pending", "p3": "building"})
        self.assertEqual(self.thread()["state"], "running")
        says = [e for e in self.store.events(self.job) if e["event"].get("type") == "fleet.say"]
        self.assertEqual((says[0]["event"]["text"], says[0]["role"]), ("Two pieces.", "lead"))

    def test_an_invalid_batch_is_refused_whole_and_the_lead_reruns_with_the_reasons(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", "x/y")]})
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.tick()  # the rejection checkpoint wakes the lead again
        self.assertIsNotNone(self.live("lead"))
        self.assertTrue(self.woke("not one of this job's repositories"))

    def test_two_invalid_batches_in_a_row_need_you(self):
        self.tick()
        self.lead_says({"done": "nothing"})
        self.tick()
        self.lead_says({"done": "nothing"})
        self.assertEqual(self.thread()["state"], "needs-you")

    def test_read_repos_stops_the_batch_and_reruns_the_lead_with_them_checked_out(self):
        self.git.repo_exists.return_value = True
        self.tick()
        self.lead_says({"read_repos": ["o/lib"]}, {"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.pieces(self.job), [])  # stopped at read_repos
        self.tick()
        self.assertTrue(self.woke("read-repos-ready"))
        workspace = Path(self.live("lead")["workspace"])
        self.assertTrue((workspace / ".fleet-repos" / "o__lib" / ".git").is_dir())

    def test_the_lead_run_limit_needs_you(self):
        self.store.set_state(self.job, "leading", "", lead_runs=25)
        self.store.add_checkpoint(self.job, "start")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("25", self.thread()["reason"])

    def test_owner_messages_wake_the_lead_and_reach_its_state(self):
        self.tick()
        self.lead_says({"say": "waiting"})
        self.eng.post_message(self.job, "also add a lobby")
        self.tick()
        state = json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual(state["messages"], ["also add a lobby"])
        self.assertTrue(self.woke("owner-message"))

    def test_a_lead_that_leaves_nothing_to_do_needs_you(self):
        self.tick()
        self.lead_says({"say": "hmm"})
        self.assertEqual(self.thread()["state"], "needs-you")


if __name__ == "__main__":
    unittest.main()
