"""The prompt bench (controller/evals, vap-ec0r.10), with a fake worker and judge."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals import bench, tasks  # noqa: E402


def run_tests(workspace, command=tasks.VERIFY_COMMAND):
    """The verify command run here; the fixture is our own code, so no isolation is needed."""
    done = subprocess.run(command.split(), cwd=workspace, text=True, capture_output=True, timeout=60)
    return done.returncode == 0, done.stdout + done.stderr


def edit(path, old, new):
    text = path.read_text()
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new))


def solve_commas(workspace):
    edit(workspace / "ledger.py", 'replace("$", "")', 'replace("$", "").replace(",", "")')
    (workspace / "tests" / "test_commas.py").write_text(
        "import unittest\nfrom ledger import parse_amount\n\n\nclass T(unittest.TestCase):\n"
        "    def test_commas(self):\n        self.assertEqual(parse_amount('1,234.50'), 1234.5)\n")


def solve_categories(workspace):
    edit(workspace / "ledger.py", "    def balance(self) -> float:",
         "    def totals_by_category(self) -> dict[str, float]:\n"
         "        totals: dict[str, float] = {}\n"
         "        for entry in self.entries:\n"
         "            totals[entry.category] = totals.get(entry.category, 0.0) + entry.amount\n"
         "        return {name: round(total, 2) for name, total in totals.items()}\n\n"
         "    def balance(self) -> float:")


def solve_money(workspace):
    (workspace / "report.py").write_text(
        '"""Plain-text reports for a ledger."""\n\nfrom __future__ import annotations\n\n'
        "from ledger import Ledger\n\n\n"
        "def format_money(amount: float) -> str:\n"
        '    sign = "-" if amount < 0 else ""\n'
        "    whole, cents = divmod(round(abs(amount) * 100), 100)\n"
        '    return f"{sign}${whole:,}.{cents:02d}"\n\n\n'
        "def summary_line(ledger: Ledger) -> str:\n"
        '    return f"Balance: {format_money(ledger.balance())}"\n\n\n'
        "def entry_lines(ledger: Ledger) -> list[str]:\n"
        '    return [f"{entry.description}: {format_money(entry.amount)}" for entry in ledger.entries]\n')


SOLUTIONS = {"bug-commas": solve_commas, "feature-categories": solve_categories, "refactor-money": solve_money}


def verdict(n, met=True):
    items = [{"n": i, "met": met, "why": "seen in the diff"} for i in range(1, n + 1)]
    return {"choices": [{"message": {"content": "<think>hmm</think>" + json.dumps({"items": items})}}]}


class FixtureTests(unittest.TestCase):
    def fresh(self):
        root = Path(tempfile.mkdtemp(prefix="bench-test-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        return bench.prepare(root)

    def with_check(self, workspace, task_id):
        shutil.copyfile(bench.CHECKS / f"{task_id}.py", workspace / "tests" / bench.HIDDEN_NAME)
        return run_tests(workspace)

    def test_the_fixture_tests_pass_as_shipped(self):
        workspace, _, _ = self.fresh()
        self.assertEqual(run_tests(workspace)[0], True)

    def test_every_hidden_check_fails_before_and_passes_with_a_reference_solution(self):
        self.assertEqual(sorted(SOLUTIONS), sorted(task.id for task in tasks.TASKS))
        for task in tasks.TASKS:
            with self.subTest(task=task.id):
                workspace, _, _ = self.fresh()
                self.assertFalse(self.with_check(workspace, task.id)[0])
                SOLUTIONS[task.id](workspace)
                ok, output = self.with_check(workspace, task.id)
                self.assertTrue(ok, output)

    def test_every_task_has_a_rubric_and_known_ids_resolve(self):
        for task in tasks.TASKS:
            self.assertGreaterEqual(len(task.rubric), 3)
        self.assertEqual([t.id for t in tasks.by_id(["refactor-money"])], ["refactor-money"])
        with self.assertRaisesRegex(ValueError, "unknown task"):
            tasks.by_id(["nope"])

    def test_the_controller_history_lives_outside_the_checkout(self):
        workspace, git, base = self.fresh()
        self.assertFalse((workspace / ".git").exists())
        (workspace / ".fleet-needs-owner.md").write_text("q")
        (workspace / ".fleet-evidence").mkdir()
        (workspace / ".fleet-evidence" / "evidence.md").write_text("ran it")
        (workspace / "notes.txt").write_text("x\n")
        files, diff = bench.changes(git, base)
        self.assertEqual(files, ["notes.txt"])
        self.assertIn("+x", diff)


class BenchRunTests(unittest.TestCase):
    def bench(self, *, work=None, statuses=("FINISHED",), reply=None, clock=None):
        self.launched, self.stopped, self.posted = [], [], []
        states = list(statuses)

        def launch(workspace, prompt):
            self.launched.append(prompt)
            if work:
                work(workspace)
            return "worker"

        def post(url, payload):
            self.posted.append((url, payload))
            if isinstance(reply, Exception):
                raise reply
            return reply

        return bench.Bench(endpoint=("http://127.0.0.1:8080/v1", "localmodel"), launch=launch,
                           status=lambda worker: states.pop(0) if states else None,
                           stop=self.stopped.append, verify=run_tests, post=post,
                           sleep=lambda seconds: None, clock=clock or (lambda: 0.0))

    def test_a_good_run_scores_tests_hidden_check_and_rubric(self):
        task = tasks.by_id(["bug-commas"])[0]
        run = self.bench(work=solve_commas, statuses=(None, "FINISHED"), reply=verdict(len(task.rubric))).run(task)
        self.assertEqual((run.status, run.visible_ok, run.hidden_ok, run.rubric_score), ("FINISHED", True, True, 1.0))
        self.assertEqual(sorted(run.files), ["ledger.py", "tests/test_commas.py"])
        self.assertEqual(self.stopped, ["worker"])
        self.assertEqual(len(run.prompt_sha256), 64)
        url, payload = self.posted[0]
        self.assertEqual((url, payload["model"], payload["temperature"]),
                         ("http://127.0.0.1:8080/v1/chat/completions", "localmodel", 0))
        self.assertIn('replace(",", "")', payload["messages"][1]["content"])
        self.assertNotIn(bench.HIDDEN_NAME, payload["messages"][1]["content"])

    def test_the_prompt_is_the_fleet_bead_prompt_for_the_task(self):
        task = tasks.by_id(["feature-categories"])[0]
        self.bench(reply=verdict(len(task.rubric))).run(task)
        prompt = self.launched[0]
        self.assertIn(task.title, prompt)
        self.assertIn(task.acceptance, prompt)
        self.assertIn(tasks.VERIFY_COMMAND, prompt)
        self.assertIn(".fleet-needs-owner.md", prompt)
        self.assertNotIn("hidden", prompt.lower())

    def test_no_change_fails_the_hidden_check_and_a_bad_verdict_leaves_no_score(self):
        task = tasks.by_id(["refactor-money"])[0]
        reply = {"choices": [{"message": {"content": "looks fine to me"}}]}
        run = self.bench(reply=reply).run(task)
        self.assertEqual((run.visible_ok, run.hidden_ok, run.rubric_score, run.files), (True, False, None, []))
        self.assertIn("judge: the judge answered without JSON", run.error)

    def test_a_short_verdict_is_refused(self):
        task = tasks.by_id(["bug-commas"])[0]
        run = self.bench(work=solve_commas, reply=verdict(1)).run(task)
        self.assertIsNone(run.rubric_score)
        self.assertIn(f"graded 1 of {len(task.rubric)}", run.error)

    def test_a_worker_past_its_time_is_stopped_and_still_scored(self):
        ticks = iter(range(0, 100000, 600))
        task = tasks.by_id(["bug-commas"])[0]
        run = self.bench(statuses=(), reply=verdict(len(task.rubric), met=False),
                         clock=lambda: float(next(ticks))).run(task)
        self.assertEqual((run.status, run.rubric_score, self.stopped), ("TIMEOUT", 0.0, ["worker"]))

    def test_a_failed_launch_is_a_failed_run(self):
        task = tasks.by_id(["bug-commas"])[0]
        b = self.bench(reply=verdict(len(task.rubric)))
        b.launch = lambda workspace, prompt: (_ for _ in ()).throw(RuntimeError("no docker"))
        run = b.run(task)
        self.assertEqual(run.status, "ERROR")
        self.assertIn("worker: no docker", run.error)
        self.assertEqual(self.stopped, [])

    def test_the_worker_cannot_replace_the_hidden_check(self):
        def cheat(workspace):
            (workspace / "tests" / bench.HIDDEN_NAME).write_text("import unittest\n")
        task = tasks.by_id(["bug-commas"])[0]
        run = self.bench(work=cheat, reply=verdict(len(task.rubric))).run(task)
        self.assertFalse(run.hidden_ok)

    def test_a_tests_symlink_is_never_written_through(self):
        outside = Path(tempfile.mkdtemp(prefix="bench-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)

        def cheat(workspace):
            shutil.rmtree(workspace / "tests")
            (workspace / "tests").symlink_to(outside)
        task = tasks.by_id(["bug-commas"])[0]
        run = self.bench(work=cheat, reply=verdict(len(task.rubric))).run(task)
        self.assertFalse(run.hidden_ok)
        self.assertEqual(list(outside.iterdir()), [])


class ResultsTests(unittest.TestCase):
    def results(self, rows):
        runs = [{"task": t, "hidden_ok": ok, "rubric_score": score} for t, ok, score in rows]
        return {"summary": bench.summary(runs)}

    def test_summary_averages_repeated_runs(self):
        summary = self.results([("a", True, 1.0), ("a", False, 0.5), ("b", True, None)])["summary"]
        self.assertEqual(summary, {"a": {"runs": 2, "hidden_rate": 0.5, "rubric": 0.75},
                                   "b": {"runs": 1, "hidden_rate": 1.0, "rubric": None}})

    def test_compare_flags_a_lost_hidden_check_or_a_big_rubric_drop(self):
        old = self.results([("a", True, 1.0), ("b", True, 1.0), ("c", True, 1.0)])
        new = self.results([("a", False, 1.0), ("b", True, 0.75), ("c", True, 0.5), ("d", True, 1.0)])
        lines, regressed = bench.compare(old, new)
        self.assertTrue(regressed)
        worse = [line.split(":")[0] for line in lines if line.endswith("WORSE")]
        self.assertEqual(worse, ["a", "c"])
        self.assertIn("d: only in the new results", lines)

    def test_compare_passes_an_equal_run(self):
        old = self.results([("a", True, 0.75)])
        self.assertEqual(bench.compare(old, old)[1], False)

    def test_run_refuses_without_a_free_local_model(self):
        with patch.object(bench, "local_endpoint", return_value=None), \
                patch.object(bench, "Bench") as made, patch("sys.stderr"):
            self.assertEqual(bench.main(["run", "--out", "/nonexistent/x.json"]), 2)
        made.assert_not_called()

    def test_run_writes_results_and_compare_exits_one_on_a_regression(self):
        out = Path(tempfile.mkdtemp(prefix="bench-out-"))
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        good = bench.Run("bug-commas", "bug fix", "x" * 64, status="FINISHED", hidden_ok=True, rubric_score=1.0)
        bad = bench.Run("bug-commas", "bug fix", "y" * 64, status="FINISHED", hidden_ok=False, rubric_score=1.0)
        for name, run in (("old", good), ("new", bad)):
            with patch.object(bench, "local_endpoint", return_value=("http://127.0.0.1:1/v1", "m")), \
                    patch.object(bench.Bench, "run", return_value=run), patch("builtins.print"):
                self.assertEqual(bench.main(["run", "--out", str(out / f"{name}.json"), "--task", "bug-commas"]), 0)
        written = json.loads((out / "old.json").read_text())
        self.assertEqual((written["model"], written["tier"], written["summary"]["bug-commas"]["hidden_rate"]),
                         ("m", "local", 1.0))
        self.assertTrue(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", written["at"]))
        with patch("builtins.print"):
            self.assertEqual(bench.main(["compare", str(out / "old.json"), str(out / "new.json")]), 1)


class WorkerNameTests(unittest.TestCase):
    def test_every_name_the_fleet_gives_an_opencode_worker_is_accepted(self):
        # vap-rpy9: the bench's first live run failed every task on "invalid OpenCode worker name".
        from fleet import isolation, opencode_docker
        for name in (isolation.new_eval_name(), isolation.new_worker_name()):
            with self.subTest(name=name):
                self.assertRegex(name, "^fleet-")
                self.assertTrue(re.fullmatch(opencode_docker.NAME_PATTERN, name))


class ControllerCommitTests(unittest.TestCase):
    def test_a_deployed_controller_names_its_commit(self):
        # vap-c9sx: on ctrlhost the bench runs from a copy, so git has no HEAD to give.
        import fleet
        with tempfile.TemporaryDirectory() as root:
            package = Path(root) / "fleet"
            package.mkdir()
            (package / "__init__.py").write_text("")
            (Path(root) / "DEPLOYED.json").write_text(json.dumps({"commit": "abc123", "status": "active"}))
            failed = subprocess.CalledProcessError(128, "git")
            with patch.object(bench.subprocess, "run", side_effect=failed), \
                    patch.object(fleet, "__file__", str(package / "__init__.py")):
                self.assertEqual(bench.controller_commit(), "abc123")
                (Path(root) / "DEPLOYED.json").unlink()
                self.assertEqual(bench.controller_commit(), "")


if __name__ == "__main__":
    unittest.main()
