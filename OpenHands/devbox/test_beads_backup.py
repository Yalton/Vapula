"""beads-backup.sh against a fake dolt: per-database Gitea remote is added when missing."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parent / "beads-backup.sh"
URL = "git@gitea.example:yalt/beads-backup.git"
FAKE_DOLT = """#!/bin/sh
echo "PW=${DOLT_CLI_PASSWORD:-} $*" >> "$FAKE_LOG"
case "$*" in
  *"FROM dolt_remotes"*)
    for d in $FAKE_HAS_REMOTE; do
      case "$*" in *"--use-db $d "*) echo gitea ;; esac
    done ;;
  *"dolt_remote('add'"*) [ -z "${FAKE_ADD_FAILS:-}" ] || exit 1 ;;
esac
exit 0
"""


class BeadsBackupTest(unittest.TestCase):
    def run_script(self, dbs=("ail", "vap"), has_remote="", url=None, add_fails=False):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            for db in dbs:
                (home / "beads-server" / db / ".dolt").mkdir(parents=True)
            (home / ".config/beads").mkdir(parents=True)
            (home / ".config/beads/credentials").write_text("password = s3cret\n")
            dolt, log = Path(tmp) / "dolt", Path(tmp) / "log"
            dolt.write_text(FAKE_DOLT)
            dolt.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if not k.startswith("BEADS_")}
            env.update(HOME=str(home), BEADS_DOLT_BIN=str(dolt), FAKE_LOG=str(log),
                       FAKE_HAS_REMOTE=has_remote)
            if url is not None:
                env["BEADS_BACKUP_GIT_URL"] = url
            if add_fails:
                env["FAKE_ADD_FAILS"] = "1"
            rc = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True).returncode
            return rc, log.read_text().splitlines() if log.exists() else []

    def test_database_without_remote_gets_it_added_with_its_own_ref_then_pushed(self):
        rc, log = self.run_script(has_remote="ail")
        self.assertEqual(rc, 0)
        adds = [l for l in log if "dolt_remote('add'" in l]
        self.assertEqual(len(adds), 1)
        self.assertIn("--use-db vap ", adds[0])
        self.assertIn(f"'add','gitea','{URL}','--ref','refs/dolt/vap'", adds[0])
        add_at = log.index(adds[0])
        push = [i for i, l in enumerate(log) if "dolt_push('gitea'" in l and "--use-db vap " in l]
        self.assertEqual(len(push), 1)
        self.assertGreater(push[0], add_at)

    def test_database_with_remote_is_not_re_added_but_is_pushed(self):
        rc, log = self.run_script(has_remote="ail vap")
        self.assertEqual(rc, 0)
        self.assertFalse([l for l in log if "dolt_remote('add'" in l])
        self.assertEqual(len([l for l in log if "dolt_push('gitea'" in l]), 2)

    def test_empty_url_skips_adding_and_pushing(self):
        rc, log = self.run_script(url="")
        self.assertEqual(rc, 0)
        self.assertFalse([l for l in log if "dolt_remote('add'" in l or "dolt_push" in l])
        self.assertEqual(len([l for l in log if "dolt_backup" in l]), 2)

    def test_url_is_overridable(self):
        _, log = self.run_script(dbs=("ail",), url="git@example.test:x/y.git")
        self.assertTrue([l for l in log if "'add','gitea','git@example.test:x/y.git','--ref','refs/dolt/ail'" in l])

    def test_failed_add_sets_status_skips_that_push_and_continues(self):
        rc, log = self.run_script(add_fails=True)
        self.assertEqual(rc, 1)
        self.assertFalse([l for l in log if "dolt_push" in l])
        self.assertEqual(len([l for l in log if "dolt_backup" in l]), 2)

    def test_password_only_in_environment_never_argv(self):
        _, log = self.run_script()
        self.assertTrue(log)
        for line in log:
            self.assertTrue(line.startswith("PW=s3cret "))
            self.assertNotIn("s3cret", line[len("PW=s3cret "):])


if __name__ == "__main__":
    unittest.main()
