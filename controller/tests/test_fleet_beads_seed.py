"""fleet-beads-seed.sh against a fake home, bd and sudo: create or copy once."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fleet-beads-seed.sh"
# Records its arguments and makes the workspace, as bd init does.
FAKE_BD = """#!/bin/sh
echo "bd $* (in $PWD)" >> "$FAKE_LOG"
mkdir -p .beads
"""
# Runs its command as the caller, logging it.
FAKE_SUDO = """#!/bin/sh
echo "sudo $*" >> "$FAKE_LOG"
exec "$@"
"""


class FleetBeadsSeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in (("bd", FAKE_BD), ("sudo", FAKE_SUDO)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.log = self.root / "log"
        self.db = self.home / "agent-fleet/beads/fleet"

    def seed(self):
        env = {**os.environ, "HOME": str(self.home), "FAKE_LOG": str(self.log),
               "BD_BIN": str(self.bin / "bd"), "PATH": f"{self.bin}:{os.environ['PATH']}"}
        result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True,
                                timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip(), (self.log.read_text().splitlines() if self.log.exists() else [])

    def test_a_host_without_legacy_state_gets_a_new_database(self):
        out, log = self.seed()
        self.assertEqual(out, "fleet beads: created")
        self.assertTrue((self.db / ".git").is_dir())
        self.assertTrue((self.db / ".beads").is_dir())
        self.assertEqual(log, [f"bd init --prefix fleet --non-interactive --stealth --skip-agents "
                               f"--skip-hooks --quiet (in {self.db})"])

    def test_a_host_with_openhands_state_copies_it_and_keeps_the_original(self):
        legacy = self.home / ".openhands/beads/fleet"
        (legacy / ".beads").mkdir(parents=True)
        (legacy / ".beads/metadata.json").write_text("{}")
        out, log = self.seed()
        self.assertEqual(out, f"fleet beads: copied from {legacy}")
        self.assertEqual((self.db / ".beads/metadata.json").read_text(), "{}")
        self.assertTrue((legacy / ".beads/metadata.json").exists())
        self.assertFalse(any(line.startswith("bd ") for line in log), log)
        self.assertTrue(any(line.startswith("sudo chown -R ") for line in log), log)

    def test_an_existing_database_is_left_alone(self):
        (self.db / ".beads").mkdir(parents=True)
        (self.db / ".beads/marker").write_text("kept")
        out, log = self.seed()
        self.assertEqual(out, "fleet beads: present")
        self.assertEqual(log, [])
        self.assertEqual((self.db / ".beads/marker").read_text(), "kept")
        self.assertFalse((self.db / ".git").exists())


class BeadsDefaultsTests(unittest.TestCase):
    """Without the units' variables, every reader finds the beads the units name."""

    def test_defaults_match_the_units(self):
        with tempfile.TemporaryDirectory() as home:
            env = {key: value for key, value in os.environ.items()
                   if key not in ("BEADS_ROOT", "FLEET_BEADS_DIR", "FLEET_STATE_DIR", "BD_BIN")}
            env.update(HOME=home, PYTHONPATH=str(SCRIPT.parents[1]))
            code = ("import importlib.util, sys\n"
                    "from fleet import beads, server_beads\n"
                    "spec = importlib.util.spec_from_file_location('scan', sys.argv[1])\n"
                    "scan = importlib.util.module_from_spec(spec); spec.loader.exec_module(scan)\n"
                    "print(beads.DB_DIR, server_beads.STUB_ROOT, scan.BEADS_ROOT, scan.STATE_DIR, sep='\\n')\n")
            result = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parents[1] / "agent-fleet-scan.py")],
                                    env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.split(), [f"{home}/agent-fleet/beads/fleet", f"{home}/agent-fleet/beads",
                                                     f"{home}/agent-fleet/beads", f"{home}/.local/state/agent-fleet"])


if __name__ == "__main__":
    unittest.main()
