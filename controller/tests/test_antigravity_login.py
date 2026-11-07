"""scripts/antigravity-login.sh login: paid credits are turned off however agy exits.

A fake `docker` on PATH stands in for the interactive agy run: it writes the
sign-in agy would, then exits with the status under test.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "antigravity-login.sh"


class LoginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home, self.bin = root / "antigravity", root / "bin"
        self.bin.mkdir()
        self.settings = self.home / ".gemini" / "antigravity-cli" / "settings.json"

    def login(self, status, sign_in=True):
        docker = self.bin / "docker"
        write = (f'mkdir -p "{self.settings.parent}"; '
                 f"printf '%s' '{{\"trustedWorkspaces\": [\"/agy\"]}}' > \"{self.settings}\"; ") if sign_in else ""
        docker.write_text(f"#!/bin/sh\n{write}exit {status}\n")
        docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FLEET_ANTIGRAVITY_HOME": str(self.home),
               "FLEET_AGENT_IMAGE": "worker@sha256:test"}
        return subprocess.run(["bash", str(SCRIPT), "login"], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)

    def test_credits_are_turned_off_after_a_clean_exit(self):
        result = self.login(0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.settings.read_text()), {"trustedWorkspaces": ["/agy"], "useG1Credits": False})

    def test_a_nonzero_exit_after_signing_in_still_turns_credits_off(self):
        # The owner's real /quit on 2026-11-07 left settings.json without useG1Credits.
        result = self.login(130)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agy exited with status 130", result.stderr)
        self.assertFalse(json.loads(self.settings.read_text())["useG1Credits"])
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)

    def test_no_sign_in_still_fails(self):
        result = self.login(1, sign_in=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("agy wrote no sign-in", result.stderr)


if __name__ == "__main__":
    unittest.main()
