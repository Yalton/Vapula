"""Production-shaped tests for controller candidate recovery."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fleet import recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tempdir.name) / "repo"
        self.repo.mkdir()
        self._git("init")
        self._git("config", "user.email", "fleet@example.test")
        self._git("config", "user.name", "Fleet")
        (self.repo / "work.txt").write_text("base\n")
        self._git("add", "work.txt")
        self._git("commit", "-m", "base")

    def tearDown(self):
        self.tempdir.cleanup()

    def _git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              text=True, capture_output=True)

    def test_dirty_workspace_is_a_recoverable_candidate(self):
        (self.repo / "work.txt").write_text("candidate\n")
        candidate = recovery.inspect(self.repo)
        self.assertIsNotNone(candidate)
        self.assertTrue(candidate.changed)

    def test_clean_workspace_is_not_retried_as_a_candidate(self):
        self.assertIsNone(recovery.inspect(self.repo))

    def test_verification_captures_the_exact_failure_output(self):
        (self.repo / "verify.py").write_text("raise SystemExit('proof failed')\n")
        candidate = recovery.inspect(self.repo)
        # An untracked verifier fixture is deliberately a candidate, and the
        # controller records its output rather than pretending it passed.
        result = recovery.verify(candidate, "python verify.py")
        self.assertFalse(result.passed)
        self.assertIn("proof failed", result.detail)

    def test_controller_publish_uses_a_clean_remote_and_one_non_force_push(self):
        bare = Path(self.tempdir.name) / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        self._git("branch", "-M", "integration")
        self._git("remote", "add", "origin", str(bare))
        self._git("push", "-u", "origin", "integration")
        workspace, starting_sha = recovery.prepare(
            Path(self.tempdir.name) / "worker", str(bare), "fix/issue-1",
            token="not-in-worktree", source="origin/integration")
        (workspace / "work.txt").write_text("candidate\n")
        candidate = recovery.inspect(workspace, starting_sha)
        self.assertIsNotNone(candidate)
        commit = recovery.commit(candidate, "Fix issue 1")
        recovery.push(workspace, "fix/issue-1", token="not-in-worktree")
        remote_sha = subprocess.run(
            ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/fix/issue-1"],
            check=True, text=True, capture_output=True).stdout.strip()
        self.assertEqual(commit, remote_sha)
        self.assertNotIn("not-in-worktree", (workspace / ".git/config").read_text())

    def test_clean_published_candidate_is_replayable_from_starting_sha(self):
        start = self._git("rev-parse", "HEAD").stdout.strip()
        (self.repo / "work.txt").write_text("candidate\n")
        self._git("add", "work.txt")
        self._git("commit", "-m", "candidate")
        self.assertIsNotNone(recovery.inspect(self.repo, start))

    def test_verifier_never_inherits_controller_token(self):
        candidate = recovery.Candidate(self.repo, "head", True, "candidate")
        with patch.dict("os.environ", {"GITEA_TOKEN": "controller-secret"}, clear=False):
            result = recovery.verify(candidate, "sh -c 'test -z \"$GITEA_TOKEN\"'")
        self.assertTrue(result.passed)

    def test_ancestry_proof_rejects_a_reset_history(self):
        bare = Path(self.tempdir.name) / "ancestry.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        self._git("remote", "add", "origin", str(bare))
        self._git("push", "origin", "HEAD:integration")
        old = self._git("rev-parse", "HEAD").stdout.strip()
        (self.repo / "work.txt").write_text("old history\n")
        self._git("commit", "-am", "old")
        old_tip = self._git("rev-parse", "HEAD").stdout.strip()
        self._git("push", "--force", "origin", f"{old_tip}:integration")
        self._git("push", "--force", "origin", f"{old}:integration")
        self.assertFalse(recovery.is_ancestor(str(bare), old_tip, "integration", token="unused"))

    def test_controller_auth_header_is_scoped_to_the_exact_gitea_origin(self):
        env = recovery._credential_env("secret", "https://repo.example.test/org/project.git")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://repo.example.test/.extraheader")
        self.assertNotIn("secret", env["GIT_CONFIG_KEY_0"])


    def test_reference_checkout_can_be_made_non_writable(self):
        nested = self.repo / "nested"
        nested.mkdir()
        child = nested / "module.gd"
        child.write_text("extends Node\n")
        recovery.make_read_only(self.repo)
        self.assertEqual((self.repo.stat().st_mode & 0o222), 0)
        self.assertEqual((nested.stat().st_mode & 0o222), 0)
        self.assertEqual((child.stat().st_mode & 0o222), 0)

    def test_read_only_reference_path_can_be_prepared_again(self):
        bare = Path(self.tempdir.name) / "reference.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        self._git("remote", "add", "origin", str(bare))
        self._git("push", "origin", "HEAD:main")
        workspace = Path(self.tempdir.name) / "reference"
        recovery.prepare(workspace, str(bare), "reference", token="", source="origin/main")
        recovery.make_read_only(workspace)
        recovery.prepare(workspace, str(bare), "reference", token="", source="origin/main")
        self.assertTrue((workspace / "work.txt").is_file())


if __name__ == "__main__":
    unittest.main()
