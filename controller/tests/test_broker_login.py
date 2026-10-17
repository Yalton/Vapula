"""Tests for moving an operator login into the broker store."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        self.assertEqual(argv[-2:], ["-y", "@anthropic-ai/claude-code@2.1.289"])

    def test_codex_login_uses_device_auth(self):
        argv = login.command("codex", self.scratch, "fleet-worker:test")
        self.assertEqual(argv[-3:], ["@openai/codex@0.160.0", "login", "--device-auth"])
        self.assertIn("CODEX_HOME=/home/openhands/.codex", argv)

    def test_login_clis_are_pinned_and_claude_matches_the_worker_image(self):
        for package in (login.CLAUDE_CLI, login.CODEX_CLI):
            self.assertRegex(package, r"^@[a-z-]+/[a-z-]+@\d+\.\d+\.\d+$")
        dockerfile = (Path(__file__).resolve().parents[1] / "worker-image" / "Dockerfile").read_text()
        self.assertIn(login.CLAUDE_CLI, dockerfile)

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

    def test_main_warns_if_throwaway_home_not_fully_removed(self):
        broker_home = Path(self.tempdir.name) / "broker"
        scratch_path = None

        def subprocess_side_effect(*args, **kwargs):
            # Extract scratch path from docker command args
            # The mount arg looks like: type=bind,src=/path/to/scratch,dst=/home/openhands
            nonlocal scratch_path
            cmd = args[0]
            for arg in cmd:
                if arg.startswith("type=bind,src="):
                    scratch_str = arg.split("src=")[1].split(",")[0]
                    scratch_path = Path(scratch_str)
                    break
            if scratch_path:
                # Create valid credential in scratch dir (simulating vendor CLI login)
                (scratch_path / ".claude").mkdir(parents=True, exist_ok=True)
                (scratch_path / ".claude" / ".credentials.json").write_text(json.dumps(
                    {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 1}}))

        stderr_capture = io.StringIO()
        with mock.patch.dict(os.environ, {"FLEET_BROKER_HOME": str(broker_home)}):
            with mock.patch("broker.login.subprocess.run", side_effect=subprocess_side_effect):
                with mock.patch("broker.login.shutil.rmtree"):
                    with contextlib.redirect_stderr(stderr_capture):
                        result = login.main(["claude"])

        # Verify scratch dir wasn't actually removed (rmtree was mocked), so warning should appear
        self.assertIsNotNone(scratch_path, "subprocess mock should have captured scratch path")
        stderr = stderr_capture.getvalue()
        expected_warning = f"warning: could not fully remove {scratch_path}; delete it by hand (it may hold login state)\n"
        self.assertIn(expected_warning, stderr)
        self.assertEqual(result, 0)
        # Verify credential was stored
        cred_file = broker_home / "credentials" / "claude" / ".credentials.json"
        self.assertTrue(cred_file.exists())


    def test_main_creates_the_vendor_config_dir_before_the_cli_runs(self):
        # Codex refuses to start when CODEX_HOME does not exist yet.
        broker_home = Path(self.tempdir.name) / "broker"
        seen = {}

        def fake_run(cmd, **kwargs):
            scratch = Path(next(a for a in cmd if a.startswith("type=bind,src=")).split("src=")[1].split(",")[0])
            seen["exists"] = (scratch / ".codex").is_dir()
            (scratch / ".codex" / "auth.json").write_text(json.dumps(
                {"tokens": {"access_token": "a", "refresh_token": "r"}}))

        with mock.patch.dict(os.environ, {"FLEET_BROKER_HOME": str(broker_home)}), \
                mock.patch("broker.login.subprocess.run", side_effect=fake_run):
            self.assertEqual(login.main(["codex"]), 0)
        self.assertTrue(seen["exists"])
        self.assertTrue((broker_home / "credentials" / "codex" / "auth.json").is_file())

if __name__ == "__main__":
    unittest.main()
