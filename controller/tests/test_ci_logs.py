"""fleet.ci_logs: reading a failed Forgejo Actions job's log for a CI repair (vap-wk1z)."""

from __future__ import annotations

import unittest

from fleet import ci_logs

# The shapes Forgejo 16 returned for Allstotle PR #50 (run number 45, run id 2809).
STATUS = {"context": "ci / test (push)", "status": "failure", "target_url": "/acme/Allstotle/actions/runs/45/jobs/0"}
RUNS = {"workflow_runs": [{"id": 2810, "index_in_repo": 46}, {"id": 2809, "index_in_repo": 45}]}
JOBS = [{"id": 3422, "run_id": 2809, "task_id": 3076, "status": "failure", "name": "test"}]
LOG = "\n".join(
    [f"2026-11-07T04:47:{i % 60:02d}.0000000Z ok   learningos/internal/pkg{i} 0.1s" for i in range(200)]
    + ["2026-11-07T04:47:45.5192502Z --- FAIL: TestComputerEngineeringJourneyHTTP (32.33s)",
       '2026-11-07T04:47:45.5192855Z     journey_integration_test.go:242: Get "http://127.0.0.1:35707/learn/'
       'lessons/23e3449ffec7c7e0/cards.apkg": context deadline exceeded (Client.Timeout exceeded while '
       "awaiting headers)"]
    + [f"2026-11-07T04:47:46.0000000Z cleanup line {i}" for i in range(60)]
    + ["2026-11-07T04:47:47.0000000Z FAIL\tlearningos/internal/web\t47.649s"])


class Forgejo:
    def __init__(self, runs=RUNS, jobs=JOBS, log=LOG, fail=None):
        self.runs, self.jobs, self.log, self.fail, self.paths = runs, jobs, log, fail, []

    def json(self, path):
        self.paths.append(path)
        if self.fail and self.fail in path:
            raise RuntimeError("GET -> 404: resource does not exist")
        return self.runs if path.split("?")[0].endswith("/actions/runs") else self.jobs

    def text(self, path):
        self.paths.append(path)
        if self.fail and self.fail in path:
            raise RuntimeError("GET -> 404: resource does not exist")
        return self.log


class CiLogTests(unittest.TestCase):
    def test_the_run_number_in_the_status_link_is_mapped_to_the_run_and_job_ids(self):
        forgejo = Forgejo()
        text, unavailable = ci_logs.failing_logs("acme/Allstotle", [STATUS], forgejo.json, forgejo.text)
        self.assertEqual(unavailable, "")
        self.assertIn("/repos/acme/Allstotle/actions/runs/2809/jobs", forgejo.paths)
        self.assertIn("/repos/acme/Allstotle/actions/jobs/3422/logs", forgejo.paths)
        # The run number is never used as an id: that is what returned "resource does not exist".
        self.assertNotIn("/repos/acme/Allstotle/actions/runs/45/jobs", forgejo.paths)
        self.assertIn("== ci / test (push) ==", text)

    def test_the_failing_test_survives_a_long_log_and_timestamps_go(self):
        forgejo = Forgejo()
        text, _ = ci_logs.failing_logs("acme/Allstotle", [STATUS], forgejo.json, forgejo.text)
        self.assertIn("--- FAIL: TestComputerEngineeringJourneyHTTP", text)
        self.assertIn("cards.apkg\": context deadline exceeded", text)
        self.assertIn("FAIL\tlearningos/internal/web", text)
        self.assertNotIn("pkg3 ", text)  # passing packages before the failure are dropped
        self.assertNotIn("2026-11-07T04:47:45", text)
        self.assertLessEqual(len(text), ci_logs.EXCERPT_LIMIT + 100)

    def test_an_api_failure_says_why_the_log_is_missing(self):
        forgejo = Forgejo(fail="/logs")
        text, unavailable = ci_logs.failing_logs("acme/Allstotle", [STATUS], forgejo.json, forgejo.text)
        self.assertEqual(text, "")
        self.assertIn("ci / test (push)", unavailable)
        self.assertIn("resource does not exist", unavailable)

    def test_a_link_that_is_not_an_actions_job_or_an_unknown_run_is_reported(self):
        forgejo = Forgejo(runs={"workflow_runs": [{"id": 1, "index_in_repo": 3}]})
        other = {"context": "ci / lint", "target_url": "https://ci.example/log"}
        _, unavailable = ci_logs.failing_logs("o/r", [other, STATUS], forgejo.json, forgejo.text)
        self.assertIn("ci / lint: its status links no Actions job", unavailable)
        self.assertIn("run 45 is not among the repository's recent runs", unavailable)

    def test_runs_are_paged_until_the_run_number_is_found(self):
        pages = {1: [{"id": 100 + i, "index_in_repo": 200 - i} for i in range(ci_logs.RUN_PAGE_SIZE)],
                 2: [{"id": 2809, "index_in_repo": 45}]}
        forgejo = Forgejo()
        forgejo.json = lambda path: (forgejo.paths.append(path) or
                                     ({"workflow_runs": pages[int(path.rsplit("page=", 1)[1])]}
                                      if "/actions/runs?" in path else JOBS))
        text, unavailable = ci_logs.failing_logs("acme/Allstotle", [STATUS], forgejo.json, forgejo.text)
        self.assertEqual(unavailable, "")
        self.assertEqual(sum("/actions/runs?" in p for p in forgejo.paths), 2)


if __name__ == "__main__":
    unittest.main()
