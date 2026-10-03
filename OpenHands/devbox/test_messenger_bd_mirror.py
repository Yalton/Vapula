"""The messenger's bd workspace mirror, against a fake bd that records its calls."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger.bd_mirror import BeadsMirror

FAKE = """#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_BD_LOG"]
open(log, "a").write(json.dumps(sys.argv[1:]) + "\\n")
if "--fail" in open(os.environ["FAKE_BD_MODE"]).read():
    sys.stderr.write("boom"); sys.exit(1)
n = sum(1 for _ in open(log))
if "create" in sys.argv:
    print(json.dumps({"id": f"msg-{n}"}))
"""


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
        calls = self.calls()
        self.assertIn("init", calls[0]); self.assertIn("--init-if-missing", calls[0])
        # init doesn't use -C (real bd doesn't allow -C with init for non-existent projects),
        # but all other calls do
        self.assertTrue(all(c[:2] == ["-C", str(Path(self.dir.name) / "ws")] for c in calls[1:]))
        self.assertIn("messenger-d-abc", calls[1])
        self.assertIn("--parent", calls[2])
        self.assertIn(["dep", "add", second, first], [c[2:6] for c in calls])
        self.assertEqual(calls[-1][2:4], ["close", first])

    def test_failure_raises(self):
        self.mode.write_text("--fail")
        with self.assertRaises(RuntimeError):
            self.m.create_parent("x", "d-1")
