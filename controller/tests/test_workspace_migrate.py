"""workspace-migrate.sh against a fake home: move the checkouts once, never delete."""

from __future__ import annotations

import fcntl
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "workspace-migrate.sh"


class WorkspaceMigrateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.old = self.home / "openhands/projects"
        self.new = self.home / "vapula/projects"

    def migrate(self, code=0):
        env = {**os.environ, "HOME": str(self.home), "WORKSPACE_MIGRATE_LOCK_SECONDS": "1"}
        env.pop("FLEET_STATE_DIR", None)
        result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def checkout(self, root, name="d-abc-1", text="work"):
        (root / name).mkdir(parents=True)
        (root / name / "file").write_text(text)

    def test_old_checkouts_move_and_the_old_path_links_to_them(self):
        self.checkout(self.old)
        # A worktree records its checkout by absolute path; it must still resolve.
        (self.old / "d-abc-1/.git").write_text(f"gitdir: {self.old}/d-abc-1-thread/.git\n")
        result = self.migrate()
        self.assertIn(f"moved {self.old} to {self.new}", result.stdout)
        self.assertTrue(self.old.is_symlink())
        self.assertEqual(self.old.resolve(), self.new.resolve())
        self.assertEqual((self.new / "d-abc-1/file").read_text(), "work")
        self.assertEqual((self.old / "d-abc-1/file").read_text(), "work")
        self.assertFalse((self.home / "openhands/.projects.moving").exists())

    def test_the_move_happens_once(self):
        self.checkout(self.old)
        self.migrate()
        result = self.migrate()
        self.assertEqual(result.stdout.strip(), f"workspaces: {self.new}")
        self.assertTrue(self.old.is_symlink())
        self.assertEqual((self.new / "d-abc-1/file").read_text(), "work")

    def test_a_new_host_has_nothing_to_move(self):
        result = self.migrate()
        self.assertEqual(result.stdout.strip(), f"workspaces: {self.new}")
        self.assertFalse(self.old.exists() or self.old.is_symlink())
        self.assertFalse((self.home / "openhands").exists())

    def test_both_directories_are_left_as_they_are_with_a_warning(self):
        self.checkout(self.old, text="old")
        self.checkout(self.new, text="new")
        result = self.migrate()
        self.assertIn("both", result.stderr)
        self.assertFalse(self.old.is_symlink())
        self.assertEqual((self.old / "d-abc-1/file").read_text(), "old")
        self.assertEqual((self.new / "d-abc-1/file").read_text(), "new")

    def test_an_empty_new_directory_from_bootstrap_does_not_block_the_move(self):
        self.checkout(self.old)
        self.new.mkdir(parents=True)
        self.migrate()
        self.assertTrue(self.old.is_symlink())
        self.assertEqual((self.new / "d-abc-1/file").read_text(), "work")

    def test_a_running_scan_holds_the_move_and_nothing_changes(self):
        self.checkout(self.old)
        state = self.home / ".local/state/agent-fleet"
        state.mkdir(parents=True)
        with (state / "scanner.lock").open("w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            result = self.migrate(code=1)
        self.assertIn("scanner.lock", result.stderr)
        self.assertFalse(self.old.is_symlink())
        self.assertEqual((self.old / "d-abc-1/file").read_text(), "work")
        self.assertFalse(self.new.exists())
        self.assertFalse((self.home / "openhands/.projects.moving").exists())


if __name__ == "__main__":
    unittest.main()
