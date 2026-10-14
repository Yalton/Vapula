"""A finished team job opens its integration -> default-branch pull request for the owner (vap-ziwm)."""

import unittest
from unittest.mock import MagicMock

from messenger import gitea
from messenger.gitea import GiteaError
from messenger.team_engine import SAY_TYPE
from team_fixture import TeamCase, piece


class ReviewPullTests(TeamCase):
    def finish_job(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.tick()
        self.lead_says({"done": "Co-op is in."})

    def opens(self, numbers):
        """Gitea opens pull request numbers[repo] for each repository named, none for the rest."""
        self.git.review_pull.side_effect = lambda repo, **kw: (
            {"number": numbers[repo], "html_url": f"https://g/{repo}/pulls/{numbers[repo]}"}
            if repo in numbers else None)

    def said(self):
        return [e["event"]["text"] for e in self.store.events(self.job) if e["event"].get("type") == SAY_TYPE]

    def test_a_finished_job_opens_the_review_pull_request_and_links_it(self):
        self.opens({"o/r": 41, "o/kit": 5})
        self.finish_job()
        job = self.thread()
        self.assertEqual(job["state"], "merged")
        self.assertEqual((job["pr_number"], job["pr_url"]), (41, "https://g/o/r/pulls/41"))
        self.assertEqual(job["review_pull"], "done")
        pulls = self.store.pulls(self.job)
        self.assertIn({"series": 0, "pr_number": 41, "pr_url": "https://g/o/r/pulls/41", "state": "open"}, pulls)
        self.assertIn({"series": 0, "pr_number": 5, "pr_url": "https://g/o/kit/pulls/5", "state": "open"}, pulls)
        self.assertIn("Co-op is in.\n\nReview and merge: o/r #41 https://g/o/r/pulls/41, "
                      "o/kit #5 https://g/o/kit/pulls/5", self.said())
        self.assertEqual([c.args for c in self.git.review_pull.call_args_list], [("o/r",), ("o/kit",)])
        call = self.git.review_pull.call_args_list[0]
        self.assertEqual(call.kwargs["head"], "integration")
        self.assertTrue(call.kwargs["title"]("main").endswith(": integration -> main"))
        body = call.kwargs["body"]
        self.assertIn("Piece p1", body)
        self.assertIn("Co-op is in.", body)
        self.assertIn("never merges", body)
        self.assertNotIn(41, [c.args[1] for c in self.git.merge.call_args_list])  # the owner merges it

    def test_nothing_ahead_finishes_without_a_pull_request(self):
        self.finish_job()
        job = self.thread()
        self.assertEqual(job["review_pull"], "done")
        self.assertNotIn("Review and merge", "\n".join(self.said()))
        self.assertIn("Co-op is in.", self.said())

    def test_a_gitea_failure_is_retried_by_the_tick_and_announced(self):
        self.git.review_pull.side_effect = GiteaError(502, "bad gateway")
        self.finish_job()
        self.assertEqual(self.thread()["state"], "merged")
        self.assertEqual(self.thread()["review_pull"], "pending")
        self.assertIn("Co-op is in.", self.said())
        self.opens({"o/r": 7})
        self.eng.team.tick()
        self.assertEqual(self.thread()["review_pull"], "pending")  # within the retry delay
        clock = self.eng.clock()
        self.eng.clock = lambda: clock + 61
        self.eng.team.tick()
        self.assertEqual(self.thread()["review_pull"], "done")
        self.assertEqual(self.thread()["pr_url"], "https://g/o/r/pulls/7")
        self.assertIn("Review and merge: o/r #7 https://g/o/r/pulls/7", self.said())
        calls = self.git.review_pull.call_count
        self.eng.team.tick()
        self.assertEqual(self.git.review_pull.call_count, calls)  # done: never again


class ClientReviewPullTests(unittest.TestCase):
    def client(self, routes):
        c = gitea.Client("https://g", "T")
        c.request = MagicMock(side_effect=lambda path, method="GET", payload=None: routes[(method, path)](payload))
        return c

    def test_reuses_an_open_pull_request_and_keeps_its_memory_proposals(self):
        proposals = f"{gitea.PROPOSALS_START}\n- remember x\n{gitea.PROPOSALS_END}"
        patched = []
        c = self.client({
            ("GET", "/repos/o/r"): lambda _: {"default_branch": "main"},
            ("GET", "/repos/o/r/compare/main...integration"): lambda _: {"total_commits": 2},
            ("GET", "/repos/o/r/pulls?state=open&limit=50"): lambda _: [
                {"number": 3, "head": {"ref": "integration"}, "base": {"ref": "main"},
                 "body": "old\n\n" + proposals, "html_url": "u3"}],
            ("PATCH", "/repos/o/r/pulls/3"): lambda payload: patched.append(payload),
        })
        pull = c.review_pull("o/r", head="integration", title=lambda d: f"x -> {d}", body="new body")
        self.assertEqual(pull["number"], 3)
        self.assertEqual(patched, [{"body": "new body\n\n" + proposals}])

    def test_opens_one_against_the_default_branch(self):
        created = []
        c = self.client({
            ("GET", "/repos/o/r"): lambda _: {"default_branch": "trunk"},
            ("GET", "/repos/o/r/compare/trunk...integration"): lambda _: {"total_commits": 1},
            ("GET", "/repos/o/r/pulls?state=open&limit=50"): lambda _: [],
            ("POST", "/repos/o/r/pulls"): lambda payload: created.append(payload) or {"number": 9},
        })
        self.assertEqual(c.review_pull("o/r", head="integration", title=lambda d: f"x -> {d}", body="b")["number"], 9)
        self.assertEqual(created, [{"title": "x -> trunk", "body": "b", "head": "integration", "base": "trunk"}])

    def test_none_when_the_integration_branch_is_default_or_not_ahead(self):
        c = self.client({("GET", "/repos/o/r"): lambda _: {"default_branch": "integration"}})
        self.assertIsNone(c.review_pull("o/r", head="integration", title=str, body="b"))
        c = self.client({
            ("GET", "/repos/o/r"): lambda _: {"default_branch": "main"},
            ("GET", "/repos/o/r/compare/main...integration"): lambda _: {"total_commits": 0},
        })
        self.assertIsNone(c.review_pull("o/r", head="integration", title=str, body="b"))


if __name__ == "__main__":
    unittest.main()
