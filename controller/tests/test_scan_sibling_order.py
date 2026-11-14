"""Bead intake holds a bead behind a sibling in flight that changes the same file (vap-l64b).

Kept apart from test_agent_fleet_scan.py, whose fixtures it borrows, so the
scanner's large test module stays easy to rebase.
"""

from __future__ import annotations

import contextlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import test_agent_fleet_scan as base  # noqa: E402

scan = base.scan
server = scan.server_beads
setUpModule = base.setUpModule

CLI = "Files: tally/cli.py, tests/test_cli.py"


class SiblingOrderIntakeTests(unittest.TestCase):
    SETTINGS = {"ladder": ["local", "frontier"], "beads": {"database": "tal"}}

    def setUp(self):
        self.store, self.mirrors, self.notes, self.lines = {}, {}, [], []
        self.bead("t-e", kind="epic")

    def bead(self, bead_id, text="Do it.", *, parent=None, kind="task", status="open", labels=()):
        self.store[bead_id] = {"id": bead_id, "title": bead_id, "description": text, "status": status,
                               "issue_type": kind, "labels": list(labels), "metadata": {},
                               **({"parent": parent} if parent else {})}

    def copy(self, row):
        return json.loads(json.dumps(row)) if row else None

    def scan(self, budget=3, list_error=None):
        store = self.store

        def claim(database, marked=False, pattern=None):
            for _, row in sorted(store.items()):
                if (row["status"] == "open" and row["issue_type"] != "epic"
                        and not set(row["labels"]) & set(server.EXCLUDED_LABELS)):
                    row.update(status="in_progress", assignee="fleet")
                    return self.copy(row)
            return None

        def run_json(database, args, actor=None):
            if list_error:
                raise list_error
            assert args[:3] == ["list", "--all", "--parent"], args
            return [self.copy(row) for _, row in sorted(store.items()) if row.get("parent") == args[3]]

        def add_labels(database, bead_id, labels):
            store[bead_id]["labels"] += [label for label in labels if label not in store[bead_id]["labels"]]

        def remove_labels(database, bead_id, labels):
            store[bead_id]["labels"] = [label for label in store[bead_id]["labels"] if label not in labels]

        def release(database, bead_id, reason):
            store[bead_id].update(status="open", assignee=None)
            return True

        def unset(database, bead_id, keys):
            for key in keys:
                store[bead_id]["metadata"].pop(key, None)

        def create(title, **kwargs):
            self.mirrors[kwargs["external_ref"]] = {"id": f"fleet-{title}", "status": "open",
                                                    "external_ref": kwargs["external_ref"]}
            return f"fleet-{title}"

        # One ExitStack, not one `with` of 21 managers: Python 3.12 (CI) allows 20 nested blocks.
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(scan, "project_settings", return_value=self.SETTINGS),
                patch.object(server, "reachable", return_value=True),
                patch.object(server, "stub"),
                patch.object(server, "handoff", return_value=(None, None)),
                patch.object(server, "finished_epics", return_value=[]),
                patch.object(server, "claim", side_effect=claim),
                patch.object(server, "show", side_effect=lambda database, bead_id: self.copy(store.get(bead_id))),
                patch.object(server, "run_json", side_effect=run_json),
                patch.object(server, "waiting", side_effect=lambda database: [
                self.copy(row) for _, row in sorted(store.items())
                if server.WAITING_LABEL in row["labels"] and row["status"] == "open"]),
                patch.object(server, "add_labels", side_effect=add_labels),
                patch.object(server, "remove_labels", side_effect=remove_labels),
                patch.object(server, "set_metadata",
                side_effect=lambda database, bead_id, **fields: store[bead_id]["metadata"].update(fields)),
                patch.object(server, "unset_metadata", side_effect=unset),
                patch.object(server, "release", side_effect=release),
                patch.object(server, "note", side_effect=lambda database, bead_id, text: self.notes.append((bead_id, text))),
                patch.object(server, "run", side_effect=AssertionError("no live bd")),
                patch.object(scan.beads, "index_by_external_ref", side_effect=lambda: dict(self.mirrors)),
                patch.object(scan.beads, "create", side_effect=create),
                patch.object(scan.usage, "unavailable_tiers", return_value=[]),
                patch.object(scan, "tiers_without_agent", return_value=[]),
            ):
                stack.enter_context(patcher)
            printed = stack.enter_context(patch("builtins.print"))
            count = scan.intake_repo_beads(["o/r"], "token", budget, {})
        self.lines = [" ".join(str(arg) for arg in call.args) for call in printed.call_args_list]
        return count

    def started(self):
        return sorted(ref.split("#", 1)[1] for ref in self.mirrors)

    def waiting(self, bead_id):
        return server.WAITING_LABEL in self.store[bead_id]["labels"]

    def test_two_ready_siblings_that_change_one_file_start_one_and_hold_the_other(self):
        self.bead("t-e.1", CLI, parent="t-e")
        self.bead("t-e.2", "Add the report command to tally/cli.py.", parent="t-e")
        self.assertEqual(self.scan(), 1)
        self.assertEqual(self.started(), ["t-e.1"])  # the server's order: the spec's first bead goes first
        held = self.store["t-e.2"]
        self.assertEqual((held["status"], self.waiting("t-e.2")), ("open", True))
        self.assertEqual((held["metadata"]["fleet_sibling_wait"], held["metadata"]["fleet_sibling_wait_path"]),
                         ("t-e.1", "tally/cli.py"))
        self.assertIn("  o/r t-e.2: waiting for t-e.1, both change tally/cli.py; claim handed back", self.lines)
        self.assertEqual([bead_id for bead_id, _ in self.notes], ["t-e.2"])
        self.assertIn("t-e.1", self.notes[0][1])
        self.assertIn("tally/cli.py", self.notes[0][1])

    def test_the_held_bead_starts_once_its_sibling_is_closed(self):
        self.bead("t-e.1", CLI, parent="t-e")
        self.bead("t-e.2", CLI, parent="t-e")
        self.scan()
        self.assertEqual(self.scan(), 0)  # the sibling is still in flight
        self.assertEqual((self.started(), self.waiting("t-e.2"), len(self.notes)), (["t-e.1"], True, 1))
        self.store["t-e.1"]["status"] = "closed"
        self.assertEqual(self.scan(), 1)
        self.assertEqual(self.started(), ["t-e.1", "t-e.2"])
        self.assertEqual((self.waiting("t-e.2"), self.store["t-e.2"]["metadata"]), (False, {}))
        self.assertIn("  tal t-e.2: blockers closed; no longer waiting", self.lines)

    def test_siblings_that_name_no_file_or_different_files_all_start(self):
        self.bead("t-e.1", "Add the model.", parent="t-e")
        self.bead("t-e.2", "Add the totals.", parent="t-e")
        self.bead("t-e.3", "Files: tally/models.py", parent="t-e")
        self.bead("t-e.4", "Files: tally/totals.py", parent="t-e")
        self.assertEqual(self.scan(budget=4), 4)
        self.assertEqual(self.notes, [])

    def test_beads_of_different_epics_or_of_no_epic_do_not_hold_each_other(self):
        self.bead("t-f", kind="epic")
        self.bead("t-e.1", CLI, parent="t-e")
        self.bead("t-f.1", CLI, parent="t-f")
        self.bead("t-x", CLI)
        self.bead("t-y", CLI)
        self.bead("t-z", kind="feature", status="deferred")
        self.bead("t-z.1", CLI, parent="t-z")  # a parent that is no epic
        self.bead("t-z.2", CLI, parent="t-z")
        self.assertEqual(self.scan(budget=9), 6)

    def test_a_sibling_stuck_with_a_human_still_holds(self):
        self.bead("t-e.1", CLI, parent="t-e", labels=["fleet:failed", "human"])  # given up, claim handed back
        self.bead("t-e.2", CLI, parent="t-e")
        self.assertEqual(self.scan(), 0)
        self.assertEqual(self.scan(), 0)
        self.assertEqual((self.started(), self.waiting("t-e.2"), len(self.notes)), ([], True, 1))

    def test_a_sibling_handed_to_the_owner_with_a_question_still_holds(self):
        self.bead("t-e.1", CLI, parent="t-e", labels=["human"])
        self.mirrors["bead-o/r#t-e.1"] = {"id": "fleet-1", "status": "closed", "external_ref": "bead-o/r#t-e.1"}
        self.bead("t-e.2", CLI, parent="t-e")
        self.assertEqual(self.scan(), 0)
        self.assertTrue(self.waiting("t-e.2"))

    def test_a_sibling_the_fleet_never_began_holds_nothing(self):
        self.bead("t-e.1", CLI, parent="t-e", labels=["human"])  # the owner's own
        self.bead("t-e.2", CLI, parent="t-e")
        self.assertEqual(self.scan(), 1)
        self.assertEqual(self.started(), ["t-e.2"])

    def test_three_siblings_run_one_after_another(self):
        for number in (1, 2, 3):
            self.bead(f"t-e.{number}", CLI, parent="t-e")
        self.assertEqual(self.scan(), 1)
        self.assertEqual((self.waiting("t-e.2"), self.waiting("t-e.3")), (True, True))
        self.store["t-e.1"]["status"] = "closed"
        self.assertEqual(self.scan(), 1)
        self.assertEqual(self.started(), ["t-e.1", "t-e.2"])
        self.assertEqual((self.waiting("t-e.3"), self.store["t-e.3"]["metadata"]["fleet_sibling_wait"]),
                         (True, "t-e.2"))
        self.store["t-e.2"]["status"] = "closed"
        self.assertEqual(self.scan(), 1)
        self.assertEqual(self.started(), ["t-e.1", "t-e.2", "t-e.3"])

    def test_a_bead_left_for_the_next_scan_by_the_budget_is_held_then(self):
        self.bead("t-e.1", CLI, parent="t-e")
        self.bead("t-e.2", CLI, parent="t-e")
        self.assertEqual(self.scan(budget=1), 1)
        self.assertFalse(self.waiting("t-e.2"))
        self.assertEqual(self.scan(budget=1), 0)
        self.assertTrue(self.waiting("t-e.2"))

    def test_a_discovered_bead_under_a_sibling_is_part_of_the_epic(self):
        self.bead("t-e.1", "Files: tally/models.py", parent="t-e", status="closed")
        self.bead("t-e.2", CLI, parent="t-e", status="in_progress")
        self.store["t-e.2"]["assignee"] = "fleet"
        self.bead("t-e.1.1", "Discovered: tally/cli.py needs a flag.", parent="t-e.1")
        self.assertEqual(self.scan(), 0)
        self.assertEqual(self.store["t-e.1.1"]["metadata"]["fleet_sibling_wait"], "t-e.2")

    def test_a_bead_already_in_the_queue_is_not_held(self):
        # Its claim was taken again while its mirror is still open: it is in flight itself.
        self.bead("t-e.1", CLI, parent="t-e", status="in_progress")
        self.store["t-e.1"]["assignee"] = "fleet"
        self.bead("t-e.2", CLI, parent="t-e")
        self.mirrors["bead-o/r#t-e.2"] = {"id": "fleet-2", "status": "open", "external_ref": "bead-o/r#t-e.2"}
        self.assertEqual(self.scan(), 1)
        self.assertFalse(self.waiting("t-e.2"))

    def test_a_failed_sibling_check_starts_the_bead_and_says_so(self):
        self.bead("t-e.1", CLI, parent="t-e")
        self.bead("t-e.2", CLI, parent="t-e")
        self.assertEqual(self.scan(list_error=RuntimeError("bd down")), 2)
        self.assertTrue(any("t-e.2: sibling check failed (bd down); starting it" in line for line in self.lines))


if __name__ == "__main__":
    unittest.main()
