"""Tests for the Beads client. Every bd invocation in the fleet goes through it."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import beads


class RunJsonTests(unittest.TestCase):
    def test_empty_output_is_an_empty_list_not_a_crash(self):
        with patch.object(beads, "run", return_value=""):
            self.assertEqual(beads.run_json(["list"]), [])

    def test_actor_is_passed_before_the_subcommand(self):
        seen = {}

        def fake_run(args, capture_output, text, check):
            seen["args"] = args
            return type("R", (), {"stdout": "[]"})()

        with patch.object(beads.subprocess, "run", side_effect=fake_run):
            beads.run(["ready", "--claim"], actor="claude-fleet")

        self.assertIn("--actor", seen["args"])
        self.assertLess(seen["args"].index("--actor"), seen["args"].index("ready"))
        self.assertEqual(seen["args"][seen["args"].index("--actor") + 1], "claude-fleet")


class ListAllTests(unittest.TestCase):
    def test_list_all_passes_the_all_flag_so_closed_beads_are_included(self):
        captured = {}

        def fake_run_json(args, actor=None):
            captured["args"] = args
            return []

        with patch.object(beads, "run_json", side_effect=fake_run_json):
            beads.list_all()

        self.assertIn("--all", captured["args"])

    def test_index_by_external_ref_skips_beads_without_one(self):
        rows = [
            {"id": "a", "external_ref": "gitea-o/r#1"},
            {"id": "b", "external_ref": ""},
            {"id": "c"},
        ]
        with patch.object(beads, "list_all", return_value=rows):
            index = beads.index_by_external_ref()

        self.assertEqual(list(index), ["gitea-o/r#1"])
        self.assertEqual(index["gitea-o/r#1"]["id"], "a")


if __name__ == "__main__":
    unittest.main()
