import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import call, patch

from fleet import launch
from vapula.gitea import Client, GiteaError
from team_fixture import RealGitTeamCase, TeamCase, git, piece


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
        self.git.merge.assert_called_once_with("o/r", 1, head="h1")
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "merged", "p2": "building"})
        self.assertTrue(self.woke("piece-merged:p1"))
        self.assertEqual(self.store.pulls(self.job)[0]["pr_number"], 1)

    def test_green_piece_with_owner_authority_finishes_without_starting_dependents(self):
        self.approved(piece("p1"), piece("p2", deps=["p1"]))
        self.pull()
        self.git.check_state.return_value = "green"
        client = Client("https://g", "token")
        self.git.merge.side_effect = client.merge
        with patch.object(client, "fetch_file", return_value='{"git_authority":{"merge":"owner"}}'), \
                patch.object(client, "request") as api:
            self.eng.team.tick()
            self.eng.team.tick()  # terminal cleanup
            self.eng.team.tick()
        api.assert_not_called()
        self.git.merge.assert_called_once()
        with self.assertRaisesRegex(ValueError, "already finished"):
            self.eng.stop(self.job)
        self.git.close_pull.assert_not_called()
        self.assertEqual(self.thread()["state"], "done")
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "done", "p2": "cancelled"})
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "open")
        reason = self.thread()["reason"]
        self.assertIn('merge is "owner"', reason)
        self.assertIn(self.store.pulls(self.job)[0]["pr_url"], reason)

    def test_red_ci_sticks_the_piece(self):
        self.approved(piece("p1"))
        self.pull()
        self.git.check_state.return_value = "red"
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "closed")

    def test_piece_retries_authority_after_an_outage(self):
        self.approved(piece("p1"))
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        client = Client("https://g", "token")
        self.git.require_merge_authority.side_effect = client.require_merge_authority
        self.git.merge.side_effect = client.merge
        config = '{"git_authority":{"merge":"agent"}}'
        with patch.object(client, "fetch_file", side_effect=[
                TimeoutError("timeout"), GiteaError(503, "unavailable"), config]), \
                patch.object(client, "request") as api:
            self.tick()
            self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
            self.assertNotIn(f"{self.job}/p1", self.eng._unmergeable)
            self.pull()
            self.tick()
            self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
            self.assertFalse(self.store.has_event(self.job, "owner-merge:o/r:1"))
            api.assert_not_called()
            self.tick()
        api.assert_called_once_with("/repos/o/r/pulls/1/merge", "POST",
                                    {"Do": "merge", "head_commit_id": "h1"})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")

    def test_no_checks_after_the_timeout_sticks_the_piece_and_closes_its_pull_request(self):
        self.approved(piece("p1"))
        self.pull()
        self.git.check_state.return_value = "none"
        created = datetime.fromisoformat("2026-10-07T10:00:00+00:00").timestamp()
        self.eng.clock = lambda: created + 1801
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")
        self.git.close_pull.assert_called_once()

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
        # One close for the rebuild, one for the rebuilt piece's pull request when it sticks.
        self.assertEqual([c.args[:2] for c in self.git.close_pull.call_args_list], [("o/r", 1), ("o/r", 2)])

    def unmergeable_then(self, **ending):
        self.approved(piece("p1"))
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        self.eng.clock = lambda: 0
        self.tick()  # first sighting, not yet confirmed
        self.assertIn(f"{self.job}/p1", self.eng._unmergeable)
        self.pull(**ending)
        self.tick()
        self.assertNotIn(f"{self.job}/p1", self.eng._unmergeable)

    def test_an_unmergeable_sighting_is_forgotten_when_the_pull_request_merges(self):
        self.unmergeable_then(merged=True)
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")

    def test_an_unmergeable_sighting_is_forgotten_when_the_pull_request_closes(self):
        self.unmergeable_then(state="closed")
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_conflict_rebuild_waits_when_fleet_fills_after_publication(self):
        self.approved(piece("p1"))
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        for i in range(self.workers):
            other = self.store.create_direct("local", "o/r", f"other {i}")
            self.store.set_state(other, "running", "")
        self.eng.clock = lambda: 0
        self.tick()
        self.eng.clock = lambda: 1000
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.assertIsNone(self.live("builder", "p1"))
        self.store.set_state(other, "merged", "")
        self.tick()
        self.assertIsNotNone(self.live("builder", "p1"))

    def test_a_closed_pull_request_sticks_the_piece(self):
        self.approved(piece("p1"))
        self.pull(state="closed")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")
        self.git.close_pull.assert_not_called()

    def stuck_with_an_open_pull(self):
        """A stuck piece whose pull request is still open, and a live lead to act on it."""
        self.approved(piece("p1"))
        self.pull()
        self.store.update_piece(self.job, "p1", state="stuck", note="stuck")
        self.store.add_checkpoint(self.job, "piece-stuck:p1")
        self.tick()

    def test_cancelling_a_stuck_piece_closes_its_open_pull_request(self):
        self.stuck_with_an_open_pull()
        self.lead_says({"cancel_pieces": ["p1"], "why": "not needed"})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "cancelled")
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))

    def test_reassigning_a_stuck_piece_closes_its_open_pull_request(self):
        self.stuck_with_an_open_pull()
        self.lead_says({"reassign": {"p1": "codex"}})
        self.git.close_pull.assert_called_once()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["builder"], p["pr_number"]), ("codex", None))
        self.assertIn(p["state"], ("pending", "building"))  # the same tick may start its new builder
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "closed")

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
        self.assertIn(call(live["container"]), launch.stop_and_revoke.call_args_list)
        self.git.close_pull.assert_called_once()


class RealGitPublishTests(RealGitTeamCase):
    """Real clones, commits and pushes into local bare repositories standing in for Gitea."""

    def test_a_piece_rebuilt_after_changes_is_pushed_to_gitea(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.build("feature.py", "x = 1\n")
        self.review("p1", "changes", ["add a test"])
        self.build("test_feature.py", "import feature\n")
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "awaiting-ci")
        pushed = git("--git-dir", str(self.bare["o/r"]), "rev-parse", p["branch"])
        self.assertEqual(pushed, p["commit_sha"])
        files = git("--git-dir", str(self.bare["o/r"]), "ls-tree", "--name-only", p["branch"]).split()
        self.assertEqual(files, ["README", "feature.py", "test_feature.py"])

    def test_the_piece_reviewer_and_the_pull_request_see_the_builders_tried_it_record(self):
        # vap-faqc: team runs captured no worker evidence, so the reviewer never saw the record.
        from fleet import try_it
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        record = Path(self.live("builder", "p1")["workspace"]) / try_it.NOTE_PATH
        record.parent.mkdir(parents=True)
        record.write_text("## Tried it\n1. ran `python feature.py`: printed 1\n")
        self.build("feature.py", "x = 1\n")
        review_prompt = self.launch.call_args.args[1]
        self.assertIn("Builder's Tried it record:\n## Tried it\n1. ran `python feature.py`: printed 1", review_prompt)
        self.assertIn("Tried-it rule", review_prompt)
        p = self.store.piece(self.job, "p1")
        from vapula import engine
        body = engine.pr_body_path(Path(p["checkout"])).read_text()
        self.assertIn("**Tried it** (the builder's own run of the changed program)", body)
        self.assertIn("    1. ran `python feature.py`: printed 1", body)
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        files = git("--git-dir", str(self.bare["o/r"]), "ls-tree", "-r", "--name-only", p["branch"]).split()
        self.assertNotIn(try_it.NOTE_PATH, files)  # the record stays out of the code commit

    def test_a_piece_review_with_no_record_says_so(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.build("feature.py", "x = 1\n")
        self.assertIn("(none: the builder left no Tried it record)", self.launch.call_args.args[1])

    def test_the_final_review_prompt_lists_the_files_merged_into_integration(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.build("feature.py", "x = 1\n")
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        git("--git-dir", str(self.bare["o/r"]), "update-ref", "refs/heads/integration", p["commit_sha"])  # Gitea merges
        self.git.pull.return_value = {"state": "closed", "merged": True}
        self.tick()
        self.lead_says({"final_review": True})
        prompt = self.launch.call_args.args[1]
        self.assertIn('everything after commit', prompt)
        self.assertIn(':\n  - A "feature.py"\n- o/kit at .fleet-repos/o__kit/', prompt)
        self.assertIn("(the list is unavailable", prompt)  # o/kit changed nothing


if __name__ == "__main__":
    unittest.main()
