"""Workstation tools for the shared beads server: enroll and migrate."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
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
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        tmp = Path(self.temp.name)
        self.clone, self.fake, self.log = tmp / "clone", tmp / "bd", tmp / "log"
        (self.clone / ".beads" / "embeddeddolt").mkdir(parents=True)
        self.fake.write_text(FAKE_BD)
        self.fake.chmod(0o755)
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.addCleanup(self.listener.close)
        self.port = self.listener.getsockname()[1]

    def enroll(self, prefix="vap", **extra):
        env = {**os.environ, "BD_BIN": str(self.fake), "FAKE_LOG": str(self.log),
               "BEADS_SERVER_HOST": "127.0.0.1", "BEADS_SERVER_PORT": str(self.port), **extra}
        return subprocess.run([str(BIN / "beads-enroll"), prefix], cwd=self.clone, env=env,
                              capture_output=True, text=True)

    def kept(self):
        return [p.name for p in self.clone.iterdir() if p.name.startswith(".beads.embedded-")]

    def test_enroll_keeps_the_embedded_copy_and_inits_server_mode(self):
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        kept = self.kept()
        self.assertEqual(len(kept), 1)
        self.assertTrue((self.clone / kept[0] / "embeddeddolt").is_dir())
        calls = self.log.read_text().splitlines()
        self.assertIn(f"init --server --external --server-host 127.0.0.1 --server-port {self.port} "
                      "--server-user beads --prefix vap --database vap", calls[0])
        self.assertEqual(calls[1], "config set dolt.auto-start false")
        self.assertEqual(calls[2], "dolt test")
        self.assertIn(f"beads-migrate --compare vap --local {kept[0]} --dry-run", result.stdout)

    def test_enroll_defaults_to_the_devbox_server(self):
        text = (BIN / "beads-enroll").read_text()
        self.assertIn("192.168.1.154", text)
        self.assertIn("3307", text)

    def test_enroll_refuses_a_bad_prefix(self):
        result = subprocess.run([str(BIN / "beads-enroll"), "Bad Prefix"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("prefix", result.stderr)

    def test_unreachable_server_changes_nothing(self):
        self.listener.close()
        result = self.enroll()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unreachable", result.stderr)
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())
        self.assertEqual(self.kept(), [])
        self.assertFalse(self.log.exists())

    def test_failure_after_the_move_restores_the_embedded_copy(self):
        self.fake.write_text(FAKE_BD.replace("exit 0", 'case "$*" in "dolt test") exit 1 ;; esac\nexit 0'))
        result = self.enroll()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())
        self.assertFalse((self.clone / ".beads" / "metadata.json").exists())
        self.assertEqual(self.kept(), [])

    def test_failed_move_leaves_the_original_untouched(self):
        shim = Path(self.temp.name, "shim")
        shim.mkdir()
        (shim / "date").write_text("#!/bin/sh\necho STAMP\n")
        (shim / "date").chmod(0o755)
        (self.clone / ".beads.embedded-STAMP").write_text("in the way")  # mv dir onto a file fails
        (self.clone / ".beads" / "precious").write_text("only copy")
        result = self.enroll(PATH=f"{shim}:{os.environ['PATH']}")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.clone / ".beads" / "precious").read_text(), "only copy")
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())
        self.assertFalse(self.log.exists())

    def test_second_run_is_idempotent(self):
        (self.clone / ".beads" / "metadata.json").write_text(
            '{"dolt_mode": "server", "dolt_server_host": "127.0.0.1", "dolt_database": "vap"}')
        result = self.enroll()
        self.assertEqual(result.returncode, 0)
        self.assertIn("already enrolled", result.stdout)
        self.assertEqual(self.kept(), [])
        self.assertFalse(self.log.exists())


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

    def test_unmatched_select_warns_and_imports_nothing(self):
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = self.migrate.main(["--compare", "t", "--local", str(self.local),
                                      "--server-dir", str(self.server), "--select", "t-local,nope"])
        self.assertEqual(code, 1)
        self.assertIn("nope", err.getvalue())
        self.assertNotIn("t-local", self.bd(self.server, "list", "--all", "--json"))

    def test_local_can_be_a_kept_copy_or_the_clone_holding_one(self):
        kept = self.local / ".beads.embedded-20261006000000"
        (self.local / ".beads").rename(kept)
        for target in (kept, self.local):
            out = io.StringIO()
            with redirect_stdout(out):
                code = self.migrate.main(["--compare", "t", "--local", str(target),
                                          "--server-dir", str(self.server), "--dry-run"])
            self.assertEqual(code, 0)
            self.assertIn("t-local", out.getvalue())

    def test_server_stub_never_runs_init(self):
        fake, log = Path(self.temp.name, "bd"), Path(self.temp.name, "log")
        fake.write_text('#!/bin/sh\necho "$*" >> "$FAKE_LOG"\n')
        fake.chmod(0o755)
        os.environ["FAKE_LOG"] = str(log)
        self.addCleanup(os.environ.pop, "FAKE_LOG")
        self.migrate.BD, self.migrate.HOST, self.migrate.PORT = str(fake), "h.example", "4321"
        stub = self.migrate.server_stub("vap", Path(self.temp.name, "stub"))
        meta = json.loads((stub / ".beads" / "metadata.json").read_text())
        self.assertEqual((meta["dolt_mode"], meta["dolt_server_host"], meta["dolt_database"]),
                         ("server", "h.example", "vap"))
        self.assertEqual((stub / ".beads" / "dolt-server.port").read_text().strip(), "4321")
        self.assertFalse(log.exists())


DOLT = shutil.which("dolt")


@unittest.skipUnless(DOLT and shutil.which("bd") and shutil.which("git"), "dolt, bd and git required")
class ServerReadOnlyTests(unittest.TestCase):
    """The migrate dry run against a live dolt server must not write to it."""

    def sql(self, port, query):
        return subprocess.run([DOLT, "--host", "127.0.0.1", "--port", str(port), "--no-tls", "-u", "root",
                               "-p", "", "--use-db", "vap", "sql", "-r", "csv", "-q", query],
                              check=True, capture_output=True, text=True).stdout

    def test_dry_run_leaves_the_server_untouched(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        data = root / "sv"
        data.mkdir()
        env = {**os.environ, "HOME": str(data)}
        server = subprocess.Popen([DOLT, "sql-server", "-H", "127.0.0.1", "-P", str(port)], cwd=data,
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(50):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        seed = root / "seed"
        subprocess.run(["git", "init", "-q", str(seed)], check=True)
        subprocess.run(["bd", "init", "--server", "--external", "--server-host", "127.0.0.1",
                        "--server-port", str(port), "--server-user", "root", "--prefix", "vap",
                        "--database", "vap", "--non-interactive", "--skip-hooks", "--skip-agents", "-q"],
                       cwd=seed, check=True, capture_output=True)
        subprocess.run(["bd", "-C", str(seed), "create", "On server", "--id", "vap-1"], check=True,
                       capture_output=True)
        local = root / "local"
        subprocess.run(["git", "init", "-q", str(local)], check=True)
        subprocess.run(["bd", "init", "--prefix", "vap", "--non-interactive", "--stealth", "-q"],
                       cwd=local, check=True, capture_output=True)
        subprocess.run(["bd", "-C", str(local), "create", "Only local", "--id", "vap-2"], check=True,
                       capture_output=True)
        before = self.sql(port, "select commit_hash from dolt_log; select * from dolt_status")
        migrate = load_migrate()
        migrate.HOST, migrate.PORT, migrate.USER = "127.0.0.1", str(port), "root"
        out = io.StringIO()
        with redirect_stdout(out):
            code = migrate.main(["--compare", "vap", "--local", str(local), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("vap-2", out.getvalue())
        self.assertNotIn("vap-1", out.getvalue())
        self.assertEqual(self.sql(port, "select commit_hash from dolt_log; select * from dolt_status"), before)


if __name__ == "__main__":
    unittest.main()
