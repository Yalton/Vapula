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
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from real_bd import init_workspace, native_bd

REAL_BD = native_bd()

BIN = Path(__file__).resolve().parents[2] / "bin"
FAKE_BD = textwrap.dedent("""\
    #!/bin/sh
    echo "$*" >> "$FAKE_LOG"
    echo "${BEADS_DOLT_PASSWORD-<unset>}" >> "$FAKE_LOG.password"
    case "$*" in *" count --json")
      # The existence probe: FAKE_PROBE=exists, missing (default) or broken.
      case "${FAKE_PROBE:-missing}" in
        exists) echo '{"count": 0}'; exit 0 ;;
        broken) echo "Error: Access denied for user 'beads'" >&2; exit 1 ;;
        *) db=$(sed -n 's/.*"dolt_database": "\\(.*\\)".*/\\1/p' .beads/metadata.json)
           echo 'Error: failed to open database: database "'"$db"'" not found on Dolt server at h:1' >&2
           exit 1 ;;
      esac ;;
    esac
    case "$*" in *" config get issue_prefix --json")
      # FAKE_PREFIX empty is a database whose init was cut off before its prefix row.
      prefix="${FAKE_PREFIX-vap}"
      [ -f "$FAKE_LOG.prefix" ] && prefix=$(cat "$FAKE_LOG.prefix")
      printf '{"key": "issue_prefix", "schema_version": 1, "value": "%s"}\\n' "$prefix"
      exit 0 ;;
    esac
    case "$*" in
      *" sql --json SELECT COUNT(*) AS n FROM issues") printf '[{"n": %s}]\\n' "${FAKE_ISSUES:-0}"; exit 0 ;;
      *" sql --json SELECT value FROM metadata WHERE "*"'_project_id'")
        # FAKE_PROJECT_ID empty is a database with no project identity.
        id="${FAKE_PROJECT_ID-0b5e7d9e-1c2a-4f00-8a00-000000000001}"
        [ -f "$FAKE_LOG.project_id" ] && id=$(cat "$FAKE_LOG.project_id")
        if [ -n "$id" ]; then printf '[{"value": "%s"}]\\n' "$id"; else echo '[]'; fi
        exit 0 ;;
      *" sql INSERT INTO config "*)
        echo "$*" | sed -n "s/.*SELECT 'issue_prefix', '\\([^']*\\)'.*/\\1/p" > "$FAKE_LOG.prefix"; exit 0 ;;
      *" sql INSERT INTO metadata "*)
        [ -n "${FAKE_PROJECT_ID-x}" ] && exit 0  # the database already has one
        echo "$*" | sed -n "s/.*SELECT '_project_id', '\\([^']*\\)'.*/\\1/p" > "$FAKE_LOG.project_id"; exit 0 ;;
    esac
    case "$*" in *init*)
      # bd 1.3.0 writes the port into metadata, where it is deprecated.
      port=$(echo "$*" | sed -n 's/.*--server-port \\([0-9]*\\).*/\\1/p')
      mkdir -p .beads
      printf '{\\n  "dolt_mode": "server",\\n  "dolt_server_port": %s\\n}\\n' "$port" > .beads/metadata.json ;;
    esac
    exit 0
""")
SECRET = "s3cr=t #not-a-comment"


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
        self.credentials = tmp / "credentials"

    def write_credentials(self):
        self.credentials.write_text(
            "[10.0.0.1:3307]\npassword = wrong-section\n\n"
            f"[127.0.0.1:{self.port}]\npassword = {SECRET}  \n")
        self.credentials.chmod(0o600)

    def passwords(self):
        """(bd command, BEADS_DOLT_PASSWORD it saw) per call."""
        return list(zip(self.log.read_text().splitlines(),
                        Path(f"{self.log}.password").read_text().splitlines()))

    def assert_port_file_shape(self):
        meta = json.loads((self.clone / ".beads" / "metadata.json").read_text())
        self.assertNotIn("dolt_server_port", meta)
        self.assertEqual(meta["dolt_mode"], "server")
        self.assertEqual((self.clone / ".beads" / "dolt-server.port").read_text(), f"{self.port}\n")

    def enroll(self, prefix="vap", *args, **extra):
        # Never read the real ~/.config/beads/credentials in a test.
        env = {key: value for key, value in os.environ.items() if key != "BEADS_DOLT_PASSWORD"}
        env.update({"BD_BIN": str(self.fake), "FAKE_LOG": str(self.log),
                    "BEADS_CREDENTIALS_FILE": str(self.credentials),
                    "BEADS_SERVER_HOST": "127.0.0.1", "BEADS_SERVER_PORT": str(self.port), **extra})
        return subprocess.run([str(BIN / "beads-enroll"), prefix, *args], cwd=self.clone, env=env,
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
        self.assertTrue(calls[0].endswith(" count --json"), calls)  # the existence probe
        self.assertIn(f"init --server --external --server-host 127.0.0.1 --server-port {self.port} "
                      "--server-user beads --prefix vap --database vap", calls[1])
        self.assertTrue(calls[2].endswith("config set dolt.auto-start false"), calls)
        self.assertEqual(calls[3], "dolt test")
        self.assertIn(f"beads-migrate --compare vap --local {kept[0]} --dry-run", result.stdout)

    def test_init_alone_gets_the_password_from_the_credentials_file(self):
        self.write_credentials()
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self.passwords()
        init = [password for command, password in seen if command.startswith("init ")]
        self.assertEqual(init, [SECRET])
        self.assertEqual({password for command, password in seen if not command.startswith("init ")},
                         {"<unset>"})
        self.assertNotIn(SECRET, self.log.read_text() + result.stdout + result.stderr)

    def test_a_password_already_in_the_environment_wins(self):
        self.write_credentials()
        self.assertEqual(self.enroll(BEADS_DOLT_PASSWORD="from-env").returncode, 0)
        self.assertIn(("from-env"), [password for command, password in self.passwords()
                                     if command.startswith("init ")])

    def test_no_credentials_file_inits_without_a_password(self):
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({password for _, password in self.passwords()}, {"<unset>"})

    def test_enroll_moves_the_port_into_the_port_file(self):
        self.assertEqual(self.enroll().returncode, 0)
        self.assert_port_file_shape()

    def test_an_existing_database_is_attached_by_hand_without_init(self):
        # bd init against a database another clone made writes a commit and
        # rewrites its metadata, and in a worktree of an enrolled clone it
        # refuses outright ("Found existing Dolt database").
        self.write_credentials()
        result = self.enroll(FAKE_PROBE="exists")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertFalse([c for c in calls if c.startswith("init") or " config set " in f" {c} "
                          or (" sql " in f" {c} " and " sql --json SELECT " not in c)], calls)
        self.assertEqual(calls[-1], "dolt test")
        beads_dir = self.clone / ".beads"
        # The database's _project_id, as bd init writes it: bd then refuses to
        # open some other project's database through this clone.
        self.assertEqual(json.loads((beads_dir / "metadata.json").read_text()), {
            "database": "dolt", "backend": "dolt", "dolt_mode": "server",
            "dolt_server_host": "127.0.0.1", "dolt_server_user": "beads", "dolt_database": "vap",
            "project_id": "0b5e7d9e-1c2a-4f00-8a00-000000000001"})
        config = (beads_dir / "config.yaml").read_text().splitlines()
        self.assertIn("dolt.auto-start: false", config)
        self.assertIn("issue-prefix: vap", config)
        self.assert_port_file_shape()
        self.assertEqual(len(self.kept()), 1)
        self.assertIn("enrolled: vap", result.stdout)
        self.assertNotIn(SECRET, self.log.read_text() + result.stdout + result.stderr)
        self.assertEqual({password for _, password in self.passwords()}, {"<unset>"})

    def test_an_existing_database_missing_its_issue_prefix_is_finished_not_trusted(self):
        # vap-prjq: a timed-out init left gpusched without its issue_prefix
        # row; enroll attached to it and every bd import then failed.
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        result = self.enroll(FAKE_PROBE="exists", FAKE_PREFIX="")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertFalse([c for c in calls if c.startswith("init") or "REPLACE" in c], calls)
        self.assertEqual(Path(f"{self.log}.prefix").read_text(), "vap\n")
        self.assertIn("finished an interrupted init of vap", result.stdout)
        self.assertIn("enrolled: vap", result.stdout)
        ignored = subprocess.run(["git", "-C", str(self.clone), "check-ignore", "-q", ".beads/metadata.json"])
        self.assertEqual(ignored.returncode, 0)

    def test_a_repaired_database_gets_a_project_id_that_its_stub_carries(self):
        # A cut-off init also left no _project_id; bd init writes one and puts
        # it in the clone's metadata.json.
        result = self.enroll(FAKE_PROBE="exists", FAKE_PREFIX="", FAKE_PROJECT_ID="")
        self.assertEqual(result.returncode, 0, result.stderr)
        made = Path(f"{self.log}.project_id").read_text().strip()
        self.assertEqual(str(uuid.UUID(made, version=4)), made)
        meta = json.loads((self.clone / ".beads" / "metadata.json").read_text())
        self.assertEqual(meta["project_id"], made)

    def test_a_database_without_a_project_id_is_attached_without_one(self):
        # Without project_id in metadata.json bd skips its identity check; a
        # made-up one would be this clone's alone.
        result = self.enroll(FAKE_PROBE="exists", FAKE_PROJECT_ID="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("project_id", json.loads((self.clone / ".beads" / "metadata.json").read_text()))
        self.assertFalse([c for c in self.log.read_text().splitlines() if " sql INSERT" in c])

    def test_a_database_with_issues_but_no_prefix_is_refused_and_left_alone(self):
        # Its issues were written under some other prefix: storing this one
        # would relabel them, and only a person can say which is right.
        result = self.enroll(FAKE_PROBE="exists", FAKE_PREFIX="", FAKE_ISSUES="32")
        self.assertNotEqual(result.returncode, 0)
        calls = self.log.read_text().splitlines()
        self.assertFalse([c for c in calls if " sql " in f" {c} " and " sql --json SELECT " not in c], calls)
        self.assertIn("already holds 32 issues", result.stderr)
        self.assertIn("changed nothing", result.stderr)
        self.assertIn("finishing an interrupted init", result.stderr)
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())
        self.assertEqual(self.kept(), [])

    def test_a_repaired_database_gets_the_repository_prefix_not_its_database_name(self):
        result = self.enroll("Example-Suite", FAKE_PROBE="exists", FAKE_PREFIX="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(f"{self.log}.prefix").read_text(), "Example-Suite\n")

    def test_an_attached_clone_is_hidden_from_git_and_has_a_role(self):
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        result = self.enroll(FAKE_PROBE="exists")
        self.assertEqual(result.returncode, 0, result.stderr)
        ignored = subprocess.run(["git", "-C", str(self.clone), "check-ignore", "-q", ".beads/metadata.json"])
        self.assertEqual(ignored.returncode, 0)
        role = subprocess.run(["git", "-C", str(self.clone), "config", "--get", "beads.role"],
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual(role, "maintainer")

    def test_a_failed_probe_restores_and_inits_nothing(self):
        result = self.enroll(FAKE_PROBE="broken")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Access denied", result.stderr)
        self.assertFalse([c for c in self.log.read_text().splitlines() if c.startswith("init")])
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())
        self.assertEqual(self.kept(), [])

    def test_enroll_has_no_built_in_server_and_refuses_without_one(self):
        text = (BIN / "beads-enroll").read_text()
        self.assertIn("3307", text)
        result = self.enroll(BEADS_SERVER_HOST="", VAPULA_CLIENT_CONFIG=str(self.clone / "none.env"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("set BEADS_SERVER_HOST or add it to ~/.config/vapula/client.env", result.stderr)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertFalse(self.log.exists())
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())

    def test_enroll_reads_the_server_from_client_env(self):
        config = self.clone.parent / "client.env"
        config.write_text("# client\nBEADS_SERVER_HOST=10.9.9.9\nBEADS_SERVER_HOST = 127.0.0.1 \n")
        self.write_credentials()
        result = self.enroll(BEADS_SERVER_HOST="", VAPULA_CLIENT_CONFIG=str(config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("enrolled: vap", result.stdout)

    def test_enroll_refuses_a_bad_prefix(self):
        result = subprocess.run([str(BIN / "beads-enroll"), "Bad Prefix"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("prefix", result.stderr)

    # vap-fz9t: repos whose existing issue IDs carry capitals or hyphens keep
    # them; only the server database name is sanitized.

    def init_call(self):
        return next(c for c in self.log.read_text().splitlines() if c.startswith("init "))

    def test_a_hyphenated_prefix_keeps_its_ids_in_an_underscored_database(self):
        result = self.enroll("Example-Suite")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--prefix Example-Suite --database Example_Suite", self.init_call())
        self.assertIn("enrolled: Example-Suite (database Example_Suite)", result.stdout)
        # The default database needs no --database for beads-migrate.
        self.assertIn(f"beads-migrate --compare Example-Suite --local {self.kept()[0]} --dry-run",
                      result.stdout)
        self.assertNotIn("note:", result.stdout)

    def test_a_hyphenated_prefix_attaches_to_its_existing_database(self):
        result = self.enroll("Example-Suite", FAKE_PROBE="exists")
        self.assertEqual(result.returncode, 0, result.stderr)
        beads_dir = self.clone / ".beads"
        self.assertEqual(json.loads((beads_dir / "metadata.json").read_text())["dolt_database"],
                         "Example_Suite")
        self.assertIn("issue-prefix: Example-Suite", (beads_dir / "config.yaml").read_text().splitlines())
        self.assertFalse([c for c in self.log.read_text().splitlines() if c.startswith("init")])

    def test_a_capitalised_prefix_is_its_own_database(self):
        result = self.enroll("AlephNought")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--prefix AlephNought --database AlephNought", self.init_call())
        self.assertIn("enrolled: AlephNought on", result.stdout)

    def test_database_can_be_named_outright(self):
        for args in (("--database", "Other_db"), ("--database=Other_db",)):
            with self.subTest(args=args):
                shutil.rmtree(self.clone)
                (self.clone / ".beads" / "embeddeddolt").mkdir(parents=True)
                self.log.unlink(missing_ok=True)
                result = self.enroll("Example-Suite", *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--prefix Example-Suite --database Other_db", self.init_call())
                self.assertIn("beads-migrate --compare Example-Suite --database Other_db --local",
                              result.stdout)

    def test_an_embedded_database_name_is_reported_not_reused_unasked(self):
        (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "embedded", "dolt_database": "lads"}))
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--prefix vap --database vap", self.init_call())
        self.assertIn("--database lads", result.stdout)

    def test_an_embedded_database_name_can_be_reused(self):
        (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "embedded", "dolt_database": "Example_Suite"}))
        result = self.enroll("Example-Suite")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--prefix Example-Suite --database Example_Suite", self.init_call())
        self.assertNotIn("note:", result.stdout)

    def test_rerun_of_a_hyphenated_prefix_is_idempotent(self):
        for database, args in (("Example_Suite", ()), ("Other_db", ()), ("Other_db", ("--database", "Other_db"))):
            with self.subTest(database=database, args=args):
                (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
                    {"dolt_mode": "server", "dolt_server_host": "127.0.0.1", "dolt_database": database}))
                (self.clone / ".beads" / "dolt-server.port").write_text(f"{self.port}\n")
                result = self.enroll("Example-Suite", *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"already enrolled: Example-Suite (database {database})", result.stdout)
                self.assertEqual(self.kept(), [])
                self.assertFalse(self.log.exists())

    def test_enroll_refuses_bad_prefixes_and_database_names(self):
        for args in (["Bad Prefix"], ["-x"], ["9lives"], ["trailing-"], [], ["a", "b"],
                     ["Example-Suite", "--database", "Bad-Name"], ["vap", "--database"],
                     ["vap", "--database="]):
            with self.subTest(args=args):
                result = subprocess.run([str(BIN / "beads-enroll"), *args], cwd=self.clone,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage: beads-enroll PREFIX", result.stderr)
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())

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
        (self.clone / ".beads" / "dolt-server.port").write_text(f"{self.port}\n")
        result = self.enroll()
        self.assertEqual(result.returncode, 0)
        self.assertIn("already enrolled", result.stdout)
        self.assertEqual(self.kept(), [])
        self.assertFalse(self.log.exists())
        self.assert_port_file_shape()

    def test_an_old_enrollment_is_migrated_to_the_port_file_on_rerun(self):
        (self.clone / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "server", "dolt_server_host": "127.0.0.1", "dolt_server_port": self.port,
             "dolt_database": "vap"}, indent=2))
        result = self.enroll()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already enrolled", result.stdout)
        self.assertEqual(self.kept(), [])
        self.assertFalse(self.log.exists())
        self.assert_port_file_shape()

    # vap-n0p: on a Mac, enroll printed only "enrollment failed; restoring the
    # previous state". Every failure must say where it failed and why.

    def test_a_failed_init_prints_bd_stdout_stderr_and_the_step(self):
        self.write_credentials()
        self.fake.write_text(FAKE_BD.replace(
            "case \"$*\" in *init*)",
            "case \"$*\" in *init*) echo 'init said this on stdout'; echo 'and this on stderr' >&2; exit 3 ;;\n"
            "esac\ncase \"$*\" in *never-matches*)"))
        result = self.enroll()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("init said this on stdout", result.stderr)
        self.assertIn("and this on stderr", result.stderr)
        self.assertIn("bd init", result.stderr)
        self.assertIn("exit 3", result.stderr)
        self.assertIn("enrollment failed at: server stub ensure", result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())

    def test_an_unexpected_error_inside_ensure_prints_its_cause_and_step(self):
        # bd init leaves metadata that is not JSON: not a bd failure, but it
        # must still name the step and the error, not die in a traceback.
        self.fake.write_text(FAKE_BD.replace(
            "> .beads/metadata.json ;;", "> .beads/metadata.json; echo 'not json' > .beads/metadata.json ;;"))
        result = self.enroll()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("moving the port", result.stderr)
        self.assertIn("JSONDecodeError", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("enrollment failed at: server stub ensure", result.stderr)

    def test_a_timed_out_bd_is_killed_with_every_process_it_started(self):
        # vap-prjq: killing only bd left init's child running to finish a
        # half-made database after enroll had already given up.
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from fleet import server_stub
        pidfile = Path(self.temp.name, "child.pid")
        script = f"sleep 30 & echo $! > {pidfile}; wait"
        with self.assertRaises(subprocess.TimeoutExpired):
            server_stub.run(["sh", "-c", script], cwd=self.temp.name, timeout=1)
        child = int(pidfile.read_text())

        def running():
            # A killed child is reparented; where nothing reaps it (a CI
            # container's PID 1) it stays a zombie, which signal 0 still finds.
            try:
                stat = Path(f"/proc/{child}/stat").read_text()
            except FileNotFoundError:
                return False
            except OSError:
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    return False
                return True
            return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")

        for _ in range(50):
            if not running():
                break
            time.sleep(0.1)
        else:
            os.kill(child, 9)
            self.fail("bd's child outlived the timeout")

    def test_init_gets_a_longer_limit_than_other_bd_calls(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from unittest.mock import patch
        from fleet import server_stub
        self.write_credentials()
        limits = {}

        def fake_run(args, *, cwd, timeout, env=None):
            limits[args[1] if args[1] != "-C" else args[3]] = timeout
            if args[3:4] == ["count"]:
                raise subprocess.CalledProcessError(1, args, "", 'database "vap" not found on Dolt server')
            if args[1] == "init":
                Path(cwd, ".beads").mkdir()
                Path(cwd, ".beads", "metadata.json").write_text("{}")
            return subprocess.CompletedProcess(args, 0, "", "")

        root = Path(self.temp.name, "stub")
        with patch.object(server_stub, "run", fake_run), \
                patch.dict(os.environ, {"BEADS_CREDENTIALS_FILE": str(self.credentials)}):
            outcome = server_stub.ensure(root, bd="bd", host="127.0.0.1", port=self.port, user="beads",
                                         database="vap", timeout=60)
        self.assertEqual(outcome, "created")
        self.assertEqual(limits, {"count": 60, "init": server_stub.INIT_TIMEOUT, "config": 60})

    def test_init_timeout_comes_from_beads_init_timeout(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from unittest.mock import patch
        from fleet import server_stub
        for value, expected in (("", max(60, server_stub.INIT_TIMEOUT)), ("900", 900), (" 45 ", 45)):
            with patch.dict(os.environ, {"BEADS_INIT_TIMEOUT": value}):
                self.assertEqual(server_stub.init_timeout(60), expected)
        for value in ("0", "-5", "1.5", "abc", "\u00b2"):
            with patch.dict(os.environ, {"BEADS_INIT_TIMEOUT": value}), self.assertRaises(ValueError):
                server_stub.init_timeout(60)

    def test_a_bad_beads_init_timeout_fails_before_anything_is_written(self):
        self.write_credentials()
        result = self.enroll(BEADS_INIT_TIMEOUT="soon")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reading BEADS_INIT_TIMEOUT", result.stderr)
        self.assertIn("'soon'", result.stderr)
        self.assertFalse(self.log.exists())  # not one bd call
        self.assertTrue((self.clone / ".beads" / "embeddeddolt").is_dir())

    def test_finish_init_never_overwrites_a_prefix_another_writer_stored(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from unittest.mock import patch
        from fleet import server_stub
        calls = []

        def fake_run(args, *, cwd, timeout, env=None):
            calls.append(args[3:])
            if args[3:5] == ["sql", "--json"]:
                return subprocess.CompletedProcess(args, 0, '[{"n": 0}]', "")
            if args[3:5] == ["config", "get"]:  # a concurrent enroll stored its own first
                return subprocess.CompletedProcess(args, 0, '{"value": "other"}', "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(server_stub, "run", fake_run), self.assertRaises(RuntimeError):
            server_stub.finish_init("bd", self.temp.name, "vap", timeout=5)
        writes = [c[1] for c in calls if c[:1] == ["sql"] and c[1] != "--json"]
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0].startswith("INSERT INTO config "), writes)
        self.assertIn("NOT EXISTS (SELECT 1 FROM config WHERE `key` = 'issue_prefix')", writes[0])
        self.assertIn("NOT EXISTS (SELECT 1 FROM issues)", writes[0])

    def test_finish_init_refuses_a_name_that_could_leave_its_sql_literal(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from fleet import server_stub
        with self.assertRaises(ValueError):
            server_stub.finish_init("bd", self.temp.name, "vap') OR ('1", timeout=5)

    def test_a_failed_dolt_test_names_its_step(self):
        self.fake.write_text(FAKE_BD.replace("exit 0", 'case "$*" in "dolt test") exit 1 ;; esac\nexit 0'))
        result = self.enroll()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("enrollment failed at: bd dolt test (exit 1)", result.stderr)

    def tool_dir(self, exclude=(), shims=None):
        """A PATH dir of symlinks to what enroll and the fake bd need,
        without the tools in *exclude*, like a stock Mac."""
        tools = Path(self.temp.name, "tools")
        tools.mkdir()
        for name in ("bash", "sh", "python3", "git", "dirname", "readlink", "grep", "date", "mv", "rm",
                     "mkdir", "sed", "cat", "perl", "env", "uname", "pwd", "ls", "head"):
            if name in exclude or name in (shims or {}):
                continue
            found = shutil.which(name)
            if found:
                (tools / name).symlink_to(found)
        for name, body in (shims or {}).items():
            (tools / name).write_text(body)
            (tools / name).chmod(0o755)
        self.assertFalse((tools / "timeout").exists())
        return tools

    def test_enroll_works_without_gnu_timeout(self):
        tools = self.tool_dir()
        result = self.enroll(PATH=str(tools))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("enrolled: vap", result.stdout)
        self.assertEqual(self.log.read_text().splitlines()[-1], "dolt test")

    def test_enroll_works_without_timeout_or_perl(self):
        tools = self.tool_dir(exclude=("perl",))
        result = self.enroll(PATH=str(tools))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("enrolled: vap", result.stdout)

    def test_unreachable_server_is_still_reported_without_timeout(self):
        tools = self.tool_dir()
        self.listener.close()
        result = self.enroll(PATH=str(tools))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unreachable", result.stderr)
        self.assertFalse(self.log.exists())

    def test_enroll_works_with_a_readlink_that_has_no_f(self):
        # macOS before 12.3: readlink takes no -f. Run enroll through a
        # symlink so the fallback has to resolve it.
        real = shutil.which("readlink")
        tools = self.tool_dir(shims={"readlink": (
            "#!/bin/sh\n"
            f'case "$1" in -*) echo "readlink: illegal option -- ${{1#-}}" >&2; exit 1 ;; esac\n'
            f'exec {real} "$@"\n')})
        link_dir = Path(self.temp.name, "linked")
        link_dir.mkdir()
        (link_dir / "beads-enroll").symlink_to(BIN / "beads-enroll")
        env = {key: value for key, value in os.environ.items() if key != "BEADS_DOLT_PASSWORD"}
        env.update({"BD_BIN": str(self.fake), "FAKE_LOG": str(self.log),
                    "BEADS_CREDENTIALS_FILE": str(self.credentials), "PATH": str(tools),
                    "BEADS_SERVER_HOST": "127.0.0.1", "BEADS_SERVER_PORT": str(self.port)})
        result = subprocess.run([str(link_dir / "beads-enroll"), "vap"], cwd=self.clone, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("enrolled: vap", result.stdout)


class InitTests(unittest.TestCase):
    """beads-init: owner Gitea repos enroll on the server; anything else gets bd init."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tmp = Path(temp.name)
        self.clone, self.log = tmp / "clone", tmp / "log"
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        (self.clone / "sub").mkdir()
        self.fake_bd = tmp / "bd"
        self.fake_bd.write_text('#!/bin/sh\necho "bd $*" >> "$FAKE_LOG"\n')
        self.fake_bd.chmod(0o755)
        self.fake_enroll = tmp / "beads-enroll"
        self.fake_enroll.write_text('#!/bin/sh\necho "enroll $* in $(pwd -P)" >> "$FAKE_LOG"\n')
        self.fake_enroll.chmod(0o755)

    def origin(self, url):
        subprocess.run(["git", "-C", str(self.clone), "remote", "add", "origin", url], check=True)

    def init(self, *args, **extra):
        env = {**os.environ, "BD_BIN": str(self.fake_bd), "BEADS_ENROLL": str(self.fake_enroll),
               "FAKE_LOG": str(self.log), "VAPULA_GITEA_HOST": "gitea.example.net",
               "BEADS_OWNER": "example-owner", **extra}
        return subprocess.run([str(BIN / "beads-init"), *args], cwd=self.clone / "sub", env=env,
                              capture_output=True, text=True)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_owner_gitea_repo_is_enrolled_from_the_clone_root(self):
        for url in ("git@gitea.example.net:example-owner/Foo.git", "ssh://git@gitea.example.net/example-owner/Foo.git",
                    "https://gitea.example.net/example-owner/Foo"):
            with self.subTest(url=url):
                subprocess.run(["git", "-C", str(self.clone), "remote", "remove", "origin"],
                               capture_output=True)
                self.origin(url)
                self.log.unlink(missing_ok=True)
                result = self.init("foo")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(), [f"enroll foo in {self.clone.resolve()}"])

    def test_several_owners_each_count_as_the_owners(self):
        for url, owned in (("git@gitea.example.net:agents/Foo.git", True),
                           ("git@gitea.example.net:example-owner/Foo.git", True),
                           ("git@gitea.example.net:someone/Foo.git", False)):
            with self.subTest(url=url):
                subprocess.run(["git", "-C", str(self.clone), "remote", "remove", "origin"],
                               capture_output=True)
                self.origin(url)
                self.log.unlink(missing_ok=True)
                result = self.init("foo", BEADS_OWNER="Example-Owner, AGENTS")  # any case
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(), [f"enroll foo in {self.clone.resolve()}"] if owned
                                 else ["bd init --prefix foo"])

    def test_other_repos_get_a_plain_bd_init_and_never_the_server(self):
        for url in ("git@github.com:example-owner/Foo.git", "git@gitea.example.net:someone/Foo.git",
                    "https://gitea.example.net/example-ownerx/Foo.git", None):
            with self.subTest(url=url):
                subprocess.run(["git", "-C", str(self.clone), "remote", "remove", "origin"],
                               capture_output=True)
                if url:
                    self.origin(url)
                self.log.unlink(missing_ok=True)
                result = self.init("foo", "--stealth")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(), ["bd init --prefix foo --stealth"])

    def test_owner_repo_refuses_bd_init_arguments_and_a_bad_prefix(self):
        self.origin("git@gitea.example.net:example-owner/Foo.git")
        for args in (("foo", "--stealth"), ("foo", "--database"), ("foo", "--database="),
                     ("foo", "--database", "x", "--stealth"), ("Bad Prefix",), ("foo-",),
                     ("1foo",), ()):
            with self.subTest(args=args):
                self.assertEqual(self.init(*args).returncode, 2)
        self.assertEqual(self.calls(), [])

    def test_prefix_follows_the_enroll_rule_and_database_passes_through(self):
        self.origin("git@gitea.example.net:example-owner/Foo.git")
        for args in (("Lads",), ("A_b-C9",), ("my-repo", "--database", "my_db"),
                     ("my-repo", "--database=my_db")):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                result = self.init(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(), [f"enroll {' '.join(args)} in {self.clone.resolve()}"])

    def test_without_host_or_owner_no_clone_is_the_owners(self):
        self.origin("git@gitea.example.net:example-owner/Foo.git")
        missing = str(self.clone / "client.env")  # Not there.
        for unset in ({"VAPULA_GITEA_HOST": ""}, {"BEADS_OWNER": ""},
                      {"VAPULA_GITEA_HOST": "", "BEADS_OWNER": ""}):
            with self.subTest(unset=unset):
                self.log.unlink(missing_ok=True)
                result = self.init("foo", VAPULA_CLIENT_CONFIG=missing, **unset)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(), ["bd init --prefix foo"])
                for word in ("VAPULA_GITEA_HOST", "BEADS_OWNER", "client.env"):
                    self.assertIn(word, result.stdout)

    def test_host_and_owner_come_from_client_env(self):
        self.origin("git@gitea.example.net:example-owner/Foo.git")
        config = self.clone.parent / "client.env"
        config.write_text("VAPULA_GITEA_HOST=gitea.example.net\nBEADS_OWNER=example-owner\n")
        result = self.init("foo", VAPULA_GITEA_HOST="", BEADS_OWNER="", VAPULA_CLIENT_CONFIG=str(config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [f"enroll foo in {self.clone.resolve()}"])
        # The environment wins over the file.
        self.log.unlink()
        result = self.init("foo", BEADS_OWNER="someone", VAPULA_CLIENT_CONFIG=str(config))
        self.assertEqual(self.calls(), ["bd init --prefix foo"])

    def test_other_repos_take_a_mixed_case_prefix(self):
        result = self.init("Lads-X", "--stealth")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["bd init --prefix Lads-X --stealth"])

    def test_owner_repo_ends_up_in_server_mode_through_the_real_enroll(self):
        """The documented path, beads-init in a fresh owner clone, against a fake bd and server."""
        self.origin("git@gitea.example.net:example-owner/Foo.git")
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.addCleanup(listener.close)
        self.fake_bd.write_text(FAKE_BD)
        result = self.init("vap", BEADS_ENROLL=str(BIN / "beads-enroll"),  # FAKE_BD's missing database
                           BEADS_SERVER_HOST="127.0.0.1", BEADS_SERVER_PORT=str(listener.getsockname()[1]),
                           BEADS_CREDENTIALS_FILE=str(self.clone / "no-credentials"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        meta = json.loads((self.clone / ".beads" / "metadata.json").read_text())
        self.assertEqual(meta["dolt_mode"], "server")
        self.assertIn("enrolled: vap", result.stdout)


class DoctorTests(unittest.TestCase):
    """beads-doctor: what to send back from a machine where enroll fails."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.addCleanup(self.listener.close)
        self.port = self.listener.getsockname()[1]
        self.credentials = self.root / "credentials"
        self.credentials.write_text(f"[127.0.0.1:{self.port}]\npassword = {SECRET}\n")
        self.credentials.chmod(0o600)
        self.fake = self.root / "bd"
        self.fake.write_text("#!/bin/sh\necho 'bd version 9.9.9 (fake)'\n")
        self.fake.chmod(0o755)

    def doctor(self, **extra):
        env = {key: value for key, value in os.environ.items() if key != "BEADS_DOLT_PASSWORD"}
        env.update({"BD_BIN": str(self.fake), "BEADS_CREDENTIALS_FILE": str(self.credentials),
                    "BEADS_SERVER_HOST": "127.0.0.1", "BEADS_SERVER_PORT": str(self.port), **extra})
        return subprocess.run([str(BIN / "beads-doctor")], cwd=self.root, env=env,
                              capture_output=True, text=True)

    def test_doctor_reports_versions_tools_server_and_credentials_but_never_the_password(self):
        result = self.doctor(BEADS_DOLT_PASSWORD=SECRET)
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("bd version 9.9.9", out)
        self.assertIn("python3:", out)
        self.assertIn("Python 3.", out)
        self.assertIn("timeout:", out)
        self.assertIn("readlink -f:", out)
        self.assertIn(f"server 127.0.0.1:{self.port}: reachable", out)
        self.assertIn(f"credentials file: {self.credentials} exists", out)
        self.assertIn(f"section [127.0.0.1:{self.port}] has a password", out)
        self.assertIn("BEADS_DOLT_PASSWORD: set", out)
        self.assertIn("server_stub.py: ok", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn("s3cr", out)

    def test_doctor_without_a_server_host_says_so_and_keeps_going(self):
        result = self.doctor(BEADS_SERVER_HOST="", VAPULA_CLIENT_CONFIG=str(self.root / "none.env"))
        out = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("server: BEADS_SERVER_HOST not set", out)
        self.assertIn(f"sections: 127.0.0.1:{self.port}", out)
        self.assertIn("server_stub.py: ok", out)
        self.assertNotIn(SECRET, out)

    def test_doctor_reports_an_unreachable_server_and_a_missing_credentials_file(self):
        self.listener.close()
        self.credentials.unlink()
        out = self.doctor().stdout
        self.assertIn("unreachable", out)
        self.assertIn("missing", out)


@unittest.skipUnless(REAL_BD and shutil.which("git"), "real bd and git required")
class MigrateTests(unittest.TestCase):
    @staticmethod
    def bd(path, *args):
        return subprocess.run([REAL_BD, "-C", str(path), *args], check=True, capture_output=True,
                              text=True).stdout

    @classmethod
    def setUpClass(cls):
        # Seeded once; each test gets its own copy, so one test's import never reaches another.
        cls.seeded = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.seeded.cleanup)
        local = init_workspace(Path(cls.seeded.name, "local"))
        server = init_workspace(Path(cls.seeded.name, "server"))
        cls.bd(local, "create", "Shared", "--id", "t-shared")
        cls.bd(server, "create", "Shared", "--id", "t-shared")
        cls.bd(local, "create", "Only local", "--id", "t-local")
        cls.bd(local, "remember", "--key", "only-local", "--", "a local fact")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.local, self.server = (
            shutil.copytree(Path(self.seeded.name, name), Path(self.temp.name, name), symlinks=True)
            for name in ("local", "server"))
        self.migrate = load_migrate()
        self.migrate.BD = REAL_BD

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
        self.assertNotIn("dolt_server_port", meta)  # deprecated: bd warns on every call
        self.assertEqual((stub / ".beads" / "dolt-server.port").read_text().strip(), "4321")
        self.assertFalse(log.exists())


class MigrateFailureTests(unittest.TestCase):
    """vap-4iy3: bd import --json fails with its error on stdout and nothing on stderr."""

    def failed(self, script):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fake = Path(temp.name, "bd")
        fake.write_text(f"#!/bin/sh\n{script}\n")
        fake.chmod(0o755)
        local = Path(temp.name, "local", ".beads")
        local.mkdir(parents=True)  # an embedded copy: no dolt_mode server in metadata
        migrate = load_migrate()
        migrate.BD = str(fake)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = migrate.main(["--compare", "vap", "--local", str(local.parent), "--server-dir", temp.name])
        self.assertEqual(code, 1)
        return err.getvalue()

    def test_a_json_error_on_stdout_is_reported(self):
        said = self.failed("echo '{\"error\": \"database not initialized: issue_prefix config is missing\"}'; exit 1")
        self.assertIn("): database not initialized: issue_prefix config is missing", said)

    def test_plain_stdout_and_stderr_are_both_reported(self):
        said = self.failed("echo 'on stdout'; echo 'on stderr' >&2; exit 1")
        self.assertIn("): on stderr; on stdout", said)

    def test_a_silent_failure_still_says_how_bd_exited(self):
        self.assertIn("): exit 3 with no output", self.failed("exit 3"))


class MigrateHostTests(unittest.TestCase):
    """beads-migrate has no built-in server: it needs BEADS_SERVER_HOST to stub one."""

    def test_refuses_without_a_host_unless_given_a_server_dir(self):
        result = subprocess.run([str(BIN / "beads-migrate"), "--compare", "vap", "--dry-run"],
                                env={**os.environ, "BEADS_SERVER_HOST": "",
                                     "VAPULA_CLIENT_CONFIG": "/nonexistent/vapula-tests/client.env"},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("set BEADS_SERVER_HOST or add it to ~/.config/vapula/client.env", result.stderr)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)

    def test_host_comes_from_the_environment_then_client_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp, "client.env")
            config.write_text("BEADS_SERVER_HOST=10.1.2.3\n")
            from unittest.mock import patch
            with patch.dict(os.environ, {"VAPULA_CLIENT_CONFIG": str(config), "BEADS_SERVER_HOST": ""}):
                self.assertEqual(load_migrate().HOST, "10.1.2.3")
            with patch.dict(os.environ, {"VAPULA_CLIENT_CONFIG": str(config), "BEADS_SERVER_HOST": "h.example"}):
                self.assertEqual(load_migrate().HOST, "h.example")


class MigrateDatabaseNameTests(unittest.TestCase):
    """vap-fz9t: beads-migrate picks the database beads-enroll picks."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.migrate = load_migrate()
        self.migrate.HOST, self.migrate.PORT = "h.example", "4321"

    def test_default_database_turns_hyphens_into_underscores(self):
        self.assertEqual(self.migrate.default_database("Example-Suite"), "Example_Suite")
        self.assertEqual(self.migrate.default_database("AlephNought"), "AlephNought")
        self.assertEqual(self.migrate.default_database("vap"), "vap")

    def test_compare_stubs_the_default_or_named_database(self):
        seen = []

        def fake_stub(database, root, prefix=None):
            seen.append((database, prefix))
            raise SystemExit(0)

        self.migrate.server_stub = fake_stub
        for argv, expected in ((["--compare", "Example-Suite"], ("Example_Suite", "Example-Suite")),
                               (["--compare", "Example-Suite", "--database", "Other_db"],
                                ("Other_db", "Example-Suite"))):
            with self.assertRaises(SystemExit):
                self.migrate.main([*argv, "--dry-run"])
            self.assertEqual(seen.pop(), expected)

    def test_server_stub_keeps_the_issue_prefix_apart_from_the_database(self):
        stub = self.migrate.server_stub("Example_Suite", Path(self.temp.name, "stub"), prefix="Example-Suite")
        meta = json.loads((stub / ".beads" / "metadata.json").read_text())
        self.assertEqual(meta["dolt_database"], "Example_Suite")
        self.assertIn("issue-prefix: Example-Suite", (stub / ".beads" / "config.yaml").read_text().splitlines())


DOLT = shutil.which("dolt")


@unittest.skipUnless(DOLT and REAL_BD and shutil.which("git"), "dolt, bd and git required")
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



@unittest.skipUnless(DOLT and REAL_BD and shutil.which("git"), "dolt, bd and git required")
class RealSharedDatabaseTests(unittest.TestCase):
    """The rollout order: the first enroll creates the database, and every
    later enroll and fleet stub, in any directory, attaches to it without
    writing to the server. A fleet stub never creates one (vap-uusz)."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        data = self.root / "sv"
        data.mkdir()
        self.dolt_env = {**os.environ, "HOME": str(data)}
        server = subprocess.Popen([DOLT, "sql-server", "-H", "127.0.0.1", "-P", str(self.port)], cwd=data,
                                  env=self.dolt_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(50):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                    break
            time.sleep(0.2)
        self.env = {key: value for key, value in os.environ.items() if key != "BEADS_DOLT_PASSWORD"}
        self.env.update({"BEADS_CREDENTIALS_FILE": str(self.root / "no-credentials"),
                         "BEADS_SERVER_HOST": "127.0.0.1", "BEADS_SERVER_PORT": str(self.port),
                         "BEADS_SERVER_USER": "root"})

    def commits(self):
        return int(subprocess.run(
            [DOLT, "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root", "-p", "",
             "--use-db", "vap", "sql", "-r", "csv", "-q", "select count(*) from dolt_log"],
            env=self.dolt_env, check=True, capture_output=True, text=True).stdout.splitlines()[-1])

    def clone(self, name):
        path = self.root / name
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        return path

    def enroll(self, clone):
        result = subprocess.run([str(BIN / "beads-enroll"), "vap"], cwd=clone, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Found existing Dolt database", result.stderr)
        return result

    def titles(self, workspace):
        listed = subprocess.run(["bd", "-C", str(workspace), "list", "--json"], cwd=workspace, env=self.env,
                                capture_output=True, text=True, check=True)
        return [row["title"] for row in json.loads(listed.stdout)]

    def server_stub(self, stub_root):
        import sys
        sys.path.insert(0, str(Path(__file__).parent))
        from unittest.mock import patch
        from fleet import beads, server_beads
        patches = [patch.object(server_beads, "HOST", "127.0.0.1"),
                   patch.object(server_beads, "PORT", self.port),
                   patch.object(server_beads, "USER", "root"),
                   patch.object(server_beads, "STUB_ROOT", stub_root),
                   patch.object(beads, "BD_BIN", REAL_BD),
                   patch.dict(os.environ, {"BEADS_CREDENTIALS_FILE": self.env["BEADS_CREDENTIALS_FILE"]})]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return server_beads

    def test_enroll_first_then_every_later_enroll_and_stub_attaches_without_a_commit(self):
        first = self.clone("first")
        self.enroll(first)
        subprocess.run(["bd", "-C", str(first), "create", "Shared bead", "-p", "1"], cwd=first, env=self.env,
                       check=True, capture_output=True)
        before = self.commits()

        second = self.clone("second")
        self.enroll(second)
        self.assertEqual(self.titles(second), ["Shared bead"])

        # A worktree of an enrolled clone: bd init checks the main clone's
        # .beads here and aborts with "Found existing Dolt database".
        subprocess.run(["git", "-C", str(first), "-c", "user.name=t", "-c", "user.email=t@e", "commit",
                        "-q", "--allow-empty", "-m", "base"], check=True)
        worktree = self.root / "first-worktree"
        subprocess.run(["git", "-C", str(first), "worktree", "add", "-q", str(worktree)], check=True,
                       capture_output=True)
        self.enroll(worktree)
        self.assertEqual(self.titles(worktree), ["Shared bead"])

        server_beads = self.server_stub(self.root / "stubs")
        self.assertIn("Shared bead", server_beads.run("vap", ["list"]))
        self.assertEqual(self.commits(), before)

    def test_enroll_finishes_a_database_whose_init_never_stored_its_prefix(self):
        first = self.clone("first")
        self.enroll(first)
        # What a cut-off `bd init` left behind on ctrlhost (vap-prjq).
        subprocess.run(
            [DOLT, "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root", "-p", "",
             "--use-db", "vap", "sql", "-q", "DELETE FROM config WHERE `key` = 'issue_prefix'"],
            env=self.dolt_env, check=True, capture_output=True)
        second = self.clone("second")
        result = self.enroll(second)
        self.assertIn("finished an interrupted init of vap", result.stdout)
        subprocess.run(["bd", "-C", str(second), "create", "After repair", "-p", "1"], cwd=second,
                       env=self.env, check=True, capture_output=True)
        self.assertEqual(self.titles(first), ["After repair"])
        self.assertEqual(self.project_id(second), self.project_id(first))

    def sql(self, query):
        return subprocess.run(
            [DOLT, "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root", "-p", "",
             "--use-db", "vap", "sql", "-r", "csv", "-q", query],
            env=self.dolt_env, check=True, capture_output=True, text=True).stdout.splitlines()

    def project_id(self, clone):
        return json.loads((clone / ".beads" / "metadata.json").read_text()).get("project_id")

    def test_enroll_gives_a_database_cut_off_before_its_identity_a_project_id(self):
        # What a cut-off init left on ctrlhost (vap-prjq): neither issue_prefix
        # nor _project_id, and no clone holding either.
        first = self.clone("first")
        self.enroll(first)
        shutil.rmtree(first / ".beads")
        self.sql("DELETE FROM config WHERE `key` = 'issue_prefix'; "
                 "DELETE FROM metadata WHERE `key` = '_project_id'")
        second = self.clone("second")
        self.assertIn("finished an interrupted init of vap", self.enroll(second).stdout)
        stored = self.sql("SELECT value FROM metadata WHERE `key` = '_project_id'")[-1]
        self.assertEqual(str(uuid.UUID(stored, version=4)), stored)
        self.assertEqual(self.project_id(second), stored)
        subprocess.run(["bd", "-C", str(second), "create", "After repair", "-p", "1"], cwd=second,
                       env=self.env, check=True, capture_output=True)
        third = self.clone("third")
        self.enroll(third)
        self.assertEqual(self.project_id(third), stored)
        self.assertEqual(self.titles(third), ["After repair"])

    def test_enroll_refuses_a_database_with_issues_but_no_prefix(self):
        first = self.clone("first")
        self.enroll(first)
        subprocess.run(["bd", "-C", str(first), "create", "Old bead", "-p", "1"], cwd=first, env=self.env,
                       check=True, capture_output=True)
        self.sql("DELETE FROM config WHERE `key` = 'issue_prefix'")
        before = self.commits()
        result = subprocess.run([str(BIN / "beads-enroll"), "vap"], cwd=self.clone("second"), env=self.env,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already holds 1 issues", result.stderr)
        self.assertEqual(self.commits(), before)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM config WHERE `key` = 'issue_prefix'")[-1], "0")

    def test_a_stub_never_creates_the_database_and_attaches_once_enrolled(self):
        # vap-uusz: the fleet only attaches; beads-enroll alone creates.
        server_beads = self.server_stub(self.root / "stubs")
        with self.assertRaisesRegex(server_beads.NotFound, "beads-enroll"):
            server_beads.run("vap", ["create", "Made by the fleet", "-p", "1"])
        databases = subprocess.run(
            [DOLT, "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root", "-p", "",
             "sql", "-r", "csv", "-q", "SHOW DATABASES"],
            env=self.dolt_env, check=True, capture_output=True, text=True).stdout.split()
        self.assertNotIn("vap", databases)
        clone = self.clone("clone")
        self.enroll(clone)
        before = self.commits()
        server_beads.run("vap", ["list"])
        self.assertEqual(self.commits(), before)

def lan_address():
    """This host's outbound IPv4 address, or None. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = sock.getsockname()[0]
    return None if address.startswith("127.") else address


@unittest.skipUnless(DOLT and REAL_BD and shutil.which("git") and lan_address(),
                     "dolt, bd, git and a LAN address required")
class RealEnrollTests(unittest.TestCase):
    """Enroll as a password user at a LAN address, as on ctrlhost. bd only
    rewrites a loopback clone's port file itself, so the deprecation warning
    needs a real address to show."""

    def test_enroll_inits_through_the_credentials_file_with_no_warning(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root, host = Path(temp.name), lan_address()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        data = root / "sv"
        data.mkdir()
        server = subprocess.Popen([DOLT, "sql-server", "-H", "0.0.0.0", "-P", str(port)], cwd=data,
                                  env={**os.environ, "HOME": str(data)},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)
        for _ in range(50):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        subprocess.run([DOLT, "--host", "127.0.0.1", "--port", str(port), "--no-tls", "-u", "root", "-p", "",
                        "sql", "-q", "CREATE USER 'beads'@'%' IDENTIFIED BY 'pw-1'; "
                                     "GRANT ALL ON *.* TO 'beads'@'%';"],
                       env={**os.environ, "HOME": str(data)}, check=True, capture_output=True)
        credentials = root / "credentials"
        credentials.write_text(f"[{host}:{port}]\npassword = pw-1\n")
        credentials.chmod(0o600)
        clone = root / "clone"
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        env = {key: value for key, value in os.environ.items() if key != "BEADS_DOLT_PASSWORD"}
        env.update({"BEADS_CREDENTIALS_FILE": str(credentials), "BEADS_SERVER_HOST": host,
                    "BEADS_SERVER_PORT": str(port)})
        result = subprocess.run([str(BIN / "beads-enroll"), "vap"], cwd=clone, env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("deprecated", result.stdout + result.stderr)
        self.assertEqual((clone / ".beads" / "dolt-server.port").read_text().strip(), str(port))
        for _ in range(2):
            listed = subprocess.run(["bd", "-C", str(clone), "list", "--json"], env=env,
                                    capture_output=True, text=True, check=True)
            self.assertNotIn("deprecated", listed.stderr)
        rerun = subprocess.run([str(BIN / "beads-enroll"), "vap"], cwd=clone, env=env,
                               capture_output=True, text=True)
        self.assertIn("already enrolled", rerun.stdout)


if __name__ == "__main__":
    unittest.main()
