"""Tests for the shared beads server client. Every server bd call goes through it."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import beads, server_beads


class FakeBd:
    """Records bd commands; answers by subcommand; can refuse some."""

    VERBS = ("init", "config", "ready", "show", "note", "close", "unclaim", "label",
             "remember", "memories", "update", "heartbeat")

    def __init__(self, answers=None, fail=()):
        self.calls, self.answers, self.fail = [], answers or {}, set(fail)

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        verb = next(word for word in command if word in self.VERBS)
        if verb == "init":
            # Real bd leaves a half-made .beads behind even when init fails.
            beads_dir = Path(kwargs["cwd"]) / ".beads"
            (beads_dir / "dolt").mkdir(parents=True, exist_ok=True)
            if verb not in self.fail:
                (beads_dir / "metadata.json").write_text("{}")
        if verb in self.fail:
            raise subprocess.CalledProcessError(1, command, stderr="refused")
        return subprocess.CompletedProcess(command, 0, stdout=self.answers.get(verb, ""), stderr="")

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
        reachable = patch.object(server_beads, "reachable", return_value=True)
        self.reachable = reachable.start()
        self.addCleanup(reachable.stop)

    def bd(self, **kwargs):
        fake = FakeBd(**kwargs)
        patcher = patch.object(server_beads.subprocess, "run", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake


class StubTests(ServerBeadsTestCase):
    def test_stub_is_initialised_once_in_external_server_mode(self):
        fake = self.bd(answers={"memories": "m\n"})
        server_beads.memories("vap")
        server_beads.memories("vap")

        init = fake.commands("init")
        self.assertEqual(len(init), 1)
        args = init[0]
        for flag, value in (("--server-host", server_beads.HOST), ("--server-port", "3307"),
                            ("--server-user", "beads"), ("--prefix", "vap"), ("--database", "vap")):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertIn("--server", args)
        self.assertIn("--external", args)
        self.assertEqual(server_beads.stub_path("vap"), Path(self.temp.name) / "server-vap")
        # A stub must never auto-start a private Dolt server when devhost's is down.
        self.assertEqual(fake.commands("config")[0][-3:], ["set", "dolt.auto-start", "false"])

    def test_a_failed_init_leaves_no_half_made_stub(self):
        self.bd(fail=("init",))
        with self.assertRaises(subprocess.CalledProcessError):
            server_beads.memories("vap")
        self.assertFalse((server_beads.stub_path("vap") / ".beads").exists())

    def test_an_unreachable_server_runs_no_bd_at_all(self):
        fake = self.bd()
        self.reachable.return_value = False
        with self.assertRaises(server_beads.Unreachable):
            server_beads.memories("vap")
        self.assertEqual(fake.calls, [])

    def test_every_call_is_bounded(self):
        fake = self.bd(answers={"memories": ""})
        server_beads.memories("vap")
        self.assertTrue(all(kwargs.get("timeout") == beads.TIMEOUT_SECONDS
                            for _, kwargs in fake.calls))


class CommandTests(ServerBeadsTestCase):
    def test_claim_is_atomic_as_fleet_and_skips_failed_and_human_beads(self):
        fake = self.bd(answers={"ready": json.dumps([{"id": "vap-1", "assignee": "fleet"}])})
        claimed = server_beads.claim("vap")

        self.assertEqual(claimed["id"], "vap-1")
        args = fake.commands("ready")[0]
        self.assertLess(args.index("--actor"), args.index("ready"))
        self.assertEqual(args[args.index("--actor") + 1], "fleet")
        self.assertIn("--claim", args)
        self.assertNotIn("--assignee", args)  # bd refuses --claim with --assignee
        self.assertEqual(args[args.index("--exclude-label") + 1], "fleet:failed,human")
        self.assertEqual(args[-1], "--json")

    def test_claim_never_takes_an_epic(self):
        fake = self.bd(answers={"ready": "[]"})
        server_beads.claim("vap")
        args = fake.commands("ready")[0]
        self.assertEqual(args[args.index("--exclude-type") + 1], "epic")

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

    def test_release_hands_back_only_a_fleet_claim(self):
        fake = self.bd()
        self.assertTrue(server_beads.release("vap", "vap-1", "ladder exhausted"))
        args = fake.calls[-1][0]
        self.assertEqual(args[args.index("unclaim"):],
                         ["unclaim", "vap-1", "--if-assignee", "fleet", "--reason", "ladder exhausted"])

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

    def test_a_refused_close_of_an_open_bead_raises(self):
        self.bd(fail=("close",), answers={"show": json.dumps([{"status": "open"}])})
        with self.assertRaises(subprocess.CalledProcessError):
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


class ReachableTests(unittest.TestCase):
    def test_a_refused_connection_is_unreachable(self):
        with patch.object(server_beads.socket, "create_connection", side_effect=OSError("refused")):
            self.assertFalse(server_beads.reachable())

    def test_an_accepted_connection_is_reachable(self):
        with patch.object(server_beads.socket, "create_connection", return_value=MagicMock()) as connect:
            self.assertTrue(server_beads.reachable())
        self.assertEqual(connect.call_args.args[0], (server_beads.HOST, server_beads.PORT))


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(shutil.which("dolt") and shutil.which("bd") and shutil.which("git"),
                     "real dolt, bd and git required")
class RealServerTests(unittest.TestCase):
    """Two stubs against one real dolt sql-server: atomic claims, shared memories."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        env = {**os.environ, "DOLT_ROOT_PATH": str(root / "dolt-home")}
        for key, value in (("user.name", "test"), ("user.email", "test@example.invalid")):
            subprocess.run(["dolt", "config", "--global", "--add", key, value], env=env,
                           check=True, capture_output=True)
        data = root / "server"
        (data / "itest").mkdir(parents=True)
        subprocess.run(["dolt", "init"], cwd=data / "itest", env=env, check=True, capture_output=True)
        self.port = _free_port()
        self.server = subprocess.Popen(
            ["dolt", "sql-server", "--data-dir", str(data), "--host", "127.0.0.1",
             "--port", str(self.port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.server.wait, 10)
        self.addCleanup(self.server.terminate)
        for name, value in (("HOST", "127.0.0.1"), ("PORT", self.port), ("USER", "root")):
            patcher = patch.object(server_beads, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(beads, "BD_BIN", shutil.which("bd"))
        patcher.start()
        self.addCleanup(patcher.stop)
        deadline = time.monotonic() + 30
        while not server_beads.reachable(timeout=0.5):
            if time.monotonic() > deadline:
                self.fail("dolt sql-server did not start")
            time.sleep(0.2)
        self.roots = [root / "stub-a", root / "stub-b"]

    def as_stub(self, index):
        return patch.object(server_beads, "STUB_ROOT", self.roots[index])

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

    def test_a_claim_skips_an_epic_for_the_task_behind_it(self):
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Big epic", "-p", "0", "-t", "epic"])
            server_beads.run("itest", ["create", "Small task", "-p", "2", "-t", "task"])
            claimed = server_beads.claim("itest")
        self.assertEqual(claimed["title"], "Small task")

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

    def test_a_memory_written_through_one_stub_is_read_through_the_other(self):
        with self.as_stub(0):
            server_beads.remember("itest", "fleet-itest-1-1", "tests run with unittest")
        with self.as_stub(1):
            self.assertIn("tests run with unittest", server_beads.memories("itest"))


if __name__ == "__main__":
    unittest.main()
