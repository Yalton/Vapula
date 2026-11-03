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
        states = {item["id"]: item["state"] for item in projects.repo_view(rows)["beads"]}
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
        def state(*children, labels=("agent:claude",)):
            rows = [bead("p-1", kind="epic", labels=list(labels))]
            rows += [bead(f"p-1.{n}", parent="p-1", **spec) for n, spec in enumerate(children, 1)]
            view = projects.repo_view(rows)
            return view["epics"][0]["state"], view["state"]

        wait = {"status": "in_progress", "metadata": {"fleet_usage_wait_until": "2026-11-02T20:00:00Z"}}
        self.assertEqual(state({"status": "in_progress"}, {}), ("running", "running"))
        self.assertEqual(state({"status": "in_progress"}, wait), ("running", "running"))
        self.assertEqual(state(wait, {}), ("usage-wait", "usage-wait"))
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
        self.assertEqual(projects.repo_view(rows)["state"], "running")  # work still going outranks it

    def test_a_bad_reset_time_does_not_break_the_view(self):
        rows = [bead("p-1", kind="epic"),
                bead("p-1.1", parent="p-1", status="in_progress", metadata={"fleet_usage_wait_until": 5}),
                bead("p-1.2", parent="p-1", status="in_progress",
                     metadata={"fleet_usage_wait_until": "2026-11-02T22:00:00Z"})]
        view = projects.repo_view(rows)
        self.assertEqual(by_id(view["beads"])["p-1.1"]["usage_wait_until"], "5")
        self.assertEqual(view["state"], "usage-wait")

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
        self.assertEqual(projects.repo_view(rows)["state"], "running")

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
                    Contact("claude", "Claude", "frontier", "claude", ("direct",)))
        threads = [  # newest first, as the store returns them
            {"id": "t-c3", "title": "p-1.1 Again", "tier": "frontier", "state": "running"},
            {"id": "t-c2", "title": "p-1.1 First go", "tier": "local", "state": "finished"},
            {"id": "t-c1", "title": "p-1.10 Other", "tier": "local", "state": "finished"},
            {"id": "t-c0", "title": "Fix #4", "tier": "local", "state": "finished"},
            {"id": "t-c9", "title": "p-1.2 Nobody lists", "tier": "gpu", "state": "running"},
        ]
        links = projects.ticket_links(threads, contacts)
        self.assertEqual(links["p-1.1"], {"thread_id": "t-c3", "contact": "frontier", "state": "running"})
        self.assertEqual(links["p-1.10"]["thread_id"], "t-c1")
        self.assertIsNone(links["p-1.2"]["contact"])
        self.assertNotIn("Fix", links)


class EnrollHintTests(unittest.TestCase):
    def test_command_and_config_from_the_repository_name(self):
        hint = projects.enroll_hint("yalt/Ancilla-Suite")
        self.assertEqual(hint["prefix"], "Ancilla-Suite")
        self.assertEqual(hint["database"], "Ancilla_Suite")
        self.assertEqual(hint["command"], "beads-enroll Ancilla-Suite")
        self.assertEqual(hint["fleet_json"], {"beads": {"database": "Ancilla_Suite"}})

    def test_an_enrolled_database_is_kept(self):
        self.assertEqual(projects.enroll_hint("yalt/vapula", "vap")["fleet_json"], {"beads": {"database": "vap"}})

    def test_a_name_beads_enroll_would_refuse_gets_no_command(self):
        for repo in ("yalt/1st", "yalt/.hidden", "yalt/trailing-"):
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
                                            {"epic": "w-3", "error": "w-3 is closed"},
                                            {"epic": "w-4", "error": "w-4 is handed to team x"}])

    def test_a_project_view_holds_its_own_epics_only(self):
        view = projects.repo_view(self.ROWS)
        mine = projects.project_view(view, ["w-2"])
        self.assertEqual([epic["id"] for epic in mine["epics"]], ["w-2"])
        self.assertEqual({item["epic"] for item in mine["beads"]}, {"w-2"})
        self.assertEqual(mine["state"], "queued")
        gone = projects.project_view(view, ["w-9"])
        self.assertEqual((gone["epics"], gone["state"], gone["missing"]), ([], "empty", ["w-9"]))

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
