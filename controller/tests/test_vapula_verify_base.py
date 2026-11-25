"""Tests for pre-existing base verification failures and missing tests/ directory (vap-v352)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import project, recovery
from fleet.recovery import Candidate, Verification
from vapula import config, engine
from vapula.config import Config, Contact
from vapula.store import Store


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return res.stdout.strip()


def _init_git_repo(path: Path, *, with_tests: bool = False) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# demo\n")
    if with_tests:
        (path / "tests").mkdir()
        (path / "tests" / "test_demo.py").write_text("import unittest\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD")


class PreexistingVerificationFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vapula.db")
        self.cfg = Config(
            (Contact("local", "Local", "local", None, ("direct",)),),
            ("yalt/*", "ancilla/*", "agents/*"),
            config.hash_password("pw"),
            2,
        )
        self.git = MagicMock()
        self.git.clone_url.return_value = "https://gitea.test/ancilla/hermes-ancilla.git"
        self.eng = engine.Engine(
            self.store, self.cfg, self.git, MagicMock(), workspace_root=self.root, token="tok",
        )

    def _setup_publishing_thread(
        self,
        repo: str,
        *,
        verify_command: str = project.DEFAULTS["verify_command"],
        with_tests: bool = True,
        repo_created: bool = False,
    ):
        ws = self.root / "worker"
        trusted = Path(str(ws) + "-controller")
        base_sha = _init_git_repo(trusted, with_tests=with_tests)
        # Agent adds a docs-only file in trusted candidate checkout.
        (trusted / "architecture").mkdir(exist_ok=True)
        (trusted / "architecture" / "map.c4").write_text("model {}\n")
        ws.mkdir(parents=True, exist_ok=True)

        tid = self.store.create_direct("local", repo, "Add architecture map")
        self.store.set_state(tid, "publishing", retries_used=1, repo_created=repo_created)
        aid = self.store.create_attempt(
            tid, provider="local", model="m", branch="fleet/arch-map",
            starting_sha=base_sha, workspace=str(ws), container="c1",
        )
        self.store.update_attempt(aid, stage="launched", status="FINISHED", finished_at="2026-11-24T00:00:00Z")
        settings = dict(project.DEFAULTS, verify_command=verify_command, publication_review=False)
        self.git.settings.return_value = settings
        self.git.open_pull.return_value = {"number": 15, "html_url": f"https://gitea.test/{repo}/pulls/15", "body": ""}
        candidate = Candidate(trusted, base_sha, True, "candidate")
        return tid, aid, trusted, base_sha, candidate

    def test_preexisting_base_failure_publishes_pr_with_note_and_cleans_up_worktree(self):
        cases = (
            ("ancilla/hermes-ancilla", "pytest -q",
             "ERROR collecting tests/test_a.py\nModuleNotFoundError: No module named 'ancilla_lib'"),
            ("yalt/Anima", "docker compose run test",
             "/bin/sh: 1: docker: not found"),
            ("agents/Eyesol8", "uv run pytest",
             "error: Failed to download Python\nCaused by: Temporary failure in name resolution"),
        )
        for idx, (repo, cmd, err_detail) in enumerate(cases):
            with self.subTest(repo=repo):
                # Use a fresh subdir per subtest so trusted checkouts don't collide.
                sub_root = self.root / f"case-{idx}"
                sub_root.mkdir()
                self.eng.workspace_root = sub_root
                self.root_backup = self.root
                self.root = sub_root
                try:
                    tid, _, trusted, _, candidate = self._setup_publishing_thread(repo, verify_command=cmd)
                finally:
                    self.root = self.root_backup

                seen_workspaces = []

                def fake_verify(cand, command, **_kwargs):
                    seen_workspaces.append(cand.workspace)
                    return Verification(False, err_detail)

                with patch("fleet.recovery.import_candidate", return_value=candidate), \
                        patch("fleet.recovery.publication_rejected", return_value=False), \
                        patch("fleet.recovery.verify", side_effect=fake_verify), \
                        patch("fleet.recovery.commit", return_value="deadbeef"), \
                        patch("fleet.recovery.push"):
                    self.eng.step(self.store.thread(tid))

                # Called once for candidate, once for base worktree.
                self.assertEqual(len(seen_workspaces), 2)
                self.assertEqual(seen_workspaces[0], trusted)
                self.assertNotEqual(seen_workspaces[1], trusted)
                # PR was published (not stalled) with clear verification note in body.
                self.assertEqual(self.store.thread(tid)["state"], "awaiting-ci")
                pr_body = self.git.open_pull.call_args.kwargs["body"]
                self.assertIn("verification fails on base too:", pr_body)
                self.assertIn(err_detail.splitlines()[0], pr_body)
                # Disposable base worktree was cleaned up.
                worktrees = _git(trusted, "worktree", "list")
                self.assertEqual(len(worktrees.splitlines()), 1)

    def test_branch_introduced_failure_when_base_passes_still_stalls(self):
        tid, _, trusted, _, candidate = self._setup_publishing_thread(
            "yalt/Vikman", verify_command="pytest -q",
        )

        def fake_verify(cand, command, **_kwargs):
            if cand.workspace == trusted:
                return Verification(False, "FAILED tests/test_core.py::test_x - AssertionError: 1 != 2")
            return Verification(True, "10 passed")

        with patch("fleet.recovery.import_candidate", return_value=candidate), \
                patch("fleet.recovery.publication_rejected", return_value=False), \
                patch("fleet.recovery.verify", side_effect=fake_verify):
            self.eng.step(self.store.thread(tid))

        self.assertEqual(self.store.thread(tid)["state"], "stalled")
        self.git.open_pull.assert_not_called()

    def test_different_failure_class_on_branch_than_base_still_stalls(self):
        tid, _, trusted, _, candidate = self._setup_publishing_thread(
            "yalt/Vikman", verify_command="pytest -q",
        )

        def fake_verify(cand, command, **_kwargs):
            if cand.workspace == trusted:
                return Verification(False, "SyntaxError: invalid syntax (app.py, line 3)")
            return Verification(False, "ModuleNotFoundError: No module named 'vikman'")

        with patch("fleet.recovery.import_candidate", return_value=candidate), \
                patch("fleet.recovery.publication_rejected", return_value=False), \
                patch("fleet.recovery.verify", side_effect=fake_verify):
            self.eng.step(self.store.thread(tid))

        self.assertEqual(self.store.thread(tid)["state"], "stalled")
        self.git.open_pull.assert_not_called()

    def test_no_tests_directory_with_default_command_passes_with_note(self):
        tid, _, trusted, _, candidate = self._setup_publishing_thread(
            "ancilla/inference-router",
            verify_command=project.DEFAULTS["verify_command"],
            with_tests=False,
        )
        detail = "ImportError: Start directory is not importable: 'tests'"
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
                patch("fleet.recovery.publication_rejected", return_value=False), \
                patch("fleet.recovery.verify", return_value=Verification(False, detail)) as mock_verify, \
                patch("fleet.recovery.commit", return_value="cafebabe"), \
                patch("fleet.recovery.push"):
            self.eng.step(self.store.thread(tid))

        # No need for a second container run when repo has no tests/ dir for the default command.
        mock_verify.assert_called_once()
        self.assertEqual(self.store.thread(tid)["state"], "awaiting-ci")
        pr_body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("nothing to verify", pr_body)
        self.assertIn("tests/", pr_body)


if __name__ == "__main__":
    unittest.main()
