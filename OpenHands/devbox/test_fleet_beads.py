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

        def fake_run(args, capture_output, text, check, timeout=None):
            seen["args"] = args
            seen["timeout"] = timeout
            return type("R", (), {"stdout": "[]"})()

        with patch.object(beads.subprocess, "run", side_effect=fake_run):
            beads.run(["ready", "--claim"], actor="claude-fleet")

        self.assertIn("--actor", seen["args"])
        self.assertLess(seen["args"].index("--actor"), seen["args"].index("ready"))
        self.assertEqual(seen["args"][seen["args"].index("--actor") + 1], "claude-fleet")
        # No bd call may hang a scan; every invocation is bounded.
        self.assertEqual(seen["timeout"], beads.TIMEOUT_SECONDS)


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


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def record(args, actor=None):
            self.calls.append(args)
            return [{"id": "fleet-abc"}]

        self.patcher = patch.object(beads, "run_json", side_effect=record)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_create_sends_external_ref_and_metadata_as_json(self):
        bead_id = beads.create(
            "Add the task model",
            body="Depends on nothing",
            external_ref="gitea-o/r#2",
            metadata={"repo": "o/r", "base": "master"},
        )

        args = self.calls[0]
        self.assertEqual(bead_id, "fleet-abc")
        self.assertEqual(args[args.index("--external-ref") + 1], "gitea-o/r#2")
        self.assertEqual(
            json.loads(args[args.index("--metadata") + 1]),
            {"repo": "o/r", "base": "master"},
        )

    def test_set_metadata_sends_one_key_value_pair_per_field(self):
        beads.set_metadata("fleet-abc", conversation_id="conv-1", attempts_local=2)

        args = self.calls[0]
        pairs = [args[i + 1] for i, a in enumerate(args) if a == "--set-metadata"]
        self.assertCountEqual(pairs, ["conversation_id=conv-1", "attempts_local=2"])

    def test_dep_add_orders_blocked_before_blocker(self):
        beads.dep_add("fleet-dependent", "fleet-prerequisite")

        self.assertEqual(
            self.calls[0][:4], ["dep", "add", "fleet-dependent", "fleet-prerequisite"]
        )

    def test_ready_claim_returns_none_when_nothing_is_ready(self):
        self.patcher.stop()
        with patch.object(beads, "run_json", return_value=[]):
            self.assertIsNone(beads.ready_claim(actor="local-fleet"))
        self.patcher.start()

    def test_ready_claim_returns_the_single_claimed_bead(self):
        self.patcher.stop()
        with patch.object(beads, "run_json", return_value=[{"id": "fleet-xyz"}]):
            claimed = beads.ready_claim(actor="local-fleet", labels=["tier:local"])
        self.patcher.start()

        self.assertEqual(claimed["id"], "fleet-xyz")


class LabelTests(unittest.TestCase):
    def test_set_labels_replaces_rather_than_adds(self):
        calls = []
        with patch.object(beads, "run_json", side_effect=lambda a, actor=None: calls.append(a) or []):
            beads.set_labels("fleet-1", ["tier:claude"])

        self.assertIn("--set-labels", calls[0])
        self.assertEqual(calls[0][calls[0].index("--set-labels") + 1], "tier:claude")


class ReopenTests(unittest.TestCase):
    def test_reopen_also_clears_the_assignee(self):
        """`bd ready --claim` skips any bead that already has an assignee, even
        an open one. Reopening without clearing it strands the bead forever:
        ready lists it, claim refuses it, and nothing ever works it again."""
        calls = []
        with patch.object(beads, "run_json", side_effect=lambda a, actor=None: calls.append(a) or []):
            beads.reopen("fleet-1")

        self.assertTrue(any("--status" in c for c in calls))
        assign = [c for c in calls if c and c[0] == "assign"]
        self.assertEqual(assign, [["assign", "fleet-1", ""]])


if __name__ == "__main__":
    unittest.main()
