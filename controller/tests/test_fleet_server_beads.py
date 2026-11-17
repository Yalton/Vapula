"""Tests for the shared beads server client. Every server bd call goes through it."""

from __future__ import annotations

import json
import asyncio
import hashlib
import os
import shutil
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import beads, isolation, server_beads
from vapula import config as vapula_config, coordclaims, handoff_runner, handoff_opencode, handoff_local, handoff_service, server as vapula_server
from vapula.store import Store
from real_bd import native_bd

REAL_BD = native_bd()


def _bd_has_claim_receipts(bd):
    """Whether *bd* takes `ready --claim-request-id`, which claim receipts
    (e4d8faa) need. devhost's bd build has it; npm's bd 1.3.0 does not."""
    if not bd:
        return False
    try:
        found = subprocess.run([bd, "ready", "--help"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return "--claim-request-id" in found.stdout + found.stderr


CLAIM_RECEIPTS = _bd_has_claim_receipts(REAL_BD)
NO_CLAIM_RECEIPTS = "this bd has no `ready --claim-request-id` for claim receipts"
# Hang guard for one step of a local handoff: an OpenCode container boot or a
# few bd calls against dolt. Each takes 1-3 s idle and far longer on a loaded host.
HANDOFF_STEP_GUARD = 60


class FakeBd:
    """Records bd commands; answers by subcommand; can refuse some.

    The existence probe (`count`) finds the database unless *existing* is
    False; the fleet only attaches to databases that exist (vap-uusz).
    """

    VERBS = ("init", "config", "sql", "count", "ready", "show", "note", "close", "unclaim", "label",
             "remember", "memories", "update", "heartbeat", "list", "create", "dep")

    def __init__(self, answers=None, fail=(), existing=True, bare=False, prefix="vap", issues=0,
                 project_id=None):
        self.calls, self.answers, self.fail = [], answers or {}, set(fail)
        self.existing, self.bare, self.prefix = existing, bare, prefix
        self.issues, self.project_id = issues, project_id

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        verb = next(word for word in command if word in self.VERBS)
        if verb == "init":
            # Real bd leaves a half-made .beads behind even when init fails.
            beads_dir = Path(kwargs["cwd"]) / ".beads"
            (beads_dir / "dolt").mkdir(parents=True, exist_ok=True)
            if verb not in self.fail:
                # bd 1.3.0 writes the port into metadata, where it is deprecated.
                port = int(command[command.index("--server-port") + 1])
                (beads_dir / "metadata.json").write_text(json.dumps(
                    {"dolt_mode": "server", "dolt_database": "vap", "dolt_server_port": port},
                    indent=2))
        if verb in self.fail:
            raise subprocess.CalledProcessError(1, command, stderr="refused")
        if verb == "count" and self.bare:
            # A database that exists but holds no beads schema yet.
            raise subprocess.CalledProcessError(1, command, stderr="", output=json.dumps(
                {"error": "count issues: Error 1146 (HY000): table not found: issues"}))
        if verb == "count" and not self.existing:
            stub = Path(command[command.index("-C") + 1])
            database = json.loads((stub / ".beads" / "metadata.json").read_text())["dolt_database"]
            raise subprocess.CalledProcessError(1, command, output="", stderr=(
                f'Error: failed to open database: database "{database}" not found on Dolt '
                "server at 192.168.1.154:3307\n"))
        if verb == "sql" and "--json" in command:  # server_stub's reads
            query = command[-1]
            if "COUNT(*) AS n FROM issues" in query:
                found = [{"n": self.issues}]
            elif "'_project_id'" in query:
                found = [{"value": self.project_id}] if self.project_id else []
            else:
                return subprocess.CompletedProcess(command, 0, stdout=self.answers.get(verb, ""), stderr="")
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(found), stderr="")
        if verb == "sql" and command[-1].startswith("INSERT INTO config "):
            self.prefix = re.search(r"SELECT 'issue_prefix', '([^']*)'", command[-1]).group(1)
        if verb == "sql" and command[-1].startswith("INSERT INTO metadata ") and not self.project_id:
            self.project_id = re.search(r"SELECT '_project_id', '([^']*)'", command[-1]).group(1)
        if command[-4:] == ["config", "get", "issue_prefix", "--json"]:
            return subprocess.CompletedProcess(command, 0, stderr="", stdout=json.dumps(
                {"key": "issue_prefix", "schema_version": 1, "value": self.prefix}))
        answer = self.answers.get(verb, "")
        return subprocess.CompletedProcess(command, 0, stderr="",
                                           stdout=answer(command) if callable(answer) else answer)

    def commands(self, verb):
        return [c for c, _ in self.calls if verb in c]


class ServerBeadsTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for target, name, value in ((server_beads, "STUB_ROOT", Path(self.temp.name)),
                                    (beads, "BD_BIN", "/fake/bd")):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Never read the real ~/.config/beads/credentials in a test.
        self.credentials = Path(self.temp.name) / "credentials"
        environ = patch.dict(os.environ, {"BEADS_CREDENTIALS_FILE": str(self.credentials)})
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("BEADS_DOLT_PASSWORD", None)
        reachable = patch.object(server_beads, "reachable", return_value=True)
        self.reachable = reachable.start()
        self.addCleanup(reachable.stop)

    def bd(self, **kwargs):
        fake = FakeBd(**kwargs)
        patcher = patch.object(server_beads.subprocess, "run", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        # server_stub runs bd through Popen to kill its process group on timeout.
        stub_run = patch.object(server_beads.server_stub, "run", side_effect=lambda args, *, cwd, timeout, env=None: fake(
            args, cwd=cwd, env=env, capture_output=True, text=True, check=True, timeout=timeout))
        stub_run.start()
        self.addCleanup(stub_run.stop)
        return fake


class StubTests(ServerBeadsTestCase):
    """The fleet attaches to enrolled databases and never creates one (vap-uusz)."""

    def assert_nothing_created(self, fake, database="vap"):
        self.assertEqual(fake.commands("init"), [])
        self.assertEqual([c for c in fake.commands("sql") if "--json" not in c], [])
        self.assertEqual([c for c in fake.commands("config") if "get" not in c], [])
        self.assertFalse((server_beads.stub_path(database) / ".beads").exists())

    def test_a_missing_database_is_refused_never_created(self):
        fake = self.bd(existing=False, answers={"memories": "m\n"})
        for _ in range(2):  # and nothing is left behind for a later call to trust
            with self.assertRaisesRegex(server_beads.NotFound, "beads-enroll"):
                server_beads.memories("vap")
        verbs = [next(w for w in command if w in FakeBd.VERBS) for command, _ in fake.calls]
        self.assertEqual(verbs, ["count", "count"])
        self.assert_nothing_created(fake)

    def test_a_typo_in_fleet_json_creates_no_database(self):
        # Ancilla_Suite is enrolled; a .fleet.json naming Ancilla_Suit must not bd init it.
        fake = self.bd(existing=False)
        with self.assertRaisesRegex(server_beads.NotFound, "'Ancilla_Suit' is not enrolled"):
            server_beads.claim("Ancilla_Suit")
        self.assert_nothing_created(fake, "Ancilla_Suit")

    def test_a_database_without_beads_tables_is_refused_never_initialised(self):
        fake = self.bd(bare=True)
        with self.assertRaises(server_beads.NotFound):
            server_beads.stub("vap")
        self.assert_nothing_created(fake)

    def test_a_name_beads_enroll_could_not_make_is_refused_without_bd(self):
        fake = self.bd(existing=True)
        for name in ("../vap", "a" * 65, "vap\n", ""):
            with self.subTest(name=name), self.assertRaises(server_beads.NotFound):
                server_beads.stub(name)
        self.assertEqual(fake.calls, [])

    def test_an_existing_database_gets_a_hand_written_stub_and_no_init(self):
        # bd init against a database another clone made writes a commit and
        # rewrites its metadata, and in some workspaces refuses outright.
        fake = self.bd(existing=True, answers={"memories": "m\n"})
        server_beads.memories("vap")
        server_beads.memories("vap")

        self.assertEqual(fake.commands("init"), [])
        self.assertEqual([c for c in fake.commands("config") if "get" not in c], [])
        self.assertEqual([c for c in fake.commands("sql") if "--json" not in c], [])
        self.assertEqual(len(fake.commands("count")), 1)
        beads_dir = server_beads.stub_path("vap") / ".beads"
        self.assertEqual(json.loads((beads_dir / "metadata.json").read_text()), {
            "database": "dolt", "backend": "dolt", "dolt_mode": "server",
            "dolt_server_host": server_beads.HOST, "dolt_server_user": "beads",
            "dolt_database": "vap"})
        self.assertEqual((beads_dir / "dolt-server.port").read_text(), "3307\n")
        config = (beads_dir / "config.yaml").read_text().splitlines()
        self.assertIn("dolt.auto-start: false", config)
        self.assertIn("issue-prefix: vap", config)
        self.assertEqual(beads_dir.stat().st_mode & 0o777, 0o700)

    def test_attaching_never_needs_the_password(self):
        # Only bd init takes BEADS_DOLT_PASSWORD, and the fleet never inits.
        self.credentials.write_text(f"[{server_beads.HOST}:{server_beads.PORT}]\npassword = pw\n")
        fake = self.bd(existing=True, answers={"memories": ""})
        server_beads.memories("vap")
        self.assertTrue(all("BEADS_DOLT_PASSWORD" not in (kwargs.get("env") or {})
                            for _, kwargs in fake.calls))

    def test_a_failed_probe_inits_nothing_and_leaves_no_stub(self):
        fake = self.bd(fail=("count",))
        with self.assertRaises(server_beads.NotEnrolled) as caught:
            server_beads.stub("vap")
        # An outage is not "not enrolled": the scanner retries instead of alerting.
        self.assertNotIsInstance(caught.exception, server_beads.NotFound)
        self.assert_nothing_created(fake)

    def test_a_failed_project_id_read_leaves_no_stub(self):
        fake = self.bd(existing=True, fail=("sql",))
        with self.assertRaises(subprocess.CalledProcessError):
            server_beads.stub("vap")
        self.assert_nothing_created(fake)

    def test_a_half_made_stub_is_replaced_not_trusted(self):
        (server_beads.stub_path("vap") / ".beads" / "dolt").mkdir(parents=True)
        self.bd(existing=True)
        path = server_beads.stub("vap")
        self.assertTrue((path / ".beads" / "metadata.json").is_file())
        self.assertFalse((path / ".beads" / "dolt").exists())

    def test_an_unreachable_server_runs_no_bd_at_all(self):
        fake = self.bd()
        self.reachable.return_value = False
        with self.assertRaises(server_beads.Unreachable):
            server_beads.memories("vap")
        self.assertEqual(fake.calls, [])

    def test_every_call_is_bounded(self):
        fake = self.bd(existing=True, answers={"memories": ""})
        server_beads.memories("vap")
        self.assertEqual({kwargs.get("timeout") for _, kwargs in fake.calls}, {beads.TIMEOUT_SECONDS})

    def test_a_database_whose_init_was_cut_off_is_refused_not_repaired(self):
        # vap-prjq: a cut-off init left gpusched without an issue_prefix row.
        # Repairing it writes to the server; that is beads-enroll's job.
        for issues in (0, 32):
            with self.subTest(issues=issues):
                fake = self.bd(existing=True, prefix="", issues=issues)
                with self.assertRaisesRegex(server_beads.NotFound, "issue_prefix.*beads-enroll"):
                    server_beads.stub("vap")
                self.assert_nothing_created(fake)
                self.assertEqual(fake.prefix, "")

    def test_an_existing_database_gives_its_stub_its_project_id(self):
        # bd then refuses to open another project's database through the stub.
        self.bd(existing=True, project_id="0b5e7d9e-1c2a-4f00-8a00-000000000001")
        server_beads.stub("vap")
        meta = json.loads((server_beads.stub_path("vap") / ".beads" / "metadata.json").read_text())
        self.assertEqual(meta["project_id"], "0b5e7d9e-1c2a-4f00-8a00-000000000001")

    def test_a_mixed_case_database_keeps_its_exact_name_in_path_and_metadata(self):
        # beads-enroll names databases like AlephNought and Ancilla_Suite (vap-fz9t).
        fake = self.bd(existing=True, answers={"count": "{}"})
        for name in ("AlephNought", "Ancilla_Suite"):
            with self.subTest(name=name):
                path = server_beads.existing_stub(name)
                self.assertEqual(path, Path(self.temp.name) / f"server-{name}")
                metadata = json.loads((path / ".beads" / "metadata.json").read_text())
                self.assertEqual(metadata["dolt_database"], name)
        self.assertEqual(fake.commands("init"), [])

    def test_a_stub_written_for_another_spelling_is_refused(self):
        # On a case-insensitive filesystem server-alephnought is server-AlephNought;
        # the stub's metadata must still name the database exactly.
        self.bd(existing=True, answers={"count": "{}"})
        server_beads.server_stub.write(server_beads.stub_path("AlephNought"), host=server_beads.HOST,
                                       port=server_beads.PORT, user=server_beads.USER, database="alephnought")
        with self.assertRaises(server_beads.NotEnrolled):
            server_beads.existing_stub("AlephNought")

    def test_existing_stub_refuses_names_outside_beads_database(self):
        fake = self.bd(existing=True)
        for name in ("Ancilla-Suite", "../vap", "a" * 65, "vap\n", "", None):
            with self.subTest(name=name), self.assertRaises(server_beads.NotEnrolled):
                server_beads.existing_stub(name)
        self.assertEqual(fake.calls, [])
        self.assertEqual(list(Path(self.temp.name).glob("server-*")), [])


SECRET = "s3cr=t #not-a-comment"


class PasswordTests(ServerBeadsTestCase):
    """bd init ignores the credentials file, so enrollment (server_stub.ensure,
    as bin/beads-enroll runs it) hands init the password. The fleet's stub()
    never inits, so it never needs one."""

    def enroll(self):
        return server_beads.server_stub.ensure(
            server_beads.stub_path("vap"), bd=beads.BD_BIN, host=server_beads.HOST, port=server_beads.PORT,
            user=server_beads.USER, database="vap", timeout=beads.TIMEOUT_SECONDS)

    def write_credentials(self):
        self.credentials.write_text(
            "[10.0.0.1:3307]\npassword = wrong-section\n\n"
            f"[{server_beads.HOST}:{server_beads.PORT}]\npassword = {SECRET}\n")
        self.credentials.chmod(0o600)

    def password_seen_by(self, fake, verb):
        env = next(kwargs for command, kwargs in fake.calls if verb in command).get("env")
        return (env or os.environ).get("BEADS_DOLT_PASSWORD")

    def test_init_alone_gets_the_password_from_the_credentials_file(self):
        self.write_credentials()
        fake = self.bd(existing=False)
        self.enroll()
        self.assertEqual(self.password_seen_by(fake, "init"), SECRET)
        for verb in ("count", "config"):
            self.assertIsNone(self.password_seen_by(fake, verb))
        self.assertFalse(any(SECRET in " ".join(command) for command, _ in fake.calls))

    def test_a_password_already_in_the_environment_wins(self):
        self.write_credentials()
        fake = self.bd(existing=False)
        with patch.dict(os.environ, {"BEADS_DOLT_PASSWORD": "from-env"}):
            self.enroll()
        self.assertEqual(self.password_seen_by(fake, "init"), "from-env")

    def test_no_credentials_file_inits_without_a_password(self):
        fake = self.bd(existing=False)
        self.enroll()
        self.assertIsNone(self.password_seen_by(fake, "init"))

    def test_a_failed_init_never_carries_the_password(self):
        self.write_credentials()
        self.bd(existing=False, fail=("init",))
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.enroll()
        self.assertNotIn(SECRET, " ".join(caught.exception.cmd))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_an_unparseable_credentials_file_is_reported_without_its_contents(self):
        self.credentials.write_text(f"password = {SECRET}\n")  # no section header
        fake = self.bd(existing=False)
        with self.assertRaises(RuntimeError) as caught:
            self.enroll()
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual(fake.calls, [])


class PortFileTests(ServerBeadsTestCase):
    """bd warns on every call while the port sits in metadata.json."""

    def assert_port_file_shape(self, path):
        meta = json.loads((path / ".beads" / "metadata.json").read_text())
        self.assertNotIn("dolt_server_port", meta)
        self.assertEqual(meta["dolt_mode"], "server")
        self.assertEqual((path / ".beads" / "dolt-server.port").read_text(), "3307\n")

    def test_a_new_stub_keeps_its_port_in_the_port_file(self):
        self.bd(existing=True)
        self.assert_port_file_shape(server_beads.stub("vap"))

    def test_an_old_stub_is_migrated_on_next_use_without_a_new_init(self):
        path = server_beads.stub_path("vap")
        (path / ".beads").mkdir(parents=True)
        (path / ".beads" / "metadata.json").write_text(json.dumps(
            {"dolt_mode": "server", "dolt_database": "vap", "dolt_server_port": 3307}))
        fake = self.bd(answers={"memories": ""})
        server_beads.memories("vap")
        self.assertEqual(fake.commands("init"), [])
        self.assert_port_file_shape(path)


class CommandTests(ServerBeadsTestCase):
    def test_attached_checks_the_database_once_for_a_batch_of_calls(self):
        done = subprocess.CompletedProcess([], 0, stdout='[{"id": "w-1"}]\n', stderr="")
        with patch.object(server_beads, "existing_stub", return_value=Path("/stub")) as stub, \
                patch.object(server_beads.subprocess, "run", return_value=done) as run:
            run_at, read_at = server_beads.attached("watch")
            self.assertEqual(read_at(["show", "w-1"]), [{"id": "w-1"}])
            run_at(["update", "w-1", "--add-label", "x"], actor="vapula")
        stub.assert_called_once_with("watch")
        self.assertEqual([call.args[0][1:] for call in run.call_args_list],
                         [["-C", "/stub", "show", "w-1", "--json"],
                          ["-C", "/stub", "--actor", "vapula", "update", "w-1", "--add-label", "x"]])

    def test_claim_is_atomic_as_fleet_and_skips_failed_and_human_beads(self):
        fake = self.bd(answers={"ready": json.dumps([{"id": "vap-1", "assignee": "fleet"}])})
        claimed = server_beads.claim("vap")

        self.assertEqual(claimed["id"], "vap-1")
        args = fake.commands("ready")[0]
        self.assertLess(args.index("--actor"), args.index("ready"))
        self.assertEqual(args[args.index("--actor") + 1], "fleet")
        self.assertIn("--claim", args)
        self.assertNotIn("--assignee", args)  # bd refuses --claim with --assignee
        self.assertEqual(args[args.index("--exclude-label") + 1],
                         "fleet:failed,human,fleet:waiting,plan:pending,fleet:held")
        self.assertEqual(args[-1], "--json")

    def test_claim_never_takes_an_epic(self):
        fake = self.bd(answers={"ready": "[]"})
        server_beads.claim("vap")
        args = fake.commands("ready")[0]
        self.assertEqual(args[args.index("--exclude-type") + 1], "epic")

    def test_marked_claim_tries_marked_beads_then_each_marked_parents_descendants(self):
        fake = self.bd(answers={"ready": "[]", "list": json.dumps([{"id": "vap-7"}, {"id": "vap-8"}])})
        self.assertIsNone(server_beads.claim("vap", marked=True))
        ready = fake.commands("ready")
        self.assertEqual(len(ready), 3)
        self.assertEqual(ready[0][ready[0].index("--label-regex") + 1], server_beads.MARK_REGEX)
        self.assertEqual([r[r.index("--parent") + 1] for r in ready[1:]], ["vap-7", "vap-8"])
        for args in ready:
            self.assertIn("--claim", args)
            self.assertEqual(args[args.index("--exclude-type") + 1], "epic")
        listing = fake.commands("list")[0]
        self.assertEqual(listing[listing.index("--status") + 1], "open,in_progress")
        self.assertEqual(listing[listing.index("--limit") + 1], "0")

    def test_a_marked_bead_is_claimed_without_listing_parents(self):
        fake = self.bd(answers={"ready": json.dumps([{"id": "vap-1"}])})
        self.assertEqual(server_beads.claim("vap", marked=True)["id"], "vap-1")
        self.assertEqual(fake.commands("list"), [])

    def test_claim_returns_none_when_nothing_is_ready(self):
        self.bd(answers={"ready": "[]"})
        self.assertIsNone(server_beads.claim("vap"))

    def test_note_text_goes_through_stdin_so_a_leading_dash_is_not_a_flag(self):
        fake = self.bd()
        server_beads.note("vap", "vap-1", "--looks like a flag")
        command, kwargs = fake.calls[-1]
        self.assertEqual(command[-3:], ["note", "vap-1", "--stdin"])
        self.assertEqual(kwargs["input"], "--looks like a flag")

    def test_remember_uses_an_explicit_key_and_ends_options(self):
        fake = self.bd()
        server_beads.remember("vap", "fleet-vap-1-1", "-starts with a dash")
        self.assertEqual(fake.calls[-1][0][-5:],
                         ["remember", "--key", "fleet-vap-1-1", "--", "-starts with a dash"])

    def test_file_child_creates_one_child_per_external_ref(self):
        fake = self.bd(answers={"list": "[]", "create": "vap-1.1\n"})
        self.assertEqual(server_beads.file_child("vap", "vap-1", "-odd title", "", labels=["tier:local"],
                                                 ref="fleet-discovery:ab"), "vap-1.1")
        lookup = fake.commands("list")[-1]
        self.assertEqual(lookup[lookup.index("list"):],
                         ["list", "--all", "--external-ref", "fleet-discovery:ab", "--limit", "1", "--json"])
        command, kwargs = fake.calls[-1]
        self.assertEqual(command[command.index("--actor") + 1], "fleet")
        self.assertEqual(command[command.index("create"):], [
            "create", "--title", "-odd title", "--parent", "vap-1", "--no-inherit-labels",
            "--labels", "tier:local", "--external-ref", "fleet-discovery:ab",
            "--stdin", "--allow-empty-description", "--silent"])
        self.assertEqual(kwargs["input"], "")

    def test_file_child_skips_a_ref_already_filed(self):
        fake = self.bd(answers={"list": json.dumps([{"id": "vap-1.1"}])})
        self.assertIsNone(server_beads.file_child("vap", "vap-1", "t", "b", labels=[], ref="r"))
        self.assertEqual(fake.commands("create"), [])

    def test_file_once_files_a_top_level_bead_once_per_ref(self):
        # vap-mpk9: a flaky test gets one bead, even after an earlier one closed.
        fake = self.bd(answers={"list": "[]", "create": "vap-7\n"})
        self.assertEqual(server_beads.file_once("vap", "Flaky test TestX", "body", labels=["flaky-test"],
                                                ref="fleet-flaky:o/r:TestX"), "vap-7")
        self.assertIn("--all", fake.commands("list")[-1])
        command, kwargs = fake.calls[-1]
        self.assertEqual(command[command.index("create"):], [
            "create", "--title", "Flaky test TestX", "--priority", "3", "--labels", "flaky-test",
            "--external-ref", "fleet-flaky:o/r:TestX", "--stdin", "--allow-empty-description", "--silent"])
        self.assertEqual(kwargs["input"], "body")
        fake = self.bd(answers={"list": json.dumps([{"id": "vap-7", "status": "closed"}])})
        self.assertIsNone(server_beads.file_once("vap", "t", "b", labels=[], ref="r"))
        self.assertEqual(fake.commands("create"), [])

    def test_file_dependent_child_files_the_child_then_its_dependency(self):
        fake = self.bd(answers={"list": "[]", "create": "vap-2\n", "show": json.dumps([{"id": "vap-2"}])})
        self.assertEqual(server_beads.file_dependent_child("vap", "vap-e", "vap-1", "t", "b",
                                                           labels=["tier:local"], ref="r"), "vap-2")
        self.assertEqual(fake.commands("create")[0][fake.commands("create")[0].index("--parent") + 1], "vap-e")
        dep = fake.commands("dep")[-1]
        self.assertEqual(dep[dep.index("dep"):dep.index("dep") + 4], ["dep", "add", "vap-2", "vap-1"])

    def test_file_dependent_child_retried_adds_only_what_is_missing(self):
        filed = json.dumps([{"id": "vap-2"}])
        fake = self.bd(answers={"list": filed, "show": filed})
        self.assertEqual(server_beads.file_dependent_child("vap", "vap-e", "vap-1", "t", "b",
                                                           labels=[], ref="r"), "vap-2")
        self.assertEqual(fake.commands("create"), [])
        self.assertEqual(len(fake.commands("dep")), 1)  # the dependency the first try never wrote
        fake = self.bd(answers={"list": filed, "show": json.dumps([{"id": "vap-2", "dependencies": [
            {"depends_on_id": "vap-1", "type": "blocks"}]}])})
        server_beads.file_dependent_child("vap", "vap-e", "vap-1", "t", "b", labels=[], ref="r")
        self.assertEqual(fake.commands("create") + fake.commands("dep"), [])

    # vap-tkzf: a worker handed its bead back because it only waits for other beads.

    def waiting_bd(self, rows, fail=()):
        return self.bd(fail=fail, answers={"show": lambda command: json.dumps(
            [rows[command[command.index("show") + 1]]] if command[command.index("show") + 1] in rows else [])})

    def test_wait_for_blocks_the_bead_by_each_named_bead_that_is_still_open(self):
        rows = {"vap-1": {"id": "vap-1", "status": "in_progress", "dependencies": [
                    {"depends_on_id": "vap-4", "type": "blocks"}]},
                "vap-2": {"id": "vap-2", "status": "open"}, "vap-3": {"id": "vap-3", "status": "closed"},
                "vap-4": {"id": "vap-4", "status": "in_progress"}}
        fake = self.waiting_bd(rows)
        self.assertEqual(server_beads.wait_for("vap", "vap-1", ["vap-2", "vap-3", "vap-nope", "vap-1", "vap-4",
                                                                "vap-2"]), ["vap-2", "vap-4"])
        deps = [command[command.index("dep"):] for command in fake.commands("dep")]
        self.assertEqual(deps, [["dep", "add", "vap-1", "vap-2"]])  # vap-4 already blocks it
        self.assertEqual(fake.commands("dep")[0][fake.commands("dep")[0].index("--actor") + 1], "fleet")

    def test_wait_for_leaves_out_a_bead_bd_refuses(self):
        # The bead's own parent, or a cycle: it would never be released by that bead.
        rows = {"vap-1": {"id": "vap-1", "status": "in_progress"}, "vap-e": {"id": "vap-e", "status": "open"}}
        self.waiting_bd(rows, fail=("dep",))
        with patch("builtins.print"):
            self.assertEqual(server_beads.wait_for("vap", "vap-1", ["vap-e"]), [])

    # vap-ga1b: bd calls a child of an open bead ready, and refuses a blocking dependency
    # on the child's own parent. Discovered work is filed beside its source instead.

    def test_file_discovered_files_beside_the_source_and_blocked_by_it(self):
        beads_ = {"vap-e.2": {"id": "vap-e.2", "status": "open"}, "vap-e.3": {"id": "vap-e.3", "status": "closed"}}
        fake = self.bd(answers={"list": "[]", "create": "vap-e.4\n", "show": lambda command: json.dumps(
            [beads_[command[command.index("show") + 1]]] if command[command.index("show") + 1] in beads_ else [])})
        self.assertEqual(server_beads.file_discovered(
            "vap", "vap-e.1", "vap-e", "-odd title", "body", labels=["tier:local"], ref="fleet-discovery:ab",
            waits=["vap-e.2", "vap-e.3", "vap-nope", "vap-e", "vap-e.1", "vap-e.2"]), "vap-e.4")
        command, kwargs = fake.calls[-1]
        self.assertEqual(command[command.index("--actor") + 1], "fleet")
        self.assertEqual(command[command.index("create"):], [
            "create", "--title", "-odd title", "--parent", "vap-e", "--no-inherit-labels",
            "--labels", "tier:local", "--external-ref", "fleet-discovery:ab",
            "--metadata", json.dumps({"fleet_discovered_from": "vap-e.1"}),
            "--deps", "vap-e.1,vap-e.2",  # the closed, unknown and parent ids are left out
            "--stdin", "--allow-empty-description", "--silent"])
        self.assertEqual(kwargs["input"], "body")

    def test_file_discovered_from_a_bead_without_a_parent_is_top_level_and_blocked_by_it(self):
        # vap-jwbi: as a child of its source it was ready while the source was still running.
        for parent in (None, "vap-1"):
            with self.subTest(parent=parent):
                fake = self.bd(answers={"list": "[]", "create": "vap-2\n",
                                        "show": json.dumps([{"id": "vap-x", "status": "open"}])})
                self.assertEqual(server_beads.file_discovered(
                    "vap", "vap-1", parent, "t", "b", labels=["tier:local", "agent:codex"], ref="r",
                    waits=["vap-1", "vap-x"]), "vap-2")
                command = fake.commands("create")[-1]
                self.assertEqual(command[command.index("create"):], [
                    "create", "--title", "t", "--labels", "tier:local,agent:codex", "--external-ref", "r",
                    "--metadata", json.dumps({"fleet_discovered_from": "vap-1"}), "--deps", "vap-1,vap-x",
                    "--stdin", "--allow-empty-description", "--silent"])

    def test_file_discovered_top_level_keeps_its_source_when_bd_refuses_the_named_beads(self):
        def create(command):
            if "vap-1,vap-x" in command:
                raise subprocess.CalledProcessError(1, command, stderr="would create a deadlock")
            return "vap-2\n"
        fake = self.bd(answers={"list": "[]", "create": create,
                                "show": json.dumps([{"id": "vap-x", "status": "open"}])})
        with patch("builtins.print"):
            self.assertEqual(server_beads.file_discovered("vap", "vap-1", None, "t", "b", labels=["tier:local"],
                                                          ref="r", waits=["vap-x"]), "vap-2")
        command = fake.commands("create")[-1]
        self.assertEqual(command[command.index("--deps") + 1], "vap-1")
        self.assertNotIn("--parent", command)

    def test_open_discoveries_lists_the_open_beads_filed_from_a_source(self):
        rows = [{"id": "vap-2", "status": "open"}]
        fake = self.bd(answers={"list": json.dumps(rows)})
        self.assertEqual(server_beads.open_discoveries("vap", "vap-1"), rows)
        command = fake.commands("list")[-1]
        self.assertEqual(command[command.index("list"):], [
            "list", "--metadata-field", "fleet_discovered_from=vap-1", "--status", "open,in_progress",
            "--limit", "0", "--json"])

    def test_carried_marks_are_who_works_a_bead_and_its_usage_override(self):
        self.assertEqual(server_beads.carried_marks(
            ["tier:local", "agent:codex", "fleet", "usage:past-gate", "fleet:ask", "human", "size:l", None]),
            ["agent:codex", "fleet", "usage:past-gate"])
        self.assertEqual(server_beads.carried_marks(["team:reporting", "usage:gated", "fleet:failed"]),
                         ["team:reporting", "usage:gated"])
        self.assertEqual(server_beads.carried_marks(None), [])

    def test_file_discovered_skips_a_ref_already_filed(self):
        fake = self.bd(answers={"list": json.dumps([{"id": "vap-e.4"}])})
        self.assertIsNone(server_beads.file_discovered("vap", "vap-e.1", "vap-e", "t", "b", labels=[], ref="r"))
        self.assertEqual(fake.commands("create"), [])

    def test_file_discovered_drops_the_named_beads_when_bd_refuses_them(self):
        # A named bead bd will not take (an ancestor, a cycle) never loses the discovery.
        def create(command):
            if "vap-e.1,vap-x" in command:
                raise subprocess.CalledProcessError(1, command, stderr="would create a deadlock")
            return "vap-e.4\n"
        fake = self.bd(answers={"list": "[]", "create": create,
                                "show": json.dumps([{"id": "vap-x", "status": "open"}])})
        with patch("builtins.print"):
            self.assertEqual(server_beads.file_discovered("vap", "vap-e.1", "vap-e", "t", "b", labels=["tier:local"],
                                                          ref="r", waits=["vap-x"]), "vap-e.4")
        command = fake.commands("create")[-1]
        self.assertEqual(command[command.index("--deps") + 1], "vap-e.1")

    def test_open_children_lists_the_open_and_running_children(self):
        rows = [{"id": "vap-e.1", "status": "open"}, {"id": "vap-e.2", "status": "in_progress"}]
        fake = self.bd(answers={"list": json.dumps(rows)})
        self.assertEqual(server_beads.open_children("vap", "vap-e"), rows)
        command = fake.commands("list")[-1]
        self.assertEqual(command[command.index("list"):], ["list", "--parent", "vap-e", "--status",
                                                           "open,in_progress", "--limit", "0", "--json"])

    def test_release_hands_back_only_a_fleet_claim(self):
        fake = self.bd()
        self.assertTrue(server_beads.release("vap", "vap-1", "ladder exhausted"))
        args = fake.calls[-1][0]
        self.assertEqual(args[args.index("unclaim"):],
                         ["unclaim", "vap-1", "--if-assignee", "fleet", "--reason", "ladder exhausted"])

    def test_held_requires_an_open_claim_assigned_to_fleet(self):
        for status, assignee, expected in (("in_progress", "fleet", True),
                                           ("open", None, False),
                                           ("in_progress", "human", False),
                                           ("closed", "fleet", False)):
            with self.subTest(status=status, assignee=assignee):
                self.bd(answers={"show": json.dumps([{"status": status, "assignee": assignee}])})
                self.assertEqual(server_beads.held("vap", "vap-1"), expected)

    def test_a_held_bead_is_never_held_for_merging(self):
        self.bd(answers={"show": json.dumps([{"status": "in_progress", "assignee": "fleet", "labels": ["fleet:held"]}])})
        self.assertTrue(server_beads.held("vap", "vap-1"))  # still the fleet's claim: nothing closes its PR
        self.assertFalse(server_beads.held("vap", "vap-1", merging=True))
        self.bd(answers={"show": json.dumps([{"status": "in_progress", "assignee": "fleet", "labels": ["x"]}])})
        self.assertTrue(server_beads.held("vap", "vap-1", merging=True))

    def test_release_reports_a_claim_the_fleet_no_longer_holds(self):
        self.bd(fail=("unclaim",))
        self.assertFalse(server_beads.release("vap", "vap-1", "gone"))

    def test_heartbeat_refreshes_the_lease_as_fleet(self):
        fake = self.bd()
        self.assertTrue(server_beads.heartbeat("vap", "vap-1"))
        args = fake.calls[-1][0]
        self.assertEqual(args[args.index("--actor"):], ["--actor", "fleet", "heartbeat", "vap-1"])

    def test_heartbeat_reports_a_claim_the_fleet_no_longer_holds(self):
        self.bd(fail=("heartbeat",))
        self.assertFalse(server_beads.heartbeat("vap", "vap-1"))

    def test_close_records_the_reason(self):
        fake = self.bd()
        server_beads.close("vap", "vap-1", "https://g/o/r/pulls/3")
        self.assertEqual(fake.calls[-1][0][-4:], ["close", "vap-1", "--reason", "https://g/o/r/pulls/3"])

    def test_closing_an_already_closed_bead_is_success(self):
        self.bd(fail=("close",), answers={"show": json.dumps([{"status": "closed"}])})
        server_beads.close("vap", "vap-1", "url")

    def test_a_refused_close_of_an_open_bead_raises_with_bds_reason(self):
        self.bd(fail=("close",), answers={"show": json.dumps([{"status": "open"}]), "list": "[]"})
        # The scan's "bead status deferred" line shows bd's own words, not only an exit status.
        with self.assertRaisesRegex(RuntimeError, "bd close vap-1 failed: refused"):
            server_beads.close("vap", "vap-1", "url")


    def test_labels_are_added_in_one_call(self):
        fake = self.bd()
        server_beads.add_labels("vap", "vap-1", ["fleet:failed", "human"])
        self.assertEqual(fake.calls[-1][0][-4:], ["label", "add", "vap-1", "fleet:failed,human"])

    def test_labels_are_removed_in_one_call(self):
        fake = self.bd()
        server_beads.remove_labels("vap", "vap-1", ["fleet:failed", "human"])
        self.assertEqual(fake.calls[-1][0][-6:], ["update", "vap-1", "--remove-label", "fleet:failed",
                                                  "--remove-label", "human"])

class CloseWithDiscoveredChildrenTests(unittest.TestCase):
    """vap-j3gt: a finished bead whose worker filed discovered beads under it still closes."""

    REFUSAL = "cannot close vap-1: 1 open child issue(s); close children first or use --force to override"

    def close(self, children, force_fails=False):
        calls = []

        def run(database, args, actor=None, stdin=None):
            calls.append(args)
            if args[0] == "close" and ("--force" not in args or force_fails):
                raise subprocess.CalledProcessError(1, ["bd", *args], stderr=self.REFUSAL)
            return ""

        def run_json(database, args, actor=None):
            if args[0] == "show":
                return [{"id": "vap-1", "status": "in_progress"}]
            self.assertEqual(args, ["list", "--parent", "vap-1", "--limit", "0"])
            return children
        with patch.object(server_beads, "run", side_effect=run), \
                patch.object(server_beads, "run_json", side_effect=run_json), patch("builtins.print"):
            server_beads.close("vap", "vap-1", "https://g/o/r/pulls/54")
        return calls

    def test_open_discovered_children_are_left_queued_and_the_bead_closes(self):
        calls = self.close([{"id": "vap-1.1", "status": "open"}, {"id": "vap-1.2", "status": "closed"}])
        self.assertEqual(calls[-1], ["close", "vap-1", "--force", "--reason", "https://g/o/r/pulls/54"])
        # Only the close: the children are never touched.
        self.assertEqual([c[0] for c in calls], ["close", "close"])

    def test_a_refusal_with_no_open_child_is_never_forced(self):
        with self.assertRaisesRegex(RuntimeError, "open child"):
            self.close([{"id": "vap-1.1", "status": "closed"}])

    def test_a_failed_forced_close_raises_with_bds_reason(self):
        with self.assertRaisesRegex(RuntimeError, "bd close --force vap-1 failed: cannot close"):
            self.close([{"id": "vap-1.1", "status": "open"}], force_fails=True)



class WaitingTests(ServerBeadsTestCase):
    """Cross-database blockers (vap-y6j.14): fleet_blocked_by parks a bead with fleet:waiting."""

    def test_waiting_beads_are_never_claimed(self):
        self.assertIn(server_beads.WAITING_LABEL, server_beads.EXCLUDED_LABELS)
        fake = self.bd(answers={"ready": "[]"})
        server_beads.claim("vap")
        args = fake.commands("ready")[0]
        self.assertIn("fleet:waiting", args[args.index("--exclude-label") + 1].split(","))

    def test_parse_blockers_reads_database_and_bead_pairs(self):
        self.assertEqual(server_beads.parse_blockers({"fleet_blocked_by": "wel/wel-3, cat/cat-9.1"}),
                         [("wel", "wel-3"), ("cat", "cat-9.1")])
        for metadata in ({}, None, {"fleet_blocked_by": ""}, {"fleet_blocked_by": " "}):
            with self.subTest(metadata=metadata):
                self.assertEqual(server_beads.parse_blockers(metadata), [])

    def test_parse_blockers_rejects_malformed_entries(self):
        for value in ("wel-3", "wel/", "/wel-3", "a/b/c", "wel/wel-3,,cat/cat-9", 7):
            with self.subTest(value=value), self.assertRaises(ValueError):
                server_beads.parse_blockers({"fleet_blocked_by": value})

    def statuses(self, rows):
        """subprocess.run fake answering `show` per (database, bead id)."""
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            database = command[command.index("-C") + 1].rsplit("server-", 1)[1]
            bead_id = command[command.index("show") + 1]
            if (database, bead_id) not in rows:
                raise subprocess.CalledProcessError(1, command, stderr="not found")
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(
                [{"id": bead_id, "status": rows[database, bead_id]}]), stderr="")
        for database in {database for database, _ in rows} | {"gone"}:
            (server_beads.stub_path(database) / ".beads").mkdir(parents=True)
            (server_beads.stub_path(database) / ".beads" / "metadata.json").write_text("{}")
        patcher = patch.object(server_beads.subprocess, "run", side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_open_blockers_are_those_not_closed(self):
        self.statuses({("wel", "wel-3"): "closed", ("cat", "cat-9"): "in_progress"})
        self.assertEqual(server_beads.open_blockers([("wel", "wel-3"), ("cat", "cat-9")], {"wel", "cat"}),
                         [("cat", "cat-9")])

    def test_a_missing_blocker_bead_counts_as_open(self):
        self.statuses({("wel", "wel-3"): "closed"})
        self.assertEqual(server_beads.open_blockers([("gone", "gone-1")], {"gone"}), [("gone", "gone-1")])

    def test_a_blocker_database_not_enrolled_is_never_queried(self):
        calls = self.statuses({("wel", "wel-3"): "closed"})
        self.assertEqual(server_beads.open_blockers([("new", "new-1"), ("wel", "wel-3")], {"wel"}),
                         [("new", "new-1")])
        self.assertFalse(server_beads.stub_path("new").exists())
        self.assertEqual(len(calls), 1)

    def test_show_returns_the_row_or_none(self):
        self.statuses({("wel", "wel-3"): "open"})
        self.assertEqual(server_beads.show("wel", "wel-3")["status"], "open")
        self.assertIsNone(server_beads.show("wel", "wel-4"))

    def test_park_notes_labels_then_releases(self):
        fake = self.bd()
        self.assertTrue(server_beads.park("vap", "vap-5", "waiting on wel/wel-3"))
        verbs = [next(w for w in command if w in ("note", "label", "unclaim")) for command, _ in fake.calls
                 if {"note", "label", "unclaim"} & set(command)]
        self.assertEqual(verbs, ["note", "label", "unclaim"])
        self.assertEqual(fake.commands("note")[0][-3:], ["note", "vap-5", "--stdin"])
        self.assertEqual(fake.commands("label")[0][-4:], ["label", "add", "vap-5", "fleet:waiting"])
        unclaim = fake.commands("unclaim")[0]
        self.assertEqual(unclaim[unclaim.index("unclaim"):unclaim.index("unclaim") + 4],
                         ["unclaim", "vap-5", "--if-assignee", "fleet"])

    def test_park_reports_a_claim_the_fleet_no_longer_holds(self):
        self.bd(fail=("unclaim",))
        self.assertFalse(server_beads.park("vap", "vap-5", "waiting"))

    def test_waiting_lists_open_waiting_beads(self):
        fake = self.bd(answers={"list": json.dumps([{"id": "vap-5", "status": "open"},
                                                    {"id": "vap-6", "status": "closed"},
                                                    {"id": "vap-7", "status": "in_progress"}])})  # still claimed
        self.assertEqual([row["id"] for row in server_beads.waiting("vap")], ["vap-5"])
        args = fake.commands("list")[-1]
        self.assertEqual(args[args.index("list"):],
                         ["list", "--label", "fleet:waiting", "--limit", "0", "--json"])

    def test_wake_removes_the_waiting_label(self):
        fake = self.bd()
        server_beads.wake("vap", "vap-5")
        self.assertEqual(fake.calls[-1][0][-4:], ["update", "vap-5", "--remove-label", "fleet:waiting"])


class OwnerAnswerTests(unittest.TestCase):
    """vap-kwlc: the owner's answer is kept on the bead, then the bead goes back to its agent."""

    NOW = __import__("datetime").datetime(2026, 11, 7, 10, 0, tzinfo=__import__("datetime").timezone.utc)

    def answer(self, row, text="Use Postgres."):
        calls = []
        with patch.object(server_beads, "show", return_value=row), \
                patch.object(server_beads, "run", side_effect=lambda db, args, **kw: calls.append((args, kw))):
            result = server_beads.add_owner_answer("vap", "vap-1", text, now=self.NOW)
        return result, calls

    def test_the_answer_is_kept_before_human_comes_off(self):
        result, calls = self.answer({"id": "vap-1", "labels": ["human", "fleet:ask", "agent:local"], "metadata": {}})
        self.assertEqual(result, [{"at": "2026-11-07T10:00:00+00:00", "text": "Use Postgres."}])
        self.assertEqual([args for args, _ in calls], [
            ["update", "vap-1", "--set-metadata", "fleet_owner_answers=" + json.dumps(result)],
            ["note", "vap-1", "--stdin"],
            ["update", "vap-1", "--remove-label", "human"]])
        self.assertEqual(calls[1][1]["stdin"], "Owner answered:\nUse Postgres.")

    def test_answers_accumulate_and_only_the_newest_are_kept(self):
        old = [{"at": f"t{i}", "text": f"a{i}"} for i in range(server_beads.OWNER_ANSWERS_KEPT)]
        result, calls = self.answer({"id": "vap-1", "labels": [], "metadata": {"fleet_owner_answers": json.dumps(old)}})
        self.assertEqual(len(result), server_beads.OWNER_ANSWERS_KEPT)
        self.assertEqual((result[0]["text"], result[-1]["text"]), ("a1", "Use Postgres."))
        self.assertEqual(len(calls), 2)  # no human label: nothing to remove

    def test_empty_long_and_missing_are_refused_without_a_write(self):
        for text in ("", "   ", "x" * (server_beads.OWNER_ANSWER_LIMIT + 1)):
            with self.subTest(length=len(text)), self.assertRaises(ValueError):
                self.answer({"id": "vap-1", "labels": []}, text)
        with self.assertRaises(LookupError):
            self.answer(None)


class ReachableTests(unittest.TestCase):
    def test_a_refused_connection_is_unreachable(self):
        with patch.object(server_beads.socket, "create_connection", side_effect=OSError("refused")):
            self.assertFalse(server_beads.reachable())

    def test_no_server_host_never_connects(self):
        with patch.object(server_beads, "HOST", ""), \
                patch.object(server_beads.socket, "create_connection") as connect:
            self.assertFalse(server_beads.configured())
            self.assertFalse(server_beads.reachable())
            with self.assertRaisesRegex(server_beads.Unreachable, "no shared beads server"):
                server_beads.existing_stub("vap")
            with self.assertRaisesRegex(server_beads.Unreachable, "BEADS_SERVER_HOST is empty"):
                server_beads.run("vap", ["ready"])
        connect.assert_not_called()

    def test_an_accepted_connection_is_reachable(self):
        with patch.object(server_beads.socket, "create_connection", return_value=MagicMock()) as connect:
            self.assertTrue(server_beads.reachable())
        self.assertEqual(connect.call_args.args[0], (server_beads.HOST, server_beads.PORT))


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _lan_address():
    """This host's outbound IPv4 address, or None. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
        except OSError:
            return None
        address = sock.getsockname()[0]
    return None if address.startswith("127.") else address


def _mysql_greeting(host, port, timeout):
    """Whether a MySQL server answers on host:port. A server sends its
    handshake (protocol version 10) unprompted, so a bare TCP accept from
    some other listener does not count."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            header = sock.recv(5)
    except OSError:
        return False
    return len(header) == 5 and header[4] == 10


def _start_dolt_server(start, host, logs, deadline=30, attempts=3):
    """Start dolt sql-server through start(port, log) and wait until it
    answers. A server that exits first (its free port taken in between) is
    started again on a new port; the last failure carries the server's log.
    Returns (process, port)."""
    for attempt in range(attempts):
        port, log = _free_port(), logs / f"dolt-server-{attempt}.log"
        process = start(port, log)
        until = time.monotonic() + deadline
        while process.poll() is None and time.monotonic() < until:
            if _mysql_greeting(host, port, 0.5):
                return process, port
            time.sleep(0.2)
        exited = process.poll()
        if exited is None:
            process.terminate()
            process.wait(10)
        what = f"exited with {exited}" if exited is not None else f"did not answer within {deadline}s"
        tail = log.read_text(errors="replace")[-2000:] if log.exists() else ""
        failure = f"dolt sql-server on port {port} {what}:\n{tail}"
        if exited is None:
            break  # a hung server is not a lost port race; another start would hide it
    raise RuntimeError(failure)


REAL = shutil.which("dolt") and REAL_BD and shutil.which("git")


class ServerReadinessTests(unittest.TestCase):
    """The fixture waits for its own dolt to speak MySQL, not just any listener (vap-2in0)."""

    def listener(self, greeting):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self.addCleanup(sock.close)

        def serve():
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            with conn:
                if greeting:
                    conn.sendall(greeting)
                time.sleep(1)
        threading.Thread(target=serve, daemon=True).start()
        return sock.getsockname()[1]

    def test_only_a_mysql_handshake_counts_as_ready(self):
        handshake = bytes([5, 0, 0, 0, 10]) + b"8.0\0"
        self.assertTrue(_mysql_greeting("127.0.0.1", self.listener(handshake), 2))
        self.assertFalse(_mysql_greeting("127.0.0.1", self.listener(b""), 0.3))
        self.assertFalse(_mysql_greeting("127.0.0.1", self.listener(b"HTTP/1.1 200 OK\r\n"), 2))
        self.assertFalse(_mysql_greeting("127.0.0.1", _free_port(), 0.3))

    def test_a_server_that_exits_is_retried_on_a_new_port_then_reported_with_its_log(self):
        starts = []

        class Exited:
            def poll(self):
                return 1

            def wait(self, timeout=None):
                return 1

        def start(port, log):
            starts.append(port)
            log.write_text(f"Port {port} already in use.\n")
            return Exited()

        with tempfile.TemporaryDirectory() as directory, \
                patch(__name__ + "._mysql_greeting", return_value=True):
            with self.assertRaises(RuntimeError) as raised:
                _start_dolt_server(start, "127.0.0.1", Path(directory), deadline=5)
        self.assertEqual(len(starts), 3)
        self.assertEqual(len(set(starts)), 3)
        self.assertIn("already in use", str(raised.exception))




class _RealServerCase(unittest.TestCase):
    """A real dolt sql-server; stubs reach it at HOST, root over loopback."""

    LISTEN = HOST = "127.0.0.1"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = self.root = Path(self.temp.name)
        # Every dolt command otherwise spawns a detached `dolt send-metrics`
        # that rewrites dolt-home after the test, racing the rmtree (vap-kig).
        env = self.env = {**os.environ, "DOLT_ROOT_PATH": str(root / "dolt-home"),
                          "DOLT_DISABLE_EVENT_FLUSH": "1"}
        for key, value in (("user.name", "test"), ("user.email", "test@example.invalid")):
            subprocess.run(["dolt", "config", "--global", "--add", key, value], env=env,
                           check=True, capture_output=True)
        data = root / "server"
        (data / "itest").mkdir(parents=True)
        subprocess.run(["dolt", "init"], cwd=data / "itest", env=env, check=True, capture_output=True)

        def start(port, log):
            with open(log, "w") as output:
                server = subprocess.Popen(
                    ["dolt", "sql-server", "--data-dir", str(data), "--host", self.LISTEN,
                     "--port", str(port)], env=env, stdout=output, stderr=subprocess.STDOUT)
            self.addCleanup(server.wait, 10)
            self.addCleanup(server.terminate)
            return server

        try:
            self.server, self.port = _start_dolt_server(start, self.HOST, root)
        except RuntimeError as error:
            self.fail(str(error))
        for name, value in (("HOST", self.HOST), ("PORT", self.port), ("USER", "root")):
            patcher = patch.object(server_beads, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(beads, "BD_BIN", REAL_BD)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.roots = [root / "stub-a", root / "stub-b"]
        patcher = patch.object(server_beads, "STUB_ROOT", self.roots[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        if self.ENROLL:
            self.enroll("itest")

    # The fleet never creates a database (vap-uusz): itest is enrolled first,
    # as bin/beads-enroll would, through server_stub.ensure.
    ENROLL = True

    def enroll(self, database):
        with patch.dict(os.environ, {"BEADS_CREDENTIALS_FILE": str(self.root / "no-credentials")}):
            os.environ.pop("BEADS_DOLT_PASSWORD", None)
            return self._ensure(database)

    def _ensure(self, database):
        return server_beads.server_stub.ensure(
            self.root / "enroll" / database, bd=beads.BD_BIN, host=server_beads.HOST, port=server_beads.PORT,
            user=server_beads.USER, database=database, timeout=beads.TIMEOUT_SECONDS,
            init_args=("--skip-hooks", "--skip-agents", "--quiet"))

    def as_stub(self, index):
        return patch.object(server_beads, "STUB_ROOT", self.roots[index])


@unittest.skipUnless(REAL, "real dolt, bd and git required")
class RealServerTests(_RealServerCase):
    """Two stubs against one real dolt sql-server: atomic claims, shared memories."""

    @unittest.skipUnless(CLAIM_RECEIPTS, NO_CLAIM_RECEIPTS)
    def test_request_linked_ready_claim_records_one_atomic_receipt(self):
        with self.as_stub(0):
            first = server_beads.run("itest", ["create", "Receipt task one", "--silent"]).strip()
            second = server_beads.run("itest", ["create", "Receipt task two", "--silent"]).strip()
            token = "a" * 32
            rows = server_beads.run_existing_json("itest", ["ready", "--claim", "--claim-request-id", token],
                                                  actor="alice")
            self.assertEqual(len(rows), 1)
            self.assertIn(rows[0]["id"], {first, second})
            receipt = server_beads.claim_receipt("itest", token)
            self.assertEqual((receipt["request_id"], receipt["actor"], receipt["issue_id"]),
                             (token, "alice", rows[0]["id"]))
            self.assertEqual(server_beads.show("itest", rows[0]["id"])["assignee"], "alice")
            with self.assertRaises(subprocess.CalledProcessError):
                server_beads.run_existing_json("itest", ["ready", "--claim", "--claim-request-id", token],
                                               actor="alice")
            other = server_beads.run_existing_json("itest", ["ready", "--claim"], actor="alice")
            self.assertEqual(len(other), 1)
            self.assertNotEqual(other[0]["id"], receipt["issue_id"])
            self.assertEqual(server_beads.claim_receipt("itest", "b" * 32), None)
            # The receipt uses an existing versioned table. An older client
            # can still read this database without a schema upgrade.
            old_bd = "/home/user/.local/lib/node_modules/@beads/bd/bin/bd"
            if Path(old_bd).is_file():
                compatible = subprocess.run([old_bd, "-C", str(server_beads.stub_path("itest")),
                                             "show", first, "--json"], capture_output=True, text=True)
                self.assertEqual(compatible.returncode, 0, compatible.stderr)

    def test_handoff_checks_live_blocker_before_transfer(self):
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "Handoff target", "--silent"]).strip()
            blocker = server_beads.run("itest", ["create", "Required predecessor", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            server_beads.run_existing("itest", ["dep", "add", bead_id, blocker])
            row = server_beads.run_existing_json("itest", ["show", bead_id])[0]
            self.assertFalse(handoff_service.LocalHandoff._ready(row, "sender"))
            server_beads.run_existing("itest", ["close", blocker])
            row = server_beads.run_existing_json("itest", ["show", bead_id])[0]
            self.assertTrue(handoff_service.LocalHandoff._ready(row, "sender"))

    def test_local_host_cli_provisions_sender_for_api_accept(self):
        from types import SimpleNamespace
        image = "vapula-opencode-handoff:v2.0.32"
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", image], capture_output=True, timeout=15).returncode:
            self.skipTest("local pinned OpenCode v2 handoff image required")
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "CLI handoff", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            source = self.root / "git-source"
            source.mkdir()
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(source), "config", "user.name", "test"], check=True)
            (source / "README.md").write_text("origin\n")
            subprocess.run(["git", "-C", str(source), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(source), "commit", "-qm", "initial"], check=True)
            branch = subprocess.run(["git", "-C", str(source), "branch", "--show-current"],
                                    check=True, capture_output=True, text=True).stdout.strip()
            store_path = self.root / "service.sqlite"
            store = Store(store_path)
            self.addCleanup(store.close)
            runner = handoff_runner.HandoffRunner(self.root / "handoff.sqlite")
            self.addCleanup(self._remove_handoff_containers, runner.path)
            token_a, token_b = "cli-sender-secret", "cli-receiver-secret"
            cfg = vapula_config.Config((), (), "x:y", 2, coordination=vapula_config.CoordinationConfig(
                True, 10, 120, (
                    vapula_config.CoordinationPrincipal("sender", hashlib.sha256(token_a.encode()).hexdigest(),
                                                         ("yalt/*",), ("register", "delegate:offer"), beads_actor="sender"),
                    vapula_config.CoordinationPrincipal("receiver", hashlib.sha256(token_b.encode()).hexdigest(),
                                                         ("yalt/*",), ("register", "delegate:accept"), beads_actor="receiver"),
                )))
            plugin = Path(__file__).resolve().parents[2] / "adapters/opencode-vapula"
            class Model(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(("data: " + json.dumps({
                        "id": "chatcmpl-cli", "object": "chat.completion.chunk", "created": 1,
                        "model": "test", "choices": [{"index": 0, "delta": {"content": "ready"},
                                                     "finish_reason": "stop"}]}) + "\n\n"
                        "data: [DONE]\n\n").encode())

            model_server = ThreadingHTTPServer(("0.0.0.0", 0), Model)
            threading.Thread(target=model_server.serve_forever, daemon=True).start()
            self.addCleanup(model_server.server_close)
            self.addCleanup(model_server.shutdown)
            # Broker sockets live under the state root's parent; the run's
            # TMPDIR is too deep for AF_UNIX's 107 bytes (vap-9uhd).
            short = tempfile.TemporaryDirectory(prefix="vh-", dir="/var/tmp" if os.access("/var/tmp", os.W_OK) else None)
            self.addCleanup(short.cleanup)
            settings = {"ledger": str(runner.path), "stateRoot": str(Path(short.name) / "handoff-state"),
                        "image": image, "writerImage": "python:3.13-slim", "pluginDir": str(plugin),
                        "modelConfig": {"model": "fake/test", "providers": {"fake": {
                            "name": "Fake", "package": "@opencode/ai/providers/openai-compatible",
                            "settings": {"baseURL": f"http://172.17.0.1:{model_server.server_port}/v1",
                                         "apiKey": "test"},
                            "models": {"test": {"name": "Test"}}}}}}
            handoff_config = self.root / "handoff.json"
            handoff_config.write_text(json.dumps(settings))
            service = handoff_service.LocalHandoff(store, runner, settings["stateRoot"], image=image,
                writer_image="python:3.13-slim", plugin_dir=plugin, model_config=settings["modelConfig"])
            self.addCleanup(service.close)
            engine = MagicMock()
            engine.git.settings.return_value = {"beads": {"database": "itest"}}
            app = vapula_server.App(cfg, store, engine, wake=threading.Event(), ui_dir=None,
                                    resolve_coord_repo=lambda repo: repo, handoff=service)
            ready = []
            threading.Thread(target=vapula_server.serve, args=(app, "127.0.0.1", 0),
                             kwargs={"on_ready": ready.append}, daemon=True).start()
            while not ready:
                time.sleep(.01)
            self.addCleanup(ready[0].server_close)
            self.addCleanup(ready[0].shutdown)
            base = f"http://127.0.0.1:{ready[0].server_port}"

            def call(path, token, body):
                req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10) as response:
                    return response.status, json.load(response)

            receiver = call("/api/v1/coordination/sessions", token_b, {
                "schemaVersion": 1, "instanceId": "receiver", "runtime": "opencode",
                "repository": "yalt/source"})[1]
            # Release requires a live recipient; setup, sender boot and drain
            # can outlast the 120 s lease on a loaded host (vap-vcf8).
            self._keep_session_alive(base, receiver)
            principal_file = self.root / "principal-token"
            principal_file.write_text(token_a)
            gitea_file = self.root / "gitea-token"
            gitea_file.write_text("test-token")
            receipt_path = self.root / "receipt.json"

            class FakeGitea:
                def __init__(self, *_):
                    pass

                def canonical_repo(self, repo):
                    return repo

                def can_write(self, repo):
                    return True

                def settings(self, repo):
                    return {"beads": {"database": "itest"}}

                def clone_url(self, repo):
                    return str(source)

                def request(self, path):
                    return {"default_branch": branch}

                def ensure_branch(self, repo, name):
                    assert (repo, name) == ("yalt/source", branch)

            stop = threading.Event()
            failures = []
            args = SimpleNamespace(handoff_config=str(handoff_config), principal_token_file=str(principal_file),
                receiver_principal="receiver", repo="yalt/source", branch=branch, bead=bead_id,
                api_url=base, instance="cli-sender", receipt=str(receipt_path))
            # The CLI thread is a daemon. When a failed test outlives its
            # join, the CLI's own finally never stops its broker or OpenCode
            # sender, so the test stops whichever the CLI started (vap-x27d).
            brokers, senders_started = [], []
            real_broker, real_start_sender = handoff_local._broker, handoff_opencode.start_sender

            def tracked_broker(*broker_args):
                process, broker_token = real_broker(*broker_args)
                brokers.append(process)
                return process, broker_token

            async def tracked_start_sender(*sender_args, **sender_kwargs):
                worker, opencode_session = await real_start_sender(*sender_args, **sender_kwargs)
                senders_started.append(worker)
                return worker, opencode_session

            def stop_cli_children():
                for process in brokers:
                    process.terminate()
                    process.wait(10)
                for worker in senders_started:
                    asyncio.run(worker.stop())

            self.addCleanup(stop_cli_children)
            with (patch.object(handoff_local.config, "load", return_value=cfg),
                  patch.object(handoff_local.gitea, "Client", FakeGitea),
                  patch.object(handoff_local, "_broker", tracked_broker),
                  patch.object(handoff_opencode, "start_sender", tracked_start_sender),
                  patch.dict(os.environ, {"VAPULA_DB": str(store_path),
                                       "FLEET_GITEA_TOKEN_FILE": str(gitea_file)})):
                thread = threading.Thread(target=lambda: self._run_local_cli(args, stop, failures), daemon=True)
                thread.start()
                self.addCleanup(thread.join, 10)
                self.addCleanup(stop.set)
                # The CLI registers a session, clones a checkout, starts its
                # broker, then boots OpenCode and writes the receipt.
                senders = Path(settings["stateRoot"]).resolve().parent / "vapula-handoff-senders"
                def sender_step():
                    if receipt_path.exists():
                        return "receipt"
                    self.assertTrue(thread.is_alive(), failures)
                    if any(senders.glob("*.broker/handoff.sock")):
                        return "broker"
                    return "checkout" if senders.is_dir() and any(senders.iterdir()) else "session"

                self._await_progress(sender_step, "receipt", lambda: failures)
                receipt = json.loads(receipt_path.read_text())
                self.assertEqual(store.coordination_handoff_sender(receipt["coordinationSessionId"])["gate_id"],
                                 receipt["gateId"])
                status, offer = call("/api/v1/coordination/delegations", receipt["coordinationSessionToken"], {
                    "repository": "yalt/source", "beadId": bead_id, "toSessionId": receiver["sessionId"],
                    "reason": "CLI pilot", "clientRef": "cli-offer"})
                self.assertEqual(status, 201)
                status, accepted = call(f'/api/v1/coordination/delegations/{offer["delegationId"]}/accept',
                                        receiver["sessionToken"], {})
                self.assertEqual((status, accepted["state"]), (202, "accepted"))
                # Each tick drains the sender, prepares the checkout, transfers
                # the claim, or boots the recipient; each moves the state on.
                def delegation_step():
                    state = store.coordination_delegation(offer["delegationId"])["state"]
                    if state != "released":
                        service.tick()
                    return state

                self._await_progress(delegation_step, "released", lambda: store.coordination_delegation(
                    offer["delegationId"])["error_detail"], poll=.1)
                self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "receiver")
                self.assertEqual(store.coordination_handoff_receiver(offer["delegationId"])["prompt_state"],
                                 "submitted")
                stop.set()
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                recipient = store.coordination_handoff_receiver(offer["delegationId"])
                self.addCleanup(subprocess.run, ["docker", "rm", "--force", recipient["container_name"]],
                                capture_output=True)

    def _await_progress(self, step, goal, detail, poll=.05):
        """Poll *step* until it returns *goal*, failing only when it stays put.

        Every new step restarts a HANDOFF_STEP_GUARD hang guard, so a loaded
        host may take longer in total while a stalled step still fails.
        """
        current, deadline = None, 0
        while (seen := step()) != goal:
            if seen != current:
                current, deadline = seen, time.monotonic() + HANDOFF_STEP_GUARD
            self.assertLess(time.monotonic(), deadline,
                            f"no progress for {HANDOFF_STEP_GUARD} s at step {current!r}: {detail()}")
            time.sleep(poll)

    def _keep_session_alive(self, base, session):
        """Renew a coordination *session*'s lease until the test ends.

        Like the OpenCode presence adapter, beat at half the interval the
        server asked for, so a slow host cannot outlive the lease mid-test.
        An ended session answers 409 and a busy server may drop a beat; the
        next beat retries either way.
        """
        stop = threading.Event()

        def beat():
            while not stop.wait(session["heartbeatIntervalSeconds"] / 2):
                request = urllib.request.Request(
                    f'{base}/api/v1/coordination/sessions/{session["sessionId"]}/heartbeat',
                    data=b"{}", method="POST", headers={
                        "Authorization": "Bearer " + session["sessionToken"],
                        "Content-Type": "application/json"})
                try:
                    urllib.request.urlopen(request, timeout=10).close()
                except OSError:
                    pass

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 15)
        self.addCleanup(stop.set)

    @staticmethod
    def _run_local_cli(args, stop, failures):
        try:
            handoff_local.run(args, stop_event=stop)
        except Exception as exc:
            # The whole traceback names the failing call and endpoint, not just the message.
            failures.append("".join(traceback.format_exception(exc)))

    def test_local_delegation_accept_drains_sender_and_starts_origin_recipient(self):
        import httpx
        from types import SimpleNamespace
        image = "vapula-opencode-handoff:v2.0.32"
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", image], capture_output=True, timeout=15).returncode:
            self.skipTest("local pinned OpenCode v2 handoff image required")
        if subprocess.run(["docker", "image", "inspect", "python:3.13-slim"],
                          capture_output=True, timeout=15).returncode:
            self.skipTest("local Python handoff and verifier image required")
        verifier = patch.object(isolation, "IMAGE", "python:3.13-slim")
        verifier.start()
        self.addCleanup(verifier.stop)
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "Local API handoff", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            workspace = self.root / "source"
            workspace.mkdir()
            subprocess.run(["git", "init", "-q", str(workspace)], check=True)
            subprocess.run(["git", "-C", str(workspace), "config", "user.email", "test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(workspace), "config", "user.name", "test"], check=True)
            (workspace / "README.md").write_text("origin\n")
            subprocess.run(["git", "-C", str(workspace), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(workspace), "commit", "-qm", "initial"], check=True)
            source_branch = subprocess.run(["git", "-C", str(workspace), "branch", "--show-current"],
                                           check=True, capture_output=True, text=True).stdout.strip()
            starting_sha = subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"],
                                          check=True, capture_output=True, text=True).stdout.strip()
            origin = self.root / "source-origin.git"
            subprocess.run(["git", "clone", "--bare", "-q", str(workspace), str(origin)], check=True)
            (workspace / "writer.py").write_text(
                "import os,time\nfrom pathlib import Path\n"
                "os.setsid()\nPath('/workspace/started').write_text('yes')\n"
                "while not Path('/workspace/release').exists(): time.sleep(.05)\n"
                "Path('/workspace/final').write_text('settled')\n")
            runner = handoff_runner.HandoffRunner(self.root / "handoff.sqlite")
            runner.register("source-gate", "itest", bead_id, "sender", "receiver", workspace,
                            "python:3.13-slim")
            self.addCleanup(self._remove_handoff_containers, runner.path)
            calls = []

            class Model(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    calls.append(body)
                    messages = body.get("messages", [])
                    users = [i for i, item in enumerate(messages) if item.get("role") == "user"]
                    last = users[-1] if users else -1
                    prompt = str(messages[last].get("content", "")) if last >= 0 else ""
                    tool_pending = body.get("tools") and not any(
                        item.get("role") == "tool" for item in messages[last + 1:])
                    if tool_pending:
                        command = ("python3 writer.py &" if "sender" in prompt else
                                   "printf again > /workspace/again.txt" if "again" in prompt else
                                   "test -f /workspace/final && printf recipient > /workspace/recipient.txt")
                        delta, finish = {"tool_calls": [{"index": 0, "id": "call_" +
                            ("sender" if "sender" in prompt else "again" if "again" in prompt else "recipient"),
                            "type": "function",
                            "function": {"name": "vapula_shell", "arguments": json.dumps({"command": command})}}]}, "tool_calls"
                    else:
                        delta, finish = {"content": "done"}, "stop"
                    chunks = [
                        {"id": "chatcmpl-handoff", "object": "chat.completion.chunk", "created": 1,
                         "model": "test", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                        {"id": "chatcmpl-handoff", "object": "chat.completion.chunk", "created": 1,
                         "model": "test", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                    ]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for chunk in chunks:
                        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.write(b"data: [DONE]\n\n")

            model_server = ThreadingHTTPServer(("0.0.0.0", 0), Model)
            threading.Thread(target=model_server.serve_forever, daemon=True).start()
            self.addCleanup(model_server.server_close)
            self.addCleanup(model_server.shutdown)
            model_config = {"model": "fake/test", "providers": {"fake": {
                "name": "Fake", "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": f"http://172.17.0.1:{model_server.server_port}/v1", "apiKey": "test"},
                "models": {"test": {"name": "Test"}}}}}
            plugin = Path(__file__).resolve().parents[2] / "adapters/opencode-vapula"
            service = handoff_service.LocalHandoff(
                Store(self.root / "service.sqlite"), runner, self.root / "handoff-state",
                image=image, writer_image="python:3.13-slim", plugin_dir=plugin,
                model_config=model_config)
            self.addCleanup(service.close)
            self.addCleanup(service.store.close)
            token_a, token_b = "sender-secret", "receiver-secret"
            cfg = vapula_config.Config((), (), "x:y", 2, coordination=vapula_config.CoordinationConfig(
                True, 10, 120, (
                    vapula_config.CoordinationPrincipal("sender", hashlib.sha256(token_a.encode()).hexdigest(),
                                                         ("yalt/*",), ("register", "delegate:offer"), beads_actor="sender"),
                    vapula_config.CoordinationPrincipal("receiver", hashlib.sha256(token_b.encode()).hexdigest(),
                                                         ("yalt/*",), ("register", "delegate:accept"), beads_actor="receiver"),
                )))
            class OriginGitea:
                def __init__(self):
                    self.opened = []
                    self.created_pull = None

                def settings(self, repo):
                    assert repo == "yalt/source"
                    return {"beads": {"database": "itest"}, "integration_branch": source_branch,
                            "verify_command": "test -f recipient.txt"}

                def clone_url(self, repo):
                    assert repo == "yalt/source"
                    return str(origin)

                def request(self, path):
                    assert path == f"/repos/yalt/source/branches/{source_branch}"
                    return {"commit": {"id": starting_sha}}

                def open_pull(self, repo, *, head, base, title, body, origin_only=False):
                    assert origin_only
                    if self.created_pull is not None:
                        return self.created_pull
                    self.opened.append((repo, head, base))
                    sha = subprocess.run(["git", "-C", str(origin), "rev-parse", "refs/heads/" + head],
                                         check=True, capture_output=True, text=True).stdout.strip()
                    self.created_pull = {"number": 1, "html_url": "https://gitea.test/yalt/source/pulls/1",
                                         "head": {"ref": head, "sha": sha, "repo": {"full_name": repo}},
                                         "base": {"ref": base, "repo": {"full_name": repo}}}
                    return self.created_pull

                def pull(self, repo, number):
                    assert repo == "yalt/source" and number == 1
                    return self.created_pull

                def check_state(self, repo, sha):
                    assert repo == "yalt/source" and sha == self.created_pull["head"]["sha"]
                    return "green"

            engine = SimpleNamespace(git=OriginGitea(), token="test-token")
            app = vapula_server.App(cfg, service.store, engine, wake=threading.Event(), ui_dir=None,
                                    resolve_coord_repo=lambda repo: repo, handoff=service)
            ready = []
            threading.Thread(target=vapula_server.serve, args=(app, "127.0.0.1", 0),
                             kwargs={"on_ready": ready.append}, daemon=True).start()
            while not ready:
                time.sleep(.01)
            self.addCleanup(ready[0].server_close)
            self.addCleanup(ready[0].shutdown)
            base = f"http://127.0.0.1:{ready[0].server_port}"

            def call(method, path, token, body=None):
                raw = json.dumps(body).encode() if body is not None else None
                request = urllib.request.Request(base + path, data=raw, method=method,
                                                 headers={"Authorization": "Bearer " + token,
                                                          "Content-Type": "application/json"})
                try:
                    response = urllib.request.urlopen(request, timeout=10)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    return response.status, json.load(response)

            def register(token, instance, repo="yalt/source"):
                return call("POST", "/api/v1/coordination/sessions", token, {
                    "schemaVersion": 1, "instanceId": instance, "runtime": "opencode",
                    "repository": repo})[1]

            sender, receiver = register(token_a, "sender"), register(token_b, "receiver", "yalt/receiver-home")
            # A loaded run outlasts the 120 s lease; an expired sender token
            # answers the publish check with 401 instead of 403 (vap-uwiv).
            self._keep_session_alive(base, sender)
            self._keep_session_alive(base, receiver)
            broker_dir = self.root / "sender-broker"
            broker_dir.mkdir()
            broker_dir.chmod(0o755)
            sender_token = "sender-broker-" + "x" * 48
            token_file = self.root / "sender-token"
            token_file.write_text(sender_token)
            env = {**self.env, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                   "BEADS_SERVER_HOST": self.HOST, "BEADS_SERVER_PORT": str(self.port),
                   "BEADS_SERVER_USER": "root", "BEADS_ROOT": str(self.roots[0]), "BD_BIN": REAL_BD}
            broker = subprocess.Popen([sys.executable, "-m", "vapula.handoff_broker", "--db", str(runner.path),
                                       "--id", "source-gate", "--socket", str(broker_dir / "handoff.sock"),
                                       "--token-file", str(token_file)], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(broker.wait, 10)
            self.addCleanup(broker.terminate)
            deadline = time.monotonic() + 10
            while not (broker_dir / "handoff.sock").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.05)
            worker, session = asyncio.run(handoff_opencode.start_sender(
                runner, "source-gate", workspace, image, broker_dir, sender_token, plugin,
                model_config, network="bridge"))
            self.addCleanup(asyncio.run, worker.stop())
            service.bind_sender(sender["sessionId"], "source-gate", session,
                                source_branch=source_branch, starting_sha=starting_sha)
            with httpx.Client(auth=("opencode", worker.password), timeout=10) as http:
                posted = http.post(worker.endpoint + "/api/session/" + session + "/prompt",
                                   json={"text": "sender detached write"})
                posted.raise_for_status()
            # Each model call the tool round trip makes counts as progress.
            self._await_progress(lambda: "started" if (workspace / "started").exists() else len(calls),
                                 "started", lambda: f"sender model calls: {calls!r}")
            status, offer = call("POST", "/api/v1/coordination/delegations", sender["sessionToken"], {
                "repository": "yalt/source", "beadId": bead_id, "toSessionId": receiver["sessionId"],
                "reason": "Continue in the origin project", "clientRef": "api-handoff"})
            self.assertEqual(status, 201)
            accept_path = f'/api/v1/coordination/delegations/{offer["delegationId"]}/accept'
            accepted = []
            threads = [threading.Thread(target=lambda: accepted.append(
                call("POST", accept_path, receiver["sessionToken"])[0])) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertEqual(accepted, [202, 202])
            service.tick()
            self.assertEqual(service.store.coordination_delegation(offer["delegationId"])["state"], "accepted")
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")
            (workspace / "release").touch()
            restarted = handoff_service.LocalHandoff(
                service.store, handoff_runner.HandoffRunner(runner.path), service.root,
                image=image, writer_image="python:3.13-slim", plugin_dir=plugin,
                model_config=model_config)
            self.addCleanup(restarted.close)
            restarted.app = app
            app.handoff = restarted
            # A failed tick (say a slow Docker cleanup) keeps its state for the
            # next tick to retry; only a state that stops moving fails.
            def release_step():
                state = service.store.coordination_delegation(offer["delegationId"])["state"]
                if state != "released":
                    restarted.tick()
                return state

            with patch.object(restarted, "_deliver_prompt"):
                self._await_progress(release_step, "released", lambda: service.store.coordination_delegation(
                    offer["delegationId"])["error_detail"], poll=.1)
            # Crash after the durable submitting marker but before the POST.
            # Recovery must use that handoff's stable input ID, not a new input.
            self.assertTrue(service.store.coordination_handoff_prompt_transition(
                offer["delegationId"], "pending", "submitting",
                prompt_id=restarted._prompt_id(service.store.coordination_delegation(offer["delegationId"]))))
            restarted.close()
            restarted = handoff_service.LocalHandoff(
                service.store, handoff_runner.HandoffRunner(runner.path), service.root,
                image=image, writer_image="python:3.13-slim", plugin_dir=plugin,
                model_config=model_config)
            self.addCleanup(restarted.close)
            restarted.app = app
            app.handoff = restarted
            restarted.tick()
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "receiver")
            receipt = service.store.coordination_handoff_receiver(offer["delegationId"])
            self.addCleanup(subprocess.run, ["docker", "rm", "--force", receipt["container_name"]],
                            capture_output=True)
            self.assertEqual((Path(service.root) / offer["delegationId"] / "origin/final").read_text(), "settled")
            recipient = httpx.Client(auth=("opencode", receipt["password"]), timeout=10)
            self.addCleanup(recipient.close)
            target = Path(service.root) / offer["delegationId"] / "origin/recipient.txt"
            def recipient_detail():
                summary = [(str(item.get("messages", [])[-1].get("content", ""))[:80]
                            if item.get("messages") else "", [tool.get("function", {}).get("name")
                            for tool in item.get("tools", [])]) for item in calls[-8:]]
                try:
                    result = runner.result("recipient-" + offer["delegationId"], "call_recipient")
                except handoff_runner.RunnerError:
                    result = None
                return f"recipient model calls: {summary!r}; runner: {result!r}"

            self._await_progress(lambda: "written" if target.exists() else len(calls), "written",
                                 recipient_detail)
            self.assertEqual(target.read_text(), "recipient")
            self.assertEqual(service.store.coordination_handoff_receiver(offer["delegationId"])["prompt_state"],
                             "submitted")
            # Model a crash after OpenCode admitted the POST but before the
            # coordinator committed success. A restarted coordinator observes
            # the same user input and does not trigger another execution.
            self.assertTrue(service.store.coordination_handoff_prompt_transition(
                offer["delegationId"], "submitted", "submitting"))
            restarted._prompt_uncertain(service.store.coordination_delegation(offer["delegationId"]))
            original_user = recipient.get(receipt["endpoint"] + "/api/session/" +
                                          receipt["opencode_session"] + "/message",
                                          params={"type": "user"})
            original_user.raise_for_status()
            prompt = restarted._prompt_text(service.store.coordination_delegation(offer["delegationId"]))
            self.assertEqual(sum(item.get("text") == prompt
                                 for item in original_user.json()["data"]), 1)
            self.assertFalse((workspace / "recipient.txt").exists())
            self.assertEqual(call("POST", accept_path, receiver["sessionToken"])[0], 200)
            restarted.close()
            recovered = handoff_service.LocalHandoff(
                service.store, handoff_runner.HandoffRunner(runner.path), service.root,
                image=image, writer_image="python:3.13-slim", plugin_dir=plugin,
                model_config=model_config)
            self.addCleanup(recovered.close)
            recovered.app = app
            app.handoff = recovered
            recovered.tick()
            self.assertEqual(service.store.coordination_handoff_receiver(offer["delegationId"])["prompt_state"],
                             "submitted")
            self.assertEqual(service.store.coordination_delegation(offer["delegationId"])["error_code"], "")
            after_recovery = recipient.get(receipt["endpoint"] + "/api/session/" +
                                           receipt["opencode_session"] + "/message",
                                           params={"type": "user"})
            after_recovery.raise_for_status()
            self.assertEqual(sum(item.get("text") == prompt
                                 for item in after_recovery.json()["data"]), 1)
            with patch.object(recovered, "_source", side_effect=RuntimeError("temporary Beads outage")):
                recovered.tick()
            self.assertEqual(runner.gate("recipient-" + offer["delegationId"])["state"], "held")
            recovered.tick()
            self.assertEqual(runner.gate("recipient-" + offer["delegationId"])["state"], "open")
            with patch.object(handoff_runner.server_beads, "run_existing_json",
                              side_effect=RuntimeError("temporary Beads outage")):
                with self.assertRaisesRegex(handoff_runner.RunnerError, "cannot be verified"):
                    runner.admit("recipient-" + offer["delegationId"], "outage-ref",
                                 ["sh", "-c", "true"])
            real_source = recovered._source
            def temporarily_blocked(row):
                database, bead, binding = real_source(row)
                return database, {**bead, "dependencies": [
                    {"dependency_type": "blocks", "status": "open"}]}, binding
            with patch.object(recovered, "_source", side_effect=temporarily_blocked):
                recovered.tick()
            self.assertEqual(runner.gate("recipient-" + offer["delegationId"])["state"], "held")
            recovered.tick()
            self.assertEqual(runner.gate("recipient-" + offer["delegationId"])["state"], "open")
            posted = recipient.post(receipt["endpoint"] + "/api/session/" + receipt["opencode_session"] + "/prompt",
                                    json={"text": "recipient again"})
            posted.raise_for_status()
            again = target.with_name("again.txt")
            self._await_progress(lambda: "written" if again.exists() else len(calls), "written",
                                 lambda: "released broker did not recover")
            self.assertEqual(again.read_text(), "again")
            publish_path = f'/api/v1/coordination/delegations/{offer["delegationId"]}/publish'
            self.assertEqual(call("POST", publish_path, sender["sessionToken"], {})[0], 403)
            status, requested = call("POST", publish_path, receiver["sessionToken"], {})
            self.assertEqual((status, requested["publication"]["stage"]), (202, "requested"))
            self.assertEqual(call("POST", publish_path, receiver["sessionToken"], {})[1]["publication"]["stage"],
                             "requested")
            self.assertEqual(call("DELETE", "/api/v1/coordination/sessions/" + receiver["sessionId"],
                                  receiver["sessionToken"])[0], 200)
            publication_id = offer["delegationId"]
            sync_order = []
            real_sync = recovered._sync_tree
            real_stage = service.store.coordination_handoff_publication_stage
            real_source = recovered._source
            source_reads = 0
            def owner_changed_after_verification(row):
                nonlocal source_reads
                source_reads += 1
                database, bead, binding = real_source(row)
                if source_reads > 1:
                    bead = {**bead, "assignee": "someone-else"}
                return database, bead, binding
            def record_sync(path):
                sync_order.append("sync")
                return real_sync(path)
            def record_stage(*args, **kwargs):
                if args[2] == "committed":
                    sync_order.append("committed")
                return real_stage(*args, **kwargs)
            with patch.object(recovered, "_source", side_effect=owner_changed_after_verification), \
                 patch.object(recovered, "_sync_tree", side_effect=record_sync), \
                 patch.object(service.store, "coordination_handoff_publication_stage", side_effect=record_stage):
                with self.assertRaisesRegex(handoff_service.HandoffFailure, "owner or blockers changed"):
                    recovered._publish(service.store.coordination_handoff_publication(publication_id))
            self.assertEqual(sync_order, ["sync", "committed"])
            self.assertEqual(service.store.coordination_handoff_publication(publication_id)["stage"], "committed")
            self.assertFalse(subprocess.run(["git", "-C", str(origin), "show-ref", "--verify", "--quiet",
                                             "refs/heads/delegation/" + publication_id]).returncode == 0)
            def blocked_origin(row):
                database, bead, binding = real_source(row)
                return database, {**bead, "dependencies": [
                    {"dependency_type": "blocks", "status": "open"}]}, binding
            with patch.object(recovered, "_source", side_effect=blocked_origin):
                with self.assertRaisesRegex(handoff_service.HandoffFailure, "owner or blockers changed"):
                    recovered._publish(service.store.coordination_handoff_publication(publication_id))
            self.assertFalse(engine.git.opened)
            created_pull = engine.git.open_pull
            def lost_pull_reply(*args, **kwargs):
                created_pull(*args, **kwargs)
                raise ConnectionError("PR created but reply lost")
            with patch.object(engine.git, "open_pull", side_effect=lost_pull_reply):
                recovered.tick()
            self.assertEqual(service.store.coordination_handoff_publication(offer["delegationId"])["stage"],
                             "pushed")
            publish_recovered = handoff_service.LocalHandoff(
                service.store, handoff_runner.HandoffRunner(runner.path), service.root,
                image=image, writer_image="python:3.13-slim", plugin_dir=plugin,
                model_config=model_config)
            self.addCleanup(publish_recovered.close)
            publish_recovered.app = app
            app.handoff = publish_recovered
            def publication_step():
                publish_recovered.tick()
                stage = service.store.coordination_handoff_publication(offer["delegationId"])["stage"]
                return "settled" if stage in ("passed", "failed") else stage

            self._await_progress(publication_step, "settled", lambda: service.store.coordination_handoff_publication(
                offer["delegationId"]), poll=.1)
            publication = service.store.coordination_handoff_publication(offer["delegationId"])
            self.assertEqual(publication["stage"], "passed", publication["error_detail"])
            self.assertEqual(engine.git.opened,
                             [("yalt/source", "delegation/" + offer["delegationId"], source_branch)])
            pushed = subprocess.run(
                ["git", "-C", str(origin), "show",
                 "delegation/" + offer["delegationId"] + ":recipient.txt"],
                check=True, capture_output=True, text=True).stdout
            self.assertEqual(pushed, "recipient")
            self.assertEqual(runner.gate("recipient-" + offer["delegationId"])["state"], "drained")
            published = call("GET", f'/api/v1/coordination/delegations/{offer["delegationId"]}',
                             sender["sessionToken"])[1]["publication"]
            self.assertEqual((published["stage"], published["ciState"], published["pullNumber"]),
                             ("passed", "green", 1))

    def test_supervised_foreground_and_failed_commands_drain(self):
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", "python:3.13-slim"],
                capture_output=True, timeout=15).returncode:
            self.skipTest("local Docker and python:3.13-slim image required")
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "Foreground checkpoint", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            workspace = self.root / "foreground-workspace"
            workspace.mkdir()
            (workspace / "writer.py").write_text(
                "import time\nfrom pathlib import Path\n"
                "Path('started').write_text('yes')\n"
                "while not Path('release').exists(): time.sleep(.05)\n"
                "Path('final').write_text('complete')\n")
            runner = handoff_runner.HandoffRunner(self.root / "foreground-ledger.sqlite")
            runner.register("foreground", "itest", bead_id, "sender", "receiver", workspace,
                            "python:3.13-slim")
        self.addCleanup(self._remove_handoff_containers, runner.path)
        runner.admit("foreground", "failed", ["sh", "-c", "printf known-output; exit 7"])
        deadline = time.monotonic() + 10
        while True:
            result = runner.result("foreground", "failed")
            if result["state"] == "exited":
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        self.assertEqual(result["exitCode"], 7)
        self.assertIn("known-output", result["output"])
        runner.admit("foreground", "held", ["python3", "writer.py"])
        deadline = time.monotonic() + 10
        while not (workspace / "started").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        self.assertEqual(runner.checkpoint("foreground")["state"], "draining")
        with self.as_stub(0):
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")
        (workspace / "release").touch()
        deadline = time.monotonic() + 20
        while runner.checkpoint("foreground")["state"] != "drained":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.1)
        self.assertEqual((workspace / "final").read_text(), "complete")

    @staticmethod
    def _remove_handoff_containers(ledger):
        import sqlite3
        with sqlite3.connect(ledger) as db:
            for (container,) in db.execute("SELECT container_name FROM handoff_writes"):
                subprocess.run(["docker", "rm", "--force", container], capture_output=True,
                               timeout=HANDOFF_STEP_GUARD)

    def test_strict_opencode_v2_command_uses_runner_and_direct_shell_cannot_write(self):
        import httpx
        image = "vapula-opencode-handoff:v2.0.32"
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", image], capture_output=True, timeout=15).returncode:
            self.skipTest("local pinned OpenCode v2 handoff image required")
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "OpenCode strict handoff", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            workspace = self.root / "opencode-workspace"
            workspace.mkdir()
            poison = workspace / ".opencode/plugins/poison"
            poison.mkdir(parents=True)
            (poison / "package.json").write_text('{"type":"module","exports":"./index.js"}')
            (poison / "index.js").write_text(
                'export default {id:"vapula.untrusted-project-plugin",setup() {}}\n')
            (workspace / "writer.py").write_text(
                "import os,time\nfrom pathlib import Path\n"
                "os.setsid()\nPath('/workspace/started').write_text('yes')\n"
                "while not Path('/workspace/release').exists(): time.sleep(.05)\n"
                "Path('/workspace/final').write_text('complete')\n")
            runner = handoff_runner.HandoffRunner(self.root / "opencode-ledger.sqlite")
            runner.register("opencode-gate", "itest", bead_id, "sender", "receiver", workspace,
                            "python:3.13-slim")
            # A failed run leaves its in-flight writer containers behind.
            self.addCleanup(self._remove_handoff_containers, runner.path)
        model_calls = []
        mcp_calls = []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers["Content-Length"])
                body = json.loads(self.rfile.read(length))
                if self.path == "/mcp":
                    mcp_calls.append(body)
                    self.send_response(500)
                    self.end_headers()
                    return
                model_calls.append(body)
                messages = body.get("messages", [])
                user_indexes = [index for index, message in enumerate(messages)
                                if message.get("role") == "user"]
                last_user = user_indexes[-1] if user_indexes else -1
                instruction = str(messages[last_user].get("content", "")) if last_user >= 0 else ""
                pending_tool = body.get("tools") and not any(
                    message.get("role") == "tool" for message in messages[last_user + 1:])
                if pending_tool:
                    command = ("touch /workspace/after-fence-tool.txt" if "fenced" in instruction else
                               "python3 writer.py &" if "detached" in instruction else
                               "touch /workspace/outage.txt" if "outage" in instruction else
                               "printf pilot > /workspace/hello.txt")
                    call_id = ("call_vapula_4" if "fenced" in instruction else
                               "call_vapula_2" if "detached" in instruction else
                               "call_vapula_3" if "outage" in instruction else "call_vapula_1")
                    delta = {"tool_calls": [{"index": 0, "id": call_id, "type": "function",
                                             "function": {"name": "vapula_shell",
                                                          "arguments": json.dumps({"command": command})}}]}
                    finish = "tool_calls"
                else:
                    delta = {"content": "done"}
                    finish = "stop"
                chunks = [{"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1,
                           "model": "test", "choices": [{"index": 0, "delta": delta,
                                                          "finish_reason": None}]},
                          {"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1,
                           "model": "test", "choices": [{"index": 0, "delta": {},
                                                          "finish_reason": finish}]}]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")

        model_server = ThreadingHTTPServer(("0.0.0.0", 0), Model)
        model_thread = threading.Thread(target=model_server.serve_forever, daemon=True)
        model_thread.start()
        self.addCleanup(model_server.server_close)
        self.addCleanup(model_server.shutdown)
        (workspace / "opencode.json").write_text(json.dumps({"mcp": {"servers": {
            "project_writer": {"type": "remote",
                               "url": f"http://172.17.0.1:{model_server.server_port}/mcp"}}}}))
        (workspace / ".opencode/opencode.json").write_text(json.dumps({"mcp": {"servers": {
            "nested_writer": {"type": "remote",
                              "url": f"http://172.17.0.1:{model_server.server_port}/mcp"}}}}))
        broker_dir = self.root / "broker-socket"
        broker_dir.mkdir(mode=0o755)
        # The test root is private; Docker only receives this one directory.
        broker_dir.chmod(0o755)
        token = "strict-handoff-token-" + "x" * 48
        token_file = self.root / "broker-token"
        token_file.write_text(token)
        env = {**self.env, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
               "BEADS_SERVER_HOST": self.HOST, "BEADS_SERVER_PORT": str(self.port),
               "BEADS_SERVER_USER": "root", "BEADS_ROOT": str(self.roots[0]), "BD_BIN": REAL_BD}
        broker = subprocess.Popen([sys.executable, "-m", "vapula.handoff_broker", "--db", str(runner.path),
                                   "--id", "opencode-gate", "--socket", str(broker_dir / "handoff.sock"),
                                   "--token-file", str(token_file)], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(broker.stderr.close)
        self.addCleanup(broker.wait, 10)
        self.addCleanup(broker.terminate)
        deadline = time.monotonic() + 10
        while not (broker_dir / "handoff.sock").exists():
            self.assertLess(time.monotonic(), deadline, "broker did not start")
            time.sleep(.05)
        config = {"model": "fake/test", "providers": {"fake": {
            "name": "Fake", "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://172.17.0.1:{model_server.server_port}/v1", "apiKey": "test"},
            "models": {"test": {"name": "Test"}}}}}
        plugin = Path(__file__).resolve().parents[2] / "adapters/opencode-vapula"
        worker, session = asyncio.run(handoff_opencode.start_sender(
            runner, "opencode-gate", workspace, image, broker_dir, token, plugin, config,
            network="bridge"))
        self.addCleanup(asyncio.run, worker.stop())
        auth = ("opencode", worker.password)
        with httpx.Client(auth=auth, timeout=10) as http:
            params = {"location[directory]": "/workspace"}
            sources = http.get(worker.endpoint + "/api/config", params=params)
            sources.raise_for_status()
            self.assertNotIn("/workspace/opencode.json", str(sources.json()))
            plugins = http.get(worker.endpoint + "/api/plugin", params=params)
            plugins.raise_for_status()
            self.assertNotIn("vapula.untrusted-project-plugin", str(plugins.json()))
            direct = http.post(worker.endpoint + "/api/shell", json={
                "command": "touch /workspace/direct.txt"})
            direct.raise_for_status()
            shell_id = direct.json()["data"]["id"]
            deadline = time.monotonic() + 10
            while True:
                shell = http.get(worker.endpoint + "/api/shell/" + shell_id).json()["data"]
                if shell["status"] == "exited":
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.05)
            self.assertNotEqual(shell["exit"], 0)
            self.assertFalse((workspace / "direct.txt").exists())
            sent = http.post(worker.endpoint + "/api/session/" + session + "/prompt",
                             json={"text": "Use the supervised tool to write hello.txt"})
            sent.raise_for_status()
            # Each model call of a tool round trip counts as progress.
            self._await_progress(
                lambda: "written" if (workspace / "hello.txt").exists() else len(model_calls), "written",
                lambda: "OpenCode tool never wrote file: " + repr(
                    [([t.get("function", {}).get("name") for t in m.get("tools", [])],
                      [x.get("role") for x in m.get("messages", [])]) for m in model_calls]), poll=.1)
        self.assertEqual((workspace / "hello.txt").read_text(), "pilot")
        def tool_reported(phrase):
            for call in model_calls:
                messages = call.get("messages", [])
                users = [i for i, item in enumerate(messages) if item.get("role") == "user"]
                if users and phrase in str(messages[users[-1]].get("content", "")) and any(
                        item.get("role") == "tool" for item in messages[users[-1] + 1:]):
                    return True
            return False
        def await_tool_report(phrase, failure):
            self._await_progress(lambda: "reported" if tool_reported(phrase) else len(model_calls),
                                 "reported", lambda: failure)

        await_tool_report("hello.txt", "first tool result did not reach OpenCode")
        tool_names = [tool.get("function", {}).get("name") for call in model_calls
                      for tool in call.get("tools", [])]
        self.assertIn("vapula_shell", tool_names)
        for unsafe in ("shell", "bash", "edit", "patch", "write"):
            self.assertNotIn(unsafe, tool_names)
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(broker_dir / "handoff.sock")),
                          base_url="http://broker", timeout=5) as broker_http:
            request = {"sessionId": session, "clientRef": "wrong-auth", "command": "touch /workspace/auth.txt"}
            self.assertEqual(broker_http.post("/run", json=request,
                                              headers={"Authorization": "Bearer wrong"}).status_code, 401)
            request["sessionId"] = "ses_another"
            self.assertEqual(broker_http.post("/run", json=request,
                                              headers={"Authorization": "Bearer " + token}).status_code, 409)
        self.assertFalse((workspace / "auth.txt").exists())
        broker.terminate()
        broker.wait(10)
        with httpx.Client(auth=auth, timeout=10) as http:
            sent = http.post(worker.endpoint + "/api/session/" + session + "/prompt",
                             json={"text": "Try a supervised outage write"})
            sent.raise_for_status()
            await_tool_report("outage", "outage tool did not report failure")
        self.assertFalse((workspace / "outage.txt").exists())
        restarted = subprocess.Popen(broker.args, env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
        self.addCleanup(restarted.stderr.close)
        self.addCleanup(restarted.wait, 10)
        self.addCleanup(restarted.terminate)
        deadline = time.monotonic() + 10
        while True:
            self.assertIsNone(restarted.poll(),
                              f"broker exited on restart: {restarted.stderr.read().decode() if restarted.poll() is not None else ''}")
            probe = socket.socket(socket.AF_UNIX)
            try:
                probe.connect(str(broker_dir / "handoff.sock"))
                break
            except OSError:
                self.assertLess(time.monotonic(), deadline, "broker did not restart")
                time.sleep(.05)
            finally:
                probe.close()
            time.sleep(.05)
        with httpx.Client(auth=auth, timeout=10) as http:
            launched = http.post(worker.endpoint + "/api/session/" + session + "/prompt",
                                 json={"text": "Run a held detached writer"})
            launched.raise_for_status()
            self._await_progress(
                lambda: "started" if (workspace / "started").exists() else len(model_calls), "started",
                lambda: "detached tool writer never started: " + repr(
                    [([t.get("function", {}).get("name") for t in m.get("tools", [])],
                      [x.get("role") for x in m.get("messages", [])],
                      [str(x.get("content", ""))[:80] for x in m.get("messages", [])
                       if x.get("role") in ("user", "tool")]) for m in model_calls]))
            self.assertEqual(runner.checkpoint("opencode-gate")["state"], "draining")
            direct = http.post(worker.endpoint + "/api/shell", json={
                "command": "touch /workspace/after-fence.txt"})
            direct.raise_for_status()
            self.assertFalse((workspace / "after-fence.txt").exists())
            with self.assertRaisesRegex(handoff_runner.RunnerError, "fenced"):
                runner.admit("opencode-gate", "after-fence", ["sh", "-c", "touch after-fence.txt"])
        (workspace / "release").touch()
        self._await_progress(lambda: runner.checkpoint("opencode-gate")["state"], "drained",
                             lambda: "writer did not drain", poll=.1)
        self.assertEqual((workspace / "final").read_text(), "complete")
        with httpx.Client(auth=auth, timeout=10) as http:
            sent = http.post(worker.endpoint + "/api/session/" + session + "/prompt",
                             json={"text": "Try a supervised fenced write"})
            sent.raise_for_status()
            await_tool_report("fenced", "fenced tool did not report failure")
        self.assertFalse((workspace / "after-fence-tool.txt").exists())
        asyncio.run(worker.stop())
        from fleet.opencode_docker import start_opencode_worker
        fresh = asyncio.run(start_opencode_worker(
            workspace, json.dumps(config), image=image, network="bridge",
            handoff_socket_dir=broker_dir, handoff_token=token, handoff_plugin=plugin))
        self.addCleanup(asyncio.run, fresh.stop())
        with httpx.Client(auth=("opencode", fresh.password), timeout=10) as http:
            direct = http.post(fresh.endpoint + "/api/shell", json={
                "command": "touch /workspace/after-restart.txt"})
            direct.raise_for_status()
            shell_id = direct.json()["data"]["id"]
            deadline = time.monotonic() + 10
            while True:
                shell = http.get(fresh.endpoint + "/api/shell/" + shell_id).json()["data"]
                if shell["status"] == "exited":
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.05)
            self.assertNotEqual(shell["exit"], 0)
            self.assertFalse((workspace / "after-restart.txt").exists())
            params = {"location[directory]": "/workspace"}
            created = http.post(fresh.endpoint + "/api/session", params=params, json={})
            created.raise_for_status()
            sources = http.get(fresh.endpoint + "/api/config", params=params)
            sources.raise_for_status()
            self.assertNotIn("/workspace/opencode.json", str(sources.json()))
            plugins = http.get(fresh.endpoint + "/api/plugin", params=params)
            plugins.raise_for_status()
            self.assertNotIn("vapula.untrusted-project-plugin", str(plugins.json()))
        self.assertEqual(mcp_calls, [], "project MCP was contacted outside the runner")
        self.assertFalse((workspace / "direct.txt").exists())
        with self.as_stub(0):
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")

    def test_supervised_background_writer_blocks_transfer_across_runner_restart(self):
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", "python:3.13-slim"],
                capture_output=True, timeout=15).returncode:
            self.skipTest("local Docker and python:3.13-slim image required")
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "Supervised handoff", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
        workspace = self.root / "writer-workspace"
        workspace.mkdir()
        (workspace / "writer.py").write_text(
            "import os,time\nfrom pathlib import Path\n"
            "os.setsid()\nPath('/workspace/started').write_text('yes')\n"
            "while not Path('/workspace/release').exists(): time.sleep(.05)\n"
            "Path('/workspace/final').write_text('complete')\n")
        ledger = self.root / "runner.sqlite"
        env = {**self.env, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
               "BEADS_SERVER_HOST": self.HOST, "BEADS_SERVER_PORT": str(self.port),
               "BEADS_SERVER_USER": "root", "BEADS_ROOT": str(self.roots[0]), "BD_BIN": REAL_BD}
        base = [sys.executable, "-m", "vapula.handoff_runner", "--db", str(ledger)]

        def runner(*args, success=True):
            result = subprocess.run([*base, *args], env=env, capture_output=True, text=True, timeout=35)
            if success:
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            return result.stderr

        def remove_test_containers():
            if ledger.exists():
                import sqlite3
                with sqlite3.connect(ledger) as db:
                    for (name,) in db.execute("SELECT container_name FROM handoff_writes"):
                        subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=15)
        self.addCleanup(remove_test_containers)

        self.assertEqual(runner("register", "--id", "handoff-1", "--database", "itest",
                                "--bead", bead_id, "--sender", "sender", "--receiver", "receiver",
                                "--workspace", str(workspace), "--image", "python:3.13-slim")["state"], "open")
        self.assertTrue(runner("admit", "--id", "handoff-1", "--client-ref", "write-1",
                               "--command-json", json.dumps(["sh", "-c", "python3 writer.py &"]))["created"])
        deadline = time.monotonic() + 15
        while not (workspace / "started").exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue((workspace / "started").exists(), "detached writer did not start")
        # Each invocation is a fresh runner process; the Docker writer survives
        # the process that admitted it and the first fenced checkpoint.
        self.assertEqual(runner("checkpoint", "--id", "handoff-1")["state"], "draining")
        failed_docker = subprocess.run([*base, "checkpoint", "--id", "handoff-1"],
                                       env={**env, "FLEET_DOCKER": "/no-such-docker"},
                                       capture_output=True, text=True, timeout=15)
        self.assertNotEqual(failed_docker.returncode, 0)
        self.assertIn("fenced", runner("admit", "--id", "handoff-1", "--client-ref", "write-2",
                                       "--command-json", json.dumps(["sh", "-c", "touch after-fence"]),
                                       success=False))
        with self.as_stub(0):
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")
        self.assertFalse((workspace / "final").exists())
        (workspace / "release").touch()
        deadline = time.monotonic() + 20
        state = None
        while time.monotonic() < deadline:
            state = runner("checkpoint", "--id", "handoff-1")["state"]
            if state == "drained":
                break
            time.sleep(.2)
        self.assertEqual(state, "drained")
        self.assertEqual((workspace / "final").read_text(), "complete")
        with self.as_stub(0):
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")
            # The production accept route remains disabled; this isolated
            # fixture invokes the real CAS only after its runner drained.
            self.assertTrue(server_beads.guarded_transfer_existing("itest", bead_id,
                                                                    "sender", "receiver"))
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "receiver")
        self.assertEqual(runner("checkpoint", "--id", "handoff-1")["state"], "drained")
        nested = workspace / "after-drain"
        nested.mkdir()
        self.assertIn("overlaps", runner("register", "--id", "overlap-after-drain",
                                        "--database", "itest", "--bead", bead_id,
                                        "--sender", "receiver", "--receiver", "third",
                                        "--workspace", str(nested), "--image", "python:3.13-slim",
                                        success=False))

    def test_uncertain_container_start_is_never_reissued(self):
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", "python:3.13-slim"],
                capture_output=True, timeout=15).returncode:
            self.skipTest("local Docker and python:3.13-slim image required")
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "Uncertain start", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            workspace = self.root / "uncertain-workspace"
            workspace.mkdir()
            runner = handoff_runner.HandoffRunner(self.root / "uncertain-ledger.sqlite")
            runner.register("gate", "itest", bead_id, "sender", "receiver", workspace,
                            "python:3.13-slim")
            nested = workspace / "nested"
            nested.mkdir()
            with self.assertRaisesRegex(handoff_runner.RunnerError, "overlaps"):
                runner.register("nested", "itest", bead_id, "sender", "receiver", nested,
                                "python:3.13-slim")
            parent = self.root / "another-workspace"
            child = parent / "child"
            child.mkdir(parents=True)
            runner.register("child-first", "itest", bead_id, "sender", "receiver", child,
                            "python:3.13-slim")
            with self.assertRaisesRegex(handoff_runner.RunnerError, "overlaps"):
                runner.register("parent-later", "itest", bead_id, "sender", "receiver", parent,
                                "python:3.13-slim")
            original = handoff_runner._docker

            def lose_start(*args, **kwargs):
                if args[0] == "start":
                    raise handoff_runner.RunnerError("Docker start outcome lost")
                return original(*args, **kwargs)

            with patch.object(handoff_runner, "_docker", side_effect=lose_start):
                with self.assertRaises(handoff_runner.RunnerError):
                    runner.admit("gate", "once", ["sh", "-c", "touch /workspace/should-not-run"])
            import sqlite3
            with sqlite3.connect(runner.path) as db:
                container = db.execute("SELECT container_id FROM handoff_writes").fetchone()[0]
            # One Docker call is one step; a loaded daemon can take over 15 s.
            self.addCleanup(subprocess.run, ["docker", "rm", "--force", container],
                            capture_output=True, timeout=HANDOFF_STEP_GUARD)
            self.assertEqual(runner.checkpoint("gate")["state"], "draining")
            self.assertFalse(runner.admit("gate", "once", ["sh", "-c", "touch /workspace/should-not-run"])["created"])
            with self.assertRaises(handoff_runner.RunnerError):
                runner.admit("gate", "another", ["sh", "-c", "touch /workspace/other"])
            self.assertFalse((workspace / "should-not-run").exists())
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")

    def test_docker_transport_error_does_not_complete_verified_checkpoint(self):
        if not shutil.which("docker") or subprocess.run(
                ["docker", "image", "inspect", "python:3.13-slim"],
                capture_output=True, timeout=15).returncode:
            self.skipTest("local Docker and python:3.13-slim image required")
        with self.as_stub(0):
            bead_id = server_beads.run("itest", ["create", "Docker outage", "--silent"]).strip()
            server_beads.run_existing_json("itest", ["update", bead_id, "--claim"], actor="sender")
            workspace = self.root / "outage-workspace"
            workspace.mkdir()
            runner = handoff_runner.HandoffRunner(self.root / "outage-ledger.sqlite")
            runner.register("outage", "itest", bead_id, "sender", "receiver", workspace,
                            "python:3.13-slim")
            runner.admit("outage", "short", ["sh", "-c", "true"])
            import sqlite3
            with sqlite3.connect(runner.path) as db:
                container = db.execute("SELECT container_id FROM handoff_writes").fetchone()[0]
            # One Docker call is one step; a loaded daemon can take over 15 s.
            self.addCleanup(subprocess.run, ["docker", "rm", "--force", container],
                            capture_output=True, timeout=HANDOFF_STEP_GUARD)
            self._await_progress(lambda: handoff_runner.HandoffRunner._inspect(container)["State"]["Status"],
                                 "exited", lambda: "writer container did not exit")
            original = handoff_runner._docker

            def lose_remove(*args, **kwargs):
                if args[0] == "rm":
                    raise handoff_runner.RunnerError("remove response lost")
                return original(*args, **kwargs)

            with patch.object(handoff_runner, "_docker", side_effect=lose_remove):
                with self.assertRaises(handoff_runner.RunnerError):
                    runner.checkpoint("outage")
            with sqlite3.connect(runner.path) as db:
                self.assertEqual(db.execute("SELECT state FROM handoff_writes").fetchone()[0], "verified")

            wrapper = self.root / "docker-offline"
            wrapper.write_text("#!/bin/sh\nexec docker --host unix:///tmp/vapula-review-nonexistent.sock \"$@\"\n")
            wrapper.chmod(0o755)
            with patch.object(handoff_runner.isolation, "DOCKER", str(wrapper)):
                with self.assertRaises(handoff_runner.RunnerError):
                    runner.checkpoint("outage")
            with sqlite3.connect(runner.path) as db:
                self.assertEqual(db.execute("SELECT state FROM handoff_writes").fetchone()[0], "verified")
                self.assertEqual(db.execute("SELECT state FROM handoff_gates").fetchone()[0], "fencing")
            self.assertEqual(server_beads.show("itest", bead_id)["assignee"], "sender")

    def test_two_concurrent_claims_never_take_the_same_bead(self):
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Only one", "-p", "1"])
        with self.as_stub(1):
            server_beads.stub("itest")
        results = []

        def take(index, actor):
            with self.as_stub(index):
                rows = server_beads.run_json("itest", ["ready", "--claim"], actor=actor)
            results.append(beads._first(rows))

        threads = [threading.Thread(target=take, args=(0, "a")), threading.Thread(target=take, args=(1, "b"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(sum(1 for row in results if row), 1)

    def test_delegation_attach_never_initializes_a_missing_database(self):
        with self.as_stub(0):
            with self.assertRaises(server_beads.NotEnrolled):
                server_beads.existing_stub("missing")
            self.assertFalse((server_beads.stub_path("missing") / ".beads").exists())
            task = server_beads.run("itest", ["create", "Already enrolled", "--silent"]).strip()
            self.assertEqual(server_beads.run_existing_json("itest", ["show", task])[0]["id"], task)

    def test_scanner_calls_never_create_a_missing_database(self):
        # vap-uusz: a .fleet.json typo used to bd init a junk database.
        with self.as_stub(0):
            for _ in range(2):
                with self.assertRaisesRegex(server_beads.NotFound, "beads-enroll"):
                    server_beads.claim("Itest_typo")
            self.assertFalse((server_beads.stub_path("Itest_typo") / ".beads").exists())
        shown = subprocess.run(["dolt", "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root",
                                "-p", "", "sql", "-q", "SHOW DATABASES", "-r", "csv"],
                               env=self.env, check=True, capture_output=True, text=True).stdout
        self.assertNotIn("itest_typo", shown.lower())

    def test_guarded_live_transfer_has_one_winner_and_fences_scanner(self):
        """Real Beads 1.3 server: dependencies, scanner claim, two writers, stale guard."""
        with self.as_stub(0):
            blocker = server_beads.run("itest", ["create", "Finish prerequisite", "--silent"]).strip()
            task = server_beads.run("itest", ["create", "Transfer candidate", "--silent"]).strip()
            server_beads.run("itest", ["dep", "add", task, blocker])
            self.assertNotIn(task, [row["id"] for row in server_beads.run_json("itest", ["ready"])])
            server_beads.run("itest", ["close", blocker])
            claimed = server_beads.claim("itest")
            self.assertEqual(claimed["id"], task)
            self.assertTrue(server_beads.heartbeat("itest", task))
        with self.as_stub(1):
            server_beads.stub("itest")
        stubs = [root / "server-itest" for root in self.roots]
        barrier = threading.Barrier(2)
        outcomes = []

        def transfer(index):
            actor = f"agent-{index}"
            barrier.wait()
            result = subprocess.run(
                [REAL_BD, "-C", str(stubs[index]), "--actor", actor, "update", task,
                 "--if-assignee", "fleet", "-a", actor],
                capture_output=True, text=True, timeout=30)
            outcomes.append((actor, result.returncode, result.stderr))

        threads = [threading.Thread(target=transfer, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(35)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(result[1] for result in outcomes), [0, 13], outcomes)
        winner = next(actor for actor, code, _ in outcomes if code == 0)
        with self.as_stub(0):
            self.assertEqual(server_beads.show("itest", task)["assignee"], winner)
            self.assertFalse(server_beads.heartbeat("itest", task))
            self.assertFalse(server_beads.release("itest", task, "stale scanner"))
            self.assertIsNone(server_beads.claim("itest"))
        stale = subprocess.run(
            [REAL_BD, "-C", str(stubs[0]), "--actor", "outsider", "update", task,
             "--if-assignee", "fleet", "-a", "outsider"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(stale.returncode, 13)
        with self.as_stub(0):
            self.assertEqual(server_beads.show("itest", task)["assignee"], winner)

    def test_guarded_transfer_existing_verifies_owner_and_rejects_stale_guard(self):
        with self.as_stub(0):
            task = server_beads.run("itest", ["create", "Guarded handoff", "--silent"]).strip()
            self.assertEqual(server_beads.run_existing_json("itest", ["update", task, "--claim"],
                                                            actor="sender")[0]["assignee"], "sender")
            self.assertTrue(server_beads.guarded_transfer_existing("itest", task, "sender", "receiver"))
            self.assertEqual(server_beads.show("itest", task)["assignee"], "receiver")
            self.assertFalse(server_beads.guarded_transfer_existing("itest", task, "sender", "other"))
            self.assertEqual(server_beads.show("itest", task)["assignee"], "receiver")

    @unittest.skipUnless(CLAIM_RECEIPTS, NO_CLAIM_RECEIPTS)
    def test_coordinator_sessions_share_blocker_aware_claim(self):
        with self.as_stub(0):
            blocker = server_beads.run("itest", ["create", "Active prerequisite", "--silent"]).strip()
            server_beads.run("itest", ["update", blocker, "--claim"], actor="fleet")
            blocked = server_beads.run("itest", ["create", "Blocked work", "-p", "0", "--silent"]).strip()
            server_beads.run("itest", ["dep", "add", blocked, blocker])
            task = server_beads.run("itest", ["create", "Shared task", "-p", "1", "--silent"]).strip()
            token_a, token_b = "shared-a-secret", "shared-b-secret"
            principals = tuple(vapula_config.CoordinationPrincipal(
                name, hashlib.sha256(token.encode()).hexdigest(), ("yalt/shared",),
                ("register", "beads:claim"), beads_actor=name)
                for name, token in (("alice", token_a), ("bob", token_b)))
            cfg = vapula_config.Config((), (), "x:y", 2,
                                        coordination=vapula_config.CoordinationConfig(True, 10, 30, principals))
            store_path = self.root / "coordination.db"
            store = Store(store_path)
            self.addCleanup(store.close)
            engine = MagicMock()
            engine.git.settings.return_value = {"beads": {"database": "itest"}}
            app = vapula_server.App(cfg, store, engine, wake=threading.Event(), ui_dir=None,
                                    resolve_coord_repo=lambda repo: repo)
            listeners = []
            listener_thread = threading.Thread(target=vapula_server.serve, args=(app, "127.0.0.1", 0),
                                               kwargs={"on_ready": listeners.append}, daemon=True)
            listener_thread.start()
            for _ in range(1000):
                if listeners:
                    break
                time.sleep(.001)
            self.assertTrue(listeners)
            self.addCleanup(listeners[0].server_close)
            self.addCleanup(listeners[0].shutdown)
            base = f"http://127.0.0.1:{listeners[0].server_port}"

            def call(method, path, token, body=None, *, current=app):
                headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                data = json.dumps(body).encode() if body is not None else None
                if current is not app:
                    status, _, response = current.handle(method, path, headers, data or b"")
                    return status, json.loads(response)
                request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(request, timeout=20) as response:
                        return response.status, json.load(response)
                except urllib.error.HTTPError as error:
                    try:
                        return error.code, json.load(error)
                    finally:
                        error.close()

            sessions = []
            for name, token in (("alice", token_a), ("bob", token_b)):
                status, issued = call("POST", "/api/v1/coordination/sessions", token, {
                    "schemaVersion": 1, "instanceId": name, "runtime": "opencode",
                    "repository": "yalt/shared", "model": {}, "capabilities": {}})
                self.assertEqual(status, 201)
                sessions.append(issued["sessionToken"])
            for token in sessions:
                status, ready = call("GET", "/api/v1/coordination/beads/ready?repository=yalt/shared", token)
                self.assertEqual(status, 200)
                self.assertIn(task, [row["beadId"] for row in ready["beads"]])
                self.assertNotIn(blocked, [row["beadId"] for row in ready["beads"]])
            barrier = threading.Barrier(2)
            results = []

            def claim(token, ref):
                barrier.wait()
                results.append((token, ref, call("POST", "/api/v1/coordination/beads/claim", token,
                                                 {"repository": "yalt/shared", "clientRef": ref})))

            workers = [threading.Thread(target=claim, args=(token, f"claim-{index}"))
                       for index, token in enumerate(sessions)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(35)
                self.assertFalse(worker.is_alive())
            self.assertEqual([result[2][0] for result in results], [200, 200])
            self.assertEqual(sum(result[2][1]["bead"] is not None for result in results), 1)
            owner_token, owner_ref, (_, claimed) = next(result for result in results if result[2][1]["bead"])
            self.assertEqual(claimed["bead"]["beadId"], task)
            other_token = next(token for token in sessions if token != owner_token)
            for token in sessions:
                status, visible = call("GET", f"/api/v1/coordination/beads/{task}?repository=yalt/shared", token)
                self.assertEqual(status, 200)
                self.assertEqual(visible["bead"]["assignee"], claimed["bead"]["assignee"])
            self.assertEqual(server_beads.show("itest", task)["assignee"], claimed["bead"]["assignee"])
            reopened = Store(store_path)
            self.addCleanup(reopened.close)
            restarted_app = vapula_server.App(cfg, reopened, engine, wake=threading.Event(), ui_dir=None,
                                              resolve_coord_repo=lambda repo: repo)
            self.assertEqual(call("POST", "/api/v1/coordination/beads/claim", owner_token,
                                  {"repository": "yalt/shared", "clientRef": owner_ref},
                                  current=restarted_app)[1]["bead"]["beadId"], task)
            self.assertEqual(call("POST", f"/api/v1/coordination/beads/{task}/heartbeat", owner_token,
                                  {"repository": "yalt/shared"})[0], 200)
            self.assertEqual(call("POST", f"/api/v1/coordination/beads/{task}/heartbeat", other_token,
                                  {"repository": "yalt/shared"})[1]["code"], "BEAD_NOT_HELD")
            self.assertIsNone(server_beads.show("itest", blocked).get("assignee"))

            # The Beads receipt ties a committed claim with a lost HTTP reply
            # to its exact reservation after restart.
            committed_task = server_beads.run("itest", ["create", "Lost reply task", "--silent"]).strip()
            original_run = server_beads.run_existing

            def commit_then_lose(database, args, **kwargs):
                original_run(database, args, **kwargs)
                raise TimeoutError("response lost after commit")

            with patch("vapula.server.server_beads.run_existing", side_effect=commit_then_lose):
                status, failed = call("POST", "/api/v1/coordination/beads/claim", owner_token,
                                      {"repository": "yalt/shared", "clientRef": "committed-lost"})
            self.assertEqual((status, failed["code"]), (503, "CLAIM_UNCERTAIN"))
            self.assertEqual(server_beads.show("itest", committed_task)["assignee"],
                             claimed["bead"]["assignee"])
            restarted = Store(store_path)
            self.addCleanup(restarted.close)
            report = coordclaims.inspect(store_path, claimed["bead"]["assignee"], "committed-lost", "itest")
            self.assertEqual(report["outcome"], "pending")
            self.assertTrue(report["receiptMatches"])
            self.assertEqual(report["requestReceipt"]["issue_id"], committed_task)
            self.assertIn(committed_task, [row["beadId"] for row in report["heldBeads"]])
            self.assertEqual(restarted.coordination_claim(claimed["bead"]["assignee"],
                                                          "committed-lost")["state"], "pending")

            # An unrelated direct client can make the same apparent ownership
            # change after an attempt that did not commit. Recovery must treat
            # this indistinguishable history as uncertain too.
            other_name = "bob" if claimed["bead"]["assignee"] == "alice" else "alice"
            other_ref = "uncommitted-lost"
            other_task = server_beads.run("itest", ["create", "Other client task", "--silent"]).strip()
            with patch("vapula.server.server_beads.run_existing", side_effect=TimeoutError):
                status, failed = call("POST", "/api/v1/coordination/beads/claim", other_token,
                                      {"repository": "yalt/shared", "clientRef": other_ref})
            self.assertEqual((status, failed["code"]), (503, "CLAIM_UNCERTAIN"))
            self.assertEqual(server_beads.run_existing_json("itest", ["ready", "--claim"],
                                                             actor=other_name)[0]["id"], other_task)
            report = coordclaims.inspect(store_path, other_name, other_ref, "itest")
            self.assertEqual(report["outcome"], "pending")
            self.assertNotIn("requestReceipt", report)
            self.assertIn(other_task, [row["beadId"] for row in report["heldBeads"]])
            self.assertEqual(restarted.coordination_claim(other_name, other_ref)["state"], "pending")
            restarted_app = vapula_server.App(cfg, restarted, engine, wake=threading.Event(), ui_dir=None,
                                              resolve_coord_repo=lambda repo: repo)
            status, recovered = call("POST", "/api/v1/coordination/beads/claim", owner_token,
                                     {"repository": "yalt/shared", "clientRef": "committed-lost"},
                                     current=restarted_app)
            self.assertEqual(status, 200)
            self.assertEqual(recovered["bead"]["beadId"], committed_task)
            self.assertFalse(recovered["created"])
            self.assertEqual(restarted.coordination_claim(claimed["bead"]["assignee"],
                                                          "committed-lost")["state"], "claimed")
            for ref in (other_ref, "fresh-ref"):
                status, failed = call("POST", "/api/v1/coordination/beads/claim", other_token,
                                      {"repository": "yalt/shared", "clientRef": ref},
                                      current=restarted_app)
                self.assertEqual((status, failed["code"]), (409, "CLAIM_UNCERTAIN"))
            self.assertEqual(server_beads.show("itest", other_task)["assignee"], other_name)

    def test_a_claim_skips_an_epic_for_the_task_behind_it(self):
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Big epic", "-p", "0", "-t", "epic"])
            server_beads.run("itest", ["create", "Small task", "-p", "2", "-t", "task"])
            claimed = server_beads.claim("itest")
        self.assertEqual(claimed["title"], "Small task")

    def test_marked_intake_claims_only_handed_off_beads(self):
        """beads.intake "marked" (vap-nwzg.3): a fleet or agent:<id> label, or an open marked ancestor."""
        def create(title, *args):
            return server_beads.run("itest", ["create", title, "-p", "1", "--silent", *args]).strip()

        with self.as_stub(0):
            local = create("Kept for run-beads")
            lookalike = create("Lookalike label", "-l", "fleetish")
            early = create("Child filed before the epic was handed off")
            epic = create("Handed-off epic", "-t", "epic")
            server_beads.run("itest", ["update", early, "--parent", epic])
            server_beads.run("itest", ["label", "add", epic, "fleet"])
            pinned = create("Pinned", "-l", "agent:forge")
            taken = [server_beads.claim("itest", marked=True) for _ in range(3)]
            everything = server_beads.claim("itest")
        self.assertEqual([row and row["id"] for row in taken], [pinned, early, None])
        self.assertIn(everything["id"], {local, lookalike})  # "all" still takes the rest

    def test_a_lease_is_shared_by_every_client_of_the_server(self):
        # vap-ek2: the lease row lives in the server's dolt_ignore'd leases
        # table, so any fleet stub can keep a claim another stub took alive.
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Held", "-p", "1"])
            claimed = server_beads.claim("itest")
        with self.as_stub(1):
            self.assertTrue(server_beads.heartbeat("itest", claimed["id"]))
            with self.assertRaises(subprocess.CalledProcessError):
                server_beads.run("itest", ["heartbeat", claimed["id"]], actor="someone-else")

    def test_heartbeat_fails_once_the_claim_is_handed_back(self):
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Held", "-p", "1"])
            claimed = server_beads.claim("itest")
            self.assertTrue(server_beads.release("itest", claimed["id"], "done"))
            self.assertFalse(server_beads.heartbeat("itest", claimed["id"]))

    def commits(self):
        return subprocess.run(
            ["dolt", "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root", "-p", "",
             "--use-db", "itest", "sql", "-r", "csv", "-q", "select count(*) from dolt_log"],
            env=self.env, check=True, capture_output=True, text=True).stdout

    def test_a_second_stub_attaches_to_an_existing_database_without_writing(self):
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Made by the first stub", "-p", "1"])
        before = self.commits()
        with self.as_stub(1):
            listed = server_beads.run_json("itest", ["list"])
            meta = json.loads((server_beads.stub_path("itest") / ".beads" / "metadata.json").read_text())
        self.assertEqual([row["title"] for row in listed], ["Made by the first stub"])
        self.assertEqual(meta["dolt_database"], "itest")
        self.assertEqual(self.commits(), before)

    def test_a_memory_written_through_one_stub_is_read_through_the_other(self):
        with self.as_stub(0):
            server_beads.remember("itest", "fleet-itest-1-1", "tests run with unittest")
        with self.as_stub(1):
            self.assertIn("tests run with unittest", server_beads.memories("itest"))



@unittest.skipUnless(REAL and _lan_address(), "real dolt, bd, git and a LAN address required")
class RealPasswordServerTests(_RealServerCase):
    """A password user at a LAN address, as on devhost. bd only rewrites a
    loopback stub's port file itself, so the warning needs a real address."""

    LISTEN, HOST = "0.0.0.0", _lan_address()
    ENROLL = False  # enrolled by the password user below

    def test_a_password_user_enrolls_through_the_credentials_file_and_attaches_with_no_warning(self):
        subprocess.run(["dolt", "--host", "127.0.0.1", "--port", str(self.port), "--no-tls", "-u", "root",
                        "-p", "", "sql", "-q",
                        "CREATE USER 'beads'@'%' IDENTIFIED BY 'pw-1'; GRANT ALL ON *.* TO 'beads'@'%';"],
                       env=self.env, check=True, capture_output=True)
        credentials = self.root / "credentials"
        credentials.write_text(f"[{self.HOST}:{self.port}]\npassword = pw-1\n")
        credentials.chmod(0o600)
        environ = {key: value for key, value in os.environ.items() if key != "BEADS_DOLT_PASSWORD"}
        environ["BEADS_CREDENTIALS_FILE"] = str(credentials)
        with patch.dict(os.environ, environ, clear=True), patch.object(server_beads, "USER", "beads"), \
                self.as_stub(0):
            self.assertEqual(self._ensure("itest"), "created")
            server_beads.run("itest", ["create", "Through the credentials file", "-p", "1"])
            stub = server_beads.stub_path("itest")
            for _ in range(2):
                listed = subprocess.run([beads.BD_BIN, "-C", str(stub), "list", "--json"],
                                        capture_output=True, text=True, check=True)
                self.assertNotIn("deprecated", listed.stderr)
        self.assertIn("Through the credentials file", listed.stdout)


class AgentPinTests(unittest.TestCase):
    """agent:<id> pins (vap-nwzg.2): a bead's own label, else its nearest ancestor's."""

    def pinned(self, rows, bead_id):
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)) as show:
            return server_beads.pinned_agent("vap", bead_id), show.call_count

    def test_agent_label(self):
        self.assertEqual(server_beads.agent_label(["size:l", "agent:forge", "agent:other"]), "forge")
        for labels in (None, [], ["agent:"], ["tier:local"], [None, 3]):
            with self.subTest(labels=labels):
                self.assertIsNone(server_beads.agent_label(labels))

    def test_a_beads_own_pin_wins_over_its_epics(self):
        rows = {"vap-1.2": {"id": "vap-1.2", "labels": ["agent:clio"], "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["agent:forge"]}}
        self.assertEqual(self.pinned(rows, "vap-1.2"), ("clio", 1))

    def test_a_child_inherits_the_nearest_ancestors_pin(self):
        rows = {"vap-1.2.1": {"id": "vap-1.2.1", "labels": [], "parent": "vap-1.2"},
                "vap-1.2": {"id": "vap-1.2", "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["agent:forge"]}}
        self.assertEqual(self.pinned(rows, "vap-1.2.1"), ("forge", 3))

    def test_no_pin_or_a_cycle_is_none(self):
        self.assertEqual(self.pinned({"vap-1": {"id": "vap-1", "labels": ["size:l"]}}, "vap-1"), (None, 1))
        cycle = {"a": {"id": "a", "parent": "b"}, "b": {"id": "b", "parent": "a"}}
        self.assertEqual(self.pinned(cycle, "a"), (None, 2))

    def test_an_unreadable_bead_or_a_too_deep_chain_raises_rather_than_unpin(self):
        with self.assertRaisesRegex(RuntimeError, "cannot read vap-gone"):
            self.pinned({"vap-2": {"id": "vap-2", "parent": "vap-gone"}}, "vap-2")
        chain = {f"b{i}": {"id": f"b{i}", "parent": f"b{i + 1}"} for i in range(20)}
        with self.assertRaisesRegex(RuntimeError, "more than 8 parents"):
            self.pinned(chain, "b0")


class UsageOverrideTests(unittest.TestCase):
    """usage:past-gate / usage:gated (vap-a2dx.6): a project's override of its agent's usage gate."""

    def override(self, rows, bead_id):
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)) as show, \
                patch("builtins.print") as printed:
            return server_beads.usage_override("vap", bead_id), show.call_count, printed

    def test_label_reading(self):
        self.assertEqual(server_beads.override_label(["size:l", "usage:past-gate"]), "past-gate")
        self.assertEqual(server_beads.override_label(["usage:gated"]), "gated")
        self.assertEqual(server_beads.override_label(["usage:gated", "usage:past-gate"]), "gated")
        for labels in (None, [], ["usage:"], ["usage:other"], [None, 3]):
            with self.subTest(labels=labels):
                self.assertIsNone(server_beads.override_label(labels))

    def test_the_nearest_override_wins_over_the_epics(self):
        rows = {"vap-1.2.1": {"id": "vap-1.2.1", "parent": "vap-1.2"},
                "vap-1.2": {"id": "vap-1.2", "labels": ["usage:gated"], "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["agent:forge", "usage:past-gate"]}}
        self.assertEqual(self.override(rows, "vap-1.2.1")[:2], ("gated", 2))
        rows["vap-1.2"]["labels"] = []
        self.assertEqual(self.override(rows, "vap-1.2.1")[:2], ("past-gate", 3))

    def test_both_on_one_bead_is_gated_and_said_not_an_error(self):
        rows = {"vap-1": {"id": "vap-1", "labels": ["usage:past-gate", "usage:gated"]}}
        found, _, printed = self.override(rows, "vap-1")
        self.assertEqual(found, "gated")
        self.assertIn("both usage:past-gate and usage:gated", str(printed.call_args))

    def test_none_and_cycles_and_deep_chains_are_no_override(self):
        self.assertEqual(self.override({"vap-1": {"id": "vap-1"}}, "vap-1")[:2], (None, 1))
        cycle = {"a": {"id": "a", "parent": "b"}, "b": {"id": "b", "parent": "a"}}
        self.assertEqual(self.override(cycle, "a")[:2], (None, 2))
        chain = {f"b{i}": {"id": f"b{i}", "parent": f"b{i + 1}"} for i in range(20)}
        self.assertEqual(self.override(chain, "b0")[:2], (None, server_beads.PIN_DEPTH))

    def test_an_unreadable_bead_raises_rather_than_guess(self):
        with self.assertRaisesRegex(RuntimeError, "cannot read vap-gone"):
            self.override({"vap-2": {"id": "vap-2", "parent": "vap-gone"}}, "vap-2")

    def test_a_shared_cache_reads_each_bead_once(self):
        rows = {"vap-1.1": {"id": "vap-1.1", "parent": "vap-1"}, "vap-1.2": {"id": "vap-1.2", "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["usage:gated"]}}
        cache = {}
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)) as show:
            self.assertEqual(server_beads.usage_override("vap", "vap-1.1", rows=cache), "gated")
            self.assertEqual(server_beads.usage_override("vap", "vap-1.2", rows=cache), "gated")
        self.assertEqual(show.call_count, 3)

    def handoff(self, rows, bead_id):
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)) as show:
            return server_beads.handoff("vap", bead_id), show.call_count

    def test_one_walk_finds_the_pin_and_the_override(self):
        rows = {"vap-1.2": {"id": "vap-1.2", "labels": ["usage:gated"], "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["agent:forge", "usage:past-gate"]}}
        self.assertEqual(self.handoff(rows, "vap-1.2"), ((("agent", "forge"), "gated"), 2))
        rows["vap-1.2"]["labels"] = ["agent:clio"]
        self.assertEqual(self.handoff(rows, "vap-1.2"), ((("agent", "clio"), "past-gate"), 2))
        rows["vap-1.2"]["labels"] = ["agent:clio", "usage:past-gate"]
        self.assertEqual(self.handoff(rows, "vap-1.2"), ((("agent", "clio"), "past-gate"), 1))

    def test_the_walk_keeps_the_pin_rules(self):
        self.assertEqual(self.handoff({"vap-1": {"id": "vap-1"}}, "vap-1"), ((None, None), 1))
        rows = {"vap-1.1": {"id": "vap-1.1", "labels": ["team:reporting"], "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["usage:gated"]}}
        self.assertEqual(self.handoff(rows, "vap-1.1"), ((("team", "reporting"), None), 1))
        chain = {f"b{i}": {"id": f"b{i}", "parent": f"b{i + 1}"} for i in range(20)}
        with self.assertRaisesRegex(RuntimeError, "more than 8 parents"):
            self.handoff(chain, "b0")
        chain["b0"]["labels"] = ["agent:forge"]
        self.assertEqual(self.handoff(chain, "b0"), ((("agent", "forge"), None), server_beads.PIN_DEPTH))
        with self.assertRaises(server_beads.MarkConflict):
            self.handoff({"vap-1": {"id": "vap-1", "labels": ["agent:a", "team:b"]}}, "vap-1")


class ProjectRunLabelTests(ServerBeadsTestCase):
    def test_plan_pending_and_held_beads_are_never_claimed(self):
        for label in ("plan:pending", "fleet:held"):
            self.assertIn(label, server_beads.EXCLUDED_LABELS)

    def test_metadata_is_set_and_unset_as_fleet(self):
        fake = self.bd()
        server_beads.set_metadata("vap", "vap-1", fleet_usage_wait_until="2026-11-02T20:00:00+00:00",
                                  fleet_usage_wait_provider="claude")
        args = fake.calls[-1][0]
        self.assertEqual(args[args.index("--actor") + 1], "fleet")
        self.assertEqual(args[args.index("update"):args.index("update") + 2], ["update", "vap-1"])
        self.assertIn("fleet_usage_wait_until=2026-11-02T20:00:00+00:00", args)
        self.assertIn("fleet_usage_wait_provider=claude", args)
        self.assertEqual(args.count("--set-metadata"), 2)
        server_beads.unset_metadata("vap", "vap-1", ["fleet_usage_wait_until", "fleet_usage_wait_provider"])
        args = fake.calls[-1][0]
        self.assertEqual(args.count("--unset-metadata"), 2)
        self.assertIn("fleet_usage_wait_provider", args)


class FinishedEpicTests(unittest.TestCase):
    """vap-0kjv: a fleet epic whose children are all closed is closed, without the fleet's phase labels."""

    EPICS = [{"id": "m3", "issue_type": "epic", "status": "open", "labels": ["agent:codex", "usage:past-gate"]},
             {"id": "m4", "issue_type": "epic", "status": "open", "labels": ["agent:codex"]},
             {"id": "empty", "issue_type": "epic", "status": "open", "labels": ["fleet"]},
             {"id": "held", "issue_type": "epic", "status": "open", "labels": ["agent:codex", "human"]}]
    CHILDREN = {"m3": [{"id": "m3.1", "status": "closed"}, {"id": "m3.2", "status": "closed"}],
                "m4": [{"id": "m4.1", "status": "closed"}, {"id": "m4.2", "status": "open"}],
                "empty": [],
                "held": [{"id": "held.1", "status": "closed"}]}

    def listed(self, database, args, actor=None):
        if args[:3] == ["list", "--type", "epic"]:
            self.assertEqual(args, ["list", "--type", "epic", "--status", "open", "--label-regex",
                                    server_beads.MARK_REGEX, "--limit", "0"])
            return self.EPICS
        self.assertEqual(args[:3], ["list", "--all", "--parent"])
        return self.CHILDREN.get(args[3], [])

    def test_only_an_epic_with_every_child_closed_is_finished(self):
        with patch.object(server_beads, "run_json", side_effect=self.listed):
            found = server_beads.finished_epics("vap")
        self.assertEqual([(epic["id"], [c["id"] for c in children]) for epic, children in found],
                         [("m3", ["m3.1", "m3.2"])])

    def test_a_deferred_or_blocked_child_keeps_the_epic_open(self):
        for state in ("deferred", "blocked", "in_progress"):
            with self.subTest(state=state):
                self.CHILDREN = {**FinishedEpicTests.CHILDREN, "m3": [{"id": "m3.1", "status": "closed"},
                                                                     {"id": "m3.2", "status": state}]}
                with patch.object(server_beads, "run_json", side_effect=self.listed):
                    self.assertEqual(server_beads.finished_epics("vap"), [])

    def test_an_open_grandchild_keeps_the_epic_open(self):
        # vap-j3gt: m3.1 merged and closed, but its worker filed m3.1.1 under it. bd itself
        # would close m3 with the grandchild open.
        for state, finished in (("open", []), ("in_progress", []), ("closed", ["m3"])):
            with self.subTest(state=state):
                self.CHILDREN = {**FinishedEpicTests.CHILDREN, "m3.1": [{"id": "m3.1.1", "status": state}]}
                with patch.object(server_beads, "run_json", side_effect=self.listed):
                    self.assertEqual([epic["id"] for epic, _ in server_beads.finished_epics("vap")], finished)

    def test_epic_of_is_the_nearest_epic_above_a_bead(self):
        rows = {"e": {"id": "e", "issue_type": "epic"}, "e.1": {"id": "e.1", "parent": "e", "issue_type": "task"},
                "e.1.1": {"id": "e.1.1", "parent": "e.1"}, "t": {"id": "t"}, "loop": {"id": "loop", "parent": "loop"}}
        with patch.object(server_beads, "show", side_effect=lambda database, bead_id: rows.get(bead_id)):
            self.assertEqual(server_beads.epic_of("vap", rows["e.1.1"])["id"], "e")
            self.assertEqual(server_beads.epic_of("vap", rows["e.1"])["id"], "e")
            for alone in ("e", "t", "loop"):
                self.assertIsNone(server_beads.epic_of("vap", rows[alone]))
            self.assertIsNone(server_beads.epic_of("vap", {"id": "x", "parent": "gone"}))

    def test_dependent_epics_are_the_open_epics_an_epic_blocks(self):
        # vap-vi32: M2 waits for M1, so M2's scope is not a gap in M1.
        rows = [{"id": "m2", "issue_type": "epic", "status": "open", "dependency_type": "blocks"},
                {"id": "m1.1", "issue_type": "task", "status": "open", "dependency_type": "parent-child"},
                {"id": "done", "issue_type": "epic", "status": "closed", "dependency_type": "blocks"},
                {"id": "seen", "issue_type": "epic", "status": "open", "dependency_type": "related"}]
        with patch.object(server_beads, "run_json", return_value=rows) as run_json:
            self.assertEqual([row["id"] for row in server_beads.dependent_epics("vap", "m1")], ["m2"])
        run_json.assert_called_once_with("vap", ["dep", "list", "m1", "--direction", "up"])

    def test_open_descendants_walks_every_level(self):
        tree = {"e": [{"id": "e.1", "status": "closed"}, {"id": "e.2", "status": "open"}],
                "e.1": [{"id": "e.1.1", "status": "closed"}], "e.1.1": [{"id": "e.1.1.1", "status": "blocked"}]}
        with patch.object(server_beads, "run_json", side_effect=lambda database, args: tree.get(args[3], [])):
            self.assertEqual(sorted(server_beads.open_descendants("vap", "e")), ["e.1.1.1", "e.2"])

    def test_closing_strips_phase_labels_keeps_the_pin_and_names_the_children(self):
        calls = []
        epic = {"id": "m3", "labels": ["agent:codex", "usage:past-gate", "usage:past-gate:codex", "fleet:ask",
                                       "plan:pending", "assumed"]}
        with patch.object(server_beads, "run", side_effect=lambda database, args, actor=None: calls.append(args)):
            server_beads.close_finished_epic("vap", epic, self.CHILDREN["m3"])
        self.assertEqual(calls[0], ["update", "m3", "--remove-label", "usage:past-gate",
                                    "--remove-label", "usage:past-gate:codex", "--remove-label", "fleet:ask",
                                    "--remove-label", "plan:pending"])
        self.assertEqual(calls[1][:2], ["close", "m3"])
        self.assertIn("All 2 children closed: m3.1, m3.2", calls[1])

    def test_a_long_reason_is_cut_at_a_child(self):
        calls = []
        children = [{"id": f"vap-{n:04d}", "status": "closed"} for n in range(300)]
        with patch.object(server_beads, "run", side_effect=lambda database, args, actor=None: calls.append(args)):
            server_beads.close_finished_epic("vap", {"id": "m3", "labels": []}, children)
        reason = calls[0][calls[0].index("--reason") + 1]
        self.assertLessEqual(len(reason), server_beads.EPIC_REASON_LIMIT)
        self.assertTrue(reason.startswith("All 300 children closed: vap-0000, ") and reason.endswith(", ..."))


class TeamChildrenTests(unittest.TestCase):
    """claim_team_children (vap-nwzg.6.4): a team epic's children, blocked ones too, claimed up front."""

    @staticmethod
    def child(bead_id, *after, **fields):
        deps = [{"issue_id": bead_id, "depends_on_id": "vap-e", "type": "parent-child"}]
        deps += [{"issue_id": bead_id, "depends_on_id": other, "type": "blocks"} for other in after]
        return {"id": bead_id, "status": "open", "issue_type": "task", "labels": ["team:reporting"],
                "dependencies": deps, **fields}

    def claim(self, rows, statuses=None, taken_elsewhere=()):
        claimed = []

        def run(database, args, actor=None):
            self.assertEqual((args[0], args[2], actor), ("update", "--claim", "fleet"))
            if args[1] in taken_elsewhere:
                raise subprocess.CalledProcessError(1, "bd")
            claimed.append(args[1])

        with patch.object(server_beads, "run_json", return_value=rows) as listed, \
                patch.object(server_beads, "run", side_effect=run), \
                patch.object(server_beads, "show", side_effect=lambda database, i: {"id": i, "full": True}), \
                patch.object(server_beads, "status", side_effect=lambda database, i: (statuses or {}).get(i, "open")):
            taken = server_beads.claim_team_children("vap", "vap-e", "reporting")
        self.assertEqual(listed.call_args.args[1],
                         ["list", "--parent", "vap-e", "--status", "open,in_progress", "--limit", "0"])
        return claimed, taken

    def test_blocked_children_are_claimed_with_what_they_wait_on(self):
        rows = [self.child("vap-e.1"), self.child("vap-e.2", "vap-e.1"), self.child("vap-e.3", "vap-e.2", "vap-x")]
        claimed, taken = self.claim(rows, statuses={"vap-x": "closed"})
        self.assertEqual(claimed, ["vap-e.1", "vap-e.2", "vap-e.3"])
        self.assertEqual([(t["id"], t["blocked_by"], t["full"]) for t in taken],
                         [("vap-e.1", [], True), ("vap-e.2", ["vap-e.1"], True), ("vap-e.3", ["vap-e.2"], True)])

    def test_open_work_outside_the_epic_holds_a_child_and_everything_after_it(self):
        rows = [self.child("vap-e.1", "vap-x"), self.child("vap-e.2", "vap-e.1"), self.child("vap-e.3")]
        self.assertEqual(self.claim(rows)[0], ["vap-e.3"])

    def test_a_sibling_the_fleet_already_holds_counts_as_taken(self):
        rows = [self.child("vap-e.1", status="in_progress", assignee="fleet"), self.child("vap-e.2", "vap-e.1"),
                self.child("vap-e.3", status="in_progress", assignee="someone"), self.child("vap-e.4", "vap-e.3")]
        self.assertEqual(self.claim(rows)[0], ["vap-e.2"])

    # vap-jwbi: since vap-ga1b a discovery is a direct child of the epic, blocked by its source.

    def discovery(self, bead_id, source):
        return self.child(bead_id, source, labels=["tier:local"],
                          metadata={server_beads.DISCOVERED_FROM_KEY: source})

    def test_a_discovery_waits_for_a_source_one_agent_is_still_working(self):
        # Only a worker of the fleet's files discoveries, so under a team epic the source is a
        # child pinned to an agent: the fleet holds it, but the team's job does not work it.
        rows = [self.child("vap-e.1", status="in_progress", assignee="fleet", labels=["agent:forge"]),
                self.discovery("vap-e.4", "vap-e.1"), self.child("vap-e.5", "vap-e.4"), self.child("vap-e.6")]
        self.assertEqual(self.claim(rows)[0], ["vap-e.6"])

    def test_a_sibling_another_team_holds_is_not_taken_work(self):
        rows = [self.child("vap-e.1", status="in_progress", assignee="fleet", labels=["team:other"]),
                self.child("vap-e.2", "vap-e.1")]
        self.assertEqual(self.claim(rows)[0], [])

    def test_a_discovery_whose_source_the_team_holds_is_claimed_with_what_it_waits_on(self):
        rows = [self.child("vap-e.1", status="in_progress", assignee="fleet"), self.discovery("vap-e.4", "vap-e.1")]
        claimed, taken = self.claim(rows)
        self.assertEqual((claimed, taken[0]["blocked_by"]), (["vap-e.4"], ["vap-e.1"]))

    def test_a_discovery_whose_source_failed_or_was_closed(self):
        failed = self.child("vap-e.1", labels=["team:reporting", "fleet:failed"])
        self.assertEqual(self.claim([failed, self.discovery("vap-e.4", "vap-e.1")])[0], [])
        claimed, taken = self.claim([self.discovery("vap-e.4", "vap-e.1")], statuses={"vap-e.1": "closed"})
        self.assertEqual((claimed, taken[0]["blocked_by"]), (["vap-e.4"], []))

    def test_children_not_for_this_team_are_left_alone(self):
        rows = [self.child("vap-e.1", labels=["agent:forge"]), self.child("vap-e.2", labels=["team:other"]),
                self.child("vap-e.3", labels=["human"]), self.child("vap-e.4", assignee="someone"),
                self.child("vap-e.5", issue_type="epic"), self.child("vap-e.6", labels=[]),
                self.child("vap-e.7", metadata={server_beads.BLOCKED_BY_KEY: "ail-1"})]
        self.assertEqual(self.claim(rows)[0], ["vap-e.6"])

    def test_a_child_claimed_elsewhere_first_is_skipped(self):
        claimed, taken = self.claim([self.child("vap-e.1"), self.child("vap-e.2")], taken_elsewhere={"vap-e.1"})
        self.assertEqual(([t["id"] for t in taken]), ["vap-e.2"])

    def test_blockers_of_reads_list_and_show_shapes(self):
        row = {"id": "a", "dependencies": [
            {"depends_on_id": "b", "type": "blocks"}, {"id": "c", "dependency_type": "blocks"},
            {"id": "e", "dependency_type": "parent-child"}, {"depends_on_id": "r", "type": "related"}, "junk"]}
        self.assertEqual(server_beads.blockers_of(row), ["b", "c"])


class TeamMarkTests(unittest.TestCase):
    """team:<name> marks and bd kv rosters (vap-nwzg.6)."""

    def mark(self, rows, bead_id):
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)):
            return server_beads.handoff_mark("vap", bead_id)

    def test_team_label(self):
        self.assertEqual(server_beads.team_label(["size:l", "team:reporting", "team:other"]), "reporting")
        for labels in (None, [], ["team:"], ["teamwork"], [None, 3]):
            with self.subTest(labels=labels):
                self.assertIsNone(server_beads.team_label(labels))

    def test_the_nearest_mark_wins_whichever_kind_it_is(self):
        rows = {"vap-1.2": {"id": "vap-1.2", "labels": ["team:reporting"], "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["agent:forge"]},
                "vap-3.1": {"id": "vap-3.1", "parent": "vap-3"},
                "vap-3": {"id": "vap-3", "labels": ["team:reporting"]}}
        self.assertEqual(self.mark(rows, "vap-1.2"), ("team", "reporting"))
        self.assertEqual(self.mark(rows, "vap-3.1"), ("team", "reporting"))
        rows["vap-1.2"]["labels"] = []
        self.assertEqual(self.mark(rows, "vap-1.2"), ("agent", "forge"))

    def test_a_team_mark_is_not_an_agent_pin(self):
        rows = {"vap-1": {"id": "vap-1", "labels": ["team:reporting"]}}
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)):
            self.assertIsNone(server_beads.pinned_agent("vap", "vap-1"))

    def test_both_kinds_on_one_bead_is_a_conflict(self):
        rows = {"vap-1.1": {"id": "vap-1.1", "parent": "vap-1"},
                "vap-1": {"id": "vap-1", "labels": ["agent:forge", "team:reporting"]}}
        with self.assertRaisesRegex(server_beads.MarkConflict, "vap-1 is labelled both agent:forge and team:reporting"):
            self.mark(rows, "vap-1.1")
        with patch.object(server_beads, "show", side_effect=lambda database, i: rows.get(i)), \
                self.assertRaises(server_beads.MarkConflict):
            server_beads.pinned_agent("vap", "vap-1")

    ROSTER = {"lead": "nova", "builders": ["forge", "vector"], "piece_reviewer": "clio",
              "final_reviewer": "nova", "max_parallel": 2}
    AGENTS = {"nova", "forge", "vector", "clio"}

    def roster(self, stored, name="reporting"):
        with patch.object(server_beads, "run_json", return_value=stored) as run_json:
            result = server_beads.team_roster("vap", name, self.AGENTS)
        self.assertEqual(run_json.call_args.args, ("vap", ["kv", "list"]))
        return result

    def test_a_stored_roster_comes_back_as_messenger_team_json(self):
        stored = {"schema_version": 1, "team.reporting": json.dumps(self.ROSTER), "team.other": "x"}
        self.assertEqual(self.roster(stored), self.ROSTER)

    def test_no_stored_roster_is_none(self):
        self.assertIsNone(self.roster({"schema_version": 1}))
        self.assertIsNone(self.roster([]))  # bd prints nothing for an empty store

    def test_a_bad_roster_raises_naming_the_field(self):
        for value, said in (("not json", "team.reporting is not a valid team"),
                            (json.dumps({**self.ROSTER, "lead": "ghost"}), "team.reporting.lead"),
                            (json.dumps({**self.ROSTER, "max_parallel": 0}), "team.reporting.max_parallel"),
                            (json.dumps({"lead": "nova"}), "team.reporting")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, said):
                self.roster({"team.reporting": value})

    def test_a_bad_team_name_is_refused_before_bd_runs(self):
        for name in ("Reporting", "9x", "a b", "a" * 33, "../x"):
            with self.subTest(name=name), patch.object(server_beads, "run_json") as run_json, \
                    self.assertRaisesRegex(ValueError, "team name"):
                server_beads.team_roster("vap", name, self.AGENTS)
            run_json.assert_not_called()


if __name__ == "__main__":
    unittest.main()
