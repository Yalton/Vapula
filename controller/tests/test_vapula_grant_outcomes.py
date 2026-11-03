"""apitoken --grant-scanner-outcomes: deploy gives the scanner's client may_report_outcomes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from vapula import apitoken

TOKEN = "vap_scanner-secret-token"


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


class GrantScannerOutcomes(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "config.json"
        self.token_file = self.dir / "vapula-token"
        self.token_file.write_text(TOKEN + "\n")
        self.data = {"contacts": [], "api_clients": [
            {"name": "ancilla", "token_sha256": sha("other"), "may_report_outcomes": False},
            {"name": "renamed-scanner", "token_sha256": sha(TOKEN), "repos": ["a/b"],
             "may_report_outcomes": False, "extra": 1}]}
        self.write(self.data)

    def write(self, data):
        self.path.write_text(json.dumps(data, indent=2) + "\n")
        self.path.chmod(0o600)

    def run_cli(self, token_file=None):
        out = io.StringIO()
        with redirect_stdout(out):
            apitoken.main(["--grant-scanner-outcomes", str(token_file or self.token_file)], path=self.path)
        return out.getvalue()

    def test_grants_the_entry_matching_the_token_hash_whatever_its_name(self):
        out = self.run_cli()
        loaded = json.loads(self.path.read_text())
        self.assertTrue(loaded["api_clients"][1]["may_report_outcomes"])
        self.assertFalse(loaded["api_clients"][0]["may_report_outcomes"])
        self.assertEqual(loaded["api_clients"][1]["token_sha256"], sha(TOKEN))
        self.assertEqual(loaded["api_clients"][1]["extra"], 1)
        self.assertNotIn(TOKEN, out)
        self.assertIn("renamed-scanner", out)

    def test_second_run_changes_nothing(self):
        self.run_cli()
        before = self.path.read_text()
        out = self.run_cli()
        self.assertEqual(self.path.read_text(), before)
        self.assertIn("already", out)

    def test_no_matching_client_leaves_the_file_alone(self):
        self.token_file.write_text("someone-else\n")
        before = self.path.read_text()
        out = self.run_cli()
        self.assertEqual(self.path.read_text(), before)
        self.assertIn("no api client", out)
        self.assertNotIn("someone-else", out)

    def test_missing_or_empty_token_file_does_nothing(self):
        before = self.path.read_text()
        self.assertIn("no token", self.run_cli(self.dir / "absent"))
        self.token_file.write_text("\n")
        self.assertIn("no token", self.run_cli())
        self.assertEqual(self.path.read_text(), before)

    def test_missing_config_does_nothing(self):
        self.path.unlink()
        self.assertIn("no config", self.run_cli())

    def test_keeps_mode_0600_and_leaves_no_temporary(self):
        self.run_cli()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["config.json", "vapula-token"])


class DeployWiring(unittest.TestCase):
    def test_deploy_grants_before_it_restarts_vapula(self):
        text = (Path(__file__).parent.parent / "deploy.sh").read_text()
        grant = text.index("vapula.apitoken --grant-scanner-outcomes")
        restart = text.index("systemctl --user restart vapula.service")
        self.assertLess(grant, restart)
        self.assertIn("agent-fleet/vapula-token", text[grant:grant + 200])


if __name__ == "__main__":
    unittest.main()
