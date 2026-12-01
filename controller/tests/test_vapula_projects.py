"""The Projects page's read-only view over a repository's beads (vap-a2dx.6, slice A)."""

from __future__ import annotations

import sys
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula import projects
from vapula.config import Contact


def bead(bead_id, *, status="open", kind="task", parent=None, labels=None, blocks=(), metadata=None,
         title=None, priority=2, assignee=None):
    deps = [{"issue_id": bead_id, "depends_on_id": parent, "type": "parent-child"}] if parent else []
    deps += [{"issue_id": bead_id, "depends_on_id": other, "type": "blocks"} for other in blocks]
    row = {"id": bead_id, "title": title or f"Title {bead_id}", "status": status, "issue_type": kind,
           "priority": priority, "dependencies": deps}
    if parent:
        row["parent"] = parent
    if labels:
        row["labels"] = labels
    if metadata:
        row["metadata"] = metadata
    if assignee:
        row["assignee"] = assignee
    return row


def by_id(items):
    return {item["id"]: item for item in items}


def live(*bead_ids):
    """Ticket links for *bead_ids* whose newest worker is live now."""
    return {bead_id: {"thread_id": f"t-{bead_id}", "contact": "claude", "state": "running",
                      "live": {"thread_id": f"t-{bead_id}", "contact": "claude"}} for bead_id in bead_ids}


class RepoViewTests(unittest.TestCase):
    def test_epics_hold_their_descendants_with_blocking_edges_only(self):
        rows = [
            bead("p-1", kind="epic", labels=["agent:claude"]),
            bead("p-1.1", parent="p-1", status="closed"),
            bead("p-1.2", parent="p-1", blocks=["p-1.1"]),
            bead("p-1.3", kind="epic", parent="p-1"),
            bead("p-1.3.1", parent="p-1.3", blocks=["p-1.2", "elsewhere-9"]),
            bead("p-9"),  # under no epic: not part of any project
            bead("p-2", kind="epic", status="closed"),
            bead("p-2.1", parent="p-2", status="closed"),
        ]
        view = projects.repo_view(rows)
        self.assertEqual([epic["id"] for epic in view["epics"]], ["p-1"])  # closed epics are history
        beads = by_id(view["beads"])
        self.assertEqual(set(beads), {"p-1", "p-1.1", "p-1.2", "p-1.3", "p-1.3.1"})
        self.assertEqual(beads["p-1.2"]["depends_on"], ["p-1.1"])
        self.assertEqual(beads["p-1.3.1"]["depends_on"], ["p-1.2"])  # outside the view: not drawn
        self.assertEqual(beads["p-1.3.1"]["epic"], "p-1")
        self.assertEqual(beads["p-1.3.1"]["parent"], "p-1.3")
        self.assertEqual(beads["p-1.3.1"]["agent"], "claude")  # inherited from the nearest pin
        epic = view["epics"][0]
        self.assertEqual(epic["agent"], "claude")
        self.assertEqual(epic["counts"], {"total": 3, "done": 1, "in_progress": 0, "needs_owner": 0})

    def test_parent_is_read_from_the_parent_child_dependency_when_the_field_is_missing(self):
        child = bead("p-1.1", parent="p-1")
        del child["parent"]
        view = projects.repo_view([bead("p-1", kind="epic"), child])
        self.assertEqual(by_id(view["beads"])["p-1.1"]["epic"], "p-1")

    def test_a_nearer_pin_wins_over_the_epic(self):
        rows = [bead("p-1", kind="epic", labels=["agent:claude"]),
                bead("p-1.1", parent="p-1", labels=["agent:codex"]),
                bead("p-1.2", parent="p-1", labels=["team:core"])]
        beads = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual(beads["p-1.1"]["agent"], "codex")
        self.assertIsNone(beads["p-1.2"]["agent"])
        self.assertEqual(beads["p-1.2"]["team"], "core")

    def test_bead_states(self):
        rows = [
            bead("p-1", kind="epic", labels=["agent:claude"]),
            bead("p-1.1", parent="p-1", status="closed", labels=["assumed"]),
            bead("p-1.2", parent="p-1", status="in_progress", assignee="fleet"),
            bead("p-1.3", parent="p-1", status="in_progress", assignee="fleet",
                 metadata={"fleet_usage_wait_until": "2026-11-02T20:00:00+00:00"}),
            bead("p-1.4", parent="p-1", labels=["human"]),
            bead("p-1.5", parent="p-1", labels=["human", "fleet:failed"]),
            bead("p-1.6", parent="p-1", blocks=["p-1.4"]),
            bead("p-1.7", parent="p-1"),
            bead("p-1.8", parent="p-1", labels=["fleet:waiting"]),
            bead("p-1.9", parent="p-1", status="blocked"),
            bead("p-1.10", parent="p-1", status="deferred"),
        ]
        states = {item["id"]: item["state"] for item in projects.repo_view(rows, live("p-1.2"))["beads"]}
        self.assertEqual(states, {
            "p-1": "epic", "p-1.1": "done", "p-1.2": "in-progress", "p-1.3": "usage-wait",
            "p-1.4": "needs-owner", "p-1.5": "failed", "p-1.6": "blocked", "p-1.7": "ready",
            "p-1.8": "blocked", "p-1.9": "blocked", "p-1.10": "deferred"})

    def test_needs_owner_and_assumption_lists(self):
        rows = [bead("p-1", kind="epic"),
                bead("p-1.1", parent="p-1", status="closed", labels=["assumed"]),
                bead("p-1.2", parent="p-1", labels=["human"], priority=0),
                bead("p-1.3", parent="p-1", labels=["human", "fleet:failed"], priority=1),
                bead("p-1.4", parent="p-1", status="closed", labels=["human"]),  # answered and done
                bead("p-9", labels=["human"])]  # not under an epic
        view = projects.repo_view(rows)
        self.assertEqual([(item["id"], item["state"]) for item in view["needs_owner"]],
                         [("p-1.2", "needs-owner"), ("p-1.3", "failed")])
        self.assertEqual([item["id"] for item in view["assumptions"]], ["p-1.1"])

    def test_epic_and_overall_run_state(self):
        def state(*children, labels=("agent:claude",), tickets=None):
            rows = [bead("p-1", kind="epic", labels=list(labels))]
            rows += [bead(f"p-1.{n}", parent="p-1", **spec) for n, spec in enumerate(children, 1)]
            view = projects.repo_view(rows, live("p-1.1") if tickets is None else tickets)
            return view["epics"][0]["state"], view["state"]

        wait = {"status": "in_progress", "metadata": {"fleet_usage_wait_until": "2026-11-02T20:00:00Z"}}
        self.assertEqual(state({"status": "in_progress"}, {}), ("running", "running"))
        self.assertEqual(state({"status": "in_progress"}, wait), ("running", "running"))
        self.assertEqual(state(wait, {}), ("usage-wait", "usage-wait"))
        # Claimed, but its builder and reviewer finished and the scanner has not published it yet.
        finished = {"p-1.1": {"thread_id": "t-1", "contact": "claude", "state": "finished"}}
        self.assertEqual(state({"status": "in_progress"}, wait, tickets=finished), ("between-runs", "between-runs"))
        self.assertEqual(state({"status": "in_progress"}, {}, tickets={}), ("between-runs", "between-runs"))
        self.assertEqual(state({"status": "closed"}, {}), ("queued", "queued"))
        self.assertEqual(state({}, labels=()), ("not-started", "not-started"))
        self.assertEqual(state({"status": "closed"}, {"labels": ["human"]}), ("needs-owner", "needs-owner"))
        self.assertEqual(state({"status": "closed"}), ("finished", "finished"))
        self.assertEqual(state({"labels": ["fleet:failed", "human"]}), ("needs-owner", "needs-owner"))
        self.assertEqual(projects.repo_view([])["state"], "empty")

    def test_the_headline_never_says_finished_while_beads_wait_on_the_owner(self):
        rows = [bead("p-1", kind="epic", labels=["agent:claude"]), bead("p-1.1", parent="p-1", status="closed"),
                bead("p-2", kind="epic", labels=["agent:claude"]), bead("p-2.1", parent="p-2", labels=["human"])]
        view = projects.repo_view(rows)
        self.assertEqual([epic["state"] for epic in view["epics"]], ["finished", "needs-owner"])
        self.assertEqual(view["state"], "needs-owner")
        rows.append(bead("p-2.2", parent="p-2", status="in_progress"))
        self.assertEqual(projects.repo_view(rows, live("p-2.2"))["state"], "running")  # work still going outranks it

    def test_a_bad_reset_time_does_not_break_the_view(self):
        rows = [bead("p-1", kind="epic"),
                bead("p-1.1", parent="p-1", status="in_progress", metadata={"fleet_usage_wait_until": 5}),
                bead("p-1.2", parent="p-1", status="in_progress",
                     metadata={"fleet_usage_wait_until": "2026-11-02T22:00:00Z"})]
        view = projects.repo_view(rows)
        self.assertEqual(by_id(view["beads"])["p-1.1"]["usage_wait_until"], "5")
        self.assertEqual(view["state"], "usage-wait")

    def test_epic_lanes_follow_blocking_then_priority_then_age(self):
        # vap-aab2: Allstotle's ids sort M5 (042), M3 (avs), M4 (pch); the lanes must read M3, M4, M5.
        rows = [bead("a-042", kind="epic", blocks=["a-pch"]), bead("a-042.1", parent="a-042"),
                bead("a-avs", kind="epic"), bead("a-avs.1", parent="a-avs"),
                bead("a-pch", kind="epic", blocks=["a-avs"]), bead("a-pch.1", parent="a-pch"),
                {**bead("a-zz", kind="epic", priority=1), "created_at": "2026-11-02"}, bead("a-zz.1", parent="a-zz"),
                {**bead("a-yy", kind="epic", priority=1), "created_at": "2026-11-01"}, bead("a-yy.1", parent="a-yy")]
        view = projects.repo_view(rows)
        self.assertEqual([epic["id"] for epic in view["epics"]], ["a-yy", "a-zz", "a-avs", "a-pch", "a-042"])
        loop = [bead("b-2", kind="epic", blocks=["b-1"]), bead("b-1", kind="epic", blocks=["b-2"])]
        self.assertEqual([epic["id"] for epic in projects.repo_view(loop)["epics"]], ["b-1", "b-2"])

    def test_a_bead_held_behind_a_sibling_names_it_and_says_why(self):
        # vap-l64b: intake holds a bead while a sibling in flight changes the same file.
        held = {"fleet_sibling_wait": "p-1.1", "fleet_sibling_wait_path": "tally/cli.py"}
        rows = [bead("p-1", kind="epic"), bead("p-1.1", parent="p-1", status="in_progress", assignee="fleet"),
                bead("p-1.2", parent="p-1", labels=["fleet:waiting"], metadata=held),
                bead("p-1.3", parent="p-1", metadata=held)]  # woken: the keys alone hold nothing
        items = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual((items["p-1.2"]["state"], items["p-1.2"]["blocked_by"], items["p-1.2"]["wait"]),
                         ("blocked", ["p-1.1"], "waiting for p-1.1, both change tally/cli.py"))
        self.assertEqual((items["p-1.3"]["state"], items["p-1.3"]["blocked_by"], items["p-1.3"]["wait"]),
                         ("ready", [], None))

    def test_a_bead_deferred_behind_the_beads_it_waits_for_reads_blocked_by_them(self):
        # vap-tkzf: a hand-back that only waits for open beads adds dependencies, no human label.
        rows = [bead("p-1", kind="epic"), bead("p-1.1", parent="p-1", status="in_progress", assignee="fleet"),
                bead("p-1.2", parent="p-1", status="closed"),
                {**bead("p-1.3", parent="p-1", blocks=["p-1.1", "p-1.2"], metadata={"fleet_handback_deferrals": "1"}),
                 "notes": "Fleet deferred this bead: its agent reported that it only waits for p-1.1."}]
        view = projects.repo_view(rows)
        item = by_id(view["beads"])["p-1.3"]
        self.assertEqual((item["state"], item["blocked_by"]), ("blocked", ["p-1.1"]))
        self.assertEqual(view["needs_owner"], [])

    def test_work_under_a_blocked_epic_is_blocked_as_bd_ready_sees_it(self):
        rows = [bead("a-avs", kind="epic"), bead("a-avs.1", parent="a-avs"),
                bead("a-pch", kind="epic", blocks=["a-avs"]), bead("a-pch.1", parent="a-pch"),
                bead("a-pch.2", parent="a-pch", blocks=["a-pch.1"]),
                bead("a-pch.3", kind="epic", parent="a-pch"), bead("a-pch.3.1", parent="a-pch.3")]
        items = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual((items["a-avs.1"]["state"], items["a-avs.1"]["blocked_by"]), ("ready", []))
        for nested in ("a-pch.1", "a-pch.3.1"):
            self.assertEqual((items[nested]["state"], items[nested]["blocked_by"], items[nested]["blocked_via"]),
                             ("blocked", ["a-avs"], "a-pch"))
        # Its own open blocker is named first, with no epic in between.
        self.assertEqual((items["a-pch.2"]["blocked_by"], items["a-pch.2"]["blocked_via"]), (["a-pch.1"], None))
        rows[0]["status"] = rows[1]["status"] = "closed"
        items = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual((items["a-pch.1"]["state"], items["a-pch.1"]["blocked_via"]), ("ready", None))
        self.assertEqual(items["a-pch.3.1"]["state"], "ready")

    def test_a_finished_project_keeps_its_epics_under_finished(self):
        # vap-kik1: Allstotle ended and the page said only "No open epics".
        rows = [bead("a-1", kind="epic", status="closed"), bead("a-1.1", parent="a-1", status="closed"),
                bead("a-1.2", kind="epic", parent="a-1", status="closed"),
                bead("a-1.2.1", parent="a-1.2", status="closed"), bead("a-1.3", parent="a-1", status="deferred"),
                bead("a-2", kind="epic", status="closed"), bead("loose", status="closed")]
        rows[0]["closed_at"], rows[0]["close_reason"] = "2026-11-08T07:00:00Z", "Merged in PR #50"
        view = projects.repo_view(rows)
        self.assertEqual((view["epics"], view["beads"]), ([], []))
        finished = by_id(view["finished"])
        self.assertEqual(set(finished), {"a-1", "a-2"})
        self.assertEqual((finished["a-1"]["closed_at"], finished["a-1"]["close_reason"]),
                         ("2026-11-08T07:00:00Z", "Merged in PR #50"))
        self.assertEqual(finished["a-1"]["counts"]["total"], 3)
        self.assertEqual({item["id"]: item["epic"] for item in view["finished_beads"]},
                         {"a-1": "a-1", "a-1.1": "a-1", "a-1.2": "a-1", "a-1.2.1": "a-1", "a-1.3": "a-1", "a-2": "a-2"})
        self.assertEqual(view["totals"], {"closed": 2, "deferred": 1, "open": 0})
        self.assertTrue(view["complete"])
        self.assertEqual(view["state"], "finished")

    def test_an_epic_shows_its_journey_walk(self):
        # vap-c6o8: the children merged; the epic stays open while its journeys are walked.
        rows = [bead("w-1", kind="epic", metadata={"fleet_walk_state": "running",
                                                   "fleet_walk_summary": "Journey walk 1: 0 of 1 journeys passed; 1 bug filed."}),
                bead("w-1.1", parent="w-1", status="closed"), bead("w-2", kind="epic"), bead("w-2.1", parent="w-2")]
        epics = by_id(projects.repo_view(rows)["epics"])
        self.assertEqual(epics["w-1"]["walk"], {"state": "running",
                                                "summary": "Journey walk 1: 0 of 1 journeys passed; 1 bug filed."})
        self.assertIsNone(epics["w-2"]["walk"])

    def test_open_and_finished_epics_side_by_side(self):
        rows = [bead("m-1", kind="epic"), bead("m-1.1", parent="m-1"),
                bead("m-1.2", parent="m-1", status="closed"),
                bead("m-2", kind="epic", status="closed"), bead("m-2.1", parent="m-2", status="closed")]
        view = projects.repo_view(rows)
        self.assertEqual([epic["id"] for epic in view["epics"]], ["m-1"])
        self.assertEqual([epic["id"] for epic in view["finished"]], ["m-2"])
        self.assertNotIn("m-2.1", by_id(view["beads"]))  # an open lane keeps its own closed beads only
        self.assertEqual(view["totals"], {"closed": 2, "deferred": 0, "open": 1})
        self.assertFalse(view["complete"])
        self.assertFalse(projects.repo_view([bead("x")])["complete"])  # no epics: nothing to complete

    def test_an_open_epic_under_a_closed_epic_gets_its_own_lane(self):
        rows = [bead("p-1", kind="epic", status="closed"),
                bead("p-1.1", parent="p-1", status="closed"),
                bead("p-1.2", kind="epic", parent="p-1", labels=["agent:claude"]),
                bead("p-1.2.1", parent="p-1.2"),
                bead("p-3", kind="epic", status="closed"),
                bead("p-3.1", kind="epic", parent="p-3", status="closed"),
                bead("p-3.1.1", parent="p-3.1")]  # open, but every epic above it is closed
        view = projects.repo_view(rows)
        lanes = by_id(view["epics"])
        self.assertEqual(set(lanes), {"p-1.2", "p-3"})
        self.assertFalse(lanes["p-1.2"]["closed"])
        self.assertTrue(lanes["p-3"]["closed"])  # kept as a lane so the stranded bead shows
        beads = by_id(view["beads"])
        self.assertEqual(beads["p-1.2.1"]["epic"], "p-1.2")
        self.assertIsNone(beads["p-1.2"]["parent"])
        self.assertEqual(beads["p-3.1.1"]["epic"], "p-3")
        self.assertNotIn("p-1.1", beads)  # closed work under a closed epic is history
        self.assertEqual(lanes["p-3"]["counts"]["total"], 1)

    def test_deep_nesting_is_never_dropped(self):
        rows = [bead("p-0", kind="epic", labels=["agent:claude"])]
        for depth in range(1, 15):
            rows.append(bead(f"p-{depth}", kind="epic" if depth < 14 else "task", parent=f"p-{depth - 1}"))
        beads = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual(beads["p-14"]["epic"], "p-0")
        self.assertEqual(beads["p-14"]["agent"], "claude")

    def test_usage_wait_reports_the_earliest_reset(self):
        rows = [bead("p-1", kind="epic", labels=["agent:codex"]),
                bead("p-1.1", parent="p-1", status="in_progress",
                     metadata={"fleet_usage_wait_until": "2026-11-03T01:00:00Z",
                               "fleet_usage_wait_provider": "codex"}),
                bead("p-1.2", parent="p-1", status="in_progress",
                     metadata={"fleet_usage_wait_until": "2026-11-02T22:00:00Z"})]
        view = projects.repo_view(rows)
        self.assertEqual(view["usage_wait_until"], "2026-11-02T22:00:00Z")
        self.assertEqual(view["epics"][0]["usage_wait_until"], "2026-11-02T22:00:00Z")
        self.assertEqual(by_id(view["beads"])["p-1.1"]["usage_wait_provider"], "codex")

    def test_held_beads_show_their_released_branch(self):
        rows = [bead("p-1", kind="epic", labels=["agent:claude"]),
                bead("p-1.1", parent="p-1", status="in_progress", labels=["fleet:held"]),
                bead("p-1.2", parent="p-1", labels=["fleet:held"],
                     metadata={"fleet_released_branch": "vapula/released/p-1.2"}),
                bead("p-1.3", parent="p-1", status="closed", labels=["fleet:held"])]
        view = projects.repo_view(rows)
        items = by_id(view["beads"])
        self.assertEqual([items[i]["state"] for i in ("p-1.1", "p-1.2", "p-1.3")], ["held", "held", "done"])
        self.assertEqual(items["p-1.2"]["released_branch"], "vapula/released/p-1.2")
        self.assertIsNone(items["p-1.1"]["released_branch"])
        self.assertEqual((view["epics"][0]["state"], view["state"]), ("held", "held"))
        rows.append(bead("p-1.4", parent="p-1", status="in_progress"))
        self.assertEqual(projects.repo_view(rows, live("p-1.4"))["state"], "running")

    def test_rows_that_are_not_beads_are_refused(self):
        for rows in ({"id": "x"}, [{"title": "no id"}], ["p-1"], [{"id": 3}]):
            with self.subTest(rows=rows):
                with self.assertRaises(ValueError):
                    projects.repo_view(rows)

    def test_a_parent_cycle_does_not_hang(self):
        rows = [bead("p-1", kind="epic", parent="p-2"), bead("p-2", kind="epic", parent="p-1"),
                bead("p-1.1", parent="p-1")]
        view = projects.repo_view(rows)
        self.assertEqual(set(by_id(view["beads"])), {"p-1", "p-2", "p-1.1"})  # each shown once

    def test_the_scanners_phase_is_shown_only_while_the_bead_is_claimed(self):
        phase = {"fleet_phase": "publication-review:review-running", "fleet_phase_at": "2026-11-06T19:00:00Z"}
        rows = [bead("p-1", kind="epic"), bead("p-1.1", parent="p-1", status="in_progress", metadata=phase),
                bead("p-1.2", parent="p-1", status="closed", metadata=phase), bead("p-1.3", parent="p-1")]
        items = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual((items["p-1.1"]["phase"], items["p-1.1"]["phase_at"], items["p-1.1"]["state"]),
                         ("publication-review:review-running", "2026-11-06T19:00:00Z", "between-runs"))
        self.assertEqual((items["p-1.2"]["phase"], items["p-1.3"]["phase"]), (None, None))

    def test_a_due_review_carries_the_scanners_wait_reason_while_claimed(self):
        wait = {"fleet_phase": "publication-review:pending", "fleet_wait": "waiting for codex review usage"}
        rows = [bead("p-1", kind="epic"), bead("p-1.1", parent="p-1", status="in_progress", metadata=wait),
                bead("p-1.2", parent="p-1", status="open", metadata=wait),
                bead("p-1.3", parent="p-1", status="in_progress", metadata={"fleet_wait": ""})]
        items = by_id(projects.repo_view(rows)["beads"])
        self.assertEqual([items[b]["wait"] for b in ("p-1.1", "p-1.2", "p-1.3")],
                         ["waiting for codex review usage", None, None])

    def test_a_bead_with_a_pull_request_carries_its_link_and_state(self):
        # vap-iriw: every bead row links its pull request and says open, CI running, merged or closed.
        def pr(state, **extra):
            return {"fleet_pr": "7", "fleet_pr_url": "https://g/o/r/pulls/7", "fleet_pr_state": state, **extra}
        rows = [bead("p-1", kind="epic"),
                bead("p-1.1", parent="p-1", status="in_progress", metadata=pr("open")),
                bead("p-1.2", parent="p-1", status="in_progress",
                     metadata=pr("open", fleet_phase="awaiting-ci")),
                bead("p-1.3", parent="p-1", status="closed",
                     metadata=pr("merged", fleet_pr_merged_at="2026-11-08T15:00:00Z")),
                bead("p-1.4", parent="p-1", status="open", metadata=pr("closed")),
                bead("p-1.5", parent="p-1", status="open", metadata=pr("open")),
                bead("p-1.6", parent="p-1"),
                bead("p-1.7", parent="p-1", metadata={**pr("open"), "fleet_pr_url": "javascript:alert(1)"})]
        items = by_id(projects.repo_view(rows)["beads"])
        link = {"number": 7, "url": "https://g/o/r/pulls/7"}
        self.assertEqual(items["p-1.1"]["pull"], {**link, "state": "open", "merged_at": None})
        self.assertEqual(items["p-1.2"]["pull"]["state"], "ci")
        self.assertEqual(items["p-1.3"]["pull"], {**link, "state": "merged", "merged_at": "2026-11-08T15:00:00Z"})
        self.assertEqual(items["p-1.4"]["pull"]["state"], "closed")
        self.assertEqual(items["p-1.5"]["pull"], {**link, "state": None, "merged_at": None})  # no longer claimed
        self.assertIsNone(items["p-1.6"]["pull"])
        self.assertIsNone(items["p-1.7"]["pull"])  # only a web link is ever linked

    def test_a_finished_epics_beads_keep_their_merged_pull_requests(self):
        merged = {"fleet_pr": "7", "fleet_pr_url": "https://g/o/r/pulls/7", "fleet_pr_state": "merged"}
        rows = [bead("p-1", kind="epic", status="closed"),
                bead("p-1.1", parent="p-1", status="closed", metadata=merged)]
        view = projects.repo_view(rows)
        self.assertEqual(by_id(view["finished_beads"])["p-1.1"]["pull"]["state"], "merged")

    def test_ticket_threads_link_their_beads(self):
        rows = [bead("p-1", kind="epic"), bead("p-1.1", parent="p-1", status="in_progress")]
        links = {"p-1.1": {"thread_id": "t-fleet-1", "contact": "frontier", "state": "running"}}
        beads = by_id(projects.repo_view(rows, tickets=links)["beads"])
        self.assertEqual(beads["p-1.1"]["ticket"], links["p-1.1"])
        self.assertIsNone(beads["p-1"]["ticket"])


class TicketLinkTests(unittest.TestCase):
    def test_newest_ticket_per_bead_with_the_contact_that_lists_it(self):
        contacts = (Contact("local", "Local", "local", None, ("tickets",)),
                    Contact("frontier", "Frontier", "frontier", None, ("tickets",)),
                    Contact("claude", "Claude", "frontier", "claude", ("direct",)),
                    Contact("codex", "Vector", "frontier", "codex", ("direct",), archived=True))
        threads = [  # newest first, as the store returns them
            {"id": "t-c3", "title": "p-1.1 Again", "contact": "codex", "tier": "frontier", "state": "running"},
            {"id": "t-c2", "title": "p-1.1 First go", "tier": "local", "state": "finished"},
            {"id": "t-c1", "title": "p-1.10 Other", "tier": "local", "state": "finished"},
            {"id": "t-c0", "title": "Fix #4", "tier": "local", "state": "finished"},
            {"id": "t-c9", "title": "p-1.2 Nobody lists", "tier": "gpu", "state": "running"},
            {"id": "t-c8", "title": "p-1.3 Unknown agent", "contact": "deleted", "tier": "frontier",
             "state": "finished"},
            {"id": "t-c7", "title": "p-1.4 Legacy", "tier": "frontier", "state": "finished"},
        ]
        links = projects.ticket_links(threads, contacts)
        self.assertEqual(links["p-1.1"], {"thread_id": "t-c3", "contact": "codex", "state": "running",
                                          "live": {"thread_id": "t-c3", "contact": "codex"}})
        self.assertIsNone(links["p-1.10"]["live"])
        self.assertEqual(links["p-1.10"]["thread_id"], "t-c1")
        self.assertIsNone(links["p-1.2"]["contact"])
        self.assertIsNone(links["p-1.3"]["contact"])
        self.assertEqual(links["p-1.4"]["contact"], "frontier")
        self.assertNotIn("Fix", links)

    def test_a_live_review_is_the_beads_live_run_but_not_its_run(self):
        threads = [{"id": "t-r", "title": "p-1.1 Review: Add X", "tier": "local", "state": "running"},
                   {"id": "t-b", "title": "p-1.1 Add X", "tier": "local", "state": "finished"},
                   {"id": "t-r2", "title": "p-1.2 Review: Only a review", "tier": "local", "state": "finished"}]
        contacts = (Contact("local", "Local", "local", None, ("tickets",)),)
        links = projects.ticket_links(threads, contacts)
        self.assertEqual((links["p-1.1"]["thread_id"], links["p-1.1"]["live"]),
                         ("t-b", {"thread_id": "t-r", "contact": "local"}))
        self.assertEqual((links["p-1.2"]["thread_id"], links["p-1.2"]["live"]), ("t-r2", None))


class EnrollHintTests(unittest.TestCase):
    def test_command_and_config_from_the_repository_name(self):
        hint = projects.enroll_hint("acme/Example-Suite")
        self.assertEqual(hint["prefix"], "Example-Suite")
        self.assertEqual(hint["database"], "Example_Suite")
        self.assertEqual(hint["command"], "beads-enroll Example-Suite")
        self.assertEqual(hint["fleet_json"], {"beads": {"database": "Example_Suite"}})

    def test_an_enrolled_database_is_kept(self):
        self.assertEqual(projects.enroll_hint("acme/vapula", "vap")["fleet_json"], {"beads": {"database": "vap"}})

    def test_a_name_beads_enroll_would_refuse_gets_no_command(self):
        for repo in ("acme/1st", "acme/.hidden", "acme/trailing-"):
            with self.subTest(repo=repo):
                hint = projects.enroll_hint(repo)
                self.assertIsNone(hint["command"])
                self.assertIsNone(hint["fleet_json"])


class BeadsCacheTests(unittest.TestCase):
    def test_forget_reloads_one_database_on_the_next_read(self):
        calls = []
        cache = projects.BeadsCache(lambda database: calls.append(database) or [], ttl=15, clock=lambda: 0.0)
        cache.rows("a"), cache.rows("b")
        cache.forget("a")
        cache.rows("a"), cache.rows("b")
        self.assertEqual(calls, ["a", "b", "a"])

    def test_reads_once_per_database_within_the_ttl(self):
        now = [100.0]
        calls = []

        def load(database):
            calls.append(database)
            return [bead(f"{database}-{len(calls)}")]

        cache = projects.BeadsCache(load, ttl=15, clock=lambda: now[0])
        first = cache.rows("a")
        self.assertIs(cache.rows("a"), first)
        cache.rows("b")
        now[0] += 15.1
        cache.rows("a")
        self.assertEqual(calls, ["a", "b", "a"])

    def test_a_failure_is_cached_for_the_ttl_too(self):
        now = [0.0]
        outcomes = [RuntimeError("down"), [bead("a-1")]]

        def load(database):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        cache = projects.BeadsCache(load, ttl=15, clock=lambda: now[0])
        for _ in range(2):  # a stalled server is asked once per ttl, not once per poll
            with self.assertRaises(RuntimeError):
                cache.rows("a")
        now[0] += 15.1
        self.assertEqual(cache.rows("a")[0]["id"], "a-1")

    def test_rows_that_are_not_beads_fail_inside_the_cache(self):
        calls = []
        cache = projects.BeadsCache(lambda database: calls.append(database) or [{"title": "no id"}],
                                    ttl=15, clock=lambda: 0.0)
        for _ in range(2):
            with self.assertRaises(ValueError):
                cache.rows("a")
        self.assertEqual(calls, ["a"])

    def test_one_load_per_database_at_a_time(self):
        started, release, calls = threading.Event(), threading.Event(), []

        def load(database):
            calls.append(database)
            if database == "a":
                started.set()
                release.wait(5)
            return [bead(f"{database}-1")]

        cache = projects.BeadsCache(load, ttl=15, clock=lambda: 0.0)
        results = []
        first = threading.Thread(target=lambda: results.append(cache.rows("a")))
        first.start()
        self.assertTrue(started.wait(5))
        second = threading.Thread(target=lambda: results.append(cache.rows("a")))
        second.start()
        self.assertEqual(cache.rows("b")[0]["id"], "b-1")  # another database is not held up
        release.set()
        first.join(5)
        second.join(5)
        self.assertEqual(calls, ["a", "b"])
        self.assertIs(results[0], results[1])


if __name__ == "__main__":
    unittest.main()


class StartProjectTests(unittest.TestCase):
    """Starting a project from existing epics (vap-a2dx.6 slice C)."""

    ROWS = [bead("w-1", kind="epic"), bead("w-1.1", parent="w-1"),
            bead("w-1.2", parent="w-1", labels=["agent:codex"]),
            bead("w-2", kind="epic", labels=["agent:local"]), bead("w-2.1", parent="w-2"),
            bead("w-2.2", parent="w-2", labels=["agent:local"]),
            bead("w-3", kind="epic", labels=["team:reporting"]),
            bead("w-4", kind="epic", status="closed"),
            bead("w-1.3", parent="w-1", kind="epic"), bead("w-1.3.1", parent="w-1.3", labels=["team:docs"])]

    def settings(self):
        from fleet import settings as fleet_settings
        from settings_fixture import sample
        raw = sample()
        raw["agents"][2]["archived"] = True  # codex
        return fleet_settings.validate(raw)

    def refused(self, call, field):
        with self.assertRaises(projects.StartRefused) as caught:
            call()
        self.assertEqual(caught.exception.field, field)
        return caught.exception.message

    def test_the_agent_must_be_an_active_settings_agent(self):
        settings = self.settings()
        self.assertEqual(projects.check_agent(settings, "claude").id, "claude")
        self.assertIn("archived", self.refused(lambda: projects.check_agent(settings, "codex"), "agent"))
        for bad in ("nobody", "", None, 3):
            with self.subTest(agent=bad):
                self.refused(lambda: projects.check_agent(settings, bad), "agent")

    def test_epics_must_be_open_lane_epics_without_a_team(self):
        view = projects.repo_view(self.ROWS)
        self.assertEqual(projects.check_epics(view, ["w-2", "w-1"]), ["w-2", "w-1"])
        for epics, says in (([], "at least one"), ("w-1", "list"), (["w-1", "w-1"], "twice"), ([3], "epic id"),
                            (["w-9"], "not an open epic"), (["w-4"], "not an open epic"),
                            (["w-1.1"], "not an open epic"), (["w-1.3"], "not an open epic"),
                            (["w-3"], "team reporting"), ([f"w-{i}" for i in range(60)], "at most")):
            with self.subTest(epics=epics):
                self.assertIn(says, self.refused(lambda: projects.check_epics(view, epics), "epics"))

    def test_beads_pinned_elsewhere_are_reported_not_changed(self):
        view = projects.repo_view(self.ROWS)
        # w-2.2 carries its own agent:local, the pin w-2 loses: it keeps running on local.
        self.assertEqual(projects.other_pins(view, ["w-1", "w-2"], "claude"),
                         [{"id": "w-1.2", "epic": "w-1", "agent": "codex", "team": None},
                          {"id": "w-1.3.1", "epic": "w-1", "agent": None, "team": "docs"},
                          {"id": "w-2.2", "epic": "w-2", "agent": "local", "team": None}])
        self.assertEqual(projects.other_pins(view, ["w-1"], "codex"),
                         [{"id": "w-1.3.1", "epic": "w-1", "agent": None, "team": "docs"}])
        self.assertEqual(projects.other_pins(view, ["w-2"], "local"), [])

    def test_epics_pinned_to_another_agent_are_named(self):
        view = projects.repo_view(self.ROWS)
        self.assertEqual(projects.epic_pins(view, ["w-1", "w-2"], "claude"), [{"epic": "w-2", "agent": "local"}])
        self.assertEqual(projects.epic_pins(view, ["w-2"], "local"), [])

    def apply(self, labels, past_gate="inherit", epics=("w-1",), fail=None, record=None, marks=None, remove=False):
        shown = {epic: {"id": epic, "issue_type": "epic", "status": "open", "labels": list(labels.get(epic, []))}
                 for epic in epics}
        shown.update(record or {})
        writes = []

        def read(args, actor=None):
            self.assertEqual(args[0], "show")
            if fail and args[1] in fail:
                raise fail[args[1]]
            return [shown[args[1]]] if shown.get(args[1]) else []

        def run(args, actor=None):
            writes.append(("watch", args, actor))
            return ""

        attached = []

        def attach(database):
            attached.append(database)
            return run, read

        with patch.object(projects.server_beads, "attached", side_effect=attach):
            if remove:
                result = projects.remove_labels("watch", list(epics), "claude", marks or {})
            else:
                result = projects.apply_labels("watch", list(epics), "claude", past_gate, marks or {})
        self.assertEqual(attached, ["watch"])  # the database is checked once per write, not per bd call
        return result, writes

    def test_labels_are_written_as_vapula_and_only_what_changes(self):
        agreed = {"w-1": {"replace": "local", "agent": False, "usage": None}}
        result, writes = self.apply({"w-1": ["agent:local", "size:l", "usage:gated"]}, past_gate="on", marks=agreed)
        self.assertEqual(writes, [("watch", ["update", "w-1", "--add-label", "agent:claude",
                                             "--add-label", "usage:past-gate", "--remove-label", "agent:local",
                                             "--remove-label", "usage:gated"], "vapula")])
        self.assertEqual(result, {"failed": [], "replaced": [{"epic": "w-1", "agent": "local"}],
                                  "wrote": {"w-1": {"agent": True, "usage": "usage:past-gate", "pin": "claude"}}})
        _, writes = self.apply({"w-1": ["agent:claude", "usage:past-gate"]}, past_gate="on")
        self.assertEqual(writes, [])  # already right: a retry writes nothing
        result, writes = self.apply({"w-1": ["agent:claude", "usage:past-gate"]}, past_gate="inherit",
                                    marks={"w-1": {"replace": None, "agent": True, "usage": "usage:past-gate"}})
        self.assertEqual(writes[0][1], ["update", "w-1", "--remove-label", "usage:past-gate"])
        self.assertEqual(result["wrote"], {"w-1": {"agent": True, "usage": None, "pin": "claude"}})
        result, writes = self.apply({"w-1": ["agent:claude", "usage:past-gate", "usage:gated"]}, past_gate="off")
        self.assertEqual(writes[0][1], ["update", "w-1", "--remove-label", "usage:past-gate"])
        self.assertEqual(result["wrote"], {"w-1": {"agent": False, "usage": None, "pin": None}})  # both were the owner's

    def test_only_the_pin_the_owner_agreed_to_is_taken_over(self):
        result, writes = self.apply({"w-1": ["agent:local"]})
        self.assertEqual(writes, [])  # no agreement: the epic fails
        self.assertEqual((result["failed"], result["wrote"]), ([{"epic": "w-1", "error": "w-1 is pinned to agent local"}], {}))
        agreed = {"w-1": {"replace": "local", "agent": True, "usage": None}}
        result, writes = self.apply({"w-1": ["agent:codex"]}, marks=agreed)  # pinned to another since
        self.assertEqual((writes, result["failed"]), ([], [{"epic": "w-1", "error": "w-1 is pinned to agent codex"}]))
        result, writes = self.apply({"w-1": ["agent:local", "agent:codex"]}, marks=agreed)
        self.assertEqual(writes, [])

    def test_each_epics_failure_is_returned_and_the_rest_still_written(self):
        import subprocess
        result, writes = self.apply({}, epics=("w-1", "w-2", "w-3", "w-4"),
                                    fail={"w-1": subprocess.CalledProcessError(1, ["bd"], stderr="Error: boom\n")},
                                    record={"w-2": None, "w-3": {"id": "w-3", "issue_type": "epic", "status": "closed"},
                                            "w-4": {"id": "w-4", "issue_type": "epic", "status": "open",
                                                    "labels": ["team:x"]}})
        self.assertEqual([w[1][1] for w in writes], [])
        self.assertEqual(result["failed"], [{"epic": "w-1", "error": "bd failed: Error: boom"},
                                            {"epic": "w-2", "error": "w-2 was not found"},
                                            {"epic": "w-4", "error": "w-4 is handed to team x"}])

    def test_a_project_view_holds_its_own_epics_only(self):
        view = projects.repo_view(self.ROWS)
        mine = projects.project_view(view, ["w-2"])
        self.assertEqual([epic["id"] for epic in mine["epics"]], ["w-2"])
        self.assertEqual({item["epic"] for item in mine["beads"]}, {"w-2"})
        self.assertEqual(mine["state"], "queued")
        ended = projects.repo_view([bead("e-1", kind="epic", status="closed"), bead("e-1.1", parent="e-1", status="closed")])
        self.assertEqual(projects.project_view(ended, ["e-1"])["state"], "finished")  # vap-kik1
        gone = projects.project_view(view, ["w-9"])
        self.assertEqual((gone["epics"], gone["state"], gone["missing"]), ([], "empty", ["w-9"]))

    def test_the_plan_lists_siblings_that_name_one_file_with_no_dependency(self):
        # vap-ifxc: the scanner runs them one after another (vap-l64b); the plan says so up front.
        text = lambda row, words: {**row, "description": words}
        rows = [bead("t-1", kind="epic"),
                text(bead("t-1.1", parent="t-1"), "Create tally/cli.py."),
                text(bead("t-1.2", parent="t-1"), "Add `add` to tally/cli.py."),
                text(bead("t-1.3", parent="t-1", blocks=["t-1.1"]), "Add `list` to tally/cli.py."),
                text(bead("t-1.4", parent="t-1", status="closed"), "Drafted tally/cli.py."),
                bead("t-1.5", parent="t-1", kind="epic"),  # a nested epic has its own siblings
                text(bead("t-1.5.1", parent="t-1.5"), "Also tally/cli.py."),
                bead("t-2", kind="epic"),
                text(bead("t-2.1", parent="t-2"), "README.md"), text(bead("t-2.2", parent="t-2"), "README.md"),
                bead("t-3", kind="epic"),
                text(bead("t-3.1", parent="t-3"), "docs/a.md"), text(bead("t-3.2", parent="t-3"), "docs/a.md")]
        view = projects.repo_view(rows)
        self.assertEqual(projects.serial_plan(rows, view, ["t-2", "t-1"]),
                         [{"epic": "t-1", "path": "tally/cli.py", "beads": ["t-1.1", "t-1.2", "t-1.3"]},
                          {"epic": "t-2", "path": "README.md", "beads": ["t-2.1", "t-2.2"]}])
        self.assertEqual(projects.serial_plan(rows, view, ["t-3"]),
                         [{"epic": "t-3", "path": "docs/a.md", "beads": ["t-3.1", "t-3.2"]}])
        ordered = [bead("o-1", kind="epic"), text(bead("o-1.1", parent="o-1"), "a.py"),
                   text(bead("o-1.2", parent="o-1", blocks=["o-1.1"]), "a.py")]
        self.assertEqual(projects.serial_plan(ordered, projects.repo_view(ordered), ["o-1"]), [])

    def test_a_project_is_complete_once_every_one_of_its_epics_is_closed(self):
        # vap-r1nq: the stored project stays "active" (it still holds its epics); this is the truth.
        rows = [bead("c-1", kind="epic", status="closed"), bead("c-1.1", parent="c-1", status="closed"),
                bead("c-2", kind="epic", status="closed"), bead("c-2.1", parent="c-2", status="closed"),
                bead("c-3", kind="epic"), bead("c-3.1", parent="c-3"),
                bead("c-3.2", parent="c-3", kind="epic", status="closed"),
                bead("c-3.2.1", parent="c-3.2", status="closed"),
                bead("c-4", kind="epic", status="closed"), bead("c-4.1", parent="c-4")]
        view = projects.repo_view(rows)
        done = projects.project_view(view, ["c-1", "c-2"])
        self.assertEqual((done["complete"], done["state"]), (True, "finished"))
        self.assertFalse(view["complete"])  # the repository has other open work; the project has none
        part = projects.project_view(view, ["c-1", "c-3"])  # one epic still open
        self.assertFalse(part["complete"])
        self.assertNotEqual(part["state"], "finished")
        nested = projects.project_view(view, ["c-3.2"])  # closed under an epic that is still open
        self.assertEqual((nested["complete"], nested["state"]), (True, "finished"))
        left = projects.project_view(view, ["c-4"])  # closed with open work left under it
        self.assertFalse(left["complete"])
        self.assertFalse(projects.project_view(view, ["c-9"])["complete"])  # gone is not finished
        self.assertFalse(projects.project_view(view, [])["complete"])
        self.assertFalse(projects.project_view(projects.repo_view(self.ROWS), ["w-2"])["complete"])

    def test_a_cancel_takes_off_only_what_vapula_wrote_and_is_still_there(self):
        ours = {"w-1": {"replace": None, "agent": True, "usage": "usage:past-gate"}}
        result, writes = self.apply({"w-1": ["agent:claude", "usage:past-gate", "size:l"]}, marks=ours, remove=True)
        self.assertEqual(writes, [("watch", ["update", "w-1", "--remove-label", "agent:claude",
                                             "--remove-label", "usage:past-gate"], "vapula")])
        self.assertEqual(result, {"failed": [], "wrote": {"w-1": {"agent": False, "usage": None, "pin": None}}})
        _, writes = self.apply({"w-1": ["agent:claude", "usage:past-gate"]}, remove=True,
                               marks={"w-1": {"replace": None, "agent": False, "usage": None}})
        self.assertEqual(writes, [])  # the owner's own labels: left alone
        _, writes = self.apply({"w-1": ["agent:claude"]}, marks=ours, remove=True)
        self.assertEqual(writes[0][1], ["update", "w-1", "--remove-label", "agent:claude"])  # usage already gone
        result, writes = self.apply({}, epics=("w-1", "w-2"), remove=True,
                                    marks={**ours, "w-2": {"replace": None, "agent": True, "usage": None}},
                                    record={"w-2": None, "w-1": {"id": "w-1", "issue_type": "epic",
                                                                 "status": "closed", "labels": ["agent:claude"]}})
        self.assertEqual(([w[1] for w in writes], result["failed"]),
                         ([["update", "w-1", "--remove-label", "agent:claude"]], []))  # gone or closed: fine

    def test_a_hand_off_takes_over_any_agent_the_project_had(self):
        handed = {"w-1": {"replace": "local claude", "agent": True, "usage": None}}
        result, writes = self.apply({"w-1": ["agent:local"]}, marks=handed)
        self.assertEqual(writes[0][1], ["update", "w-1", "--add-label", "agent:claude", "--remove-label", "agent:local"])
        self.assertEqual(result["failed"], [])

    def test_a_release_holds_the_projects_open_work_on_its_agent_only(self):
        view = projects.repo_view([*self.ROWS, bead("w-1.4", parent="w-1", status="closed"),
                                   bead("w-1.5", parent="w-1", status="in_progress", assignee="fleet")])
        apply = lambda epics, agent: projects.hold_targets(view, epics, agent)
        self.assertEqual(apply(["w-2"], "local"), ["w-2.1", "w-2.2"])
        self.assertEqual(apply(["w-1"], "local"), [])  # labels never on w-1: nothing of it to hold
        with_pin = projects.repo_view([{**row, "labels": ["agent:claude"]} if row["id"] == "w-1" else row
                                       for row in [*self.ROWS, bead("w-1.5", parent="w-1", status="in_progress")]])
        # Its own pin elsewhere (w-1.2 codex, w-1.3.1 team) runs on there; closed work and epics are left.
        self.assertEqual(projects.hold_targets(with_pin, ["w-1"], "claude"), ["w-1.1", "w-1.5"])

    def test_a_release_after_a_half_done_hand_off_holds_the_old_agents_work_too(self):
        rows = [bead("w-1", kind="epic", labels=["agent:local"]), bead("w-1.1", parent="w-1"),
                bead("w-1.2", parent="w-1", labels=["agent:local"]),
                bead("w-2", kind="epic", labels=["agent:claude"]), bead("w-2.1", parent="w-2")]
        view = projects.repo_view(rows)
        # Handed from local to claude, w-1's write failed: its inherited work still runs on local.
        self.assertEqual(projects.hold_targets(view, ["w-1", "w-2"], "claude", previous=["local"]), ["w-1.1", "w-2.1"])
        self.assertEqual(projects.hold_targets(view, ["w-1", "w-2"], "claude"), ["w-2.1"])

    def test_a_start_finds_the_held_beads_under_its_epics(self):
        rows = [bead("w-1", kind="epic", labels=["fleet:held"]), bead("w-1.1", parent="w-1", labels=["fleet:held"]),
                bead("w-1.2", parent="w-1", status="closed", labels=["fleet:held"]), bead("w-1.3", parent="w-1"),
                bead("w-2", kind="epic"), bead("w-2.1", parent="w-2", labels=["fleet:held"])]
        self.assertEqual(projects.held_under(projects.repo_view(rows), ["w-1"]), ["w-1.1"])

    def test_unhold_beads_takes_fleet_held_off_as_vapula(self):
        shown = {"w-1.1": {"id": "w-1.1", "status": "open", "labels": ["fleet:held"]},
                 "w-1.2": {"id": "w-1.2", "status": "open", "labels": []}}
        writes = []
        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append((args, actor)),
                                        lambda args, actor=None: [shown[args[1]]])):
            self.assertEqual(projects.unhold_beads("watch", ["w-1.1", "w-1.2"]), [])
        self.assertEqual(writes, [(["update", "w-1.1", "--remove-label", "fleet:held"], "vapula")])

    def test_hold_beads_adds_fleet_held_as_vapula(self):
        shown = {"w-1.1": {"id": "w-1.1", "status": "open", "labels": ["size:l"]},
                 "w-1.2": {"id": "w-1.2", "status": "in_progress", "labels": ["fleet:held"]},
                 "w-1.3": {"id": "w-1.3", "status": "closed", "labels": []}}
        writes = []

        def read(args, actor=None):
            if args[1] == "w-1.4":
                raise RuntimeError("bd timed out")
            return [shown[args[1]]]

        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append((args, actor)), read)):
            failed = projects.hold_beads("watch", ["w-1.1", "w-1.2", "w-1.3", "w-1.4"])
        self.assertEqual(writes, [(["update", "w-1.1", "--add-label", "fleet:held"], "vapula")])
        self.assertEqual(failed, [{"epic": "w-1.4", "error": "bd timed out"}])

    def test_a_release_takes_off_the_pin_vapula_wrote_not_any_old_agents(self):
        written = {"w-1": {"replace": "local", "agent": True, "usage": None, "pin": "local"}}
        _, writes = self.apply({"w-1": ["agent:local"]}, marks=written, remove=True)
        self.assertEqual(writes[0][1], ["update", "w-1", "--remove-label", "agent:local"])
        # The owner's own agent:local, after Vapula's claude pin came off: left alone.
        _, writes = self.apply({"w-1": ["agent:local"]}, remove=True,
                               marks={"w-1": {"replace": "local", "agent": True, "usage": None, "pin": "claude"}})
        self.assertEqual(writes, [])

    def test_a_release_holds_the_beads_the_owner_pinned_through_the_project(self):
        view = projects.repo_view([*self.ROWS, bead("w-1.4", parent="w-1", labels=["agent:local"]),
                                   bead("w-1.5", parent="w-1", labels=["agent:codex"])])
        # w-1.2 and w-1.4 were pinned through the project; w-1.5's pin was changed by hand since.
        pins = {"w-1.2": "codex", "w-1.4": "local", "w-1.5": "local"}
        self.assertEqual(projects.hold_targets(view, ["w-1"], "claude", bead_pins=pins), ["w-1.2", "w-1.4"])

    def pin(self, record, agent):
        writes = []
        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append((args, actor)),
                                        lambda args, actor=None: [record] if record else [])):
            before, retried = projects.pin_bead("watch", "w-1.1", agent)
        self.assertFalse(retried)
        return before, writes

    def test_pin_bead_replaces_the_beads_own_agent_label_as_vapula(self):
        before, writes = self.pin({"id": "w-1.1", "status": "open", "labels": ["size:l"]}, "local")
        self.assertEqual((before, writes), (None, [(["update", "w-1.1", "--add-label", "agent:local"], "vapula")]))
        before, writes = self.pin({"id": "w-1.1", "status": "open", "labels": ["agent:codex"]}, "local")
        self.assertEqual((before, writes[0][0]),
                         ("codex", ["update", "w-1.1", "--add-label", "agent:local", "--remove-label", "agent:codex"]))
        before, writes = self.pin({"id": "w-1.1", "status": "open", "labels": ["agent:local"]}, "local")
        self.assertEqual((before, writes), ("local", []))  # already there: nothing written
        before, writes = self.pin({"id": "w-1.1", "status": "blocked", "labels": ["agent:local"]}, None)
        self.assertEqual((before, writes[0][0]), ("local", ["update", "w-1.1", "--remove-label", "agent:local"]))

    def test_a_failed_bead_given_to_an_agent_is_tried_again(self):
        record = {"id": "w-1.1", "status": "open", "labels": ["fleet:failed", "human", "agent:codex", "size:l"]}
        writes = []
        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append(args),
                                        lambda args, actor=None: [record])):
            self.assertEqual(projects.pin_bead("watch", "w-1.1", "local"), ("codex", True))
        self.assertEqual(writes, [["update", "w-1.1", "--add-label", "agent:local", "--remove-label", "agent:codex",
                                   "--remove-label", "fleet:failed", "--remove-label", "human"]])

    def test_a_retried_bead_claimed_after_the_write_is_left_running(self):
        shown = [{"id": "w-1.1", "status": "open", "labels": ["fleet:failed", "human"]},
                 {"id": "w-1.1", "status": "in_progress", "assignee": "fleet", "labels": ["agent:local"]}]
        writes = []
        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append(args),
                                        lambda args, actor=None: [shown.pop(0)])):
            self.assertEqual(projects.pin_bead("watch", "w-1.1", "local"), (None, True))
        self.assertEqual(len(writes), 1)  # never undone: that claim is the retry

    def test_a_bead_waiting_on_the_owner_given_to_an_agent_asks_first(self):
        """vap-kwlc: the owner gives a needs-owner bead to an agent, which asks what it needs."""
        _, writes = self.pin({"id": "w-1.1", "status": "open", "labels": ["human"]}, "local")
        self.assertEqual(writes[0][0], ["update", "w-1.1", "--add-label", "agent:local", "--add-label", "fleet:ask",
                                        "--remove-label", "human"])
        _, writes = self.pin({"id": "w-1.1", "status": "open", "labels": ["human", "fleet:ask"]}, "local")
        self.assertEqual(writes[0][0], ["update", "w-1.1", "--add-label", "agent:local", "--remove-label", "human"])

    def test_taking_a_pin_off_a_bead_waiting_on_the_owner_leaves_it_waiting(self):
        _, writes = self.pin({"id": "w-1.1", "status": "open", "labels": ["human", "agent:codex"]}, None)
        self.assertEqual(writes[0][0], ["update", "w-1.1", "--remove-label", "agent:codex"])

    def test_a_claim_between_the_read_and_the_write_is_undone(self):
        shown = [{"id": "w-1.1", "status": "open", "labels": ["agent:codex"]},
                 {"id": "w-1.1", "status": "in_progress", "assignee": "fleet", "labels": ["agent:local"]}]
        writes = []
        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append(args),
                                        lambda args, actor=None: [shown.pop(0)])):
            with self.assertRaises(projects.StartRefused):
                projects.pin_bead("watch", "w-1.1", "local")
        self.assertEqual(writes, [["update", "w-1.1", "--add-label", "agent:local", "--remove-label", "agent:codex"],
                                  ["update", "w-1.1", "--add-label", "agent:codex", "--remove-label", "agent:local"]])

    def test_pin_bead_refuses_running_closed_claimed_and_handed_back_beads(self):
        for record in (None, {"id": "w-1.1", "status": "in_progress"}, {"id": "w-1.1", "status": "closed"},
                       {"id": "w-1.1", "status": "open", "assignee": "fleet"},
                       {"id": "w-1.1", "status": "open", "issue_type": "epic"},
                       {"id": "w-1.1", "status": "open", "labels": ["team:docs"]},
                       {"id": "w-1.1", "status": "open", "labels": ["fleet:held"]}):
            with self.subTest(record=record):
                with self.assertRaises(projects.StartRefused) as caught:
                    self.pin(record, "local")
                self.assertEqual(caught.exception.field, "bead")

    def test_unpin_beads_takes_off_only_the_pin_still_recorded(self):
        shown = {"w-1.1": {"id": "w-1.1", "labels": ["agent:local", "size:l"]},
                 "w-1.2": {"id": "w-1.2", "labels": ["agent:claude"]}}  # changed by hand since
        writes = []
        with patch.object(projects.server_beads, "attached",
                          return_value=(lambda args, actor=None: writes.append((args, actor)),
                                        lambda args, actor=None: [shown[args[1]]] if args[1] in shown else [])):
            failed = projects.unpin_beads("watch", {"w-1.1": "local", "w-1.2": "local", "w-1.9": "local"})
        self.assertEqual((failed, writes), ([], [(["update", "w-1.1", "--remove-label", "agent:local"], "vapula")]))

    def test_an_unreachable_database_fails_every_epic_once(self):
        with patch.object(projects.server_beads, "attached", side_effect=RuntimeError("no route")) as attach:
            result = projects.apply_labels("watch", ["w-1", "w-2"], "claude", "inherit", {})
        self.assertEqual(attach.call_count, 1)
        self.assertEqual(result["failed"], [{"epic": "w-1", "error": "no route"}, {"epic": "w-2", "error": "no route"}])



def breakdown(**over):
    data = {"summary": "Two parts", "questions": [],
            "epics": [{"key": "core", "title": "Core", "description": "The core.",
                       "children": [{"key": "lex", "title": "Lexer", "description": "Tokens.",
                                     "acceptance": "Lexer tests pass.", "priority": 1},
                                    {"key": "parse", "title": "Parser", "description": "Trees.",
                                     "acceptance": "Parser tests pass.", "depends_on": ["lex"]}]}]}
    data.update(over)
    return data


class BreakdownTests(unittest.TestCase):
    """A planner's breakdown is untrusted: read once, never through a link, strictly checked."""

    def setUp(self):
        import tempfile
        from vapula import plan
        self.plan = plan
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def write(self, data, name=None):
        import json
        path = self.root / (name or self.plan.BREAKDOWN_FILE)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def refused(self, data):
        with self.assertRaises(self.plan.BreakdownInvalid) as caught:
            self.plan.validate_breakdown(data)
        return str(caught.exception)

    def test_a_good_breakdown_is_read_once_and_removed(self):
        path = self.write(breakdown())
        got, note = self.plan.read_breakdown(self.root)
        self.assertEqual(note, "")
        self.assertFalse(path.exists())
        self.assertEqual([c["key"] for c in got["epics"][0]["children"]], ["lex", "parse"])
        self.assertEqual(got["epics"][0]["children"][1], {"key": "parse", "title": "Parser", "description": "Trees.",
                                                         "acceptance": "Parser tests pass.", "priority": 2,
                                                         "depends_on": ["lex"]})

    def test_a_symlinked_breakdown_is_refused_and_its_target_kept(self):
        target = self.root / "secret.json"
        target.write_text('{"epics": []}')
        (self.root / self.plan.BREAKDOWN_FILE).symlink_to(target)
        got, note = self.plan.read_breakdown(self.root)
        self.assertIsNone(got)
        self.assertIn("wrote no", note)
        self.assertTrue(target.exists())
        self.assertFalse((self.root / self.plan.BREAKDOWN_FILE).is_symlink())

    def test_an_oversized_breakdown_is_refused(self):
        self.write("x" * (self.plan.BREAKDOWN_LIMIT + 10))
        got, note = self.plan.read_breakdown(self.root)
        self.assertIsNone(got)
        self.assertIn("larger than", note)

    def test_unknown_fields_bad_keys_and_bad_priorities_are_refused(self):
        self.assertIn("unknown field", self.refused(breakdown(extra=1)))
        bad = breakdown()
        bad["epics"][0]["children"][0]["shell"] = "$(rm -rf /)"
        self.assertIn("unknown field", self.refused(bad))
        for key in ("Core", "-x", "a b", "a;b", "", "x" * 41, 7):
            bad = breakdown()
            bad["epics"][0]["key"] = key
            self.assertIn("needs a key", self.refused(bad))
        for priority in (True, 5, -1, "1", 1.5):
            bad = breakdown()
            bad["epics"][0]["children"][0]["priority"] = priority
            self.assertIn("priority", self.refused(bad))

    def test_duplicate_keys_unknown_dependencies_and_cycles_are_refused(self):
        bad = breakdown()
        bad["epics"][0]["children"][1]["key"] = "lex"
        self.assertIn("used twice", self.refused(bad))
        bad = breakdown()
        bad["epics"][0]["children"][1]["depends_on"] = ["core"]
        self.assertIn("not another child bead", self.refused(bad))
        bad = breakdown()
        bad["epics"][0]["children"][0]["depends_on"] = ["parse"]
        self.assertIn("loop", self.refused(bad))
        bad = breakdown()
        bad["epics"][0]["children"][0]["depends_on"] = ["lex"]
        self.assertIn("not another child bead", self.refused(bad))

    def test_size_limits_refuse_the_whole_breakdown(self):
        child = lambda i: {"key": f"c{i}", "title": "T", "description": "D", "acceptance": "A"}
        bad = breakdown()
        bad["epics"][0]["children"] = [child(i) for i in range(self.plan.CHILD_LIMIT + 1)]
        self.assertIn("children", self.refused(bad))
        bad = breakdown()
        bad["epics"][0]["children"][0]["title"] = "t" * 81
        self.assertIn("title", self.refused(bad))
        self.assertIn("questions", self.refused(breakdown(questions=["q"] * (self.plan.QUESTION_LIMIT + 1))))
        many = [{"key": f"e{e}", "title": "E", "description": "D", "children": [child(f"{e}x{i}") for i in range(40)]}
                for e in range(4)]
        self.assertIn("more than", self.refused(breakdown(epics=many)))

    def test_text_is_stripped_of_controls_and_leading_dashes(self):
        bad = breakdown()
        bad["epics"][0]["children"][0]["title"] = "--force\x1b[31m Lexer‮\nnext"
        bad["epics"][0]["children"][0]["description"] = "- line one\r\n\x00line two\n\n\n\nend"
        got = self.plan.validate_breakdown(bad)
        lex = got["epics"][0]["children"][0]
        self.assertEqual(lex["title"], "force[31m Lexer next")
        self.assertEqual(lex["description"], "line one\nline two\n\nend")

    def test_questions_alone_are_a_breakdown_but_nothing_at_all_is_not(self):
        got = self.plan.validate_breakdown({"questions": ["Which database?"], "epics": []})
        self.assertEqual((got["questions"], got["epics"]), (["Which database?"], []))
        self.assertIn("no epics", self.refused({"epics": []}))

    def test_a_concept_spec_is_read_once_as_plain_text(self):
        path = self.root / self.plan.SPEC_FILE
        path.write_text("# Spec\r\n\x07Build it.\n")
        self.assertEqual(self.plan.read_spec(self.root), ("# Spec\nBuild it.", ""))
        self.assertFalse(path.exists())
        path.write_bytes(b"\xff\xfe")
        self.assertEqual(self.plan.read_spec(self.root)[0], None)
        target = self.root / "t.md"
        target.write_text("secret")
        path.symlink_to(target)
        self.assertEqual(self.plan.read_spec(self.root), (None, ""))
        self.assertTrue(target.exists())


class FakeBd:
    """An in-memory beads database behind server_beads.attached: create, update, dep, close."""

    def __init__(self):
        self.rows, self.calls, self.fail_on, self.n = {}, [], set(), 0
        self.after_create = lambda bead_id: None  # a test's hook: something else happens mid-write

    def add(self, bead_id, **row):
        self.rows[bead_id] = {"id": bead_id, "status": "open", "labels": [], "dependencies": [], "priority": 2,
                              "description": "", "issue_type": "task", **row}
        return self.rows[bead_id]

    def attached(self, database):
        return self.run, self.read

    def read(self, args, actor=None):
        if args[0] == "list":
            return [dict(row) for row in self.rows.values()]
        row = self.rows.get(args[1])
        return [dict(row)] if row else []

    @staticmethod
    def _flag(args, name):
        for arg in args:
            if arg.startswith(f"--{name}="):
                return arg.split("=", 1)[1]
        return None

    def run(self, args, actor=None, stdin=None):
        import subprocess
        self.calls.append((args, actor, stdin))
        key = self._flag(args, "title") or (args[1] if len(args) > 1 else "")
        if any(f in key for f in self.fail_on) or (args[0] == "dep" and args[2] in self.fail_on):
            raise subprocess.CalledProcessError(1, "bd", stderr="bd timed out")
        if args[0] == "create":
            self.n += 1
            parent = self._flag(args, "parent")
            bead_id = f"{parent}.{self.n}" if parent else f"w-{self.n}"
            ref = args[args.index("--external-ref") + 1]
            labels = args[args.index("--labels") + 1].split(",") if "--labels" in args else []
            row = self.add(bead_id, title=self._flag(args, "title"), description=stdin,
                           acceptance_criteria=self._flag(args, "acceptance") or "",
                           priority=int(self._flag(args, "priority")), issue_type=self._flag(args, "type"),
                           external_ref=ref, labels=labels)
            if parent:
                row["parent"] = parent
                row["dependencies"].append({"issue_id": bead_id, "depends_on_id": parent, "type": "parent-child"})
            self.after_create(bead_id)
            return bead_id + "\n"
        if args[0] == "update":
            row = self.rows[args[1]]
            for name, field in (("title", "title"), ("acceptance", "acceptance_criteria"), ("status", "status"),
                                ("type", "issue_type"), ("parent", "parent")):
                if self._flag(args, name) is not None:
                    row[field] = self._flag(args, name) or None
            if self._flag(args, "priority") is not None:
                row["priority"] = int(self._flag(args, "priority"))
            if "--stdin" in args:
                row["description"] = stdin
            for flag, value in zip(args, args[1:]):
                if flag == "--add-label" and value not in row["labels"]:
                    row["labels"].append(value)
                if flag == "--remove-label" and value in row["labels"]:
                    row["labels"].remove(value)
            return ""
        if args[0] == "dep":
            row = self.rows[args[2]]
            if args[1] == "add":
                row["dependencies"].append({"issue_id": args[2], "depends_on_id": args[3], "type": "blocks"})
            else:
                row["dependencies"] = [d for d in row["dependencies"] if d["depends_on_id"] != args[3]]
            return ""
        if args[0] == "close":
            self.rows[args[1]]["status"] = "closed"
            self.rows[args[1]]["close_reason"] = args[args.index("--reason") + 1]
            return ""
        raise AssertionError(args)


class WriteBreakdownTests(unittest.TestCase):
    """E2: the controller writes a validated breakdown as beads, idempotent by external ref."""

    def setUp(self):
        from vapula import plan
        self.bd = FakeBd()
        patcher = patch.object(projects.server_beads, "attached", side_effect=self.bd.attached)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.breakdown = plan.validate_breakdown(breakdown())

    def write(self, data=None, recorded=None, pending=True):
        return projects.write_breakdown("watch", "p-1", data or self.breakdown, recorded or {}, pending=pending)

    def test_every_bead_is_written_from_argument_lists_and_stdin_with_its_ref(self):
        got = self.write()
        self.assertEqual(got["failed"], [])
        beads = got["beads"]
        self.assertEqual(set(beads), {"core", "lex", "parse"})
        lex = self.bd.rows[beads["lex"]]
        self.assertEqual((lex["title"], lex["description"], lex["acceptance_criteria"], lex["priority"], lex["parent"],
                          lex["external_ref"], lex["labels"]),
                         ("Lexer", "Tokens.", "Lexer tests pass.", 1, beads["core"], "vapula-project:p-1:lex",
                          ["plan:pending"]))
        self.assertEqual(self.bd.rows[beads["core"]]["issue_type"], "epic")
        self.assertIn(beads["lex"], projects.server_beads.blockers_of(self.bd.rows[beads["parse"]]))
        for args, actor, stdin in self.bd.calls:
            self.assertEqual(actor, "vapula")
            self.assertIsInstance(args, list)
            if args[0] == "create":
                self.assertIn("--stdin", args)
                self.assertIn("--no-inherit-labels", args)
                self.assertTrue(all(a.startswith("--") or a in ("create", "vapula-project:p-1:core",
                                    "vapula-project:p-1:lex", "vapula-project:p-1:parse", "plan:pending")
                                    for a in args), args)  # text only ever as --flag=value or stdin

    def test_approval_off_writes_no_plan_pending(self):
        got = self.write(pending=False)
        self.assertTrue(all("plan:pending" not in self.bd.rows[i]["labels"] for i in got["beads"].values()))

    def test_a_retry_after_a_partial_write_creates_nothing_twice(self):
        self.bd.fail_on = {"Parser"}
        first = self.write()
        self.assertEqual([f["epic"] for f in first["failed"]], ["parse"])
        self.bd.fail_on = set()
        second = self.write(recorded={})  # even a lost record: found again by external ref
        self.assertEqual(second["failed"], [])
        self.assertEqual(len(self.bd.rows), 3)
        self.assertEqual({k: v for k, v in second["beads"].items() if k != "parse"},
                         {k: v for k, v in first["beads"].items()})
        third = self.write(recorded=second["beads"])
        self.assertEqual(len(self.bd.rows), 3)
        self.assertEqual([a for a, _, _ in self.bd.calls[-len(self.bd.calls):] if a[0] in ("create", "dep")][-1:],
                         [["dep", "add", second["beads"]["parse"], second["beads"]["lex"]]])
        self.assertEqual(third["beads"], second["beads"])

    def test_children_of_an_epic_that_failed_are_not_written(self):
        self.bd.fail_on = {"Core"}
        got = self.write()
        self.assertEqual(sorted(f["epic"] for f in got["failed"]), ["core", "lex", "parse"])
        self.assertEqual(self.bd.rows, {})

    def test_a_revision_updates_changed_beads_and_closes_dropped_unclaimed_ones(self):
        from vapula import plan
        first = self.write()["beads"]
        revised = breakdown()
        revised["epics"][0]["children"] = [
            {"key": "lex", "title": "Lexer v2", "description": "Tokens and spans.", "acceptance": "Lexer tests pass.",
             "priority": 0},
            {"key": "eval", "title": "Evaluator", "description": "Run it.", "acceptance": "Eval tests pass.",
             "depends_on": ["lex"]}]
        self.bd.calls.clear()
        got = self.write(plan.validate_breakdown(revised), recorded=first)
        self.assertEqual(got["failed"], [])
        lex = self.bd.rows[first["lex"]]
        self.assertEqual((lex["title"], lex["description"], lex["priority"]), ("Lexer v2", "Tokens and spans.", 0))
        self.assertEqual(self.bd.rows[first["parse"]]["status"], "closed")
        self.assertEqual(self.bd.rows[first["parse"]]["close_reason"], "dropped in planning")
        self.assertNotIn("parse", got["beads"])
        self.assertEqual(got["closed"], [first["parse"]])
        self.assertIn("eval", got["beads"])
        unchanged = [a for a, _, _ in self.bd.calls if a[0] == "update" and a[1] == first["core"]]
        self.assertEqual(unchanged, [])  # nothing changed on the epic: nothing written

    def test_a_dropped_bead_the_fleet_claimed_or_worked_is_kept_and_reported(self):
        from vapula import plan
        first = self.write()["beads"]
        self.bd.rows[first["parse"]].update(status="in_progress", assignee="fleet")
        smaller = breakdown()
        smaller["epics"][0]["children"] = smaller["epics"][0]["children"][:1]
        got = self.write(plan.validate_breakdown(smaller), recorded=first)
        self.assertEqual(self.bd.rows[first["parse"]]["status"], "in_progress")
        self.assertEqual([(k["key"], k["id"]) for k in got["kept"]], [("parse", first["parse"])])
        self.assertIn("claimed", got["kept"][0]["why"])
        self.assertEqual(got["beads"]["parse"], first["parse"])  # still the project's
        # A dropped epic whose child is kept stays open too.
        self.bd.rows[first["lex"]].update(metadata={projects.RELEASED_BRANCH: "vapula/released/x"})
        other = {"epics": [{"key": "docs", "title": "Docs", "description": "d", "children": [
            {"key": "readme", "title": "Readme", "description": "r", "acceptance": "a"}]}]}
        got = self.write(plan.validate_breakdown(other), recorded=first)
        self.assertEqual(self.bd.rows[first["core"]]["status"], "open")
        self.assertEqual(sorted(k["key"] for k in got["kept"]), ["core", "lex", "parse"])

    def test_a_dropped_bead_with_a_pull_request_or_a_past_claim_is_kept(self):
        from vapula import plan
        first = self.write()["beads"]
        self.bd.rows[first["lex"]]["metadata"] = {"ci_pull": "12"}
        self.bd.rows[first["parse"]]["started_at"] = "2026-11-02T18:00:00Z"
        empty = {"epics": [{"key": "docs", "title": "Docs", "description": "d", "children": [
            {"key": "readme", "title": "Readme", "description": "r", "acceptance": "a"}]}]}
        got = self.write(plan.validate_breakdown(empty), recorded=first)
        whys = {k["key"]: k["why"] for k in got["kept"]}
        self.assertIn("pull request #12", whys["lex"])
        self.assertIn("started", whys["parse"])
        self.assertEqual({self.bd.rows[i]["status"] for i in first.values()}, {"open"})

    def test_dropping_the_whole_plan_closes_only_unclaimed_beads(self):
        first = self.write()["beads"]
        self.bd.rows[first["lex"]].update(status="in_progress", assignee="fleet")
        got = projects.drop_plan_beads("watch", "p-1", first, "dropped: project released before approval")
        self.assertEqual(got["closed"], [first["parse"]])
        self.assertEqual(sorted(k["key"] for k in got["kept"]), ["core", "lex"])
        self.assertEqual(got["failed"], [])

    def test_a_key_that_switches_between_task_and_epic_changes_its_type(self):
        from vapula import plan
        first = self.write()["beads"]
        moved = breakdown()
        moved["epics"][0]["children"] = moved["epics"][0]["children"][:1]
        moved["epics"].append({"key": "parse", "title": "Parser", "description": "Trees.", "children": [
            {"key": "ast", "title": "Tree", "description": "Nodes.", "acceptance": "a"}]})
        got = self.write(plan.validate_breakdown(moved), recorded=first)
        self.assertEqual(got["failed"], [])
        parse = self.bd.rows[first["parse"]]
        self.assertEqual((parse["issue_type"], parse.get("parent")), ("epic", None))
        self.assertIn(first["parse"], got["epics"])
        back = self.write(self.breakdown, recorded=got["beads"])
        self.assertEqual(back["failed"], [])
        parse = self.bd.rows[first["parse"]]
        self.assertEqual((parse["issue_type"], parse["parent"]), ("task", first["core"]))

    def test_approval_takes_plan_pending_off_every_bead(self):
        first = self.write()["beads"]
        self.assertEqual(projects.clear_plan_pending("watch", list(first.values())), [])
        self.assertTrue(all("plan:pending" not in row["labels"] for row in self.bd.rows.values()))


class StandalonePendingTests(unittest.TestCase):
    """vap-acjf: plan:pending beads no planning chat owns (review themes) wait for the owner on the
    Projects page, who approves (plan:pending comes off) or dismisses (the bead is closed)."""

    def setUp(self):
        self.bd = FakeBd()
        patcher = patch.object(projects.server_beads, "attached", side_effect=self.bd.attached)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bd.add("w-7", title="Theme: wrap long lines", labels=["review-theme", "plan:pending"], priority=3)
        self.bd.add("w-8", title="Planned", labels=["plan:pending"], external_ref="vapula-project:p-000000000001:lex")
        self.bd.add("w-9", title="Recorded", labels=["plan:pending"])
        self.bd.add("w-10", title="Shut", labels=["plan:pending"], status="closed")
        self.bd.add("w-11", title="Free", labels=["review-theme"])
        self.bd.add("w-12", title="Urgent theme", labels=["plan:pending"], priority=1)
        self.bd.add("w-13", title="Old plan", labels=["plan:pending"], external_ref="vapula-project:p-000000000002:x")

    def test_only_open_unowned_plan_pending_beads_are_listed_by_priority(self):
        got = projects.standalone_pending(list(self.bd.rows.values()), owned={"w-9"}, live={"p-000000000001"})
        self.assertEqual([item["id"] for item in got], ["w-12", "w-13", "w-7"])
        self.assertEqual(got[2], {"id": "w-7", "title": "Theme: wrap long lines", "priority": 3, "status": "open",
                                  "issue_type": "task", "labels": ["review-theme", "plan:pending"]})
        self.assertEqual(projects.standalone_pending([]), [])

    def test_approve_takes_plan_pending_off_as_vapula(self):
        self.assertEqual(projects.release_pending("watch", "w-7", dismiss=False), ("ok", ""))
        self.assertEqual(self.bd.rows["w-7"]["labels"], ["review-theme"])
        self.assertEqual(self.bd.rows["w-7"]["status"], "open")
        self.assertEqual(self.bd.calls[-1][:2], (["update", "w-7", "--remove-label", "plan:pending"], "vapula"))

    def test_dismiss_closes_the_bead_with_the_owners_reason(self):
        self.assertEqual(projects.release_pending("watch", "w-7", dismiss=True), ("ok", ""))
        self.assertEqual((self.bd.rows["w-7"]["status"], self.bd.rows["w-7"]["close_reason"]),
                         ("closed", "dismissed by owner"))
        self.assertEqual(self.bd.calls[-1][:2], (["close", "w-7", "--reason", "dismissed by owner"], "vapula"))

    def test_beads_a_planning_chat_owns_or_not_pending_are_refused_unwritten(self):
        for bead_id, says in (("w-8", "planning chat"), ("w-9", "planning chat"), ("w-10", "closed"),
                              ("w-11", "not waiting"), ("w-99", "not found")):
            for dismiss in (False, True):
                with self.subTest(bead=bead_id, dismiss=dismiss):
                    state, message = projects.release_pending("watch", bead_id, dismiss=dismiss, owned={"w-9"},
                                                              live={"p-000000000001"})
                    self.assertEqual(state, "refused")
                    self.assertIn(says, message)
        self.assertEqual([a for a, _, _ in self.bd.calls], [])

    def test_a_beads_server_error_is_reported_not_raised(self):
        self.bd.fail_on = {"w-7"}
        state, message = projects.release_pending("watch", "w-7", dismiss=False)
        self.assertEqual((state, message), ("failed", "bd failed: bd timed out"))
        with patch.object(projects.server_beads, "attached", side_effect=RuntimeError("server down")):
            self.assertEqual(projects.release_pending("watch", "w-7", dismiss=True), ("failed", "server down"))


class OwnerQuestionTests(unittest.TestCase):
    """vap-kwlc: the question a ticket thread shows the owner."""

    def test_the_latest_needs_owner_note_without_the_answer_hint(self):
        notes = ("The agent found no safe assumption and needs the owner:\nOld?\n\nOwner answered:\nYes.\n\n"
                 "The agent found no safe assumption and needs the owner:\nNew?\n\nAnswer in the bead (its note)")
        self.assertEqual(projects.owner_question(notes), "New?")
        self.assertEqual(projects.owner_question("Fleet gave up."), "")
        self.assertEqual(projects.owner_question(None), "")
        long = projects.owner_question(projects.NEEDS_OWNER_NOTE + "x" * 5000)
        self.assertTrue(long.endswith("[cut; read the bead for the rest]"))

    def test_only_a_ticket_for_a_bead_waiting_on_the_owner_counts(self):
        rows = [{"id": "w-1.1", "status": "open", "labels": ["human"], "notes": ""},
                {"id": "w-1.2", "status": "open", "labels": ["human", "fleet:failed"]},
                {"id": "w-1.3", "status": "open", "labels": []}]
        self.assertEqual(projects.waiting_ticket_bead("w-1.1 Store", rows), ("w-1.1", ""))
        for title in ("w-1.2 Failed", "w-1.3 Ready", "w-9 Gone", "Store", None):
            with self.subTest(title=title):
                self.assertIsNone(projects.waiting_ticket_bead(title, rows))
