"""vap-p82y: a failed verification's failing tests are rerun once, alone, before it counts."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fleet import flaky  # noqa: E402

GO_OUTPUT = """=== RUN   TestComputerEngineeringJourneyHTTP
--- FAIL: TestComputerEngineeringJourneyHTTP (10.02s)
    journey_test.go:88: Get "http://127.0.0.1/cards.apkg": context deadline exceeded
    --- FAIL: TestComputerEngineeringJourneyHTTP/deck (10.00s)
--- FAIL: TestOther (0.10s)
FAIL
FAIL\tgit.example/allstotle/internal/web\t151.203s
ok  \tgit.example/allstotle/internal/deck\t3.1s
FAIL
"""


class GoTests(unittest.TestCase):
    def test_failing_top_level_tests_rerun_in_their_packages_only(self):
        self.assertEqual(flaky.rerun_command("go vet ./... && go test ./...", GO_OUTPUT), (
            "go test -count=1 -run '^(TestComputerEngineeringJourneyHTTP|TestOther)$' "
            "git.example/allstotle/internal/web",
            ["TestComputerEngineeringJourneyHTTP", "TestOther"]))

    def test_cd_steps_are_kept(self):
        rerun, _ = flaky.rerun_command("cd server && go vet ./... && go test -race ./...", GO_OUTPUT)
        self.assertTrue(rerun.startswith("cd server && go test -count=1 -run "))

    def test_build_vet_and_unnamed_failures_are_never_rerun(self):
        for name, output in (
                ("build", "FAIL\tgit.example/a/web [build failed]\nFAIL\n"),
                ("setup", GO_OUTPUT + "FAIL\tgit.example/a/x [setup failed]\n"),
                ("vet", "# git.example/a/web\n./x.go:3:2: unreachable code\n"),
                ("no test named", "FAIL\tgit.example/a/web\t1.0s\n"),
                ("too many", "".join(f"--- FAIL: Test{n} (0.0s)\n" for n in range(25))
                 + "FAIL\tgit.example/a/web\t1s\n")):
            with self.subTest(name):
                self.assertIsNone(flaky.rerun_command("go test ./...", output))

    def test_a_test_step_that_is_not_last_or_a_shell_construct_is_never_rerun(self):
        for command in ("go test ./... && npm test", "go test ./... || true", "go test ./...; echo",
                        "go test $(go list ./...)", "go test ./... | tee log", "make test"):
            with self.subTest(command=command):
                self.assertIsNone(flaky.rerun_command(command, GO_OUTPUT))


class PytestTests(unittest.TestCase):
    OUTPUT = ("FAILED tests/test_web.py::test_journey[chromium] - TimeoutError\n"
              "FAILED tests/test_web.py::test_other - assert 1 == 2\n2 failed, 40 passed\n")

    def test_failed_ids_rerun_with_the_same_invocation(self):
        self.assertEqual(flaky.rerun_command("pip check && python -m pytest -q tests -x", self.OUTPUT), (
            "python -m pytest -q 'tests/test_web.py::test_journey[chromium]' tests/test_web.py::test_other",
            ["tests/test_web.py::test_journey[chromium]", "tests/test_web.py::test_other"]))
        self.assertTrue(flaky.rerun_command("pytest", self.OUTPUT)[0].startswith("pytest -q "))

    def test_errors_are_never_rerun(self):
        self.assertIsNone(flaky.rerun_command("pytest", self.OUTPUT + "ERROR tests/test_x.py - ImportError\n"))


if __name__ == "__main__":
    unittest.main()
