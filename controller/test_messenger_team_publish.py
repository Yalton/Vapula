import os
import subprocess
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import call, patch

from fleet import launch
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
        self.git.merge.assert_called_once_with("o/r", 1, head="h1")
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
        self.git.close_pull.assert_called_once()
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "closed")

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


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


class RealGitPublishTests(TeamCase):
    """Real clones, commits and pushes into local bare repositories standing in for Gitea."""
    real_git = True

    def setUp(self):
        super().setUp()
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        env = patch.dict(os.environ, identity)
        env.start()
        self.addCleanup(env.stop)
        self.bare = {}
        for repo in ("o/r", "o/kit"):
            seed = self.root / "seed" / repo
            seed.mkdir(parents=True)
            git("-C", str(seed), "init", "-q", "-b", "integration")
            (seed / "README").write_text(repo)
            git("-C", str(seed), "add", "-A")
            git("-C", str(seed), "commit", "-q", "-m", "init")
            self.bare[repo] = self.root / "gitea" / f"{repo}.git"
            git("clone", "-q", "--bare", str(seed), str(self.bare[repo]))
        self.git.clone_url.side_effect = lambda repo: str(self.bare[repo])

    def build(self, name, text):
        workspace = Path(self.live("builder", "p1")["workspace"])
        (workspace / name).write_text(text)
        self.finish("builder", "p1")
        self.tick()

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
