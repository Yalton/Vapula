import dataclasses
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from messenger import engine
from team_fixture import TeamCase, piece


class Planned(TeamCase):
    def plan(self, *new):
        self.tick()
        self.lead_says({"add_pieces": list(new)})


class BuildTests(Planned):
    def test_a_builder_works_on_its_own_branch_from_integration(self):
        self.plan(piece("p1"))
        attempt = self.live("builder", "p1")
        self.assertEqual(attempt["branch"], f"team/{self.job}-p1")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["branch"]), ("building", f"team/{self.job}-p1"))
        prompt = self.launch.call_args.args[1]
        self.assertIn("build p1", prompt)
        self.assertIn("p1 works", prompt)

    def test_a_verified_build_is_committed_and_reviewed_read_only(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "reviewing")
        self.assertTrue(p["commit_sha"].startswith("commit-"))
        kwargs = self.launch.call_args.kwargs
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-review.json",)))
        self.assertEqual(self.live("piece-review", "p1")["provider"], "claude")

    def test_a_failed_build_retries_once_then_sticks_and_wakes_the_lead(self):
        self.plan(piece("p1"))
        for _ in range(2):
            attempt = self.live("builder", "p1")
            self.gated[attempt["id"]] = engine.Gate(None, None, "verification failed: boom", False)
            self.finish("builder", "p1")
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "stuck")
        self.assertTrue(self.woke("piece-stuck:p1"))

    def test_pieces_wait_for_fleet_slots(self):
        self.store.create_direct("local", "o/r", "something else")  # not running: no slot used
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["fleet"]["max_direct_workers"] = 2
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()  # the lead holds one of the two slots while it runs
        self.lead_says({"add_pieces": [piece("p1"), piece("p2"), piece("p3")]})
        states = [p["state"] for p in self.store.pieces(self.job)]
        self.assertEqual(states.count("building"), 2)
        waiting = next(p for p in self.store.pieces(self.job) if p["state"] == "pending")
        self.assertIn("fleet limit 2", waiting["note"])


class ReviewTests(Planned):
    def built(self, pid="p1"):
        self.plan(piece(pid))
        self.finish("builder", pid)
        self.tick()

    def test_approval_opens_a_pull_request_into_integration(self):
        self.built()
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["pr_number"]), ("awaiting-ci", 1))
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"team/{self.job}-p1", "integration"))

    def test_changes_go_back_to_a_builder_with_the_notes_then_stick_after_two_rounds(self):
        self.built()
        self.review("p1", "changes", ["add a test"])
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["review_rounds"]), ("building", 1))
        self.assertIn("add a test", self.launch.call_args.args[1])
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "changes", ["still no test"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def done_already(self, pid="p1"):
        attempt = self.live("builder", pid)
        unchanged = MagicMock(changed=False, workspace=Path(attempt["workspace"]))
        self.gated[attempt["id"]] = engine.Gate(unchanged, None, engine.NO_CHANGE, True)
        self.finish("builder", pid, {".fleet-bead.json": {"done_already": True, "why": "it is already there"}})
        self.tick()

    def test_done_already_on_a_first_build_merges_the_piece(self):
        self.plan(piece("p1"))
        self.done_already()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["note"]), ("merged", "it is already there"))

    def test_done_already_after_changes_goes_back_to_review_on_the_same_commit(self):
        self.built()
        sha = self.store.piece(self.job, "p1")["commit_sha"]
        self.review("p1", "changes", ["add a test"])
        self.done_already()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["commit_sha"], p["review_rounds"]), ("reviewing", sha, 1))
        self.assertIn("it is already there", p["note"])
        self.assertIsNotNone(self.live("piece-review", "p1"))
        self.git.open_pull.assert_not_called()
        self.review("p1", "changes", ["still no test"])  # the round limit still applies
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_a_reviewer_that_fails_twice_approves_with_a_note(self):
        self.built()
        for _ in range(2):
            self.finish("piece-review", "p1", status="ERROR")
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "awaiting-ci")
        self.assertIn("approved without review", p["note"])

    def test_a_failed_reviewer_is_replaced_in_the_same_tick(self):
        self.built()
        first = self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        second = self.live("piece-review", "p1")
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")

    def test_an_approval_after_a_failed_reviewer_clears_the_failure_count(self):
        self.built()
        self.finish("piece-review", "p1", status="ERROR")
        self.tick()
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["failures"]), ("awaiting-ci", 0))

    def test_a_reviewer_on_the_builders_model_is_swapped_for_the_paired_model(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["piece_reviewer"] = "local"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        model = self.cfg.engine_for("local", "local").model
        self.cfg._cfg = dataclasses.replace(self.cfg._cfg, review_models=((model, "other-model"),))
        self.built()
        self.assertEqual(self.live("piece-review", "p1")["model"], "other-model")
        self.assertIn(f"reviewed by other-model instead of {model}", self.store.piece(self.job, "p1")["note"])



class NeedsYouTests(Planned):
    workers = 1

    def test_a_job_that_needs_you_finishes_its_workers_and_frees_their_slots(self):
        self.plan(piece("p1"))
        self.store.set_state(self.job, "needs-you", "the lead used all 25 runs")
        self.assertEqual(self.eng.running_count(), 1)
        self.finish("builder", "p1")
        self.eng.team.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["reason"]), ("needs-you", "the lead used all 25 runs"))
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(self.store.live_attempts(self.job), [])  # no reviewer starts while it waits
        self.assertEqual(self.store.checkpoints(self.job), [])  # and nothing wakes it but the owner
        self.assertEqual(self.eng.running_count(), 0)
        chat = self.store.create_direct("local", "o/r", "something else")
        self.eng.step(self.store.thread(chat))
        self.assertNotIn("limit", self.store.thread(chat)["reason"])
        self.assertIsNotNone(self.store.current_attempt(chat))

    def test_the_poller_still_reads_the_workers_of_a_job_that_needs_you(self):
        from messenger.__main__ import team_workers
        self.plan(piece("p1"))
        self.store.set_state(self.job, "needs-you", "parked")
        self.assertEqual([(job, pid, role) for job, _, _, pid, role in team_workers(self.store, self.eng)],
                         [(self.job, "p1", "builder")])

    def test_a_job_that_needs_you_starts_no_rebuild_after_changes(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        self.store.set_state(self.job, "needs-you", "parked")
        self.finish("piece-review", "p1", {".fleet-review.json": {"verdict": "changes", "notes": ["x"]}})
        self.eng.team.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertEqual(self.store.live_attempts(self.job), [])
        self.store.add_checkpoint(self.job, "owner-message")
        self.eng.team.tick()  # resumed: the rebuild starts
        self.assertIsNotNone(self.live("builder", "p1"))


if __name__ == "__main__":
    unittest.main()
