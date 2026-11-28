"""Which files a bead names, and which sibling in flight holds it (vap-l64b)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from unittest.mock import patch

from fleet import server_beads, sibling_order


def row(bead_id, text="", *, status="open", assignee=None, labels=()):
    return {"id": bead_id, "title": bead_id, "description": text, "status": status,
            "assignee": assignee, "labels": list(labels)}


class PathsNamedTests(unittest.TestCase):
    def test_paths_with_an_extension_or_a_trailing_slash_are_found(self):
        text = ("Add the `add` command.\n\nFiles: tally/cli.py, tests/test_cli.py, README.md, pyproject.toml,\n"
                "examples/sample.csv and the docs/ folder. See ./tally/models.py.")
        self.assertEqual(sibling_order.paths_named(text),
                         {"tally/cli.py", "tests/test_cli.py", "README.md", "pyproject.toml",
                          "examples/sample.csv", "docs/", "tally/models.py"})

    def test_no_files_label_is_needed_and_punctuation_is_dropped(self):
        self.assertEqual(sibling_order.paths_named("Change (tally/cli.py), then 'Makefile'; also .fleet.json."),
                         {"tally/cli.py", "Makefile", ".fleet.json"})

    def test_prose_versions_ids_urls_and_dotted_names_are_not_paths(self):
        for text in ("e.g. the totals, i.e. per category, and/or both",
                     "Python 3.12 or v1.2.3, bead tally-88k.3 and tally-baj.3.1",
                     "see https://example.com/docs/page.html for more",
                     "call tally.cli.main or os.path.join, self.assertEqual",
                     "claimed/in progress, read/write access, 24/7",
                     "python -m pytest -q controller/tests -k intake",
                     "go up with ../other/x.py"):
            with self.subTest(text=text):
                self.assertEqual(sibling_order.paths_named(text), set())

    def test_a_bead_names_what_its_title_and_description_name(self):
        bead = {"id": "t-1", "title": "Create tally/cli.py", "description": "Files: tests/test_cli.py"}
        self.assertEqual(sibling_order.bead_paths(bead), {"tally/cli.py", "tests/test_cli.py"})
        self.assertEqual(sibling_order.bead_paths({"id": "t-2", "title": None}), set())


class HolderTests(unittest.TestCase):
    PATHS = {"tally/cli.py", "README.md"}

    def holder(self, siblings, started=()):
        return sibling_order.holder(self.PATHS, siblings, started)

    def test_a_sibling_the_fleet_holds_that_names_the_same_file_holds_it(self):
        siblings = [row("t-1", "Files: tally/cli.py", status="in_progress", assignee="fleet")]
        self.assertEqual(self.holder(siblings), ("t-1", "tally/cli.py"))

    def test_a_ready_sibling_holds_nothing_so_two_ready_beads_never_hold_each_other(self):
        self.assertIsNone(self.holder([row("t-1", "Files: tally/cli.py")]))

    def test_a_sibling_that_waits_for_this_bead_never_holds_it(self):
        # vap-tkzf / vap-itxe: a sibling deferred behind open bd dependencies (queue mirror
        # exists, claim handed back) is waiting and must not hold its blocker or other siblings.
        waiting = {**row("t-1", "Files: tally/cli.py"),
                   "dependencies": [{"issue_id": "t-1", "depends_on_id": "t-2", "type": "blocks"}]}
        self.assertIsNone(self.holder([waiting], started={"t-1"}))
        self.assertIsNone(sibling_order.holder(self.PATHS, [waiting], {"t-1"}, "t-2"))
        self.assertIsNone(sibling_order.holder(self.PATHS, [waiting], {"t-1"}, "t-3"))
        # Once the blocker is closed, the started sibling is no longer waiting on it.
        closed_blocker = row("t-2", status="closed")
        self.assertEqual(sibling_order.holder(self.PATHS, [waiting, closed_blocker], {"t-1"}, "t-3"),
                         ("t-1", "tally/cli.py"))

    def test_indirect_wait_cycle_through_same_file_sibling_never_holds(self):
        # vap-itxe: A waits on B, B waits on C, and A & C share tally/cli.py.
        # Even if A is still claimed in_progress by fleet, A transitively waits on C
        # and must not hold C.
        a = {**row("t-a", "Files: tally/cli.py", status="in_progress", assignee="fleet"),
             "dependencies": [{"issue_id": "t-a", "depends_on_id": "t-b", "type": "blocks"}]}
        b = {**row("t-b", "Files: other.py"),
             "dependencies": [{"issue_id": "t-b", "depends_on_id": "t-c", "type": "blocks"}]}
        self.assertIsNone(sibling_order.holder(self.PATHS, [a, b], {"t-a"}, "t-c"))
        # An unrelated bead t-d is still held by the actively claimed in_progress bead t-a.
        self.assertEqual(sibling_order.holder(self.PATHS, [a, b], {"t-a"}, "t-d"), ("t-a", "tally/cli.py"))

    def test_someone_elses_claim_is_not_the_fleets_work(self):
        self.assertIsNone(self.holder([row("t-1", "tally/cli.py", status="in_progress", assignee="dalton")]))

    def test_no_file_in_common_or_no_files_named_does_not_hold(self):
        siblings = [row("t-1", "Files: tally/models.py", status="in_progress", assignee="fleet"),
                    row("t-2", "Tidy up.", status="in_progress", assignee="fleet")]
        self.assertIsNone(self.holder(siblings))
        self.assertIsNone(sibling_order.holder(set(), [row("t-1", "tally/cli.py", status="in_progress",
                                                           assignee="fleet")], ()))

    def test_a_closed_sibling_releases(self):
        self.assertIsNone(self.holder([row("t-1", "tally/cli.py", status="closed", assignee="fleet")], {"t-1"}))

    def test_a_sibling_the_fleet_gave_up_on_or_started_before_still_holds(self):
        self.assertEqual(self.holder([row("t-1", "tally/cli.py", labels=["fleet:failed", "human"])]),
                         ("t-1", "tally/cli.py"))
        # Handed to the owner with a question: open again on the server, its fleet mirror remains.
        self.assertEqual(self.holder([row("t-1", "tally/cli.py", labels=["human"])], {"t-1"}),
                         ("t-1", "tally/cli.py"))

    def test_a_waiting_sibling_never_holds(self):
        waiting = row("t-1", "tally/cli.py", status="in_progress", assignee="fleet", labels=["fleet:waiting"])
        self.assertIsNone(self.holder([waiting], {"t-1"}))

    def test_the_first_holder_in_id_order_and_its_first_shared_path_are_named(self):
        siblings = [row("t-3", "README.md tally/cli.py", status="in_progress", assignee="fleet"),
                    row("t-2", "README.md tally/cli.py", status="in_progress", assignee="fleet")]
        self.assertEqual(self.holder(siblings), ("t-2", "README.md"))

    def test_the_reason_reads_as_one_line(self):
        self.assertEqual(sibling_order.reason("t-1", "tally/cli.py"), "waiting for t-1, both change tally/cli.py")


class ServerSideTests(unittest.TestCase):
    TREE = {"e": [{"id": "e.1", "issue_type": "task"}, {"id": "e.2", "issue_type": "task"},
                  {"id": "e.3", "issue_type": "epic"}],
            "e.1": [{"id": "e.1.1", "issue_type": "bug"}], "e.2": [{"id": "e.2.1", "issue_type": "task"}],
            "e.3": [{"id": "e.3.1", "issue_type": "task"}]}
    SHOWN = {"e": {"id": "e", "issue_type": "epic"}, "e.1": {"id": "e.1", "issue_type": "task", "parent": "e"},
             "top": {"id": "top", "issue_type": "feature"}}

    def siblings(self, row):
        with patch.object(server_beads, "show", side_effect=lambda database, bead_id: self.SHOWN.get(bead_id)), \
                patch.object(server_beads, "run_json", side_effect=lambda database, args: self.TREE.get(args[3], [])):
            return sorted(found["id"] for found in server_beads.epic_siblings("tal", row))

    def test_siblings_are_every_other_bead_under_the_nearest_epic(self):
        self.assertEqual(self.siblings({"id": "e.2", "parent": "e"}), ["e.1", "e.1.1", "e.2.1", "e.3.1"])

    def test_a_discovered_bead_finds_the_epic_through_its_parent(self):
        deps = [{"depends_on_id": "e.1", "type": "parent-child"}]  # as bd list spells a parent
        self.assertEqual(self.siblings({"id": "e.1.1", "dependencies": deps}), ["e.1", "e.2", "e.2.1", "e.3.1"])

    def test_a_claim_record_without_its_parent_is_looked_up(self):
        self.assertEqual(self.siblings({"id": "e.1"}), ["e.1.1", "e.2", "e.2.1", "e.3.1"])

    def test_a_bead_under_no_epic_has_no_siblings(self):
        self.assertEqual(self.siblings({"id": "x"}), [])
        self.assertEqual(self.siblings({"id": "top.1", "parent": "top"}), [])

    def test_parking_records_the_wait_before_the_claim_goes_back(self):
        calls = []
        with patch.object(server_beads, "run",
                          side_effect=lambda database, args, actor=None, stdin=None: calls.append(args)):
            self.assertTrue(server_beads.park_behind_sibling("tal", "e.2", "e.1", "tally/cli.py", "why"))
        self.assertEqual(calls[0], ["update", "e.2", "--set-metadata", "fleet_sibling_wait=e.1",
                                    "--set-metadata", "fleet_sibling_wait_path=tally/cli.py"])
        self.assertEqual([call[0] for call in calls], ["update", "note", "label", "unclaim"])

    def test_the_wait_lasts_until_the_sibling_is_closed_or_gone(self):
        row = {"id": "e.2", "metadata": {"fleet_sibling_wait": "e.1"}}
        for shown, waits in (({"status": "in_progress"}, True), ({"status": "open"}, True),
                             ({"status": "closed"}, False), (None, False)):
            with self.subTest(shown=shown), patch.object(server_beads, "show", return_value=shown), \
                    patch.object(server_beads, "unset_metadata") as unset:
                self.assertEqual(server_beads.waits_on_sibling("tal", row), waits)
                self.assertEqual(unset.called, not waits)
        with patch.object(server_beads, "show", side_effect=AssertionError("not asked")):
            self.assertFalse(server_beads.waits_on_sibling("tal", {"id": "e.9", "metadata": {}}))


def dep(bead_id, text, *blocks):
    return {**row(bead_id, text), "dependencies": [{"depends_on_id": other, "type": "blocks"} for other in blocks]}


class UnorderedTests(unittest.TestCase):
    """Which siblings name one file with no dependency between them (vap-ifxc)."""

    def test_beads_naming_one_file_with_no_dependency_are_listed_per_path(self):
        rows = [row("e.3", "extend tally/cli.py"), row("e.1", "create tally/cli.py and README.md"),
                row("e.2", "add to tally/cli.py"), row("e.4", "write docs/usage.md")]
        self.assertEqual(sibling_order.unordered(rows), [{"path": "tally/cli.py", "beads": ["e.1", "e.2", "e.3"]}])

    def test_beads_that_depend_on_each_other_are_not_listed(self):
        rows = [row("e.1", "create tally/cli.py"), dep("e.2", "add to tally/cli.py", "e.1"),
                dep("e.3", "more in tally/cli.py", "e.2")]  # e.3 follows e.1 through e.2
        self.assertEqual(sibling_order.unordered(rows), [])

    def test_a_bead_with_no_dependency_on_the_others_lists_all_it_may_collide_with(self):
        rows = [row("e.1", "create tally/cli.py"), dep("e.2", "add to tally/cli.py", "e.1"),
                row("e.3", "more in tally/cli.py")]
        self.assertEqual(sibling_order.unordered(rows), [{"path": "tally/cli.py", "beads": ["e.1", "e.2", "e.3"]}])

    def test_a_parent_link_or_a_dependency_loop_is_no_order(self):
        linked = {**row("e.2", "add to a.py"), "dependencies": [{"depends_on_id": "e.1", "type": "parent-child"}]}
        self.assertEqual(sibling_order.unordered([row("e.1", "a.py"), linked]),
                         [{"path": "a.py", "beads": ["e.1", "e.2"]}])
        loop = [dep("e.1", "a.py", "e.2"), dep("e.2", "a.py", "e.1")]
        self.assertEqual(sibling_order.unordered(loop), [])  # each waits for the other: never started together

    def test_paths_come_in_order_and_no_file_named_is_no_overlap(self):
        rows = [row("e.1", "b.py and a.py"), row("e.2", "a.py, b.py"), row("e.3", "no file named")]
        self.assertEqual([entry["path"] for entry in sibling_order.unordered(rows)], ["a.py", "b.py"])
        self.assertEqual(sibling_order.unordered([]), [])

    def test_the_note_is_one_line_and_capped(self):
        self.assertEqual(sibling_order.serial_note([]), None)
        one = [{"epic": "e", "path": "tally/cli.py", "beads": ["e.1", "e.2", "e.3"]}]
        self.assertEqual(sibling_order.serial_note(one),
                         "e.1, e.2 and e.3 all change tally/cli.py and have no dependency between them: "
                         "they will run one after another.")
        many = [{"epic": "e", "path": f"f{i}.py", "beads": ["e.1", "e.2"]} for i in range(7)]
        note = sibling_order.serial_note(many)
        self.assertNotIn("\n", note)
        self.assertIn("e.1 and e.2 both change f0.py", note)
        self.assertIn("f2.py", note)
        self.assertNotIn("f3.py", note)
        self.assertIn("4 more", note)
        self.assertEqual(sibling_order.serial_note(many, total=30).count("27 more"), 1)


if __name__ == "__main__":
    unittest.main()
