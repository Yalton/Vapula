"""Goal jobs (vap-ec0r.9): iterations on one branch until a stop condition holds or a cap is reached."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import recovery
from test_vapula_engine_beads import BEAD_WORKER, CALC, CFG, SETTINGS, TEST_CALC, git, run_unittests
from vapula import engine, goals
from vapula.store import Store


PASSING = "import unittest\nclass T(unittest.TestCase):\n    def test(self):\n        pass\n"


class ParseTests(unittest.TestCase):
    def test_stop_command_with_defaults(self):
        goal = goals.parse({"stop_command": "make check"})
        self.assertEqual(goal, {"mode": "check", "command": "make check", "target": None, "direction": None,
                                "max_iterations": 5, "max_minutes": 480, "token_budget": None,
                                "check_timeout_seconds": 600, "keep": "all"})

    def test_metric_command(self):
        goal = goals.parse({"metric_command": "./bench", "target": 2, "direction": "min", "max_iterations": 9})
        self.assertEqual((goal["mode"], goal["target"], goal["direction"], goal["max_iterations"]),
                         ("metric", 2.0, "min", 9))

    def test_refusals_name_the_field(self):
        for raw, field in (([], "goal"), ({}, "goal"), ({"stop_command": "a", "metric_command": "b"}, "goal"),
                           ({"stop_command": " "}, "stop_command"), ({"stop_command": "a", "target": 1}, "goal"),
                           ({"metric_command": "b", "direction": "min"}, "target"),
                           ({"metric_command": "b", "target": True, "direction": "min"}, "target"),
                           ({"metric_command": "b", "target": 1, "direction": "up"}, "direction"),
                           ({"stop_command": "a", "max_iterations": 51}, "max_iterations"),
                           ({"stop_command": "a", "max_minutes": 1}, "max_minutes"),
                           ({"stop_command": "a", "token_budget": 10}, "token_budget"),
                           ({"stop_command": "a", "check_timeout_seconds": True}, "check_timeout_seconds"),
                           ({"stop_command": "a", "shell": "x"}, "goal"),
                           ({"stop_command": "x" * 2001}, "stop_command"),
                           ({"metric_command": "b", "target": 1, "direction": "min", "keep": "worst"}, "keep"),
                           ({"stop_command": "a", "keep": 1}, "keep")):
            with self.subTest(raw=raw), self.assertRaises(goals.GoalError) as caught:
                goals.parse(raw)
            self.assertEqual(caught.exception.field, field)

    def test_no_token_limit_unless_the_submitter_sets_one(self):
        goal = goals.parse({"stop_command": "a"})
        self.assertIsNone(goal["token_budget"])
        self.assertEqual(goals.review_reserve(goal), 0)
        self.assertEqual(goals.cap_reason(goal, next_seq=1, elapsed_seconds=None, tokens_charged=10**9,
                                          iterations=[]), "")
        self.assertIn("no token limit (12 charged)", goals.pr_section(goal, "met", [], 12))
        self.assertEqual(goals.parse({"stop_command": "a", "token_budget": 100_000})["token_budget"], 100_000)

    def test_keep_best(self):
        goal = goals.parse({"metric_command": "b", "target": 1, "direction": "max", "keep": "best"})
        self.assertEqual(goal["keep"], "best")
        self.assertEqual(goals.parse({"stop_command": "a", "keep": "best"})["keep"], "best")  # stored, ignored

    def test_metric_is_the_last_line_that_is_one_number(self):
        self.assertEqual(goals.read_metric("ran 3 tests\n12.5\nok\n"), 12.5)
        self.assertIsNone(goals.read_metric("score: 4\n"))
        goal = goals.parse({"metric_command": "b", "target": 10, "direction": "max"})
        self.assertEqual(goals.evaluate(goal, True, "11\n"), ("passed", 11.0, True))
        self.assertEqual(goals.evaluate(goal, True, "9\n"), ("failed", 9.0, False))
        self.assertEqual(goals.evaluate(goal, False, "11\n"), ("failed", None, False))

    def test_check_input_warning(self):
        self.assertIn("bench.py", goals.check_input_warning("python bench.py --fast", ["bench.py", "src/a.py"]))
        self.assertIn("tools/run", goals.check_input_warning("./tools/run", ["tools/run"]))
        self.assertEqual(goals.check_input_warning("make check", ["src/a.py"]), "")

    def test_caps(self):
        goal = goals.parse({"stop_command": "a", "max_iterations": 2, "max_minutes": 5, "token_budget": 100_000})
        common = {"next_seq": 1, "elapsed_seconds": None, "tokens_charged": 0, "iterations": []}
        self.assertEqual(goals.cap_reason(goal, **common), "")
        self.assertIn("iteration cap", goals.cap_reason(goal, **{**common, "next_seq": 3}))
        self.assertIn("wall-clock", goals.cap_reason(goal, **{**common, "elapsed_seconds": 300}))
        self.assertIn("token budget", goals.cap_reason(goal, **{**common, "tokens_charged": 90_000}))
        # The loop also leaves the review its reserve: a quarter of a small budget, 25,000 here.
        self.assertEqual(goals.review_reserve(goal), 25_000)
        self.assertEqual(goals.cap_reason(goal, **{**common, "tokens_charged": 55_000}), "")
        self.assertIn("token budget", goals.cap_reason(goal, **{**common, "tokens_charged": 55_001}))
        self.assertEqual(goals.review_reserve(goals.parse({"stop_command": "a", "token_budget": 50_000_000})),
                         goals.REVIEW_RESERVE)
        failed = [{"seq": i, "outcome": "failed"} for i in (1, 2, 3)]
        self.assertIn("stuck", goals.cap_reason(goal, **{**common, "iterations": failed}))


class GoalFixture:
    CONTACT = "local"
    GOAL = {"stop_command": "test -f done.txt", "max_iterations": 3}
    BASELINE = (False, "not yet at the start")  # what the goal's check answers on the base, before iteration 1

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        env = patch.dict(os.environ, {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                                      "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                                      "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto",
                                      "GIT_CONFIG_VALUE_0": "false"})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("claude" if self.CONTACT == "claude" else "local", "")
        self.offset = 0  # seconds the engine's clock runs ahead of real time
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=MagicMock(), beads=True, clock=lambda: time.time() + self.offset)
        self.tid = self.store.create_direct(self.CONTACT, "o/r", "Make a calculator", past_gate="on",
                                            goal=goals.parse(self.GOAL))
        self.gate = patch.object(self.eng, "_publication_gate", return_value=True)
        self.gate.start()
        self.addCleanup(lambda: self.gate.stop() if self.gate is not None else None)
        self.branch = f"direct/{self.tid}"
        # The thread repository as _ensure_thread_repo leaves it: a checkout of the base.
        self.repo = self.eng.thread_repo(self.store.thread(self.tid))
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / "tests" / "__init__.py").write_text("")
        (self.repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
        git(self.repo, "init", "-q", "-b", self.branch)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "initial")
        self.initial = git(self.repo, "rev-parse", "HEAD")
        self.checks = [self.BASELINE]  # (passed, output) the goal's check answers, in order
        for target, kwargs in (("fleet.launch.start", {"return_value": (BEAD_WORKER, "")}),
                               ("fleet.launch.stop_and_revoke", {"return_value": {}}),
                               ("fleet.isolation.new_direct_name", {"return_value": BEAD_WORKER.container}),
                               ("fleet.isolation.running_containers", {"return_value": set()}),
                               ("fleet.isolation.reclaim_candidate", {}),
                               ("fleet.isolation.verify", {"side_effect": lambda *a, **k: self.checks.pop(0)}),
                               ("fleet.recovery.verify", {"side_effect": run_unittests}),
                               ("fleet.recovery.push", {}),
                               ("fleet.recovery.import_candidate", {"wraps": recovery.import_candidate}),
                               ("vapula.worker_events.fetch_events", {"return_value": []})):
            patcher = patch(target, **kwargs)
            # fleet.isolation.verify (the goal's check) is self.check; fleet.recovery.verify self.verify.
            name = "check" if target == "fleet.isolation.verify" else target.rsplit(".", 1)[1]
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(engine.Engine, "_worker_outcome", return_value="FINISHED")
        patcher.start()
        self.addCleanup(patcher.stop)

    def thread(self):
        return self.store.thread(self.tid)

    def step(self):
        self.eng.step(self.thread())

    def launch(self):
        self.step()  # queued -> running
        self.assertEqual(self.thread()["state"], "running", self.thread()["reason"])
        return self.store.current_attempt(self.tid)

    def iterate(self, files, check=(False, "not yet")):
        """Run one iteration: its worker writes *files*, verification runs, the check answers *check*."""
        workspace = Path(self.launch()["workspace"])
        for name, text in files.items():
            (workspace / name).parent.mkdir(parents=True, exist_ok=True)
            (workspace / name).write_text(text)
        self.checks.append(check)
        self.step()  # running -> publishing
        self.assertEqual(self.thread()["state"], "publishing", self.thread()["reason"])
        self.step()  # publishing: verified, committed and checked, or refused
        return self.store.current_attempt(self.tid)

    def rows(self):
        """The iterations, without the baseline (iteration 0)."""
        return [(r["seq"], r["outcome"], r["check_result"]) for r in self.store.goal_iterations(self.tid, 0)
                if r["seq"] >= 1]

    def commits(self):
        return git(self.repo, "log", "--format=%s").splitlines()


class LoopTests(GoalFixture, unittest.TestCase):
    def test_goal_job_never_runs_past_the_usage_gate(self):
        self.assertEqual(self.thread()["past_gate"], "off")

    def test_iterations_commit_until_the_check_passes_then_one_pull_request(self):
        first = self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        self.assertEqual(first["workspace"], str(self.root / f"{self.tid}-1-iter1-1"))
        self.assertEqual(self.rows(), [(1, "committed", "failed")])
        # Each committed iteration reaches the job's branch at once.
        self.push.assert_called_once_with(self.repo, self.branch, token="T", remote_url="https://g/o/r.git",
                                          sha=first["commit_sha"])
        # The check ran in the isolated verifier on the candidate, with the goal's timeout.
        args, kwargs = self.check.call_args
        self.assertEqual((args[1], kwargs), ("test -f done.txt", {"timeout_seconds": 600}))
        second = self.iterate({"done.txt": "yes\n"}, check=(True, "ok"))
        thread = self.thread()
        self.assertEqual((thread["state"], thread["goal_outcome"], second["stage"]), ("publishing", "met", "committed"))
        self.assertEqual(self.commits()[:2], [f"Goal iteration 2: Make a calculator (fleet {self.tid})",
                                              f"Goal iteration 1: Make a calculator (fleet {self.tid})"])
        prompt = engine.launch.start.call_args.args[1]
        self.assertIn("iteration 1: committed", prompt)
        self.assertIn("not yet", prompt)  # the last check's output
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        self.step()  # publishing -> awaiting-ci
        self.assertEqual((self.thread()["state"], self.thread()["pr_number"]), ("awaiting-ci", 7))
        text = repr(self.git.open_pull.call_args)
        self.assertIn("Goal met: Make a calculator", text)
        self.assertIn("| 1 | `" + first["commit_sha"][:10], text)
        self.assertIn("| 2 | `" + second["commit_sha"][:10] + "` | passed", text)
        # With green CI, an approving exact-head review, and repository authority, it merges.
        self.store.add_review(self.tid, str(second["id"]), "publication", 1, "reviewer", "model",
                              "approve", [], scope_hash=second["commit_sha"])
        self.git.pull.return_value = {"state": "open", "merged": False, "head": {"sha": second["commit_sha"]}}
        self.git.check_state.return_value = "green"
        self.step()
        self.assertEqual(self.thread()["state"], "merged")
        self.git.merge.assert_called_once_with("o/r", 7, head=second["commit_sha"])

    def test_goal_pull_without_review_finishes_for_the_owner_even_with_green_ci(self):
        self.git.settings.return_value = dict(SETTINGS, publication_review=False)
        url = "https://g/o/r/pulls/7"
        builder = self.iterate({"done.txt": "yes\n", "calc.py": CALC, "tests/test_calc.py": TEST_CALC},
                               check=(True, "ok"))
        self.git.open_pull.return_value = {"number": 7, "html_url": url}
        self.step()
        self.assertEqual(self.thread()["state"], "awaiting-ci", self.thread()["reason"])
        self.git.pull.return_value = {"state": "open", "head": {"sha": builder["commit_sha"]}}
        self.git.check_state.return_value = "green"
        self.step()
        self.git.merge.assert_not_called()
        self.assertEqual(self.thread()["state"], "done")
        self.assertIn("publication review was disabled", self.thread()["reason"])
        self.assertEqual(self.store.pulls(self.tid)[0]["state"], "open")

    def test_goal_pull_cannot_merge_an_older_approved_head_after_repair(self):
        builder = self.iterate({"done.txt": "yes\n", "calc.py": CALC, "tests/test_calc.py": TEST_CALC},
                               check=(True, "ok"))
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        self.step()
        for round_, head in enumerate((self.initial, builder["commit_sha"]), 1):
            self.store.add_review(self.tid, str(builder["id"]), "publication", round_, "reviewer", "model",
                                  "approve", [], scope_hash=head)
        self.git.pull.return_value = {"state": "open", "head": {"sha": self.initial}}
        self.git.check_state.return_value = "green"
        self.step()
        self.git.merge.assert_not_called()
        self.assertEqual(self.thread()["state"], "done")
        self.assertIn("head changed after its publication review", self.thread()["reason"])

    def test_a_needs_owner_note_is_never_committed_by_a_goal_iteration(self):
        # Goal iterations hand nothing to the owner: the note is dropped and the iteration is judged as usual.
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC, ".fleet-needs-owner.md": "Which?\n"})
        self.assertEqual(self.rows(), [(1, "committed", "failed")])
        self.assertNotIn(".fleet-needs-owner.md", git(self.repo, "ls-files"))
        said = [row["event"]["text"] for row in self.store.events(self.tid)
                if row["event"].get("type") == "fleet.say"]
        self.assertTrue(any("Which?" in text for text in said), said)

    def test_a_goal_iteration_that_only_asks_the_owner_says_so_in_its_reason(self):
        self.iterate({".fleet-needs-owner.md": "Which metric?\n"})
        self.assertIn("the agent asked the owner: Which metric?", self.thread()["reason"])

    def test_iteration_cap_opens_a_not_met_pull_request(self):
        for i in range(3):
            self.iterate({f"tests/test_f{i}.py": PASSING})
        self.step()  # queued at 4: the cap ends the loop
        thread = self.thread()
        self.assertEqual((thread["state"], thread["goal_outcome"]), ("publishing", "not met: iteration cap reached (3)"))
        self.assertEqual(engine.launch.start.call_count, 3)
        self.assertTrue(engine.pr_title(thread).startswith("Goal not met: "))

    def test_failed_verification_is_not_committed_but_counts_and_three_end_the_loop(self):
        for _ in range(3):
            self.iterate({"tests/test_bad.py": "import unittest\nclass T(unittest.TestCase):\n"
                                               "    def test(self):\n        self.fail('no')\n"})
        self.assertEqual([r[1] for r in self.rows()], ["failed"] * 3)
        self.assertEqual(self.commits(), ["initial"])
        self.assertEqual(self.check.call_count, 1)  # the baseline only: a failed verification runs no check
        self.step()
        thread = self.thread()
        self.assertEqual(thread["state"], "failed")
        self.assertIn("stuck", thread["reason"])
        self.assertIn("no iteration was committed", thread["reason"])
        self.push.assert_not_called()

    def test_gate_pause_waits_without_counting_an_iteration(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.cap.decide.return_value = (None, "usage over the gate")
        self.step()
        thread = self.thread()
        self.assertEqual(thread["reason"], "usage over the gate")
        self.assertEqual(engine.launch.start.call_count, 1)
        self.assertEqual((thread["bead_seq"], len(self.rows())), (2, 1))
        self.assertFalse(self.cap.decide.call_args.args[0].past_gate)
        self.cap.decide.return_value = ("local", "")
        self.store.set_state(self.tid, "queued", "", resume_at="")
        self.launch()
        self.assertEqual(self.rows()[-1][:2], (2, "running"))

    def test_restart_after_the_commit_records_the_iteration_without_redoing_it(self):
        first = self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        commits = self.commits()
        # A crash between the commit and recording it: the row still running, the thread publishing.
        self.store.goal_iteration_finish(self.tid, 0, 1, "running")
        self.store.set_state(self.tid, "publishing", "", bead_seq=1)
        restarted = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                  mirror=MagicMock(), beads=True, clock=lambda: time.time() + self.offset)
        with patch.object(restarted, "_publication_gate", return_value=True):
            restarted.step(self.thread())
        self.assertEqual(self.commits(), commits)
        self.assertEqual(self.check.call_count, 2)  # the baseline and iteration 1: never checked again
        self.assertEqual(self.rows(), [(1, "committed", "failed")])
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        self.assertEqual(self.store.goal_iterations(self.tid, 0)[1]["commit_sha"], first["commit_sha"])

    def test_wall_clock_stops_a_running_iteration_and_publishes_what_was_committed(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.launch()
        self.offset += 480 * 60  # the default wall-clock cap, from the first iteration's launch
        self.step()
        thread = self.thread()
        self.assertEqual(thread["state"], "publishing")
        self.assertIn("wall-clock cap", thread["goal_outcome"], (thread["state"], thread["reason"]))
        self.assertEqual(self.rows()[-1][:2], (2, "failed"))
        engine.launch.stop_and_revoke.assert_called()

    def test_stop_mid_loop_keeps_committed_iterations_on_the_branch(self):
        first = self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.launch()
        with patch.object(self.eng, "_quiesce_attempt"):  # CI has no Docker
            self.eng.stop(self.tid)
        self.assertEqual(self.thread()["state"], "stopped")
        self.assertEqual(self.push.call_args.kwargs["sha"], first["commit_sha"])
        self.assertEqual(self.push.call_args.args[1], self.branch)

    def test_release_mid_loop_pushes_the_committed_iterations(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        head = git(self.repo, "rev-parse", "HEAD")
        self.launch()
        with patch.object(self.eng, "_quiesce_attempt"):  # CI has no Docker
            self.eng.stop(self.tid)
        branch = self.eng.release(self.tid)
        self.assertEqual(branch, engine.release_branch(self.tid, head))
        self.assertEqual(self.push.call_args.kwargs["sha"], head)

    def test_a_retry_after_the_loop_ended_only_publishes_it(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.store.set_state(self.tid, "stalled", "publication review stalled", goal_outcome="not met: x")
        self.eng.retry(self.tid)  # recorded; the next tick applies it
        self.eng._start_follow_ups()
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("publishing", 2))
        self.store.set_state(self.tid, "stalled", "ci", pr_number=7)
        with self.assertRaises(ValueError):
            self.eng.retry(self.tid)

    def test_retry_after_a_stall_publishes_a_finished_iteration_instead_of_rerunning_it(self):
        workspace = Path(self.launch()["workspace"])
        (workspace / "calc.py").write_text(CALC)
        (workspace / "tests" / "test_calc.py").write_text(TEST_CALC)
        self.step()  # running -> publishing: the worker finished
        self.store.set_state(self.tid, "stalled", "push failed")
        self.eng.retry(self.tid)
        self.eng._start_follow_ups()
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("publishing", 1))
        self.checks.append((False, "not yet"))
        self.step()
        self.assertEqual(self.rows(), [(1, "committed", "failed")])
        self.assertEqual(engine.launch.start.call_count, 1)

    def test_retry_after_a_committed_iteration_whose_push_failed_publishes_it(self):
        self.push.side_effect = [RuntimeError("gitea down"), None]
        workspace = Path(self.launch()["workspace"])
        (workspace / "calc.py").write_text(CALC)
        (workspace / "tests" / "test_calc.py").write_text(TEST_CALC)
        self.step()
        self.checks.append((False, "not yet"))
        with self.assertRaises(RuntimeError):
            self.eng._on_publishing(self.thread())
        commits = self.commits()
        self.store.set_state(self.tid, "stalled", "push failed")
        self.eng.retry(self.tid)
        self.eng._start_follow_ups()
        self.step()
        self.assertEqual(self.commits(), commits)  # never committed twice
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        self.assertEqual(engine.launch.start.call_count, 1)

    def test_the_check_never_outlasts_the_wall_clock(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        workspace = Path(self.launch()["workspace"])
        (workspace / "more.py").write_text("x = 1\n")
        self.offset = 480 * 60 - 100  # 100 seconds left
        self.checks.append((False, "not yet"))
        self.step()
        self.step()
        self.assertEqual(self.check.call_count, 3)
        self.assertLessEqual(self.check.call_args.kwargs["timeout_seconds"], 100)
        self.assertLessEqual(self.verify.call_args.kwargs["timeout_seconds"], 100)

    def test_no_check_starts_once_the_wall_clock_ran_out(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        workspace = Path(self.launch()["workspace"])
        (workspace / "more.py").write_text("x = 1\n")
        self.step()  # running -> publishing
        self.offset = 480 * 60
        self.step()
        thread = self.thread()
        self.assertIn("wall-clock cap", thread["goal_outcome"])
        self.assertEqual((self.check.call_count, self.verify.call_count), (2, 1))
        self.assertEqual(self.rows()[-1][:2], (2, "failed"))

    def test_a_check_that_reads_files_the_loop_changed_is_flagged_in_the_pull_request(self):
        self.iterate({"done.txt": "yes\n", "tests/test_calc.py": TEST_CALC, "calc.py": CALC}, check=(True, "ok"))
        text = engine._read_regular(engine.pr_body_path(self.repo))
        self.assertIn("done.txt", text)
        self.assertIn("edited files the check uses", text)

    def test_a_finished_loop_with_a_pull_request_ignores_pending_messages(self):
        self.store.set_state(self.tid, "stalled", "ci", goal_outcome="met", pr_number=7)
        self.store.add_message(self.tid, "one more")
        version = self.thread()["version"]
        self.eng._start_follow_ups()
        self.eng._start_follow_ups()
        self.assertEqual(self.thread()["version"], version)

    def test_a_finished_loop_takes_no_message(self):
        self.store.set_state(self.tid, "awaiting-ci", "", goal_outcome="met", pr_number=7)
        with self.assertRaises(PermissionError):
            self.eng.post_message(self.tid, "one more")


class BaselineTests(GoalFixture, unittest.TestCase):
    GOAL = {"metric_command": "python bench.py", "target": 2, "direction": "min", "max_iterations": 2}
    BASELINE = (True, "warming up\n10\n")

    def baseline(self):
        return self.store.goal_iterations(self.tid, 0)[0]

    def test_the_check_runs_on_the_base_before_iteration_1_and_is_iteration_0(self):
        self.launch()
        row = self.baseline()
        self.assertEqual((row["seq"], row["outcome"], row["metric"], row["commit_sha"]),
                         (0, "baseline", 10.0, self.initial))
        args, kwargs = self.check.call_args_list[0]
        self.assertEqual((Path(args[0]), args[1]), (self.repo, "python bench.py"))
        self.assertLessEqual(kwargs["timeout_seconds"], 600)
        prompt = engine.launch.start.call_args.args[1]
        self.assertIn("baseline", prompt)
        self.assertIn("Best metric so far: 10", prompt)
        self.assertIn("warming up", prompt)  # the baseline check's output is the last check

    def test_the_baseline_is_not_an_iteration_and_shows_in_the_pull_request(self):
        first = self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC}, check=(True, "7\n"))
        self.iterate({"tests/test_b.py": PASSING}, check=(True, "3\n"))
        self.step()  # queued at 3: two iterations ran, the baseline does not count
        thread = self.thread()
        self.assertEqual(thread["goal_outcome"], "not met: iteration cap reached (2)")
        self.assertEqual(engine.launch.start.call_count, 2)
        text = engine._read_regular(engine.pr_body_path(self.repo))
        self.assertIn(f"| 0 (baseline) | `{self.initial[:10]}` | failed | 10 |", text)
        self.assertIn("| 1 | `" + first["commit_sha"][:10], text)

    def test_a_baseline_check_still_running_waits_without_launching(self):
        self.eng.verifications = engine.Verifications(background=True)
        release = __import__("threading").Event()
        self.check.side_effect = lambda *a, **k: (release.wait(10), self.checks.pop(0))[1]
        self.step()
        self.assertEqual(self.thread()["state"], "queued")
        self.assertIn("baseline", self.thread()["reason"])
        engine.launch.start.assert_not_called()
        self.assertEqual(self.baseline()["outcome"], "running")
        release.set()
        for _ in range(100):
            if not self.eng.verifications.busy(self.repo):
                break
            time.sleep(0.05)
        self.launch()
        self.assertEqual(self.baseline()["outcome"], "baseline")

    def test_a_restart_during_the_baseline_checks_again_and_keeps_one_row(self):
        self.store.goal_iteration_start(self.tid, 0, 0, 0)  # the baseline started before a restart
        started = self.baseline()["created_at"]
        self.launch()
        rows = self.store.goal_iterations(self.tid, 0)
        self.assertEqual([(r["seq"], r["outcome"]) for r in rows], [(0, "baseline"), (1, "running")])
        self.assertEqual(rows[0]["created_at"], started)  # the wall clock runs from the first try
        self.assertEqual(self.check.call_count, 1)


class BaselineWallClockTests(GoalFixture, unittest.TestCase):
    def test_a_baseline_check_that_keeps_failing_ends_at_the_wall_clock(self):
        self.check.side_effect = OSError("verifier unavailable")
        self.step()
        self.step()
        self.assertEqual(self.thread()["state"], "queued")
        calls = self.check.call_count
        self.offset += 480 * 60
        self.step()
        thread = self.thread()
        self.assertEqual(thread["state"], "failed", thread["reason"])
        self.assertIn("wall-clock cap", thread["goal_outcome"])
        self.assertEqual(self.check.call_count, calls)  # no check starts once the clock is spent
        engine.launch.start.assert_not_called()


class AlreadyMetTests(GoalFixture, unittest.TestCase):
    BASELINE = (True, "ok")

    def test_a_goal_already_met_ends_with_no_worker_and_no_pull_request(self):
        self.step()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["goal_outcome"]), ("merged", "already met"))
        self.assertIn("already met", thread["reason"])
        engine.launch.start.assert_not_called()
        self.push.assert_not_called()
        self.git.open_pull.assert_not_called()
        self.assertEqual([(r["seq"], r["outcome"]) for r in self.store.goal_iterations(self.tid, 0)],
                         [(0, "baseline")])
        said = [e["event"].get("text", "") for e in self.store.events(self.tid)]
        self.assertTrue(any("already met" in text and "no change" in text for text in said), said)
        self.step()  # a finished job stays finished
        self.assertEqual(self.thread()["state"], "merged")
        engine.launch.start.assert_not_called()

    def test_the_job_shows_no_branch_it_never_pushed(self):
        from vapula import jobs, mcp
        self.step()
        row = self.store.thread(self.tid)
        body = jobs.view(dict(row, branch=row.get("branch") or self.branch))
        self.assertIsNone(body["branch"])
        self.assertNotIn("Branch ", mcp.describe(body))


class KeepBestTests(GoalFixture, unittest.TestCase):
    """keep: best drops an iteration that made the metric worse instead of committing it (vap-9es5)."""
    GOAL = {"metric_command": "python bench.py", "target": 2, "direction": "min", "max_iterations": 4,
            "keep": "best"}
    BASELINE = (True, "10\n")

    def test_an_iteration_worse_than_the_best_is_discarded_and_the_branch_stays_put(self):
        first = self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC}, check=(True, "8\n"))
        kept = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(kept, first["commit_sha"])
        self.iterate({"tests/test_b.py": PASSING}, check=(True, "9\n"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), kept)  # the thread repository never moved
        self.assertEqual(self.rows(), [(1, "committed", "failed"), (2, "discarded", "failed")])
        row = self.store.goal_iterations(self.tid, 0)[2]
        self.assertEqual((row["metric"], row["commit_sha"]), (9.0, ""))
        self.assertEqual(self.push.call_count, 1)  # only the kept iteration reached the branch
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 3))
        third = self.launch()
        self.assertEqual(third["starting_sha"], kept)  # the next iteration starts from the best
        prompt = engine.launch.start.call_args.args[1]
        self.assertIn("iteration 2: discarded", prompt)
        self.assertIn("Best metric so far: 8", prompt)
        workspace = Path(third["workspace"])
        (workspace / "tests" / "test_c.py").write_text(PASSING)
        self.checks.append((True, "no number\n"))  # an unreadable metric is no better than the best
        self.step()
        self.step()
        self.assertEqual(self.rows()[-1][:2], (3, "discarded"))
        self.iterate({"tests/test_d.py": PASSING}, check=(True, "8\n"))  # as good as the best: kept
        self.assertEqual(self.rows()[-1][:2], (4, "committed"))
        self.step()  # the iteration cap ends the loop
        text = engine._read_regular(engine.pr_body_path(self.repo))
        self.assertIn("| 2 | discarded | failed | 9 |", text)
        self.assertIn("keep: best", text)
        self.assertEqual(len(self.commits()), 3)  # initial, 1 and 4

    def test_a_restart_after_deciding_to_discard_never_checks_again(self):
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC}, check=(True, "8\n"))
        workspace = Path(self.launch()["workspace"])
        (workspace / "tests" / "test_b.py").write_text(PASSING)
        self.step()  # running -> publishing
        self.checks.append((True, "9\n"))
        finish = self.store.goal_iteration_finish

        def crash(tid, series, seq, outcome, **kwargs):
            if outcome == "discarded":
                raise RuntimeError("controller died")
            return finish(tid, series, seq, outcome, **kwargs)

        with patch.object(self.store, "goal_iteration_finish", side_effect=crash), \
                self.assertRaises(RuntimeError):
            self.eng._on_publishing(self.thread())
        calls = self.check.call_count
        restarted = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                  mirror=MagicMock(), beads=True, clock=lambda: time.time() + self.offset)
        restarted.step(self.thread())
        self.assertEqual(self.check.call_count, calls)
        self.assertEqual(self.rows()[-1][:2], (2, "discarded"))
        self.assertEqual(self.thread()["bead_seq"], 3)

    def test_keep_all_commits_a_worse_iteration(self):
        self.store.set_state(self.tid, "queued", "")
        with self.store._connect() as db:
            db.execute("UPDATE threads SET goal_json = ? WHERE id = ?",
                       (json.dumps({**goals.parse(self.GOAL), "keep": "all"}), self.tid))
        self.iterate({"calc.py": CALC, "tests/test_calc.py": TEST_CALC}, check=(True, "8\n"))
        self.iterate({"tests/test_b.py": PASSING}, check=(True, "9\n"))
        self.assertEqual(self.rows(), [(1, "committed", "failed"), (2, "committed", "failed")])


class TokenBudgetTests(GoalFixture, unittest.TestCase):
    CONTACT = "claude"
    GOAL = {"stop_command": "test -f done.txt", "max_iterations": 9, "token_budget": 100_000}

    def test_each_grant_is_held_to_what_is_left_and_the_budget_ends_the_loop(self):
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 20_000, "output_tokens": 10_000}
        self.iterate({"tests/test_a.py": PASSING})
        # The grant leaves the review reserve (25,000 of a 100,000 budget) untouched.
        self.assertEqual(engine.launch.start.call_args.kwargs["settings"]["broker_budget"], 75_000)
        self.assertEqual(self.store.current_attempt(self.tid)["tokens_spent"], 30_000)
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 26_000, "output_tokens": 0}
        self.iterate({"tests/test_b.py": PASSING})
        self.assertEqual(engine.launch.start.call_args.kwargs["settings"]["broker_budget"], 45_000)
        self.step()  # 44,000 left: below a useful grant plus the review reserve
        thread = self.thread()
        self.assertEqual(thread["state"], "publishing")
        self.assertIn("token budget spent (56,000 of 100,000", thread["goal_outcome"])

    def test_a_goal_with_no_token_limit_grants_none_and_keeps_going(self):
        with self.store._connect() as db:
            db.execute("UPDATE threads SET goal_json = ? WHERE id = ?",
                       (json.dumps(goals.parse({"stop_command": "test -f done.txt", "max_iterations": 9})),
                        self.tid))
        self.git.settings.return_value = dict(SETTINGS, broker_budget=None)  # the repository sets none either
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 4_000_000, "output_tokens": 0}
        self.iterate({"tests/test_a.py": PASSING})
        self.assertIsNone(engine.launch.start.call_args.kwargs["settings"]["broker_budget"])
        self.assertEqual(self.store.current_attempt(self.tid)["token_budget"], 0)
        self.iterate({"tests/test_b.py": PASSING})  # 4M charged is no reason to stop
        self.assertEqual(self.thread()["goal_outcome"], "")

    def test_a_failed_launch_is_charged_its_grant_or_what_the_broker_reported(self):
        engine.launch.start.side_effect = RuntimeError("docker refused")
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 10, "output_tokens": 5}
        self.step()
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 15)
        engine.launch.stop_and_revoke.return_value = {}  # no report: the whole grant
        self.store.set_state(self.tid, "queued", "")
        self.step()
        self.assertEqual(self.store.current_attempt(self.tid)["token_budget"], 75_000 - 15)
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 75_000)

    def test_a_usage_limit_pause_mid_iteration_is_charged_and_resumes_the_same_iteration(self):
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 30_000, "output_tokens": 0}
        self.iterate({"tests/test_a.py": PASSING})
        paused = self.launch()
        self.assertEqual((paused["bead_seq"], paused["token_budget"]), (2, 45_000))
        (Path(paused["workspace"]) / "half.txt").write_text("half done\n")
        self.store.add_events(self.tid, [{"id": "quota-2", "type": "error", "error": "You've hit your usage limit"}],
                              bead_seq=2)
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 15_000, "output_tokens": 5_000}
        with patch.object(self.eng, "_worker_outcome", return_value="ERROR"), \
                patch("fleet.recovery.save_wip", return_value="wip"):
            self.step()
        self.assertEqual(self.thread()["state"], "usage-wait")
        self.assertEqual(self.store.attempt(paused["id"])["status"], "usage-wait")
        self.assertEqual(self.store.attempt(paused["id"])["tokens_spent"], 20_000)
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 50_000)
        self.assertEqual(self.rows(), [(1, "committed", "failed"), (2, "running", "")])
        self.store.set_state(self.tid, "queued", "usage available again; resuming", resume_at="")
        resumed = self.launch()
        self.assertEqual((resumed["bead_seq"], resumed["continuation_of"]), (2, paused["id"]))
        self.assertEqual(resumed["token_budget"], 25_000)  # held to what is left after the pause and reserve
        self.assertEqual(engine.launch.start.call_args.kwargs["settings"]["broker_budget"], 25_000)
        self.assertEqual((Path(resumed["workspace"]) / "half.txt").read_text(), "half done\n")
        rows = self.store.goal_iterations(self.tid, 0)
        self.assertEqual((len(rows), rows[-1]["attempt_id"]), (3, resumed["id"]))  # the baseline, 1 and 2
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 10_000, "output_tokens": 0}
        self.checks.append((False, "not yet"))
        self.step()
        self.step()
        self.assertEqual(self.rows(), [(1, "committed", "failed"), (2, "committed", "failed")])
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 60_000)
        self.assertEqual(self.thread()["bead_seq"], 3)

    def test_open_requests_charge_the_whole_grant(self):
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 1, "output_tokens": 1, "pending_requests": 1}
        self.iterate({"a.txt": "a\n"})
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 75_000)


class ReviewBudgetTests(GoalFixture, unittest.TestCase):
    """The publication reviewer and repair spend the goal's frontier budget too (vap-me3k)."""
    CONTACT = "claude"
    GOAL = {"stop_command": "test -f done.txt", "token_budget": 1_000_000}  # review reserve 150,000

    def setUp(self):
        super().setUp()
        self.gate.stop()  # the real publication review runs here
        self.gate = None
        self.git.settings.return_value = dict(SETTINGS, publication_review=True)
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        self.spawn = patch.object(self.eng, "spawn", return_value=BEAD_WORKER)
        self.spawn.start()
        self.addCleanup(self.spawn.stop)
        resolved = patch.object(self.eng, "_publication_engine",
                                side_effect=lambda thread, builder: self.eng.cfg.engine_for("claude", "claude"))
        resolved.start()
        self.addCleanup(resolved.stop)

    def meet(self, spent):
        """One iteration that meets the goal, its worker charged *spent* tokens; the loop ends publishing."""
        engine.launch.stop_and_revoke.return_value = {"input_tokens": spent, "output_tokens": 0}
        with patch.object(self.eng, "_publication_gate", return_value=False):
            self.iterate({"done.txt": "yes\n", "calc.py": CALC, "tests/test_calc.py": TEST_CALC},
                         check=(True, "ok"))
        self.assertEqual((self.thread()["state"], self.thread()["goal_outcome"]), ("publishing", "met"))

    def reviewer(self, role):
        return next(a for a in self.store.attempts(self.tid) if a["role"] == role)

    def finish(self, role, verdict=None, spent=0):
        """The *role* worker finishes, having spent *spent* tokens and written *verdict*."""
        attempt = self.reviewer(role)
        if verdict is not None:
            (Path(attempt["workspace"]) / ".fleet-review.json").write_text(json.dumps(verdict))
        engine.launch.stop_and_revoke.return_value = {"input_tokens": spent, "output_tokens": 0}
        with patch.object(self.eng, "worker_status", return_value="FINISHED"):
            self.step()

    def test_the_reviewer_is_charged_and_its_grant_held_to_what_is_left(self):
        self.meet(700_000)
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 700_000)
        self.step()  # the reviewer starts
        attempt = self.reviewer("publication-review")
        self.assertEqual(self.eng.spawn.call_args.args[6]["broker_budget"], 300_000)
        self.assertEqual(attempt["token_budget"], 300_000)
        self.finish("publication-review", {"verdict": "approve", "notes": [], "risk": "low",
                                           "risk_reasons": ["small"]}, spent=120_000)
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 820_000)
        self.step()  # the verdict is consumed: push and open the pull request
        self.assertEqual(self.thread()["state"], "awaiting-ci")
        self.assertIn("Fresh-context review", self.git.open_pull.call_args.kwargs["body"])

    def test_a_spent_budget_skips_the_review_and_the_pull_request_says_so(self):
        self.meet(900_000)  # 100,000 left: less than the review reserve
        self.step()
        self.assertEqual(self.eng.spawn.call_count, 1)  # the iteration only: no reviewer
        self.assertEqual(self.thread()["state"], "awaiting-ci")
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("**Fresh-context review**", body)
        self.assertIn("Skipped for commit", body)
        self.assertIn("token budget is spent (900,000 of 1,000,000", body)
        self.git.set_risk_label.assert_not_called()
        self.assert_goal_handoff("the goal's token budget is spent")

    def assert_goal_handoff(self, reason):
        head = self.store.current_attempt(self.tid)["commit_sha"]
        self.git.pull.return_value = {"state": "open", "head": {"sha": head}}
        self.git.check_state.return_value = "green"
        self.step()
        self.git.merge.assert_not_called()
        self.assertEqual(self.thread()["state"], "done")
        self.assertIn(reason, self.thread()["reason"])
        self.assertEqual(self.store.pulls(self.tid)[0]["state"], "open")

    def test_a_repair_the_budget_cannot_pay_for_is_skipped(self):
        self.meet(700_000)
        self.step()
        self.finish("publication-review", {"verdict": "changes", "notes": ["rename x"], "risk": "medium",
                                           "risk_reasons": ["naming"]}, spent=200_000)  # 100,000 left
        self.step()  # no repair: publish with the reviewer's verdict
        self.assertFalse(any(a["role"] == "publication-repair" for a in self.store.attempts(self.tid)))
        self.assertEqual(self.thread()["state"], "awaiting-ci")
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("Verdict: **changes**", body)
        self.assertIn("skipped", body)
        self.assertIn("rename x", body)

    def test_a_repair_is_charged_and_its_grant_held_to_what_is_left(self):
        self.meet(500_000)
        self.step()
        self.finish("publication-review", {"verdict": "changes", "notes": ["rename x"], "risk": "medium",
                                           "risk_reasons": ["naming"]}, spent=100_000)
        self.step()  # the repair starts with what is left
        repair = self.reviewer("publication-repair")
        self.assertEqual((self.eng.spawn.call_args.args[6]["broker_budget"], repair["token_budget"]),
                         (400_000, 400_000))
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 0, "output_tokens": 0, "pending_requests": 1}
        with patch.object(self.eng, "worker_status", return_value="ERROR"):
            self.step()
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 1_000_000)  # the open grant, whole

    def test_a_reviewer_that_ran_out_of_budget_falls_back_to_the_skip_section(self):
        self.meet(700_000)
        self.step()
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 0, "output_tokens": 0, "pending_requests": 1}
        with patch.object(self.eng, "worker_status", return_value="ERROR"):
            self.step()  # the reviewer ended unfinished and its whole grant is charged: nothing is left
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 1_000_000)
        self.assertEqual(self.thread()["state"], "awaiting-ci", self.thread()["reason"])
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("Skipped for commit", body)
        self.assertIn("ended ERROR", body)

    def test_a_reviewer_that_ended_unfinished_with_budget_left_still_stalls(self):
        self.meet(500_000)
        self.step()
        engine.launch.stop_and_revoke.return_value = {"input_tokens": 10_000, "output_tokens": 0}
        with patch.object(self.eng, "worker_status", return_value="ERROR"):
            self.step()
        self.assertEqual(self.thread()["state"], "stalled")
        self.assertIn("reviewer ended with ERROR", self.thread()["reason"])

    def test_a_re_review_the_budget_cannot_pay_for_keeps_the_first_verdict(self):
        self.meet(500_000)
        self.step()
        first = self.reviewer("publication-review")
        reviewed = first["starting_sha"]
        self.finish("publication-review", {"verdict": "changes", "notes": ["rename x"], "risk": "medium",
                                           "risk_reasons": ["naming"]}, spent=100_000)
        self.step()  # the repair starts
        repair = self.reviewer("publication-repair")
        (Path(repair["workspace"]) / "notes.txt").write_text("renamed\n")
        self.finish("publication-repair", spent=300_000)  # 100,000 left: no re-review
        builder = self.store.current_attempt(self.tid)
        self.assertNotEqual(builder["commit_sha"], reviewed)  # the repair was committed
        self.step()
        self.assertEqual(self.thread()["state"], "awaiting-ci", self.thread()["reason"])
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn(f"Reviewed commit `{reviewed}`", body)
        self.assertIn("Verdict: **changes**", body)
        self.assertIn("rename x", body)
        self.assertIn("re-review skipped", body)
        self.assertNotIn("No reviewer read this change", body)
        self.assert_goal_handoff("head changed after its publication review")

    def test_local_reviewers_are_not_charged(self):
        aid = self.store.new_attempt(self.tid, self.branch, str(self.root / "r"), "local", bead_seq=1,
                                     role="publication-review", continuation_of=1)
        self.store.update_attempt(aid, tokens_spent=-1)
        self.assertEqual(self.store.goal_tokens_charged(self.tid, 0), 0)


if __name__ == "__main__":
    unittest.main()
