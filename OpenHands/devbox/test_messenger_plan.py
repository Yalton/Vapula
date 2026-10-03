"""Plans and bead notes written by agents: untrusted, size-limited, removed after reading."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import plan, prompts


def bead(i=1, **extra):
    return {"title": f"Step {i}", "description": f"do {i}", "acceptance": f"test {i}", **extra}


class ReadPlanTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, data, name=plan.PLAN_FILE):
        (self.root / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_valid_plan(self):
        self.write({"beads": [bead(1), bead(2)]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual([b["title"] for b in beads], ["Step 1", "Step 2"])
        self.assertEqual(note, "")
        self.assertFalse((self.root / plan.PLAN_FILE).exists())

    def test_more_than_eight_beads_are_truncated(self):
        self.write({"beads": [bead(i) for i in range(1, 12)]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual(len(beads), 8)
        self.assertIn("first 8", note)

    def test_read_plan_rejects_bad_input(self):
        cases = {"missing": None, "not json": "{", "not object": [1], "no beads": {"beads": []},
                 "missing field": {"beads": [{"title": "x", "description": "y"}]},
                 "empty field": {"beads": [bead(1, acceptance="  ")]},
                 "too long": {"beads": [bead(1, title="t" * 81)]},
                 "huge": "x" * 20000, "deep": "[" * 5000}
        for label, data in cases.items():
            with self.subTest(label):
                if data is not None:
                    self.write(data)
                beads, note = plan.read_plan(self.root)
                self.assertIsNone(beads)
                if data is not None:
                    self.assertTrue(note)
                self.assertFalse((self.root / plan.PLAN_FILE).exists())

    def test_read_plan_never_follows_symlinks(self):
        target = self.root / "real.json"
        target.write_text(json.dumps({"beads": [bead(1)]}))
        os.symlink(target, self.root / plan.PLAN_FILE)
        self.assertIsNone(plan.read_plan(self.root)[0])
        self.assertTrue(target.exists())

    def test_control_characters_are_stripped(self):
        self.write({"beads": [bead(1, title="Core\x00\x1b[31m")]})
        self.assertEqual(plan.read_plan(self.root)[0][0]["title"], "Core[31m")

    def test_bead_note(self):
        self.write({"done_already": True, "why": "bead 1 covered it"}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (True, "bead 1 covered it"))
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))
        self.write({"done_already": "yes"}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))

    def test_fallback_plan(self):
        beads = plan.fallback_plan("Make a calculator\nwith tests")
        self.assertEqual(len(beads), 1)
        self.assertEqual(beads[0]["title"], "Make a calculator")
        self.assertIn("with tests", beads[0]["description"])


class PromptTests(unittest.TestCase):
    def test_planning_prompt(self):
        text = prompts.planning_prompt(repo="fleet/x", instruction="Make a calculator", follow_ups=[],
                                       existing_work=False)
        for needle in (plan.PLAN_FILE, "1 to 8", "Do not change", "acceptance", "Never ask"):
            self.assertIn(needle, text)

    def test_bead_prompt(self):
        text = prompts.bead_prompt(repo="fleet/x", task_line="Make a calculator", bead=bead(2), n=2, total=3,
                                   done_titles=["Step 1"], verify_command="python -m unittest discover -s tests -v",
                                   new_repo=True, follow_ups=["also sqrt"], previous_failure="")
        for needle in ("bead 2 of 3", "Step 2", "test 2", "Step 1", "also sqrt", plan.BEAD_FILE,
                       "python -m unittest discover -s tests -v", "tests/test_*.py", "Never ask"):
            self.assertIn(needle, text)
        self.assertNotIn("Build the project from scratch", text)
