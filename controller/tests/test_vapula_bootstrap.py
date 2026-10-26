"""vapula.bootstrap: first-run config and credentials, created once, never overwritten."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

from vapula import bootstrap, config


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def gitea(login="fleet-bot", *, status=None, seen=None):
    def opener(request, timeout):
        url = request if isinstance(request, str) else request.full_url
        if seen is not None:
            seen.append((url, None if isinstance(request, str) else request.get_header("Authorization")))
        if status:
            raise urllib.error.HTTPError(url, status, "no", {}, None)
        return FakeResponse(json.dumps({"login": login}).encode())
    return opener


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / ".config/agent-fleet").mkdir(parents=True)
        (self.home / ".config/agent-fleet/install.env").write_text(
            "GITEA_URL=https://gitea.example.net\nVAPULA_PORT=8800\n")
        self.secrets = self.root / "secrets"
        self.secrets.mkdir()
        (self.secrets / "bot").write_text("bot-token-123\n")
        (self.secrets / "password").write_text("correct horse\n")
        env = {k: v for k, v in os.environ.items() if k not in ("VAPULA_CONFIG", "GITEA_URL")}
        patcher = unittest.mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def bootstrap(self, *extra, opener=None, run=None):
        args = ["--bot-token-file", str(self.secrets / "bot"), "--password-file", str(self.secrets / "password"),
                *extra]
        return bootstrap.main(args, home=self.home, opener=opener or gitea(),
                              run=run or (lambda *a, **k: subprocess.CompletedProcess(a, 0)))

    def test_a_new_host_gets_a_valid_config_and_private_token_files(self):
        seen = []
        self.assertEqual(self.bootstrap("--repo", "acme/app", opener=gitea(seen=seen)), 0)
        self.assertEqual(seen, [("https://gitea.example.net/api/v1/user", "token bot-token-123")])
        path = self.home / ".config/vapula/config.json"
        cfg = config.load(path)
        self.assertEqual([c.id for c in cfg.contacts], ["local"])
        self.assertEqual(cfg.repos, ("acme/app",))
        self.assertTrue(config.check_password(cfg.password_scrypt, "correct horse"))
        for secret in (path, self.home / ".config/agent-fleet/gitea-token", self.home / ".config/vapula/gitea-token"):
            with self.subTest(secret):
                self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.home / ".config/vapula/gitea-token").read_text(), "bot-token-123\n")
        self.assertNotIn("correct horse", path.read_text())
        for directory in (".local/state/vapula", "agent-fleet/avatars", "openhands/projects"):
            self.assertTrue((self.home / directory).is_dir(), directory)
        self.assertEqual((self.home / ".config/vapula").stat().st_mode & 0o777, 0o700)

    def test_existing_files_are_kept_byte_for_byte(self):
        (self.home / ".config/vapula").mkdir(parents=True)
        existing = {self.home / ".config/vapula/config.json":
                    json.dumps({"contacts": [{"id": "x", "name": "X", "tier": "local", "modes": ["direct"]}],
                                "password_scrypt": config.hash_password("old password")}),
                    self.home / ".config/agent-fleet/gitea-token": "old-bot\n",
                    self.home / ".config/vapula/gitea-token": "old-vapula\n"}
        for path, text in existing.items():
            path.write_text(text)
        seen = []
        self.assertEqual(bootstrap.main([], home=self.home, opener=gitea(seen=seen)), 0)
        for path, text in existing.items():
            self.assertEqual(path.read_text(), text)
        self.assertEqual(seen, [])  # nothing new to check

    def test_a_separate_vapula_token(self):
        (self.secrets / "vapula").write_text("vapula-token\n")
        self.bootstrap("--vapula-token-file", str(self.secrets / "vapula"))
        self.assertEqual((self.home / ".config/vapula/gitea-token").read_text(), "vapula-token\n")
        self.assertEqual((self.home / ".config/agent-fleet/gitea-token").read_text(), "bot-token-123\n")

    def test_a_refused_token_writes_nothing(self):
        with self.assertRaises(SystemExit) as caught:
            self.bootstrap(opener=gitea(status=401))
        self.assertIn("refused the bot token (HTTP 401)", str(caught.exception))
        self.assertFalse((self.home / ".config/agent-fleet/gitea-token").exists())
        self.assertFalse((self.home / ".config/vapula/config.json").exists())

    def test_without_a_gitea_url_it_says_to_deploy_first(self):
        (self.home / ".config/agent-fleet/install.env").unlink()
        with self.assertRaisesRegex(SystemExit, "deploy first"):
            self.bootstrap()
        self.assertEqual(self.bootstrap("--offline"), 0)

    def test_a_short_password_is_refused(self):
        (self.secrets / "password").write_text("short\n")
        with self.assertRaisesRegex(SystemExit, "at least 8"):
            self.bootstrap()
        self.assertFalse((self.home / ".config/vapula/config.json").exists())

    def test_secrets_are_never_taken_from_a_pipe(self):
        with unittest.mock.patch("sys.stdin", io.StringIO("bot-token\n")):
            with self.assertRaisesRegex(SystemExit, "pass it in a file or run interactively"):
                bootstrap.main([], home=self.home, opener=gitea())

    def test_start_enables_vapula_and_waits_until_it_answers(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)
        seen = []
        self.assertEqual(self.bootstrap("--start", opener=gitea(seen=seen), run=run), 0)
        self.assertEqual(calls, [["systemctl", "--user", "enable", "--now", "vapula.service"],
                                 ["systemctl", "--user", "enable", "--now",
                                  "agent-fleet-scan.timer", "agent-fleet-watchdog.timer"]])
        self.assertIn(("http://127.0.0.1:8800/", None), seen)

    def test_a_service_that_will_not_start_names_the_journal(self):
        with self.assertRaisesRegex(SystemExit, "journalctl --user -u vapula.service"):
            self.bootstrap("--start", run=lambda argv, **k: subprocess.CompletedProcess(argv, 1))

    def test_bad_repo_names_are_refused(self):
        with self.assertRaises(SystemExit):
            self.bootstrap("--repo", "no-slash")


if __name__ == "__main__":
    unittest.main()
