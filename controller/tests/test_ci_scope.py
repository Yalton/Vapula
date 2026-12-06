"""Which CI test steps a change needs (.gitea/ci_scope.py)."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / ".gitea" / "ci_scope.py"
_spec = importlib.util.spec_from_file_location("ci_scope", SCRIPT)
ci_scope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_scope)

TESTS = {
    "controller/tests/test_deploy.py": 'runbook = (SRC.parent / "docs" / "runbook.md").read_text()',
    "controller/tests/test_vapula_coordination.py": 'ROOT / "adapters/coordination-bridge/bridge.py"',
    "controller/tests/test_fleet_server_beads.py": 'ROOT / "adapters/opencode-vapula"',
    "controller/tests/test_both.py": '"adapters/opencode-vapula" and "coordination-bridge"',
}
FULL = {"controller": "full", "controller_tests": "", "adapters": "true", "go": "true"}


class ScopeTests(unittest.TestCase):
    def test_a_controller_change_runs_everything(self):
        for path in ("controller/vapula/server.py", "controller/docs/coordination-api.md",
                     "controller/tests/test_deploy.py", ".gitea/workflows/ci.yml", "bin/vapula",
                     "docs/headroom-ctrlhost/setup.sh"):
            self.assertEqual(ci_scope.scope([path], TESTS), FULL, path)

    def test_markdown_no_controller_test_reads_needs_no_tests(self):
        self.assertEqual(ci_scope.scope(["GLOSSARY.md", "docs/design.md"], TESTS),
                         {"controller": "none", "controller_tests": "", "adapters": "false", "go": "false"})

    def test_go_only_change_runs_only_go_tests(self):
        self.assertEqual(ci_scope.scope(["go/internal/config/config.go", "go/go.mod"], TESTS),
                         {"controller": "none", "controller_tests": "", "adapters": "false", "go": "true"})

    def test_markdown_a_controller_test_reads_runs_everything(self):
        self.assertEqual(ci_scope.scope(["docs/design.md", "docs/runbook.md"], TESTS), FULL)

    def test_an_adapter_change_runs_its_tests_and_the_controller_modules_that_load_it(self):
        self.assertEqual(ci_scope.scope(["adapters/coordination-bridge/hook.py",
                                         "adapters/coordination-bridge/README.md"], TESTS),
                         {"controller": "some", "adapters": "true", "go": "false",
                          "controller_tests": "tests/test_both.py tests/test_vapula_coordination.py"})
        self.assertEqual(ci_scope.scope(["adapters/opencode-vapula/index.js"], TESTS)["controller_tests"],
                         "tests/test_both.py tests/test_fleet_server_beads.py")

    def test_an_adapter_no_controller_test_loads_runs_only_the_adapter_tests(self):
        self.assertEqual(ci_scope.scope(["adapters/new-harness/plugin.py"], TESTS),
                         {"controller": "none", "controller_tests": "", "adapters": "true", "go": "false"})

    def test_one_controller_file_among_adapter_changes_runs_everything(self):
        self.assertEqual(ci_scope.scope(["adapters/opencode-vapula/index.js", "controller/vapula/server.py"],
                                        TESTS), FULL)

    def test_an_empty_or_unknown_diff_runs_everything(self):
        self.assertEqual(ci_scope.scope([], TESTS), FULL)

    def test_the_real_modules_that_load_each_adapter(self):
        tests = ci_scope.controller_tests()
        for adapter in ("opencode-vapula", "coordination-bridge"):
            chosen = ci_scope.scope([f"adapters/{adapter}/x"], tests)["controller_tests"].split()
            self.assertIn("tests/test_vapula_coordination.py", chosen, adapter)


class ChangedPathsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q")
        (self.repo / "a.md").write_text("a\n")
        (self.repo / "old.py").write_text("x\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.rev()
        self.git("checkout", "-qb", "topic")
        self.git("mv", "old.py", "adapters-new.py")
        (self.repo / "a.md").write_text("b\n")
        self.git("commit", "-qam", "topic")
        self.head = self.rev()
        self.git("checkout", "-q", self.base)
        (self.repo / "master-only.py").write_text("m\n")
        self.git("add", ".")
        self.git("commit", "-qm", "master moved on")
        self.master = self.rev()
        root = ci_scope.ROOT
        ci_scope.ROOT = self.repo
        self.addCleanup(setattr, ci_scope, "ROOT", root)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout

    def rev(self):
        return self.git("rev-parse", "HEAD").strip()

    def test_lists_the_branchs_own_changes_with_both_sides_of_a_rename(self):
        self.assertEqual(sorted(ci_scope.changed_paths(self.master, self.head)),
                         ["a.md", "adapters-new.py", "old.py"])

    def test_no_base_or_an_unknown_commit_gives_none(self):
        for base in ("", "0" * 40, "f" * 40):
            self.assertIsNone(ci_scope.changed_paths(base, self.head), base)

    def test_main_writes_the_decision_for_later_steps(self):
        with tempfile.NamedTemporaryFile("r", suffix=".out") as output:
            env = {**os.environ, "GITHUB_OUTPUT": output.name}
            done = subprocess.run([sys.executable, str(SCRIPT), "0" * 40, "HEAD"], env=env,
                                  capture_output=True, text=True, check=True)
            self.assertIn("controller=full", done.stdout)
            self.assertEqual(output.read().splitlines(),
                             ["controller=full", "controller_tests=", "adapters=true", "go=true"])


if __name__ == "__main__":
    unittest.main()
