"""Tests for moving an operator login into the broker store."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import login


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.scratch = Path(self.tempdir.name) / "scratch"
        self.root = Path(self.tempdir.name) / "credentials"

    def test_claude_login_runs_in_a_throwaway_container_home(self):
        argv = login.command("claude", self.scratch, "fleet-worker:test")
        self.assertIn("-it", argv)
        self.assertIn(f"type=bind,src={self.scratch},dst=/home/openhands", argv)
        self.assertIn("CLAUDE_CONFIG_DIR=/home/openhands/.claude", argv)
        self.assertEqual(argv[-2:], ["-y", "@anthropic-ai/claude-code"])

    def test_codex_login_uses_device_auth(self):
        argv = login.command("codex", self.scratch, "fleet-worker:test")
        self.assertEqual(argv[-3:], ["@openai/codex", "login", "--device-auth"])
        self.assertIn("CODEX_HOME=/home/openhands/.codex", argv)

    def test_install_moves_a_valid_claude_login_privately(self):
        (self.scratch / ".claude").mkdir(parents=True)
        (self.scratch / ".claude" / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 1}}))
        path = login.install("claude", self.scratch, self.root)
        self.assertEqual(path, self.root / "claude" / ".credentials.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "claude").stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.scratch / ".claude" / ".credentials.json").exists())

    def test_install_refuses_a_login_without_a_refresh_token(self):
        (self.scratch / ".codex").mkdir(parents=True)
        (self.scratch / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "a"}}))
        with self.assertRaisesRegex(RuntimeError, "no usable"):
            login.install("codex", self.scratch, self.root)
        self.assertFalse((self.root / "codex" / "auth.json").exists())


if __name__ == "__main__":
    unittest.main()
