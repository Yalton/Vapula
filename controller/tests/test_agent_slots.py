"""An agent's concurrent job limit holds across scanner and Vapula launches (vap-4vqk.3)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fleet import agent_slots, settings as fleet_settings
from settings_fixture import sample
from vapula.store import Store


def settings(local_limit=2):
    raw = sample()
    for agent in raw["agents"]:
        if agent["id"] == "local":
            agent["max_concurrent"] = local_limit
    return fleet_settings.validate(raw)


class StoreCountTests(unittest.TestCase):
    """The scanner reads Vapula's own jobs with the store's query, on a read-only connection."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "vapula.db"
        self.store = Store(self.path)

    def add(self, sql, *args):
        with sqlite3.connect(self.path) as db:
            db.execute(sql, args)

    def thread(self, kind, state, contact):
        self.made = getattr(self, "made", 0) + 1
        thread_id = f"t-{self.made}"
        self.add("INSERT INTO threads (id, kind, repo, state, contact, created_at, updated_at, version)"
                 " VALUES (?, ?, 'o/r', ?, ?, 'now', 'now', 1)", thread_id, kind, state, contact)
        return thread_id

    def attempt(self, thread, agent, role="", finished=None):
        self.add("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at, agent, role,"
                 " finished_at) VALUES (?, 'b', '/w', 'local', 'now', ?, ?, ?)", thread, agent, role, finished)

    def test_the_copy_counts_exactly_what_the_store_counts(self):
        self.thread("direct", "running", "local")
        self.thread("direct", "done", "local")
        review = self.thread("direct", "merged", "claude")
        self.attempt(review, "codex", role="publication-review")
        team = self.thread("team", "running", "")
        self.attempt(team, "local")
        self.attempt(team, "local", finished="then")
        expected = {"local": 2, "codex": 1}
        self.assertEqual(self.store.running_by_agent(), expected)
        self.assertEqual(dict(agent_slots.controller_jobs(self.path)), expected)

    def test_no_store_is_no_controller_jobs_and_an_unreadable_one_never_holds_the_fleet(self):
        self.assertEqual(agent_slots.controller_jobs(Path(self.dir.name) / "missing.db"), Counter())
        broken = Path(self.dir.name) / "broken.db"
        broken.write_text("not a database")
        with patch("sys.stderr"):
            self.assertEqual(agent_slots.controller_jobs(broken), Counter())

    def test_the_store_is_never_written(self):
        before = self.path.stat().st_mtime_ns
        agent_slots.controller_jobs(self.path)
        self.assertEqual(self.path.stat().st_mtime_ns, before)


class TicketWorkerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        registry = Path(self.dir.name) / "registry.json"
        registry.write_text(json.dumps({
            "fleet-worker-a": {"agent_id": "local", "stopped_at": None},
            "fleet-worker-b": {"agent_id": "local", "stopped_at": None},
            "fleet-worker-c": {"agent_id": "local", "stopped_at": "2026-12-05T00:00:00+00:00"},
            "fleet-worker-d": {"agent_id": "claude", "stopped_at": None},
            "fleet-worker-e": {"agent_id": "", "stopped_at": None},
        }))
        patcher = patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(registry)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_live_registry_workers_still_running_in_docker_are_counted(self):
        self.assertEqual(agent_slots.ticket_workers({"fleet-worker-a", "fleet-worker-c", "fleet-worker-d"}),
                         Counter({"local": 1, "claude": 1}))

    def test_without_docker_every_unstopped_entry_counts(self):
        self.assertEqual(agent_slots.ticket_workers(None), Counter({"local": 2, "claude": 1}))

    def test_running_adds_the_scanner_and_the_controller(self):
        listed = subprocess.CompletedProcess([], 0, "fleet-worker-a\nfleet-worker-b\n", "")
        with patch.object(agent_slots.isolation, "_run", return_value=listed), \
                patch.object(agent_slots, "controller_jobs", return_value=Counter({"local": 1})):
            self.assertEqual(agent_slots.running(), Counter({"local": 3}))

    def test_a_docker_that_cannot_answer_falls_back_to_the_registry(self):
        with patch.object(agent_slots.isolation, "_run", side_effect=OSError("no docker")), \
                patch.object(agent_slots, "controller_jobs", return_value=Counter()), patch("sys.stderr"):
            self.assertEqual(agent_slots.running(), Counter({"local": 2, "claude": 1}))


class CheckTests(unittest.TestCase):
    def test_an_agent_at_its_limit_is_a_wait_not_a_failure(self):
        local = settings(2).agent("local")
        agent_slots.check(local, Counter({"local": 1}))
        with self.assertRaises(agent_slots.AgentAtLimit) as caught:
            agent_slots.check(local, Counter({"local": 2}))
        self.assertIsInstance(caught.exception, agent_slots.launch.ProviderBusy)
        self.assertEqual(str(caught.exception), "agent local is at its concurrent job limit (2)")
        agent_slots.check(None, Counter({"local": 9}))


class DispatchHoldTests(unittest.TestCase):
    def hold(self, counts, limit=2):
        self.plain, self.override, self.pinned = ["fleet:stuck"], [], ["fleet:stuck"]
        self.handed_back = []
        return agent_slots.DispatchHold(settings(limit), ("local", "frontier"), counts=Counter(counts),
                                        plain=[self.plain, self.override], pinned=[self.pinned],
                                        hand_back=lambda bead, why: self.handed_back.append((bead, why)))

    def test_a_full_agent_loses_its_pin_everywhere_and_its_tier_only_on_plain_passes(self):
        with patch("builtins.print"):
            self.hold({"local": 2}).hold_full()
        self.assertEqual(self.plain, ["fleet:stuck", "agent:local", "tier:local"])
        self.assertEqual(self.override, ["agent:local", "tier:local"])
        self.assertEqual(self.pinned, ["fleet:stuck", "agent:local"])

    def test_an_agent_with_free_slots_is_not_held(self):
        with patch("builtins.print"):
            self.hold({"local": 1}).hold_full()
        self.assertEqual(self.plain, ["fleet:stuck"])

    def test_launches_this_scan_fill_the_agent(self):
        slots = self.hold({})
        local = settings().agent("local")
        with patch("builtins.print"):
            slots.took(local)
            self.assertNotIn("agent:local", self.plain)
            slots.took(local)
        self.assertTrue(slots.full(local))
        self.assertIn("agent:local", self.plain)

    def test_a_wait_adds_a_pinned_pass_once(self):
        slots = self.hold({"local": 2})
        passes = [(self.plain, None)]
        with patch("builtins.print"):
            slots.wait("bead", settings().agent("local"), "full", passes, 1)
            slots.wait("bead", settings().agent("local"), "full", passes, 1)
        self.assertEqual(passes, [(self.plain, None), (self.pinned, "agent:*")])
        self.assertEqual(self.handed_back, [("bead", "full"), ("bead", "full")])


class LaunchBudgetTests(unittest.TestCase):
    """vap-4vqk.3: no host-wide cap; a scan may start every agent's free slots."""

    def test_the_budget_is_every_agent_free_slots(self):
        configured = settings(2)
        total = sum(agent.max_concurrent for agent in configured.active())
        with patch("builtins.print"):
            self.assertEqual(agent_slots.launch_budget(configured, counts=Counter()), total)
            # Forge over its limit frees nothing and takes nothing from the others.
            self.assertEqual(agent_slots.launch_budget(configured, counts=Counter({"local": 4, "claude": 1})),
                             total - 2 - 1)

    def test_max_spawn_overrides_and_no_settings_starts_one(self):
        self.assertEqual(agent_slots.launch_budget(settings(), 3), 3)
        self.assertEqual(agent_slots.launch_budget(None), 1)


if __name__ == "__main__":
    unittest.main()
