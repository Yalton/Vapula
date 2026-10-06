"""Workstation tools for the shared beads server: enroll and migrate."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

BIN = Path(__file__).resolve().parents[2] / "Beads" / "bin"
FAKE_BD = textwrap.dedent("""\
    #!/bin/sh
    echo "$*" >> "$FAKE_LOG"
    case "$*" in *init*) mkdir -p .beads && echo '{}' > .beads/metadata.json ;; esac
    exit 0
""")


def load_migrate():
    loader = importlib.machinery.SourceFileLoader("beads_migrate", str(BIN / "beads-migrate"))
    spec = importlib.util.spec_from_loader("beads_migrate", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class EnrollTests(unittest.TestCase):
    def test_enroll_keeps_the_embedded_copy_and_inits_server_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            clone, fake, log = Path(tmp, "clone"), Path(tmp, "bd"), Path(tmp, "log")
            (clone / ".beads" / "embeddeddolt").mkdir(parents=True)
            fake.write_text(FAKE_BD)
            fake.chmod(0o755)
            env = {**os.environ, "BD_BIN": str(fake), "FAKE_LOG": str(log)}
            subprocess.run([str(BIN / "beads-enroll"), "vap"], cwd=clone, env=env, check=True,
                           capture_output=True, text=True)
            kept = [p.name for p in clone.iterdir() if p.name.startswith(".beads.embedded-")]
            self.assertEqual(len(kept), 1)
            self.assertTrue((clone / kept[0] / "embeddeddolt").is_dir())
            calls = log.read_text().splitlines()
        self.assertIn("init --server --external --server-host 192.168.1.154 --server-port 3307 "
                      "--server-user beads --prefix vap --database vap", calls[0])
        self.assertEqual(calls[1], "config set dolt.auto-start false")
        self.assertEqual(calls[2], "dolt test")

    def test_enroll_refuses_a_bad_prefix(self):
        result = subprocess.run([str(BIN / "beads-enroll"), "Bad Prefix"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("prefix", result.stderr)


@unittest.skipUnless(shutil.which("bd") and shutil.which("git"), "real bd and git required")
class MigrateTests(unittest.TestCase):
    def make_db(self, root, name):
        path = Path(root, name)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["bd", "init", "--prefix", "t", "--non-interactive", "--stealth", "-q"],
                       cwd=path, check=True, capture_output=True)
        return path

    def bd(self, path, *args):
        return subprocess.run(["bd", "-C", str(path), *args], check=True, capture_output=True,
                              text=True).stdout

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.local = self.make_db(self.temp.name, "local")
        self.server = self.make_db(self.temp.name, "server")
        self.bd(self.local, "create", "Shared", "--id", "t-shared")
        self.bd(self.server, "create", "Shared", "--id", "t-shared")
        self.bd(self.local, "create", "Only local", "--id", "t-local")
        self.bd(self.local, "remember", "--key", "only-local", "--", "a local fact")
        self.migrate = load_migrate()

    def test_compare_lists_only_what_the_server_lacks(self):
        local, server = self.migrate.export(self.local), self.migrate.export(self.server)
        self.assertEqual(self.migrate.missing(local, server), (["t-local"], ["only-local"]))

    def test_dry_run_writes_nothing(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.migrate.main(["--compare", "t", "--local", str(self.local),
                                      "--server-dir", str(self.server), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("t-local", out.getvalue())
        self.assertIn("only-local", out.getvalue())
        self.assertNotIn("t-local", self.bd(self.server, "list", "--all", "--json"))

    def test_only_selected_items_are_imported(self):
        with redirect_stdout(io.StringIO()):
            code = self.migrate.main(["--compare", "t", "--local", str(self.local),
                                      "--server-dir", str(self.server), "--select", "only-local"])
        self.assertEqual(code, 0)
        self.assertNotIn("t-local", self.bd(self.server, "list", "--all", "--json"))
        self.assertIn("a local fact", self.bd(self.server, "memories"))


if __name__ == "__main__":
    unittest.main()
