"""Tests for bead-sourced work helpers."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import bead_work

LADDER = ["local", "frontier"]


class NamingTests(unittest.TestCase):
    def test_refs_branches_and_bodies(self):
        self.assertEqual(bead_work.external_ref("o/r", "vap-y6j.6"), "bead-o/r#vap-y6j.6")
        self.assertEqual(bead_work.branch_name("vap-y6j.6"), "bead/vap-y6j.6")
        self.assertEqual(bead_work.pr_body("vap-y6j.6"), "Bead: vap-y6j.6")

    def test_a_bead_pull_is_recognised_by_branch_and_body(self):
        pull = {"head": {"ref": "bead/vap-1a.2"}, "body": "Bead: vap-1a.2"}
        self.assertEqual(bead_work.pull_bead_id(pull), "vap-1a.2")

    def test_a_branch_alone_is_enough(self):
        self.assertEqual(bead_work.pull_bead_id({"head": {"ref": "bead/vap-1"}, "body": ""}), "vap-1")

    def test_disagreeing_branch_and_body_belong_to_no_bead(self):
        pull = {"head": {"ref": "bead/vap-1"}, "body": "Bead: vap-2"}
        self.assertIsNone(bead_work.pull_bead_id(pull))

    def test_a_pull_whose_branch_was_deleted_is_recognised_by_label_and_body(self):
        # vap-011p: once the head branch is deleted (delete_branch_after_merge), Gitea
        # reports head.ref as refs/pull/N/head and keeps the branch name in head.label.
        head = {"ref": "refs/pull/14/head", "label": "bead/vap-1a.2"}
        self.assertEqual(bead_work.pull_bead_id({"head": head, "body": "Bead: vap-1a.2"}), "vap-1a.2")
        # Without a branch to vouch for it, the body must name the same bead.
        self.assertIsNone(bead_work.pull_bead_id({"head": head, "body": ""}))
        self.assertIsNone(bead_work.pull_bead_id({"head": head, "body": "Bead: vap-2"}))
        fork = {"ref": "refs/pull/14/head", "label": "someone:bead/vap-1a.2"}
        self.assertIsNone(bead_work.pull_bead_id({"head": fork, "body": "Bead: vap-1a.2"}))

    def test_issue_and_direct_pulls_are_not_bead_pulls(self):
        for ref in ("fix/issue-5", "direct/abc", "bead/", "bead/../x", ""):
            with self.subTest(ref=ref):
                self.assertIsNone(bead_work.pull_bead_id({"head": {"ref": ref}, "body": "Bead: x"}))


class TierTests(unittest.TestCase):
    def test_a_tier_label_in_the_ladder_wins(self):
        self.assertEqual(bead_work.choose_tier(["size:l", "tier:local"], LADDER), "local")

    def test_a_tier_label_outside_the_ladder_is_ignored(self):
        self.assertEqual(bead_work.choose_tier(["tier:local-coder"], ["local", "frontier"]), "local")
        self.assertEqual(bead_work.choose_tier(["tier:claude", "size:l"], LADDER), "frontier")

    def test_size_l_starts_at_the_top(self):
        self.assertEqual(bead_work.choose_tier(["size:l"], LADDER), "frontier")

    def test_otherwise_the_bottom(self):
        self.assertEqual(bead_work.choose_tier(None, ["frontier", "local"]), "frontier")
        self.assertEqual(bead_work.choose_tier(["area:ui"], ["local", "frontier"]), "local")

    def test_unlabelled_beads_start_at_the_project_tier_like_issues(self):
        self.assertEqual(bead_work.choose_tier(None, LADDER, start="local"), "local")
        self.assertEqual(bead_work.choose_tier(["area:ui"], LADDER, start="local"), "local")

    def test_a_label_still_beats_the_project_tier(self):
        self.assertEqual(bead_work.choose_tier(["tier:frontier"], LADDER, start="local"), "frontier")
        self.assertEqual(bead_work.choose_tier(["size:l"], LADDER, start="local"), "frontier")

    def test_a_project_tier_outside_the_ladder_falls_back_to_the_bottom(self):
        self.assertEqual(bead_work.choose_tier(None, ["local", "frontier"], start="local-small"), "local")

    def test_the_retired_small_label_runs_on_local_whatever_the_project_tier(self):
        # Without the mapping a frontier project would start such a bead at frontier.
        self.assertEqual(bead_work.choose_tier(["tier:local-small"], LADDER, start="frontier"), "local")
        self.assertEqual(bead_work.choose_tier(["tier:local-small"], ["frontier"], start="frontier"), "frontier")


class TaskTextTests(unittest.TestCase):
    def test_description_acceptance_and_design_are_rendered_in_order(self):
        text = bead_work.render_task({"description": "Do X.", "acceptance_criteria": "X works.",
                                      "design": "Use Y."})
        self.assertEqual(text, "Do X.\n\n## Acceptance criteria\n\nX works.\n\n## Design notes\n\nUse Y.")

    def test_owner_answers_follow_the_description(self):
        """vap-kwlc: the next run of a bead sees what the owner answered."""
        answers = '[{"at": "2026-11-07T10:00:00+00:00", "text": "Use Postgres."}, {"text": " Keep v1. "}]'
        text = bead_work.render_task({"description": "Do X.", "design": "Use Y.",
                                      "metadata": {"fleet_owner_answers": answers}})
        self.assertEqual(text, "Do X.\n\n## Owner answers\n\n2026-11-07T10:00:00+00:00:\nUse Postgres.\n\n"
                               "Earlier:\nKeep v1.\n\n## Design notes\n\nUse Y.")
        for broken in ("not json", "{}", '[1, {"at": "x"}]', ""):
            with self.subTest(broken=broken):
                self.assertEqual(bead_work.render_task({"description": "Do X.",
                                                        "metadata": {"fleet_owner_answers": broken}}), "Do X.")

    # vap-vi32: a worker saw only its small bead. One followed a discovered bead's "standardise
    # on exit status 1" against the epic's "exit 2 on bad input"; one built in M1 what M2 owned.

    EPIC = {"id": "tally-88k", "title": "M2 command line", "description": "Exit 2 on bad input.\n" + "y" * 9000}

    def test_a_bead_under_an_epic_gets_the_epics_text(self):
        text = bead_work.render_context(self.EPIC)
        self.assertTrue(text.startswith("\n\n## Epic tally-88k: M2 command line\n"))
        self.assertIn("Exit 2 on bad input.", text)
        self.assertLess(len(text), bead_work.EPIC_CONTEXT_CHARS + 400)
        self.assertNotIn("the epic wins", text)
        self.assertEqual(bead_work.render_context(None), "")

    def test_a_fleet_filed_bead_is_told_the_epic_wins_and_shown_where_it_came_from(self):
        source = {"id": "tally-88k.3", "title": "tally months", "description": "Print months.",
                  "acceptance_criteria": "Exit 2 on a bad month."}
        text = bead_work.render_context(self.EPIC, source=source, fleet_filed=True)
        self.assertIn("the epic wins", text)
        self.assertIn("## Discovered while working tally-88k.3: tally months", text)
        self.assertIn("Print months.", text)
        self.assertIn("Exit 2 on a bad month.", text)

    def test_a_fleet_filed_bead_is_told_what_later_epics_own(self):
        later = [{"id": "tally-88k", "title": "M2 command line", "description": "The tally command."}]
        text = bead_work.render_context({"id": "tally-baj", "title": "M1", "description": "No CLI."},
                                        later=later, fleet_filed=True)
        self.assertIn("- tally-88k: M2 command line: The tally command.", text)
        self.assertIn("Do not build", text)

    def test_empty_fields_add_no_heading(self):
        self.assertEqual(bead_work.render_task({"description": "Do X.", "design": "  "}), "Do X.")
        self.assertEqual(bead_work.render_task({}), "")


class LearnedFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / bead_work.LEARNED_FILE

    def test_lines_are_cleaned_bounded_and_the_file_removed(self):
        self.path.write_text("## Learned\n- Tests run from OpenHands/ctrlhost\n\n* bd is at ~/.local/bin\x07\n"
                             "third\nfourth is dropped\n")
        self.assertEqual(bead_work.read_learned(self.temp.name),
                         ["Tests run from OpenHands/ctrlhost", "bd is at ~/.local/bin", "third"])
        self.assertFalse(self.path.exists())

    def test_overlong_lines_are_dropped_not_truncated(self):
        self.path.write_text("x" * 301 + "\nshort\n")
        self.assertEqual(bead_work.read_learned(self.temp.name), ["short"])

    def test_a_symlink_is_never_followed_and_is_removed(self):
        target = Path(self.temp.name) / "secret"
        target.write_text("host secret\n")
        os.symlink(target, self.path)
        self.assertEqual(bead_work.read_learned(self.temp.name), [])
        self.assertFalse(self.path.is_symlink())
        self.assertTrue(target.exists())

    def test_a_huge_file_yields_nothing_and_is_removed(self):
        self.path.write_text("a\n" * 10_000)
        self.assertEqual(bead_work.read_learned(self.temp.name), [])
        self.assertFalse(self.path.exists())

    def test_no_file_is_no_lines(self):
        self.assertEqual(bead_work.read_learned(self.temp.name), [])

    def test_metadata_round_trip_and_memory_keys(self):
        stored = {"learned": json.dumps(["a", "b"])}
        self.assertEqual(bead_work.learned_from_metadata(stored), ["a", "b"])
        self.assertEqual(bead_work.learned_from_metadata({"learned": ""}), [])
        self.assertEqual(bead_work.learned_from_metadata({"learned": "not json"}), [])
        self.assertEqual(bead_work.learned_from_metadata({}), [])
        self.assertEqual(bead_work.memory_entries("vap-1", ["a", "b"]),
                         [("fleet-vap-1-1", "a"), ("fleet-vap-1-2", "b")])


class HandbackReasonTests(unittest.TestCase):
    """vap-tkzf: the structured first line of .fleet-needs-owner.md."""

    def test_the_first_line_names_the_beads_the_work_waits_for(self):
        text = "fleet-reason: waits_for vap-2, vap-e.3\n\nThe parser from vap-2 is not merged yet."
        self.assertEqual(bead_work.handback_waits(text), ["vap-2", "vap-e.3"])
        self.assertEqual(bead_work.handback_waits("fleet-reason: waits_for vap-2 vap-2  vap-3\n"), ["vap-2", "vap-3"])
        self.assertEqual(bead_work.handback_waits("Fleet-Reason:waits_for vap-2"), ["vap-2"])

    def test_anything_else_is_an_ordinary_question(self):
        for text in ("", "Postgres or SQLite?", "Postgres?\nfleet-reason: waits_for vap-2",  # not the first line
                     "fleet-reason: budget vap-2",  # unknown kind
                     "fleet-reason: waits_for", "fleet-reason: waits_for ,",  # no ids
                     "fleet-reason: waits_for vap-2 and vap-3 land",  # prose, not ids
                     "fleet-reason: waits_for vap-2; rm -rf", "fleet-reason: waits_for -x",
                     "fleet-reason: waits_for " + " ".join(f"vap-{n}" for n in range(11)),  # too many
                     "waits_for: vap-2", None, 7):
            self.assertEqual(bead_work.handback_waits(text), [], text)


if __name__ == "__main__":
    unittest.main()
