"""Vapula's bd workspace mirror, against a fake bd that records its calls."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula.bd_mirror import BeadsMirror
from real_bd import init_workspace, native_bd

FAKE = """#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_BD_LOG"]
previous = [json.loads(line) for line in open(log)] if os.path.exists(log) else []
open(log, "a").write(json.dumps(sys.argv[1:]) + "\\n")
if "--fail" in open(os.environ["FAKE_BD_MODE"]).read():
    sys.stderr.write("boom"); sys.exit(1)
if "create" in sys.argv and "CREATE_LANDS_THEN_FAILS" in open(os.environ["FAKE_BD_MODE"]).read():
    sys.stderr.write("timed out after landing"); sys.exit(1)  # the log line above already recorded it
if "create" in sys.argv and "CREATE_PRINTS_THEN_KILLED" in open(os.environ["FAKE_BD_MODE"]).read():
    print(json.dumps({"id": "msg-landed"}), flush=True)
    os.kill(os.getpid(), 15)  # like earlyoom's SIGTERM after the create landed (vap-ydku)
n = sum(1 for _ in open(log))
if "where" in sys.argv:
    print(json.dumps({"path": os.path.join(sys.argv[sys.argv.index("-C") + 1], ".beads")}))
if "list" in sys.argv:
    if "--external-ref" in sys.argv:
        sys.stderr.write("Error: unknown flag: --external-ref"); sys.exit(1)
    print(json.dumps([{"id": f"msg-{i}", "issue_type": "epic",
                       "external_ref": args[args.index("--external-ref") + 1]}
                      for i, args in enumerate(previous, 1)
                      if "create" in args and "--external-ref" in args]))
if "create" in sys.argv:
    print(json.dumps({"id": f"msg-{n}"}))
"""


REAL_BD = native_bd()


def real_mirror(db_dir):
    """A BeadsMirror on the real bd. The other real-bd tests run bd with no timeout; these keep one so a
    stuck bd still fails, but with far more room than ctrlhost's, because a first bd init can take over a
    minute when several suites share the host."""
    return BeadsMirror(db_dir, REAL_BD, timeout=300, write_timeout=300, init_timeout=300)


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.bd = root / "bd"; self.bd.write_text(FAKE); self.bd.chmod(self.bd.stat().st_mode | stat.S_IEXEC)
        self.log = root / "log"; self.mode = root / "mode"; self.mode.write_text("")
        os.environ["FAKE_BD_LOG"], os.environ["FAKE_BD_MODE"] = str(self.log), str(self.mode)
        self.m = BeadsMirror(root / "ws", bd_bin=str(self.bd))

    def tearDown(self):
        self.dir.cleanup()

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_parent_children_dependencies_and_close(self):
        self.m.ensure()
        parent = self.m.create_parent("Make a calculator", "d-abc")
        first = self.m.create_child("Core", "add()", parent, None)
        second = self.m.create_child("CLI", "argv", parent, first)
        self.m.close(first, "verified c0ffee")
        calls = [call for call in self.calls() if "where" not in call]
        self.assertIn("init", calls[0]); self.assertIn("--init-if-missing", calls[0])
        # init doesn't use -C (real bd doesn't allow -C with init for non-existent projects),
        # but all other calls do
        self.assertTrue(all(c[:2] == ["-C", str(Path(self.dir.name) / "ws")] for c in calls[1:]))
        self.assertIn("messenger-d-abc", calls[2])
        self.assertIn("--parent", calls[3])
        self.assertIn(["dep", "add", second, first], [c[2:6] for c in calls])
        self.assertEqual(calls[-1][2:4], ["close", first])

    def test_follow_up_children_reuse_parent_even_after_mirror_restart(self):
        self.m.ensure()
        parent = self.m.create_parent("Initial task", "d-abc")
        first = self.m.create_child("Core", "build core", parent, None)
        restarted = BeadsMirror(self.m.db_dir, self.m.bd_bin)
        self.assertEqual(restarted.create_parent("Follow-up", "d-abc"), parent)
        second = restarted.create_child("Docs", "add docs", parent, None)
        calls = self.calls()
        parent_creates = [c for c in calls if "create" in c and "--external-ref" in c]
        child_creates = [c for c in calls if "create" in c and "--parent" in c]
        self.assertEqual(len(parent_creates), 1)
        self.assertEqual(len(child_creates), 2)
        self.assertEqual([c[c.index("--parent") + 1] for c in child_creates], [parent, parent])
        self.assertNotEqual(first, second)

    def test_parent_lookup_requires_exact_external_reference(self):
        self.m.ensure()
        longer = self.m.create_parent("Longer", "d-abc-extra")
        exact = self.m.create_parent("Exact", "d-abc")
        self.assertNotEqual(longer, exact)
        self.assertEqual(self.m.create_parent("Again", "d-abc"), exact)

    def test_timeouts_allow_for_a_slow_disk_and_give_writes_the_most_room(self):
        # On ctrlhost's busy virtual disk a bd create took 3-17 s and a list 2-5 s, so a 10 s cap killed creates
        # that had already landed (vap-eext). Reads get 30 s; writes and a first-time init get 60 s.
        real, timeouts = subprocess.run, []
        def run(cmd, *args, **kwargs):
            verb = next(a for a in ("init", "create", "dep", "close", "list", "where", "show") if a in cmd)
            if verb == "dep":
                verb = "dep " + cmd[cmd.index("dep") + 1]
            timeouts.append((verb, kwargs["timeout"]))
            return real(cmd, *args, **kwargs)
        with unittest.mock.patch("vapula.bd_mirror.subprocess.run", run):
            self.m.ensure()
            parent = self.m.create_parent("x", "d-1")
            first = self.m.create_child("a", "d", parent, None)
            self.m.create_child("b", "d", parent, first)
            self.m.create_epic("e", "d", parent, "d-1", "e1")
            self.m.create_piece("p", "d", parent, [first], external_ref="messenger-d-1-p1")
            self.m.close(first, "done")
            (self.m.db_dir / ".beads").mkdir()
            self.m.ensure()
        self.assertEqual(timeouts[:2], [("init", 60), ("init", 60)])  # git init, then a first bd init
        by_verb = {}
        for verb, timeout in timeouts[2:]:
            by_verb.setdefault(verb, set()).add(timeout)
        self.assertEqual(by_verb, {"where": {30}, "list": {30}, "show": {30}, "init": {30},
                                   "create": {60}, "dep add": {60}, "close": {60}})
        self.assertEqual((BeadsMirror(".").timeout, BeadsMirror(".").write_timeout), (30, 60))

    def test_failure_raises(self):
        self.mode.write_text("--fail")
        with self.assertRaises(RuntimeError):
            self.m.create_parent("x", "d-1")

    def test_a_bd_killed_by_a_signal_says_so(self):
        self.mode.write_text("CREATE_PRINTS_THEN_KILLED")
        with self.assertRaisesRegex(RuntimeError, r"^bd create was killed by SIGTERM"):
            self.m.create_parent("x", "d-1")

    @unittest.skipUnless(REAL_BD and shutil.which("git"), "real bd and git required")
    def test_real_bd_uses_own_workspace_below_ancestor_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            ancestor = init_workspace(temp)
            mirror_dir = ancestor / "fleet" / "messenger"
            mirror = real_mirror(mirror_dir)
            mirror.ensure()
            self.assertTrue((mirror_dir / ".git").exists())
            where = json.loads(subprocess.check_output(
                [REAL_BD, "-C", str(mirror_dir), "where", "--json"], text=True))
            self.assertEqual(Path(where["path"]).resolve(), (mirror_dir / ".beads").resolve())
            parent = mirror.create_parent("Calculator", "d-real")
            first = mirror.create_child("Core", "Implement core", parent, None)
            second = mirror.create_child("CLI", "Add CLI", parent, first)
            mirror.ensure()
            self.assertEqual(mirror.create_parent("Calculator", "d-real"), parent)
            local = json.loads(subprocess.check_output(
                [REAL_BD, "-C", str(mirror_dir), "list", "--all", "--json"], text=True))
            inherited = json.loads(subprocess.check_output(
                [REAL_BD, "-C", str(ancestor), "list", "--all", "--json"], text=True))
            self.assertEqual({item["id"] for item in local}, {parent, first, second})
            self.assertEqual(inherited, [])


    def test_missing_links_lists_once_and_refreshes_the_cache(self):
        self.m.ensure()
        parent = self.m.create_parent("Team job", "d-1")
        a = self.m.create_piece("a", "d", parent, [], external_ref="messenger-d-1-a")
        b = self.m.create_piece("b", "d", parent, [], external_ref="messenger-d-1-b")
        before = self.lists()
        self.assertEqual(self.m.missing_links({b: [a, "msg-gone"], "msg-gone": [a]}), {b: [a]})
        self.assertEqual(self.m.create_parent("Team job", "d-1"), parent)
        self.assertEqual(self.lists(), before + 1)

    @unittest.skipUnless(REAL_BD and shutil.which("git"), "real bd and git required")
    def test_real_bd_list_carries_the_links_missing_links_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            mirror = real_mirror(Path(temp) / "ws")
            mirror.ensure()
            parent = mirror.create_parent("Team job", "d-real")
            a = mirror.create_piece("a", "d", parent, [], external_ref="messenger-d-real-a")
            b = mirror.create_piece("b", "d", parent, [a], external_ref="messenger-d-real-b")
            c = mirror.create_piece("c", "d", parent, [], external_ref="messenger-d-real-c")
            mirror.close(a, "done")
            self.assertEqual(mirror.missing_links({b: [a], c: [a, b]}), {c: [a, b]})

    @unittest.skipUnless(REAL_BD and shutil.which("git"), "real bd and git required")
    def test_real_bd_hands_a_bead_to_the_owner_once(self):
        with tempfile.TemporaryDirectory() as temp:
            mirror = real_mirror(Path(temp) / "ws")
            mirror.ensure()
            parent = mirror.create_parent("Make a calculator", "d-owner")
            bead = mirror.create_child("Core", "add()", parent, None)
            text = "-- Which rounding mode?\nI tried both."
            mirror.hand_to_owner(bead, text)
            mirror.hand_to_owner(bead, text)  # a replay after a restart adds nothing
            shown = json.loads(mirror._run("show", bead, "--json"))
            issue = shown[0] if isinstance(shown, list) else shown
            self.assertEqual(issue["status"], "open")
            self.assertIn("human", issue["labels"])
            self.assertEqual(issue["notes"].count("Which rounding mode?"), 1)
            self.assertIn("-- Which rounding mode?\nI tried both.", issue["notes"])

    def test_a_piece_depends_on_every_bead_it_waits_for(self):
        self.m.ensure()
        parent = self.m.create_parent("Team job", "d-abc")
        bead = self.m.create_piece("Lobby", "build the lobby", parent, ["msg-8", "msg-9"])
        deps = [c[2:] for c in self.calls() if c[2:4] == ["dep", "add"]]
        self.assertEqual(deps, [["dep", "add", bead, "msg-8"], ["dep", "add", bead, "msg-9"]])

    def test_depend_skips_self_and_dependencies_already_present(self):
        self.m.ensure()
        self.m.depend("msg-3", ["msg-3", "msg-1"])
        self.assertEqual([c[2:] for c in self.calls() if "dep" in c], [["dep", "add", "msg-3", "msg-1"]])

    def lists(self):
        return sum(1 for c in self.calls() if "list" in c)

    def test_a_batch_of_creates_lists_the_workspace_once(self):
        # On ctrlhost one bd list takes 2-5 s, so a batch must not list once per create (vap-7wp9).
        self.m.ensure()
        parent = self.m.create_parent("Team job", "d-1")
        epic = self.m.create_epic("Epic", "d", parent, "d-1", "e1")
        pieces = [self.m.create_piece(f"p{i}", "d", epic, [], external_ref=f"messenger-d-1-p{i}") for i in range(3)]
        self.assertEqual(self.lists(), 1)
        self.assertEqual(len(set(pieces + [parent, epic])), 5)
        # Beads created in this batch are found again by ref, without another list or create.
        creates = sum(1 for c in self.calls() if "create" in c)
        self.assertEqual(self.m.create_piece("p0", "d", epic, [], external_ref="messenger-d-1-p0"), pieces[0])
        self.assertEqual(self.m.create_epic("Epic", "d", parent, "d-1", "e1"), epic)
        self.assertEqual(self.m.create_parent("Team job", "d-1"), parent)
        self.assertEqual((self.lists(), sum(1 for c in self.calls() if "create" in c)), (1, creates))

    def test_a_fresh_process_finds_pieces_by_ref(self):
        self.m.ensure()
        bead = self.m.create_piece("p", "d", "msg-0", [], external_ref="messenger-d-1-p1")
        restarted = BeadsMirror(self.m.db_dir, self.m.bd_bin)
        self.assertEqual(restarted.create_piece("p", "d", "msg-0", [], external_ref="messenger-d-1-p1"), bead)
        self.assertEqual(sum(1 for c in self.calls() if "create" in c), 1)

    def test_a_create_that_fails_after_landing_is_not_created_twice(self):
        self.m.ensure()
        self.m.create_piece("a", "d", "msg-0", [], external_ref="messenger-d-1-a")  # loads the cache
        self.mode.write_text("CREATE_LANDS_THEN_FAILS")
        with self.assertRaises(RuntimeError):
            self.m.create_piece("b", "d", "msg-0", [], external_ref="messenger-d-1-b")
        self.mode.write_text("")
        landed = self.m.create_piece("b", "d", "msg-0", [], external_ref="messenger-d-1-b")
        creates = [c for c in self.calls() if "create" in c and "messenger-d-1-b" in c]
        self.assertEqual(len(creates), 1)
        self.assertTrue(landed)

    def test_ensure_starts_a_new_batch(self):
        self.m.ensure()
        self.m.create_parent("x", "d-1")
        other = BeadsMirror(self.m.db_dir, self.m.bd_bin)
        theirs = other.create_parent("y", "d-2")  # another writer, unseen by self.m's cache
        self.m.ensure()
        self.assertEqual(self.m.create_parent("y", "d-2"), theirs)

    def test_the_cache_expires_so_outside_writes_are_seen(self):
        now = [0.0]
        m = BeadsMirror(self.m.db_dir, self.m.bd_bin, clock=lambda: now[0])
        m.ensure()
        m.create_parent("x", "d-1")
        theirs = BeadsMirror(self.m.db_dir, self.m.bd_bin).create_parent("y", "d-2")
        now[0] += m.cache_ttl + 1
        self.assertEqual(m.create_parent("y", "d-2"), theirs)
        self.assertEqual(sum(1 for c in self.calls() if "create" in c and "messenger-d-2" in c), 1)
