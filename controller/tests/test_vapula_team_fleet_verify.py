"""vap-1gq0: a repository without CI gets the fleet's own fleet/verify commit status."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from fleet import merge, project, recovery
from vapula import engine, gitea, team_engine
from team_fixture import TeamCase, piece
from test_vapula_gitea import Resp


class FleetVerifyTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.posted = {}  # sha -> statuses, standing in for Gitea's combined status
        self.real = {}    # sha -> statuses a real CI reported
        self.git.has_workflows.return_value = False
        self.git.create_status.side_effect = lambda repo, sha, state, context, description: \
            self.posted.setdefault(sha, []).append({"status": state, "context": context})
        self.git.check_state.side_effect = lambda repo, sha: merge.check_state(
            self.real.get(sha, []) + self.posted.get(sha, []))

    def approved(self, pid="p1"):
        self.tick()
        self.lead_says({"add_pieces": [piece(pid)]})
        self.finish("builder", pid)
        self.tick()
        self.review(pid, "approve")
        return self.store.piece(self.job, pid)

    def pull(self, head, **fields):
        self.git.pull.return_value = {"state": "open", "merged": False, "mergeable": True,
                                      "head": {"sha": head}, "created_at": "2026-10-07T10:00:00Z", **fields}

    def notices(self, pid="p1"):
        return [e["event"] for e in self.store.events(self.job)
                if e["piece_id"] == pid and e["role"] == "builder"
                and e["event"].get("tool") == team_engine.FLEET_VERIFY_NOTICE]

    def test_no_ci_and_a_passed_verify_posts_success_and_the_piece_merges(self):
        p = self.approved()
        self.assertEqual(p["state"], "awaiting-ci")
        self.pull(p["commit_sha"])
        self.tick()
        self.git.create_status.assert_called_once()
        repo, sha, state, context, _ = self.git.create_status.call_args.args
        self.assertEqual((repo, sha, state, context), ("o/r", p["commit_sha"], "success", "fleet/verify"))
        self.tick()
        self.git.merge.assert_called_once_with("o/r", 1, head=p["commit_sha"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        # One visible notice that the fleet posted its own check, and why.
        notices = self.notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("no CI workflow", notices[0]["output"])
        self.assertEqual(notices[0]["status"], "noted")
        self.tick()
        self.assertEqual(len(self.notices()), 1)

    def test_the_publish_push_sends_the_verified_sha(self):
        self.approved()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(recovery.push.call_args.kwargs["sha"], p["commit_sha"])

    def test_a_head_changed_outside_the_fleet_posts_failure_once_and_waits_for_the_owner(self):
        p = self.approved()
        self.pull("someone-else-pushed")
        self.tick()
        self.assertEqual(self.git.create_status.call_args.args[1:4],
                         ("someone-else-pushed", "failure", "fleet/verify"))
        self.assertNotEqual(p["commit_sha"], "someone-else-pushed")
        held = self.store.piece(self.job, "p1")
        self.assertEqual(held["state"], "awaiting-ci")  # not a silent permanent stuck
        self.assertIn("branch changed outside the fleet; not verified", held["note"])
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("branch changed outside the fleet", self.thread()["reason"])
        for _ in range(3):  # parked: the fleet's own red check neither sticks nor re-posts
            self.tick()
        self.assertEqual(self.git.create_status.call_count, 1)
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
        self.assertEqual(len(self.notices()), 1)
        self.git.merge.assert_not_called()
        self.eng.retry(self.job)  # the owner retries: the piece is rebuilt and verified again
        self.eng.team.tick()  # resumes the job
        self.tick()
        rebuilt = self.store.piece(self.job, "p1")
        self.assertEqual((rebuilt["state"], rebuilt["commit_sha"], rebuilt["pr_number"]), ("building", "", None))
        self.assertEqual(self.git.close_pull.call_args.args[:2], ("o/r", 1))
        self.assertEqual(self.store.pulls(self.job)[0]["state"], "closed")

    def test_a_head_that_moves_between_check_and_merge_is_not_merged(self):
        p = self.approved()
        self.pull(p["commit_sha"])
        self.tick()  # success posted

        def pushed_meanwhile(repo, number, head=None):
            self.pull("pushed-meanwhile")  # Gitea's PR now has a new head
            raise gitea.GiteaError(409, "POST merge: head out of date")
        self.git.merge.side_effect = pushed_meanwhile
        self.tick()
        self.git.merge.assert_called_once_with("o/r", 1, head=p["commit_sha"])
        q = self.store.piece(self.job, "p1")
        self.assertEqual(q["state"], "awaiting-ci")
        self.assertIn("changed while merging", q["note"])
        self.git.merge.side_effect = None
        self.tick()  # the new head has no status: the fleet does not vouch for it
        self.assertEqual(self.git.create_status.call_args.args[1:3], ("pushed-meanwhile", "failure"))
        self.assertEqual(self.git.merge.call_count, 1)

    def test_a_failed_re_read_after_a_409_waits_for_the_next_tick(self):
        p = self.approved()
        self.pull(p["commit_sha"])
        self.tick()  # success posted
        reply = self.git.pull.return_value

        def gitea_down(repo, number, head=None):
            self.git.pull.side_effect = gitea.GiteaError(502, "GET pull: bad gateway")
            raise gitea.GiteaError(409, "POST merge: merge failed because of conflict")
        self.git.merge.side_effect = gitea_down
        self.tick()  # neither raises nor counts the 409
        q = self.store.piece(self.job, "p1")
        self.assertEqual(q["state"], "awaiting-ci")
        self.assertNotIn("(1/3)", q["note"])
        self.assertNotEqual(self.thread()["state"], "needs-you")
        self.git.pull.side_effect = None
        self.git.pull.return_value = reply
        self.git.merge.side_effect = None
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")

    def test_a_merge_409_on_an_unchanged_head_needs_you_after_three(self):
        p = self.approved()
        self.pull(p["commit_sha"])
        self.tick()  # success posted
        self.git.merge.side_effect = gitea.GiteaError(409, "POST merge: merge failed because of conflict")
        self.tick()
        self.tick()
        q = self.store.piece(self.job, "p1")
        self.assertIn("(2/3)", q["note"])
        self.assertNotEqual(self.thread()["state"], "needs-you")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("refused to merge pull request #1 3 times", self.thread()["reason"])
        for _ in range(3):  # parked: no merge is retried on the same head
            self.tick()
        self.assertEqual(self.git.merge.call_count, 3)
        self.git.merge.side_effect = None
        self.eng.retry(self.job)
        self.eng.team.tick()
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")

    def test_a_refused_status_post_needs_you_after_three(self):
        p = self.approved()
        self.git.create_status.side_effect = gitea.GiteaError(403, "forbidden")
        self.pull(p["commit_sha"])
        created = datetime.fromisoformat("2026-10-07T10:00:00+00:00").timestamp()
        for i in range(3):
            self.eng.clock = lambda i=i: created + 10 + i * (team_engine.STATUS_RETRY_SECONDS + 1)
            self.tick()
        self.assertEqual(self.git.create_status.call_count, 3)
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("could not post fleet/verify", self.thread()["reason"])
        self.assertIn("(3/3)", self.store.piece(self.job, "p1")["note"])
        self.eng.clock = lambda: created + 100_000
        self.tick()  # held: no fourth post while the job waits for its owner
        self.assertEqual(self.git.create_status.call_count, 3)

    def test_publishing_without_a_verified_commit_pushes_nothing(self):
        p = self.approved()
        self.store.update_piece(self.job, "p1", state="publishing", commit_sha="")
        recovery.push.reset_mock()
        self.tick()
        recovery.push.assert_not_called()
        self.assertIn("no verified commit", self.thread()["reason"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "publishing")
        self.assertTrue(p["commit_sha"])

    def test_a_merge_error_other_than_a_moved_head_still_raises(self):
        p = self.approved()
        self.pull(p["commit_sha"])
        self.tick()
        self.git.merge.side_effect = gitea.GiteaError(405, "not mergeable")
        self.tick()
        self.assertTrue(self.thread()["reason"].startswith("waiting: "))

    def test_a_failed_verify_publishes_nothing_and_posts_no_success(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.finish("builder", "p1")
        self.gated[attempt["id"]] = engine.Gate(None, None, "verification failed: 1 test failed", False)
        self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertIn(p["state"], ("pending", "building"))  # the same tick may start the retry
        self.assertEqual((p["commit_sha"], p["pr_number"]), ("", None))
        self.assertEqual(p["failures"], 1)  # retried with the verify failure in its prompt
        self.git.open_pull.assert_not_called()
        self.git.create_status.assert_not_called()

    def test_a_repository_with_ci_gets_no_fleet_status(self):
        self.git.has_workflows.return_value = True
        p = self.approved()
        self.pull(p["commit_sha"])
        created = datetime.fromisoformat("2026-10-07T10:00:00+00:00").timestamp()
        self.eng.clock = lambda: created + 60
        self.tick()
        self.git.create_status.assert_not_called()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "awaiting-ci")
        self.eng.clock = lambda: created + 1801
        self.tick()  # the no-checks timeout is unchanged, and says why nothing ran
        stuck = self.store.piece(self.job, "p1")
        self.assertEqual(stuck["state"], "stuck")
        self.assertIn("the repo has a workflow file but no CI ran for this commit", stuck["note"])
        self.git.create_status.assert_not_called()

    def test_a_piece_that_adds_a_workflow_gets_no_fleet_status(self):
        p = self.approved()
        self.git.has_workflows.side_effect = lambda repo, ref: ref == p["commit_sha"]
        self.pull(p["commit_sha"])
        self.tick()
        self.git.create_status.assert_not_called()

    def test_a_real_check_is_never_overridden(self):
        p = self.approved()
        self.real[p["commit_sha"]] = [{"status": "failure", "context": "ci/test"}]
        self.pull(p["commit_sha"])
        self.tick()
        self.git.create_status.assert_not_called()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")
        self.git.merge.assert_not_called()

    def test_a_rebuilt_head_gets_its_own_status(self):
        p = self.approved()
        self.pull(p["commit_sha"], mergeable=False)
        self.eng.clock = lambda: 0
        self.tick()  # posts success on the first head
        self.tick()  # green, first unmergeable sighting
        self.eng.clock = lambda: 1000
        self.tick()  # confirmed: rebuild
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        rebuilt = self.store.piece(self.job, "p1")
        self.assertNotEqual(rebuilt["commit_sha"], p["commit_sha"])
        self.pull(rebuilt["commit_sha"])
        self.tick()
        shas = [c.args[1:3] for c in self.git.create_status.call_args_list]
        self.assertEqual(shas, [(p["commit_sha"], "success"), (rebuilt["commit_sha"], "success")])
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        self.assertEqual(len(self.notices()), 2)

    def test_a_stale_status_is_not_reused_for_a_new_head(self):
        p = self.approved()
        self.posted[p["commit_sha"]] = [{"status": "success", "context": "fleet/verify"}]
        self.pull("new-unverified-head")
        self.tick()
        self.git.merge.assert_not_called()
        self.assertEqual(self.git.create_status.call_args.args[1:3], ("new-unverified-head", "failure"))

    def test_detection_is_cached_and_rechecked(self):
        p = self.approved()
        self.git.check_state.side_effect = lambda repo, sha: "none"
        self.git.create_status.side_effect = None
        self.pull(p["commit_sha"])
        self.eng.clock = lambda: 1000
        self.tick()
        self.tick()
        self.tick()
        integration = [c for c in self.git.has_workflows.call_args_list if c.args[1] == "integration"]
        head = [c for c in self.git.has_workflows.call_args_list if c.args[1] == p["commit_sha"]]
        self.assertEqual((len(integration), len(head)), (1, 1))
        self.eng.clock = lambda: 1000 + team_engine.CI_RECHECK_SECONDS + 1
        self.git.has_workflows.return_value = True  # the owner added CI by hand
        self.git.create_status.reset_mock()
        self.tick()
        integration = [c for c in self.git.has_workflows.call_args_list if c.args[1] == "integration"]
        self.assertEqual(len(integration), 2)
        self.git.create_status.assert_not_called()

    def test_a_merge_rechecks_detection(self):
        self.eng.team._integration_ci[(self.job, "o/r")] = (False, self.eng.clock())
        self.approved()
        self.git.pull.return_value = {"state": "closed", "merged": True}
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        self.assertNotIn((self.job, "o/r"), self.eng.team._integration_ci)

    def test_a_refused_status_post_is_shown_on_the_piece(self):
        p = self.approved()
        self.git.create_status.side_effect = gitea.GiteaError(403, "POST /repos/o/r/statuses: forbidden")
        self.pull(p["commit_sha"])
        created = datetime.fromisoformat("2026-10-07T10:00:00+00:00").timestamp()
        self.eng.clock = lambda: created + 10
        self.tick()
        q = self.store.piece(self.job, "p1")
        self.assertEqual(q["state"], "awaiting-ci")
        self.assertIn("could not post fleet/verify", q["note"])
        self.assertEqual(self.notices(), [])
        version = self.thread()["version"]
        for _ in range(5):  # backed off: no new post, no new note, no notice
            self.tick()
        self.assertEqual(self.git.create_status.call_count, 1)
        self.assertEqual(self.thread()["version"], version)
        self.eng.clock = lambda: created + 10 + team_engine.STATUS_RETRY_SECONDS + 1
        self.git.create_status.side_effect = lambda repo, sha, state, context, description: \
            self.posted.setdefault(sha, []).append({"status": state, "context": context})
        self.tick()  # the retry succeeds
        self.assertEqual(self.git.create_status.call_count, 2)
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "merged")
        self.assertEqual(len(self.notices()), 1)  # one notice across the retries

    def test_the_notice_is_posted_once_when_gitea_lags(self):
        p = self.approved()
        self.git.check_state.side_effect = lambda repo, sha: "none"  # the posted status is not read back yet
        self.pull(p["commit_sha"])
        created = datetime.fromisoformat("2026-10-07T10:00:00+00:00").timestamp()
        self.eng.clock = lambda: created + 10
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.notices()), 1)


class GiteaStatusTests(unittest.TestCase):
    def setUp(self):
        self.client = gitea.Client("https://git.example", "SECRET")

    def test_create_status_posts_to_the_sha(self):
        with patch.object(self.client, "request") as req:
            self.client.create_status("o/r", "abc", "success", "fleet/verify", "x" * 500)
        path, method, body = req.call_args.args
        self.assertEqual((path, method), ("/repos/o/r/statuses/abc", "POST"))
        self.assertEqual((body["state"], body["context"]), ("success", "fleet/verify"))
        self.assertEqual(len(body["description"]), gitea.STATUS_DESCRIPTION_LIMIT)

    def test_create_status_errors_never_carry_the_token(self):
        import io
        import urllib.error
        err = urllib.error.HTTPError("u", 403, "x", {}, io.BytesIO(b"denied for SECRET"))
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(gitea.GiteaError) as caught:
                self.client.create_status("o/r", "abc", "success", "fleet/verify", "ok")
        self.assertNotIn("SECRET", str(caught.exception))

    def test_has_workflows_reads_the_first_existing_directory_like_gitea(self):
        missing = gitea.GiteaError(404, "object does not exist")
        workflow = [{"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"}]
        with patch.object(self.client, "request", side_effect=[missing, missing]) as req:
            self.assertFalse(self.client.has_workflows("o/r", "integration"))
        self.assertEqual([c.args[0] for c in req.call_args_list],
                         ["/repos/o/r/contents/.gitea/workflows?ref=integration",
                          "/repos/o/r/contents/.github/workflows?ref=integration"])
        with patch.object(self.client, "request", side_effect=[missing, workflow]):
            self.assertTrue(self.client.has_workflows("o/r", "abc"))
        with patch.object(self.client, "request", side_effect=gitea.GiteaError(502, "down")):
            with self.assertRaises(gitea.GiteaError):
                self.client.has_workflows("o/r", "abc")

    def test_a_github_workflow_beside_a_gitea_dir_without_one_counts_as_ci(self):
        # Gitea 1.27 reads only .gitea/workflows when it exists and would run nothing here; the
        # fleet still treats .github/workflows/ci.yml as CI, so it never posts beside real CI.
        readme = [{"type": "file", "name": "README.md", "path": ".gitea/workflows/README.md"}]
        workflow = [{"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"}]
        with patch.object(self.client, "request", side_effect=[readme, workflow]) as req:
            self.assertTrue(self.client.has_workflows("o/r", "abc"))
        self.assertEqual(req.call_args_list[-1].args[0], "/repos/o/r/contents/.github/workflows?ref=abc")
        missing = gitea.GiteaError(404, "object does not exist")
        with patch.object(self.client, "request", side_effect=[readme, missing]):
            self.assertFalse(self.client.has_workflows("o/r", "abc"))

    def test_a_workflow_in_a_subdirectory_counts(self):
        # Gitea 1.27 lists the workflow directory recursively (ListEntriesRecursiveFast in
        # modules/actions/workflows.go), so .gitea/workflows/ci/test.yml runs as CI.
        replies = [[{"type": "file", "name": "notes.txt", "path": ".gitea/workflows/notes.txt"},
                    {"type": "dir", "name": "ci", "path": ".gitea/workflows/ci"}],
                   [{"type": "file", "name": "test.yml", "path": ".gitea/workflows/ci/test.yml"}]]
        with patch.object(self.client, "request", side_effect=replies) as req:
            self.assertTrue(self.client.has_workflows("o/r", "abc"))
        self.assertEqual(req.call_args_list[-1].args[0], "/repos/o/r/contents/.gitea/workflows/ci?ref=abc")
        replies = [[{"type": "dir", "name": "ci", "path": ".gitea/workflows/ci"}],
                   [{"type": "file", "name": "test.json", "path": ".gitea/workflows/ci/test.json"}],
                   gitea.GiteaError(404, "object does not exist")]
        with patch.object(self.client, "request", side_effect=replies):
            self.assertFalse(self.client.has_workflows("o/r", "abc"))  # only .yml and .yaml

    def test_workflow_listing_limit_is_unknown_for_enrollment(self):
        root = [{"type": "dir", "name": str(index),
                 "path": f".gitea/workflows/{index}"} for index in range(gitea.WORKFLOW_LISTINGS)]
        with patch.object(self.client, "request", return_value=root):
            self.assertTrue(self.client.has_workflows("o/r", "main"))
        with patch.object(self.client, "request", return_value=root):
            self.assertIsNone(self.client.has_workflows("o/r", "main", assume_on_limit=False))
        workflow = [{"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"}]
        def listing(path):
            if path.endswith("/.gitea/workflows?ref=main"):
                return root
            if path.endswith("/.github/workflows?ref=main"):
                return workflow
            return []
        with patch.object(self.client, "request", side_effect=listing):
            self.assertTrue(self.client.has_workflows("o/r", "main", assume_on_limit=False))

    def test_merge_pins_the_head_commit(self):
        with patch.object(self.client, "fetch_file", return_value='{"git_authority":{"merge":"agent"}}'), \
                patch.object(self.client, "request") as req:
            self.client.merge("o/r", 3, head="abc")
            self.client.merge("o/r", 4)
        self.assertEqual(req.call_args_list[0].args,
                         ("/repos/o/r/pulls/3/merge", "POST", {"Do": "merge", "head_commit_id": "abc"}))
        self.assertEqual(req.call_args_list[1].args, ("/repos/o/r/pulls/4/merge", "POST", {"Do": "merge"}))


class NewRepositoryTests(unittest.TestCase):
    """A repository the New team job dialog creates can be planned on and verified."""

    def test_a_new_repository_is_initialised_and_integration_branches_from_main(self):
        client = gitea.Client("https://git.example", "SECRET")
        with patch.object(client, "request", return_value={"full_name": "fleet/calc"}) as req:
            client.create_org_repo("fleet", "calc")
        body = req.call_args.args[2]
        self.assertEqual((body["auto_init"], body["default_branch"]), (True, "main"))
        replies = [gitea.GiteaError(404, "branch does not exist"), {"default_branch": "main"}, {}]
        with patch.object(client, "request", side_effect=replies) as req:
            client.ensure_branch("fleet/calc", "integration")
        self.assertEqual(req.call_args.args, ("/repos/fleet/calc/branches", "POST",
                                              {"new_branch_name": "integration", "old_branch_name": "main"}))

    def verify(self, files):
        """The default verify_command on a fresh repository's files, run here instead of a container."""
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("# calc\n")
            for name, text in files.items():
                (workspace / name).parent.mkdir(parents=True, exist_ok=True)
                (workspace / name).write_text(text)

            def run_here(path, command, timeout_seconds=None):
                snapshot = Path(directory + "-snapshot")
                shutil.copytree(path, snapshot)
                try:
                    done = subprocess.run(command.replace("python ", f"{sys.executable} ", 1), shell=True,
                                          cwd=snapshot, capture_output=True, text=True, timeout=60)
                finally:
                    shutil.rmtree(snapshot)
                return done.returncode == 0, done.stdout + done.stderr

            candidate = recovery.Candidate(workspace, "", True, "")
            command = project.DEFAULTS["verify_command"]
            with patch("fleet.isolation.verify", side_effect=run_here):
                return recovery.verify(candidate, command), command

    def test_the_first_piece_verifies_once_it_has_tests(self):
        verification, command = self.verify({})
        self.assertFalse(verification.passed)
        reason = engine.Engine._verification_reason(None, verification.detail, {"verify_command": command})
        self.assertIn("put test files in tests/test_*.py", reason)
        verification, _ = self.verify({"calc.py": "def add(a, b):\n    return a + b\n",
                                       "tests/test_calc.py": "import unittest\nfrom calc import add\n\n\n"
                                                             "class T(unittest.TestCase):\n"
                                                             "    def test_add(self):\n"
                                                             "        self.assertEqual(add(1, 2), 3)\n"})
        self.assertTrue(verification.passed, verification.detail)


if __name__ == "__main__":
    unittest.main()
