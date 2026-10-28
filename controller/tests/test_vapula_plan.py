"""Plans and bead notes written by agents: untrusted, size-limited, removed after reading."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula import plan, prompts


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

    def test_more_than_eight_beads_are_preserved(self):
        self.write({"beads": [bead(i) for i in range(1, 12)]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual(len(beads), 11)
        self.assertEqual(beads[-1]["title"], "Step 11")
        self.assertEqual(note, "")

    def test_plan_larger_than_old_16k_limit_is_preserved(self):
        items = [bead(i, description="work " + "x" * 200) for i in range(100)]
        self.assertGreater(len(json.dumps({"beads": items}).encode("utf-8")), plan.BEAD_LIMIT)
        self.write({"beads": items})
        beads, note = plan.read_plan(self.root)
        self.assertEqual(len(beads), 100)
        self.assertEqual(beads[-1]["title"], "Step 99")
        self.assertEqual(note, "")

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
        self.assertFalse((self.root / plan.PLAN_FILE).exists())

    def test_control_characters_are_stripped(self):
        self.write({"beads": [bead(1, title="Core\x00\x1b[31m")]})
        self.assertEqual(plan.read_plan(self.root)[0][0]["title"], "Core[31m")

    def test_newlines_and_tabs_preserved_as_spaces(self):
        self.write({"beads": [bead(1, description="line one\nline two\tend")]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual(beads[0]["description"], "line one line two end")

    def test_plan_exactly_at_byte_limit_accepted(self):
        # Create a plan with extra JSON fields to pad to exactly the limit
        base = {"beads": [bead(1)], "meta": ""}
        base_json = json.dumps(base)
        pad_needed = plan.PLAN_LIMIT - len(base_json.encode("utf-8"))
        if pad_needed > 0:
            base["meta"] = "x" * pad_needed
        actual_json = json.dumps(base)
        # Verify it's at or just under the limit
        self.assertLessEqual(len(actual_json.encode("utf-8")), plan.PLAN_LIMIT)
        self.write(actual_json)
        beads, note = plan.read_plan(self.root)
        self.assertIsNotNone(beads)
        self.assertEqual(beads[0]["title"], "Step 1")

    def test_plan_past_byte_limit_rejected(self):
        # Create a plan that's definitely past the limit
        base = {"beads": [{"title": "Step 1", "description": "x" * (plan.PLAN_LIMIT), "acceptance": "test 1"}]}
        self.write(base)
        beads, note = plan.read_plan(self.root)
        self.assertIsNone(beads)
        self.assertIn("byte", note.lower())

    def test_valid_but_deep_json_rejected(self):
        self.write("[" * 5000 + "{\"beads\": [" + json.dumps(bead(1)) + "]}" + "]" * 5000)
        beads, note = plan.read_plan(self.root)
        self.assertIsNone(beads)

    def test_fifo_plan_path_handled(self):
        fifo_path = self.root / plan.PLAN_FILE
        os.mkfifo(fifo_path)
        beads, note = plan.read_plan(self.root)
        self.assertIsNone(beads)
        self.assertFalse(fifo_path.exists())

    def test_directory_plan_path_handled(self):
        (self.root / plan.PLAN_FILE).mkdir()
        beads, note = plan.read_plan(self.root)
        self.assertIsNone(beads)
        self.assertFalse((self.root / plan.PLAN_FILE).exists())

    def test_non_utf8_bytes_rejected(self):
        (self.root / plan.PLAN_FILE).write_bytes(b"\xff\xfe invalid utf-8")
        beads, note = plan.read_plan(self.root)
        self.assertIsNone(beads)
        self.assertIn("not valid JSON", note)

    def test_non_dict_bead_element_rejected(self):
        self.write({"beads": [bead(1), "not a dict"]})
        beads, note = plan.read_plan(self.root)
        self.assertIsNone(beads)
        self.assertIn("not an object", note)

    def test_a_planned_tier_is_dropped_now_that_local_small_is_retired(self):
        self.write({"beads": [bead(1, tier="local-small"), bead(2, tier="frontier"), bead(3)]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual([b.get("tier", "") for b in beads], ["", "", ""])
        self.assertEqual(note, "")

    def test_bead_note(self):
        self.write({"done_already": True, "why": "bead 1 covered it"}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (True, "bead 1 covered it"))
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))

    def test_oversized_bead_note_is_rejected(self):
        self.write({"done_already": True, "why": "x" * plan.BEAD_LIMIT}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))
        self.write({"done_already": "yes"}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))

    def test_fallback_plan(self):
        beads = plan.fallback_plan("Make a calculator\nwith tests")
        self.assertEqual(len(beads), 1)
        self.assertEqual(beads[0]["title"], "Make a calculator")
        self.assertIn("with tests", beads[0]["description"])


    def test_follow_up_fallback_plan_is_the_follow_up_with_the_task_as_context(self):
        (bead,) = plan.fallback_plan("Make a calculator\nwith tests", ["use argparse", "thanks"])
        self.assertEqual(bead["title"], "thanks")
        self.assertEqual(bead["description"], "Follow-up from the owner (newest last): use argparse | thanks. "
                                              "Earlier task, already worked on, for context only: "
                                              "Make a calculator with tests")
        self.assertIn("change nothing", bead["acceptance"])
        # Blank messages are no follow-up: the task itself is the bead.
        self.assertEqual(plan.fallback_plan("Make a calculator", [" ", ""]), plan.fallback_plan("Make a calculator"))

class PromptTests(unittest.TestCase):
    def test_feature_map_hint_only_for_a_present_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            direct = lambda: prompts.direct_prompt(repo="o/r", instruction="fix it", follow_ups=[],
                                                    verify_command="pytest", workspace=workspace)
            bead_text = lambda: prompts.bead_prompt(repo="o/r", task_line="fix it", bead=bead(), n=1,
                                                     total=1, done_titles=[], verify_command="pytest",
                                                     new_repo=False, follow_ups=[], previous_failure="",
                                                     workspace=workspace)
            self.assertNotIn(prompts.FEATURE_MAP, direct())
            self.assertNotIn(prompts.FEATURE_MAP, bead_text())
            path = workspace / prompts.FEATURE_MAP
            path.parent.mkdir()
            path.write_text("# Feature map\n")
            for text in (direct(), bead_text()):
                self.assertIn("Read `.fleet/feature-map.md`", text)
                self.assertIn("Update it if you add or move", text)

    def test_planning_prompt(self):
        text = prompts.planning_prompt(repo="fleet/x", instruction="Make a calculator", follow_ups=[],
                                       existing_work=False)
        for needle in (plan.PLAN_FILE, "fewest cohesive", "simple file addition is one bead",
                       "Do not make separate beads just to inspect, test, verify, or wait",
                       "The controller verifies each change, commits it, and pushes it",
                       "the controller opens the pull request after the final bead",
                       "do not\nchange any project file", "acceptance", "Never ask",
                       "do not run commands or tests", "cannot edit project files"):
            self.assertIn(needle, text)
        self.assertNotIn("1 to 8", text)

    def test_no_planning_prompt_offers_a_tier(self):
        local = prompts.planning_prompt(repo="fleet/x", instruction="Make a calculator", follow_ups=[],
                                        existing_work=False)
        frontier = prompts.planning_prompt(repo="fleet/x", instruction="Make a calculator", follow_ups=[],
                                           existing_work=False, local=False)
        self.assertNotIn("local-small", frontier)
        self.assertNotIn("local-small", local)
        self.assertNotIn('"tier"', local)
        self.assertNotIn("small coding model", frontier)
        self.assertIn("small coding model", local)
        for needle in (plan.PLAN_FILE, "fewest cohesive", "acceptance", "Never ask",
                       "cannot edit project files"):
            self.assertIn(needle, frontier)
        self.assertTrue(frontier.endswith('"acceptance": "what must be true or tested when it is done"}]}\n'))

    def test_bead_prompt(self):
        text = prompts.bead_prompt(repo="fleet/x", task_line="Make a calculator", bead=bead(2), n=2, total=3,
                                   done_titles=["Step 1"], verify_command="python -m unittest discover -s tests -v",
                                   new_repo=True, follow_ups=["also sqrt"], previous_failure="")
        for needle in ("bead 2 of 3", "Step 2", "test 2", "Step 1", "also sqrt", plan.BEAD_FILE,
                       "python -m unittest discover -s tests -v", "tests/test_*.py", "Never ask",
                       ".fleet-assumptions.md", "trailing whitespace",
                       "Do not commit, push, open or merge a pull request"):
            self.assertIn(needle, text)
        self.assertNotIn("Build the project from scratch", text)

    def test_bead_prompt_with_previous_failure(self):
        text = prompts.bead_prompt(repo="fleet/x", task_line="Make a calculator", bead=bead(1), n=1, total=1,
                                   done_titles=[], verify_command="python -m unittest", new_repo=True,
                                   follow_ups=[], previous_failure="test failed")
        self.assertIn("test failed", text)

    def test_bead_prompt_n1_new_repo_has_naming_hint(self):
        text = prompts.bead_prompt(repo="fleet/x", task_line="Make a calculator", bead=bead(1), n=1, total=2,
                                   done_titles=[], verify_command="python -m unittest", new_repo=True,
                                   follow_ups=[], previous_failure="")
        self.assertIn(".fleet-repo.json", text)
        self.assertIn("short-lowercase-name", text)

    def test_bead_prompt_n2_no_naming_hint(self):
        text = prompts.bead_prompt(repo="fleet/x", task_line="Make a calculator", bead=bead(2), n=2, total=2,
                                   done_titles=["Step 1"], verify_command="python -m unittest", new_repo=True,
                                   follow_ups=[], previous_failure="")
        self.assertNotIn(".fleet-repo.json", text)
