"""Local direct tasks are planned into beads before any building starts."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.isolation import Worker
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),
              Contact("claude", "Claude", "frontier", "claude", ("direct",))),
             ("o/r",), "x:y", 2)
SETTINGS = {"integration_branch": "integration", "verify_command": "python -m unittest discover -s tests -v",
            "broker_budget": 3_000_000, "broker_deadline_seconds": 7200}
PLANNER = Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")


def B(i):
    return {"title": f"Step {i}", "description": f"build part {i}", "acceptance": f"part {i} is tested"}


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("local", "")
        self.mirror = MagicMock()
        self.mirror.create_parent.return_value = "msg-p"
        self.mirror.create_child.side_effect = ["msg-1", "msg-2"]
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=self.mirror, beads=True)
        self.tid = self.store.create_direct("local", "o/r", "Make a calculator\nwith a CLI")
        for target, kwargs in (("fleet.recovery.prepare", {"return_value": (Path("/w"), "sha0")}),
                               ("fleet.isolation.new_direct_name", {"return_value": PLANNER.container}),
                               ("fleet.isolation.running_containers", {"return_value": set()})):
            patcher = patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch("fleet.launch.start", return_value=(PLANNER, ""))
        self.start = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(self.eng, "_head", return_value="sha0")
        self.head = patcher.start()
        self.addCleanup(patcher.stop)

    def step(self, tid=None):
        self.eng.step(self.store.thread(tid or self.tid))

    def plan_until_finished(self, data):
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        self.step()  # queued -> planning
        self.assertEqual(self.store.thread(self.tid)["state"], "planning")
        workdir = Path(self.store.current_attempt(self.tid)["workspace"])
        workdir.mkdir(parents=True, exist_ok=True)
        (workdir / ".fleet-plan.json").write_text(data if isinstance(data, str) else json.dumps(data))
        with patch.object(engine.Engine, "_worker_outcome", return_value="FINISHED"), \
             patch("fleet.launch.stop_and_revoke") as self.stop, \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("messenger.worker_events.fetch_events", return_value=[]):
            self.step()  # planning -> queued at bead 1

    def test_local_thread_plans_first_with_frontier_when_available(self):
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        self.step()  # queued -> planning
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "planning")
        args, kwargs = self.start.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual(kwargs["settings"]["broker_budget"], 200_000)
        self.assertIn(".fleet-plan.json", args[1])
        self.assertEqual(self.store.current_attempt(self.tid)["bead_seq"], 0)

    def test_planner_falls_back_to_local_when_frontier_unavailable(self):
        self.cap.decide.side_effect = lambda c: (None, "over gate") if c.tier == "frontier" else ("local", "")
        self.step()
        self.assertEqual(self.start.call_args.args[2], "local")

    def test_planner_runs_in_its_own_checkout_of_the_thread_repository(self):
        self.step()
        thread_repo = self.root / f"{self.tid}-1-thread"
        first, second = self.prepare.call_args_list
        self.assertEqual(first.args[:3], (thread_repo, "https://g/o/r.git", f"direct/{self.tid}"))
        self.assertEqual(first.kwargs["source"], "integration")
        self.assertEqual(second.args[:3], (self.root / f"{self.tid}-1-plan", str(thread_repo),
                                           f"direct/{self.tid}"))
        self.assertEqual(second.kwargs["source"], "sha0")
        attempt = self.store.current_attempt(self.tid)
        self.assertEqual((attempt["container"], attempt["stage"], attempt["starting_sha"]),
                         (PLANNER.container, "launched", "sha0"))
        self.assertEqual(self.eng.running_count(), 1)

    def test_finished_planner_stores_plan_mirrors_beads_and_queues_bead_one(self):
        self.plan_until_finished({"beads": [B(1), B(2)]})
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["bead_seq"], thread["planner"]), ("queued", 1, "claude"))
        self.assertEqual([b["bd_id"] for b in self.store.plan(self.tid, 0)], ["msg-1", "msg-2"])
        self.mirror.create_parent.assert_called_once_with("Make a calculator", self.tid)
        self.assertEqual(self.mirror.create_child.call_args_list[0].args[2:], ("msg-p", None))
        self.assertEqual(self.mirror.create_child.call_args_list[1].args[3], "msg-1")  # chained
        self.stop.assert_called_once_with(PLANNER.container)
        planning = self.store.attempt(1)
        self.assertEqual((planning["status"], planning["bead_seq"]), ("FINISHED", 0))
        self.assertIsNotNone(planning["finished_at"])

    def test_invalid_plan_falls_back_to_one_bead_with_a_note(self):
        self.plan_until_finished("not json")
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["planner"], "fallback")
        self.assertEqual(len(self.store.plan(self.tid, 0)), 1)
        self.assertEqual(self.store.plan(self.tid, 0)[0]["title"], "Make a calculator")
        self.assertIn("not valid JSON", thread["reason"])

    def test_planner_that_errors_gets_the_fallback_plan(self):
        self.step()
        with patch.object(engine.Engine, "_worker_outcome", return_value="ERROR"), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("messenger.worker_events.fetch_events", return_value=[]):
            self.step()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["planner"], thread["bead_seq"]), ("queued", "fallback", 1))
        self.assertIn("planner ended ERROR", thread["reason"])

    def test_running_planner_is_left_alone_and_messages_stay_pending(self):
        self.step()
        self.store.add_message(self.tid, "use argparse")
        with patch.object(engine.Engine, "_worker_outcome", return_value=None), \
             patch("messenger.worker_events.send_message") as send:
            self.step()
        send.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "planning")
        self.assertEqual(len(self.store.pending_messages(self.tid)), 1)

    def test_planner_launch_failure_falls_back_instead_of_requeueing_the_plan(self):
        self.start.side_effect = RuntimeError("docker run failed")
        with patch("fleet.launch.stop_and_revoke") as stop:
            self.step()
        stop.assert_called_once_with(PLANNER.container)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["planner"], thread["bead_seq"]), ("queued", "fallback", 1))
        self.assertIn("planner could not start: docker run failed", thread["reason"])
        self.assertEqual(self.store.attempt(1)["status"], "launch-failed")

    def test_mirror_failure_keeps_the_plan(self):
        self.mirror.ensure.side_effect = RuntimeError("bd init failed")
        self.step()
        workdir = Path(self.store.current_attempt(self.tid)["workspace"])
        workdir.mkdir(parents=True)
        (workdir / ".fleet-plan.json").write_text(json.dumps({"beads": [B(1), B(2)]}))
        with patch.object(engine.Engine, "_worker_outcome", return_value="FINISHED"), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("messenger.worker_events.fetch_events", return_value=[]):
            self.step()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["bead_seq"]), ("queued", 1))
        self.assertEqual([b["title"] for b in self.store.plan(self.tid, 0)], ["Step 1", "Step 2"])
        self.assertIn("bd init failed", thread["reason"])

    def test_planning_interrupted_before_launch_plans_again(self):
        self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "p"), "claude")
        self.store.set_state(self.tid, "planning")
        self.step()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["bead_seq"]), ("queued", 0))
        self.assertEqual(self.store.attempt(1)["status"], "interrupted")

    def test_thread_repository_is_prepared_once(self):
        repo = self.eng.thread_repo(self.store.thread(self.tid))
        (repo / ".git").mkdir(parents=True)
        self.assertEqual(self.eng._ensure_thread_repo(self.store.thread(self.tid), "integration", "b"), "sha0")
        self.prepare.assert_not_called()

    def test_non_local_contact_never_plans(self):
        tid = self.store.create_direct("claude", "o/r", "x")
        self.cap.decide.return_value = ("claude", "")
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "running")
        self.assertNotIn(".fleet-plan.json", self.start.call_args.args[1])

    def test_planning_is_off_unless_enabled(self):
        eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T")
        eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "running")
        self.assertNotIn(".fleet-plan.json", self.start.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
