"""Pins the process-wide git auto-maintenance opt-out (see git_quiet.py)."""

import subprocess
import tempfile
import unittest

import git_quiet  # noqa: F401  (importing installs the environment)


class GitMaintenanceOff(unittest.TestCase):
    def test_new_repo_has_auto_maintenance_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            out = subprocess.run(["git", "-C", tmp, "config", "--type=bool", "maintenance.auto"],
                                 check=True, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "false")


if __name__ == "__main__":
    unittest.main()
