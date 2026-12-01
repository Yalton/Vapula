"""Direct tasks, Local or frontier, are planned into beads before any building starts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import recovery
from fleet import isolation
from fleet.isolation import Worker
from fleet.settings import ResolvedEngine
from vapula import agents, engine
from vapula.config import Config, Contact
from settings_fixture import EngineConfig, sample, write_settings
from vapula.store import Store

CFG = EngineConfig((Contact("local", "Local", "local", None, ("direct",)),
              Contact("claude", "Claude", "frontier", "claude", ("direct",))),
             ("o/r",), "x:y")
SETTINGS = {"integration_branch": "integration", "verify_command": "python -m unittest discover -s tests -v",
            "broker_budget": 3_000_000, "broker_deadline_seconds": 7200}
PLANNER = Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")


def _prepared(workdir, *args, **kwargs):
    """A stand-in for recovery.prepare that leaves a checkout on disk."""
    (Path(workdir) / ".git").mkdir(parents=True, exist_ok=True)
    return Path(workdir), "sha0"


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
        for target, kwargs in (("fleet.recovery.prepare", {"side_effect": _prepared}),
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
             patch("vapula.worker_events.fetch_events", return_value=[]):
            self.step()  # planning -> queued at bead 1

    def test_local_thread_plans_first_with_frontier_when_available(self):
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        self.step()  # queued -> planning
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "planning")
        args, kwargs = self.start.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual(kwargs["settings"]["broker_budget"], 3_000_000)  # the repository's, no planner cap
        self.assertIn(".fleet-plan.json", args[1])
        self.assertEqual(self.store.current_attempt(self.tid)["bead_seq"], 0)

    def test_planner_launch_is_read_only_except_the_plan_file(self):
        for frontier in ("claude", None):
            with self.subTest(frontier=frontier):
                self.cap.decide.side_effect = (lambda c, f=frontier: (f, "") if c.tier == "frontier"
                                               else ("local", ""))
                self.store.set_state(self.tid, "queued", "")
                self.step()
                kwargs = self.start.call_args.kwargs
                self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-plan.json",)))

    def test_planner_falls_back_to_local_when_frontier_unavailable(self):
        self.cap.decide.side_effect = lambda c: (None, "over gate") if c.tier == "frontier" else ("local", "")
        self.step()
        self.assertEqual(self.start.call_args.args[2], "local")

    def test_planner_runs_past_the_gate_when_its_job_may(self):
        self.cap.decide.side_effect = lambda c: (("claude", "") if c.past_gate else (None, "over gate")) \
            if c.tier == "frontier" else ("local", "")
        self.store.set_past_gate(self.tid, "on")
        self.step()
        self.assertEqual(self.start.call_args.args[2], "claude")

    def test_planner_quota_handoff_preserves_partial_plan(self):
        class AutoConfig(Config):
            def planner_engine(self, provider, contact_id=None):
                return (ResolvedEngine("opencode", "local", "fallback-model", "http://local/v1")
                        if provider == "local" else ResolvedEngine("claude-code", "claude", "opus"))

        self.eng.cfg = AutoConfig((Contact("local", "Nova", "frontier", None, ("direct",),
                                           local_fallback=True),), ("o/r",), "x:y", 2)
        self.cap.decide.return_value = ("claude", "")
        self.step()
        first = self.store.current_attempt(self.tid)
        Path(first["workspace"], ".fleet-plan.json").write_text('{"beads": []}')
        self.store.add_events(self.tid, [{"id": "planner-quota", "type": "error",
                                          "error": "You've hit your usage limit"}])
        self.cap.decide.return_value = ("local", "usage full")
        with patch.object(self.eng, "_worker_outcome", return_value="ERROR"), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
            self.step()
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")

        def imported(source, dest, *args, **kwargs):
            shutil.copytree(source, dest, dirs_exist_ok=True)
            return MagicMock(workspace=Path(dest))

        with patch("fleet.recovery.import_candidate", side_effect=imported):
            self.step()
        second = self.store.current_attempt(self.tid)
        self.assertEqual((second["provider"], second["model"]), ("local", "fallback-model"))
        self.assertEqual(Path(second["workspace"], ".fleet-plan.json").read_text(), '{"beads": []}')
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")

    def test_planner_runs_in_its_own_checkout_of_the_thread_repository(self):
        self.step()
        thread_repo = self.root / f"{self.tid}-1-thread"
        first, second = self.prepare.call_args_list
        # Prepared beside its final path, then renamed into place.
        self.assertEqual(first.args[:3], (Path(f"{thread_repo}.tmp"), "https://g/o/r.git", f"direct/{self.tid}"))
        self.assertTrue((thread_repo / ".git").is_dir())
        self.assertFalse(Path(f"{thread_repo}.tmp").exists())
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
        self.assertEqual(self.mirror.create_child.call_args_list[1].args[2:], ("msg-p", None))
        self.assertEqual(self.mirror.depend.call_args.args, ("msg-2", ["msg-1"]))  # chained
        self.stop.assert_called_once_with(PLANNER.container)
        planning = self.store.attempt(1)
        self.assertEqual((planning["status"], planning["bead_seq"]), ("FINISHED", 0))
        self.assertIsNotNone(planning["finished_at"])

    def test_planner_stores_and_mirrors_every_bead_above_eight(self):
        self.mirror.create_child.side_effect = [f"msg-{i}" for i in range(1, 12)]
        self.plan_until_finished({"beads": [B(i) for i in range(1, 12)]})
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")
        self.assertEqual(self.store.thread(self.tid)["bead_seq"], 1)
        stored = self.store.plan(self.tid, 0)
        self.assertEqual([item["title"] for item in stored],
                         [f"Step {i}" for i in range(1, 12)])
        self.assertEqual(stored[-1]["bd_id"], "msg-11")
        self.assertEqual(self.mirror.create_child.call_count, 11)
        self.assertEqual(self.mirror.depend.call_args.args, ("msg-11", ["msg-10"]))

    def test_a_failed_dependency_keeps_every_bead_mirrored(self):
        self.mirror.create_child.side_effect = ["msg-1", "msg-2", "msg-3"]
        self.mirror.depend.side_effect = [RuntimeError("bd dep add failed"), None]
        self.plan_until_finished({"beads": [B(1), B(2), B(3)]})
        thread = self.store.thread(self.tid)
        self.assertEqual([b["bd_id"] for b in self.store.plan(self.tid, 0)], ["msg-1", "msg-2", "msg-3"])
        self.assertEqual(self.mirror.depend.call_args.args, ("msg-3", ["msg-2"]))
        self.assertEqual((thread["state"], thread["bead_seq"]), ("queued", 1))
        self.assertIn("bd dep add failed", thread["reason"])

    def test_a_failed_dependency_is_linked_by_a_later_reconcile_even_after_a_restart(self):
        self.mirror.create_child.side_effect = ["msg-1", "msg-2", "msg-3"]
        self.mirror.depend.side_effect = [RuntimeError("bd dep add failed"), None, None]
        self.mirror.missing_links.side_effect = lambda wanted: {"msg-2": ["msg-1"]}
        self.plan_until_finished({"beads": [B(1), B(2), B(3)]})
        restarted = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                  mirror=self.mirror, beads=True)
        restarted._reconcile_mirror_links(force=True)
        self.mirror.missing_links.assert_called_once_with({"msg-2": ["msg-1"], "msg-3": ["msg-2"]})
        self.assertEqual(self.mirror.depend.call_args.args, ("msg-2", ["msg-1"]))
        restarted._reconcile_mirror_links(force=True)
        self.assertEqual(self.mirror.depend.call_count, 3)  # both links now known; no bd call
        self.assertEqual(self.mirror.missing_links.call_count, 1)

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
             patch("vapula.worker_events.fetch_events", return_value=[]):
            self.step()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["planner"], thread["bead_seq"]), ("queued", "fallback", 1))
        self.assertIn("planner ended ERROR", thread["reason"])

    def test_running_planner_is_left_alone_and_messages_stay_pending(self):
        self.step()
        self.store.add_message(self.tid, "use argparse")
        with patch.object(engine.Engine, "_worker_outcome", return_value=None), \
             patch("vapula.worker_events.send_message") as send:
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

    def test_planner_restart_preserves_quota_lineage_at_import_checkpoint(self):
        for imported in (False, True):
            with self.subTest(imported=imported):
                tid = self.store.create_direct("local", "o/r", "make another calculator")
                parent = self.store.new_attempt(tid, f"direct/{tid}", str(self.root / f"parent-{tid}"),
                                                "claude", bead_seq=0)
                self.store.update_attempt(parent, status="quota-switch", starting_sha="sha0", finished_at=engine.now())
                path = self.root / f"plan-{tid}"
                child = self.store.new_attempt(tid, f"direct/{tid}", str(path), "local", bead_seq=0,
                                               continuation_of=parent)
                self.store.update_attempt(child, container=PLANNER.container,
                                          starting_sha="sha0" if imported else "")
                if imported:
                    path.mkdir()
                self.store.set_state(tid, "planning")
                with patch.object(self.eng, "_stop_attempt") as stop:
                    self.eng._on_planning(self.store.thread(tid))
                stop.assert_called_once()
                self.assertEqual(self.store.attempt(child)["status"],
                                 "quota-resume" if imported else "launch-failed")
                self.assertEqual(self.store.continuation_source(tid, 0)["id"], child if imported else parent)

    def follow_up_series(self):
        """Series 1 of the thread, after a first run, with the owner's follow-up pending."""
        self.store.set_state(self.tid, "queued", "follow-up requested", followups=1)
        self.store.add_message(self.tid, "thanks, now add a --help flag")

    def assert_follow_up_fallback(self):
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["planner"], thread["bead_seq"]), ("queued", "fallback", 1))
        self.assertEqual(self.store.plan(self.tid, 0), [])
        (bead,) = self.store.plan(self.tid, 1)
        self.assertEqual(bead["title"], "thanks, now add a --help flag")
        self.assertTrue(bead["description"].startswith("Follow-up from the owner"))
        self.assertIn("thanks, now add a --help flag", bead["description"])
        self.assertIn("for context only: Make a calculator with a CLI", bead["description"])
        return thread

    def test_follow_up_planner_without_plan_falls_back_to_the_follow_up(self):
        self.follow_up_series()
        self.step()  # queued -> planning
        with patch.object(engine.Engine, "_worker_outcome", return_value="FINISHED"), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
            self.step()  # no plan file written
        self.assertIn("the planner wrote no .fleet-plan.json", self.assert_follow_up_fallback()["reason"])
        self.assertEqual(len(self.store.pending_messages(self.tid)), 1)  # still for the bead

    def test_follow_up_planner_that_errors_falls_back_to_the_follow_up(self):
        self.follow_up_series()
        self.step()
        with patch.object(engine.Engine, "_worker_outcome", return_value="ERROR"), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
            self.step()
        self.assertIn("planner ended ERROR", self.assert_follow_up_fallback()["reason"])

    def test_follow_up_planner_launch_failure_falls_back_to_the_follow_up(self):
        self.follow_up_series()
        self.start.side_effect = RuntimeError("docker run failed")
        with patch("fleet.launch.stop_and_revoke"):
            self.step()
        self.assertIn("planner could not start", self.assert_follow_up_fallback()["reason"])

    def test_mirror_failure_keeps_the_plan(self):
        self.mirror.ensure.side_effect = RuntimeError("bd init failed")
        self.step()
        workdir = Path(self.store.current_attempt(self.tid)["workspace"])
        workdir.mkdir(parents=True, exist_ok=True)
        (workdir / ".fleet-plan.json").write_text(json.dumps({"beads": [B(1), B(2)]}))
        with patch.object(engine.Engine, "_worker_outcome", return_value="FINISHED"), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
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

    def test_recover_requeues_interrupted_planning(self):
        self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "p"), "claude")
        self.store.set_state(self.tid, "planning")
        self.eng.recover()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["bead_seq"]), ("queued", 0))
        self.assertEqual(self.store.attempt(1)["status"], "interrupted")

    def test_thread_repository_is_prepared_once(self):
        repo = self.eng.thread_repo(self.store.thread(self.tid))
        (repo / ".git").mkdir(parents=True)
        self.assertEqual(self.eng._ensure_thread_repo(self.store.thread(self.tid), "integration", "b"), "sha0")
        self.prepare.assert_not_called()

    def test_failed_thread_repository_prepare_leaves_none_and_is_redone_fresh(self):
        thread = self.store.thread(self.tid)
        repo = self.eng.thread_repo(thread)
        tmp = Path(f"{repo}.tmp")

        def half_clone(workdir, *args, **kwargs):
            (Path(workdir) / ".git").mkdir(parents=True)
            raise subprocess.CalledProcessError(128, ["git", "clone"], stderr="connection reset")

        self.prepare.side_effect = half_clone
        with self.assertRaises(subprocess.CalledProcessError):
            self.eng._ensure_thread_repo(thread, "integration", "b")
        self.assertFalse(repo.exists())

        seen = []

        def fresh(workdir, *args, **kwargs):
            seen.append(Path(workdir).exists())  # the leftover was removed first
            return _prepared(workdir)

        self.prepare.side_effect = fresh
        self.assertEqual(self.eng._ensure_thread_repo(thread, "integration", "b"), "sha0")
        self.assertEqual(seen, [False])
        self.assertTrue((repo / ".git").is_dir())
        self.assertFalse(tmp.exists())

    def test_followup_recreates_missing_thread_repo_after_bead1_stall(self):
        """vap-3wr2: if <job>-1-thread was pruned or never created before a bead-1 stall,
        launching a follow-up recreates it cleanly instead of failing git rev-parse HEAD (exit 128)."""
        self.store.set_plan(self.tid, 0, [{"title": "Only bead", "description": "Do it", "acceptance": "Tests pass"}], "claude")
        self.store.set_state(self.tid, "queued", "", bead_seq=1)
        thread = self.store.thread(self.tid)
        repo = self.eng.thread_repo(thread)
        self.assertFalse(repo.exists())

        def make_repo(workdir, *args, **kwargs):
            return _prepared(workdir)

        self.prepare.side_effect = make_repo
        self.eng.step(self.store.thread(self.tid))
        self.assertTrue((repo / ".git").is_dir())
        self.assertEqual(self.store.thread(self.tid)["state"], "running")

    def test_frontier_contact_plans_first_like_a_local_one(self):
        tid = self.store.create_direct("claude", "o/r", "Make a calculator")
        self.cap.decide.return_value = ("claude", "")
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "planning")
        attempt = self.store.current_attempt(tid)
        self.assertEqual((attempt["bead_seq"], attempt["provider"]), (0, "claude"))
        self.assertEqual(attempt["workspace"], str(self.root / f"{tid}-1-plan"))
        args, kwargs = self.start.call_args
        self.assertEqual(args[2], "claude")
        self.assertIn(".fleet-plan.json", args[1])
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-plan.json",)))
        self.assertEqual(kwargs["settings"]["broker_budget"], 3_000_000)  # the repository's, no planner cap
        self.assertNotIn("local-small", args[1])
        self.assertNotIn("small coding model", args[1])

    def test_local_planner_prompt_offers_no_tier(self):
        self.step()
        self.assertNotIn("local-small", self.start.call_args.args[1])

    def test_planning_is_off_unless_enabled(self):
        eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T")
        eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "running")
        self.assertNotIn(".fleet-plan.json", self.start.call_args.args[1])


CORE = {"title": "Core", "description": "add calc.add", "acceptance": "add is tested"}
CLI = {"title": "CLI", "description": "add cli.main", "acceptance": "main is tested"}
CALC = "def add(a, b):\n    return a + b\n"
TEST_CALC = ("import unittest\n\nfrom calc import add\n\n\nclass CalcTest(unittest.TestCase):\n"
             "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n")
CLI_PY = "from calc import add\n\n\ndef main(argv):\n    return add(int(argv[0]), int(argv[1]))\n"
TEST_CLI = ("import unittest\n\nimport cli\n\n\nclass CliTest(unittest.TestCase):\n"
            "    def test_main(self):\n        self.assertTrue(callable(cli.main))\n")
# A little-endian 64-bit ELF header with e_type ET_CORE (4).
ELF_CORE = b"\x7fELF\x02\x01\x01" + bytes(9) + (4).to_bytes(2, "little") + bytes(46) + b"dump" * 64
BEAD_WORKER = Worker("fleet-direct-00000000000000bb", "http://b", "k", "conv-b")


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def run_unittests(candidate, command, **_kwargs):
    """The verifier, without Docker: the project's tests on a copy of the candidate."""
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "candidate"
        shutil.copytree(candidate.workspace, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        done = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=copy,
                              capture_output=True, text=True, timeout=120,
                              env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    return recovery.Verification(done.returncode == 0, done.stdout + done.stderr)


class BeadFixture:
    """Each bead runs in a fresh worker and is committed, in order, into a real thread repository."""

    CONTACT = "local"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        # maintenance.auto=false: commit, fetch and merge otherwise start a detached
        # `git maintenance run --auto`. When objects/17 happens to hold two loose objects, git's
        # default geometric strategy repacks in that detached child, which recreates .git/objects
        # while TemporaryDirectory cleanup is removing the checkout ("Directory not empty").
        env = patch.dict(os.environ, {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                                      "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                                      "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto",
                                      "GIT_CONFIG_VALUE_0": "false"})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("local", "")
        self.mirror = MagicMock()
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=self.mirror, beads=True)
        self.tid = self.store.create_direct(self.CONTACT, "o/r", "Make a calculator\nwith a CLI")
        gate = patch.object(self.eng, "_publication_gate", return_value=True)
        gate.start()
        self.addCleanup(gate.stop)
        self.branch = f"direct/{self.tid}"
        # The thread repository as planning leaves it: a checkout of the base on the thread's branch.
        self.repo = self.eng.thread_repo(self.store.thread(self.tid))
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / "tests" / "__init__.py").write_text("")
        (self.repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
        git(self.repo, "init", "-q", "-b", self.branch)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "initial")
        self.initial = git(self.repo, "rev-parse", "HEAD")
        self.store.set_plan(self.tid, 0, [CORE, CLI], "claude")
        self.store.update_bead(self.tid, 0, 1, bd_id="msg-1")
        self.store.update_bead(self.tid, 0, 2, bd_id="msg-2")
        self.store.set_state(self.tid, "queued", "", bead_seq=1)
        # Docker and the worker are the only boundaries; git, import and the tests run for real.
        for target, kwargs in (("fleet.launch.start", {"return_value": (BEAD_WORKER, "")}),
                               ("fleet.launch.stop_and_revoke", {}),
                               ("fleet.isolation.new_direct_name", {"return_value": BEAD_WORKER.container}),
                               ("fleet.isolation.running_containers", {"return_value": set()}),
                               ("fleet.isolation.reclaim_candidate", {}),
                               ("fleet.recovery.verify", {"side_effect": run_unittests}),
                               ("fleet.recovery.import_candidate", {"wraps": recovery.import_candidate}),
                               ("vapula.worker_events.fetch_events", {"return_value": []})):
            patcher = patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(engine.Engine, "_worker_outcome", return_value="FINISHED")
        patcher.start()
        self.addCleanup(patcher.stop)

    def thread(self):
        return self.store.thread(self.tid)

    def step(self):
        self.eng.step(self.thread())

    def run_bead(self, files):
        """Launch the current bead, let its worker write *files*, finish it and publish it."""
        self.step()  # queued -> running
        self.assertEqual(self.thread()["state"], "running", self.thread()["reason"])
        workspace = Path(self.store.current_attempt(self.tid)["workspace"])
        for name, text in files.items():
            (workspace / name).parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, bytes):
                (workspace / name).write_bytes(text)
            else:
                (workspace / name).write_text(text)
        self.step()  # running -> publishing
        self.assertEqual(self.thread()["state"], "publishing", self.thread()["reason"])
        self.step()  # publishing: the bead is verified and committed, or refused
        return self.store.current_attempt(self.tid)

    def no_push(self):
        """A needs-owner bead's work is pushed to a side branch: never to a network in these tests.
        Only the tests that hand a bead off patch it, so a usage pause still saves its WIP for real."""
        patcher = patch("fleet.recovery.save_wip", return_value="5a7ed0000000abc")
        self.addCleanup(patcher.stop)
        return patcher.start()

    def subjects(self):
        return git(self.repo, "log", "--format=%s").splitlines()

class BeadTests(BeadFixture, unittest.TestCase):
    def test_one_file_change_reaches_controller_publication(self):
        self.store.set_plan(self.tid, 0, [CORE], "local")
        attempt = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        committed = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(committed, self.initial)
        self.assertEqual((attempt["stage"], self.thread()["state"]), ("committed", "publishing"))
        self.assertEqual(self.store.plan(self.tid, 0)[0]["state"], "done")
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        with patch("fleet.recovery.push") as push:
            self.step()
        push.assert_called_once_with(self.repo, self.branch, token="T",
                                     remote_url="https://g/o/r.git",
                                     sha=self.store.current_attempt(self.tid)["commit_sha"])
        self.assertEqual((self.thread()["state"], self.thread()["pr_number"]), ("awaiting-ci", 7))

    def test_thread_git_disables_detached_maintenance(self):
        with patch.dict(os.environ, {"GIT_CONFIG_VALUE_0": "true"}):
            self.assertEqual(engine._git(self.repo, "config", "--get", "maintenance.auto"),
                             "false")

    def test_two_beads_land_two_commits_in_order(self):
        first = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.assertEqual(first["workspace"], str(self.root / f"{self.tid}-1-bead1-1"))
        self.assertEqual((first["bead_seq"], first["starting_sha"]), (1, self.initial))
        self.import_candidate.assert_called_once_with(
            first["workspace"], Path(first["workspace"] + "-controller"), str(self.repo), self.branch,
            token="T", starting_sha=self.initial)
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"], thread["retries_used"]), ("queued", 2, 0))
        core_sha = git(self.repo, "rev-parse", "HEAD")
        second = self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI})
        self.assertEqual(second["workspace"], str(self.root / f"{self.tid}-1-bead2-1"))
        self.assertEqual((second["bead_seq"], second["starting_sha"]), (2, core_sha))
        self.assertEqual(self.subjects(), [f"CLI (fleet {self.tid}, bead 2/2)",
                                           f"Core (fleet {self.tid}, bead 1/2)", "initial"])
        cli_sha = git(self.repo, "rev-parse", "HEAD")
        beads = self.store.plan(self.tid, 0)
        self.assertEqual([(b["state"], b["commit_sha"]) for b in beads], [("done", core_sha), ("done", cli_sha)])
        self.assertEqual([c.args for c in self.mirror.close.call_args_list],
                         [("msg-1", f"verified {core_sha[:12]}"), ("msg-2", f"verified {cli_sha[:12]}")])
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"]), ("publishing", 3))
        self.assertEqual((second["stage"], second["commit_sha"]), ("committed", cli_sha))
        body = engine.pr_body_path(self.repo).read_text()
        self.assertIn("**Beads**", body)
        self.assertIn("1. Core\n2. CLI", body)

    def test_a_bead_verifies_within_the_project_verify_timeout(self):
        self.git.settings.return_value = dict(SETTINGS, verify_timeout_seconds=1500)
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.assertEqual(self.verify.call_args.kwargs["timeout_seconds"], 1500)

    def test_bead_that_breaks_earlier_tests_is_not_committed(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        core_sha = git(self.repo, "rev-parse", "HEAD")
        self.run_bead({"calc.py": "def add(a, b):\n    return a - b\n", "cli.py": CLI_PY,
                       "tests/test_cli.py": TEST_CLI})
        thread = self.thread()
        self.assertEqual((thread["state"], thread["retries_used"], thread["bead_seq"]), ("queued", 1, 2))
        self.assertTrue(thread["reason"].startswith("retrying: bead 2/2: verification failed"), thread["reason"])
        self.assertIn("test_add", thread["reason"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), core_sha)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(self.store.plan(self.tid, 0)[1]["state"], "pending")
        self.assertEqual(self.mirror.close.call_count, 1)
        # The retry is a fresh worker on the same bead, told why the last one was refused.
        self.step()
        retry = self.store.current_attempt(self.tid)
        self.assertEqual((retry["workspace"], retry["bead_seq"]), (str(self.root / f"{self.tid}-1-bead2-2"), 2))
        self.assertIn("previous attempt was not published because: bead 2/2: verification failed",
                      self.start.call_args.args[1])

    def test_done_already_closes_the_bead_without_a_commit(self):
        attempt = self.run_bead({".fleet-bead.json": json.dumps({"done_already": True,
                                                                 "why": "the repo already adds"})})
        bead = self.store.plan(self.tid, 0)[0]
        self.assertEqual((bead["state"], bead["note"], bead["commit_sha"]), ("done", "the repo already adds", ""))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)
        self.mirror.close.assert_called_once_with("msg-1", "the repo already adds")
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"], thread["retries_used"]), ("queued", 2, 0))
        self.assertFalse((Path(attempt["workspace"] + "-controller") / ".fleet-bead.json").exists())

    def test_a_bead_that_needs_the_owner_is_handed_off_and_the_next_bead_runs(self):
        save_wip = self.no_push()
        attempt = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC,
                                 ".fleet-needs-owner.md": "Which rounding mode?\n",
                                 ".fleet-assumptions.md": "used ints\n"})
        # Nothing of the bead is committed: it needs the owner, so its work is not trusted as done.
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)
        bead = self.store.plan(self.tid, 0)[0]
        self.assertEqual((bead["state"], bead["commit_sha"]), ("needs-owner", ""))
        self.assertIn("Which rounding mode?", bead["note"])
        self.assertIn("used ints", bead["note"])
        self.mirror.close.assert_not_called()
        self.mirror.hand_to_owner.assert_called_once()
        bd_id, text = self.mirror.hand_to_owner.call_args.args
        self.assertEqual(bd_id, "msg-1")
        self.assertTrue(text.startswith("The agent found no safe assumption and needs the owner:\n"
                                        "Which rounding mode?"), text)
        # The unfinished work goes to a needs-owner branch, as the scanner pushes it, without the note.
        branch = f"needs-owner/msg-1-{attempt['id']}"
        self.assertIn(f"The unfinished work is on branch {branch} (5a7ed0000000); it was not merged.", text)
        save_wip.assert_called_once()
        trusted, ref = save_wip.call_args.args[:2]
        self.assertEqual((trusted, ref), (Path(attempt["workspace"] + "-controller"), f"refs/heads/{branch}"))
        self.assertEqual(save_wip.call_args.kwargs["remote_url"], "https://g/o/r.git")
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"], thread["retries_used"]), ("queued", 2, 0))
        self.assertIn("bead 1/2 needs the owner", thread["reason"])
        self.assertFalse(engine.assumptions_path(self.repo).exists())
        self.step()  # launch bead 2: bead 1 is not listed as done, but as skipped with its question
        prompt = self.start.call_args.args[1]
        self.assertNotIn("Already done", prompt)
        self.assertIn("Skipped, waiting for the owner:\n- Core: Which rounding mode?\n", prompt)
        self.assertIn("Do not make those decisions yourself", prompt)
        workspace = Path(self.store.current_attempt(self.tid)["workspace"])
        for name, text in {"calc.py": CALC, "cli.py": CLI_PY, "tests/test_calc.py": TEST_CALC,
                           "tests/test_cli.py": TEST_CLI}.items():
            (workspace / name).write_text(text)
        self.step()
        self.step()
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("publishing", 3),
                         self.thread()["reason"])
        self.assertNotIn(".fleet-needs-owner.md", git(self.repo, "ls-files"))
        body = engine.pr_body_path(self.repo).read_text()
        self.assertIn("1. Core (handed to the owner, not built)\n2. CLI", body)
        self.assertIn("**Handed to the owner**", body)
        self.assertIn("Which rounding mode?", body)
        self.assertIn(f"The unfinished work is on branch {branch}", body)
        self.assertNotIn("used ints", body)  # nothing went ahead with that bead's assumptions

    def test_a_last_bead_that_needs_the_owner_publishes_the_earlier_beads(self):
        self.no_push()
        first = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        core_sha = git(self.repo, "rev-parse", "HEAD")
        self.store.add_events(self.tid, [{"id": "t1", "type": "token", "content": "built core"}],
                              bead_seq=1, series=0)
        self.store.add_events(self.tid, [{"id": "t2", "type": "token", "content": "stopped to ask"}],
                              bead_seq=2, series=0)
        last = self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI,
                              ".fleet-needs-owner.md": "Which flags?"})
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), core_sha)
        self.assertEqual([b["state"] for b in self.store.plan(self.tid, 0)], ["done", "needs-owner"])
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"]), ("publishing", 3))
        # The skipped attempt is not stamped with an earlier bead's commit; the last committed one lands.
        self.assertEqual((last["stage"], last["commit_sha"]), ("launched", ""))
        self.assertEqual(self.store.attempt(first["id"])["stage"], "committed")
        review = json.loads(engine.review_input_path(self.repo).read_text())
        self.assertEqual(review["summary"], "built core")
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        with patch("fleet.recovery.push") as push:
            self.step()
        push.assert_called_once_with(self.repo, self.branch, token="T", remote_url="https://g/o/r.git",
                                     sha=core_sha)
        body = self.git.open_pull.call_args.kwargs["body"]
        self.assertIn("1. Core\n2. CLI (handed to the owner, not built)", body)
        self.assertIn("Which flags?", body)
        self.assertEqual(self.thread()["state"], "awaiting-ci")

    def test_a_plan_whose_only_bead_needs_the_owner_stalls_for_the_owner(self):
        self.store.set_plan(self.tid, 0, [CORE], "local")
        self.store.update_bead(self.tid, 0, 1, bd_id="msg-1")
        self.no_push()
        self.run_bead({"calc.py": CALC, ".fleet-needs-owner.md": "Which rounding mode?"})
        thread = self.thread()
        # Not merged: nothing was built, and merged reads as success and is pruned.
        self.assertEqual((thread["state"], thread["bead_seq"]), ("stalled", 2))
        self.assertIn("needs the owner", thread["reason"])
        self.assertIn("Core: Which rounding mode?", thread["reason"])
        self.git.open_pull.assert_not_called()
        self.mirror.hand_to_owner.assert_called_once()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)
        # The owner's reply plans a new series.
        self.store.add_message(self.tid, "use banker's rounding")
        self.eng._start_follow_ups()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["followups"], thread["bead_seq"]), ("queued", 1, 0))

    def test_a_restart_mid_hand_off_neither_repeats_it_nor_commits_the_file(self):
        self.no_push()
        real_remove = engine.publication_review.remove_note
        calls = []

        def crash_once(workspace, name):
            calls.append(name)
            if len(calls) == 1:
                raise RuntimeError("crash after recording the hand-off")
            return real_remove(workspace, name)

        with patch("vapula.engine.publication_review.remove_note", side_effect=crash_once):
            self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC,
                           ".fleet-needs-owner.md": "Which rounding mode?"})
        self.assertEqual(self.thread()["state"], "publishing")
        self.assertEqual(self.store.plan(self.tid, 0)[0]["state"], "needs-owner")
        self.step()  # resumes the recorded hand-off; never imports or verifies the bead again
        self.assertEqual(self.import_candidate.call_count, 1)
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        self.assertEqual(self.mirror.hand_to_owner.call_count, 1)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)

    def test_a_tracked_needs_owner_file_is_project_content(self):
        (self.repo / ".fleet-needs-owner.md").write_text("project notes\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "track notes")
        self.store.set_state(self.tid, "queued", "", bead_seq=1)
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC,
                       ".fleet-needs-owner.md": "project notes, edited\n"})
        self.assertEqual(self.store.plan(self.tid, 0)[0]["state"], "done")
        self.assertEqual(git(self.repo, "show", "HEAD:.fleet-needs-owner.md"), "project notes, edited")
        self.mirror.hand_to_owner.assert_not_called()

    def test_waits_for_header_is_stripped_from_needs_owner_question(self):
        """vap-o4nl: plan beads run in series, so strip the scanner's waits_for header line."""
        (self.repo / ".fleet-needs-owner.md").write_text(
            "fleet-reason: waits_for vap-a1 vap-b2\n\nNeeds API schema from vap-a1 first.\n")
        self.assertEqual(engine.read_needs_owner(self.repo, self.initial),
                         "Needs API schema from vap-a1 first.")
        # Header-only note still produces a readable fallback question.
        (self.repo / ".fleet-needs-owner.md").write_text("fleet-reason: waits_for vap-a1\n")
        self.assertEqual(engine.read_needs_owner(self.repo, self.initial), "Waiting on vap-a1.")
        (self.repo / ".fleet-needs-owner.md").unlink()

    def test_no_change_without_note_fails_the_bead(self):
        self.run_bead({})
        thread = self.thread()
        self.assertEqual((thread["state"], thread["retries_used"], thread["bead_seq"]), ("queued", 1, 1))
        self.assertEqual(thread["reason"], "retrying: bead 1/2: the agent finished with no change")
        self.assertEqual(self.store.plan(self.tid, 0)[0]["state"], "pending")
        self.mirror.close.assert_not_called()
        self.run_bead({})  # the one retry fails too: the thread stalls at this bead
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"]), ("stalled", 1))
        self.assertEqual(thread["reason"], "bead 1/2: the agent finished with no change")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)

    def test_a_core_dump_alone_is_no_change(self):
        self.run_bead({"core": ELF_CORE})
        thread = self.thread()
        self.assertEqual(thread["reason"], "retrying: bead 1/2: the agent finished with no change")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)

    def test_done_already_with_a_core_dump_closes_the_bead_without_a_commit(self):
        # The live case: the agent found nothing to do, then a crashing browser dumped core.
        self.run_bead({".fleet-bead.json": json.dumps({"done_already": True, "why": "already there"}),
                       "core": ELF_CORE, "shots/core.991": b"dump"})
        self.assertEqual(self.store.plan(self.tid, 0)[0]["state"], "done")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.initial)

    def test_core_dumps_beside_a_real_change_are_not_committed(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC, "core": ELF_CORE,
                       "build/crash.bin": ELF_CORE})
        self.assertEqual(self.thread()["bead_seq"], 2, self.thread()["reason"])
        self.assertEqual(sorted(git(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines()),
                         ["calc.py", "tests/test_calc.py"])

    def test_bead_prompt_lists_done_beads_and_steering(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.store.add_message(self.tid, "use argparse")
        self.step()  # launch bead 2
        prompt = self.start.call_args.args[1]
        self.assertIn("Overall task: Make a calculator\n", prompt)
        self.assertIn("You are doing bead 2 of 2: CLI", prompt)
        self.assertIn("Already done: Core", prompt)
        self.assertIn("- use argparse", prompt)
        self.assertNotIn("previous attempt", prompt)
        attempt = self.store.current_attempt(self.tid)
        self.assertEqual(self.store.pending_messages(self.tid), [])
        self.assertEqual(self.store.messages(self.tid)[0]["attempt_id"], attempt["id"])
        # The worker starts from bead 1's verified commit.
        self.assertTrue((Path(attempt["workspace"]) / "calc.py").is_file())
        self.assertEqual(self.thread()["bead_seq"], 2)

    def test_bead_prompt_offers_the_needs_owner_note_as_the_scanner_does(self):
        self.step()
        prompt = " ".join(self.start.call_args.args[1].split())
        self.assertIn("Only if no safe assumption exists (any choice could do real harm or be costly to undo), "
                      "stop: write the question the owner must answer, and what you tried, to "
                      "`.fleet-needs-owner.md`, then finish.", prompt)

    def test_after_the_last_bead_landing_pushes_the_thread_repository(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI})
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        with patch("fleet.recovery.push") as push:
            self.step()
        push.assert_called_once_with(self.repo, self.branch, token="T",
                                     remote_url="https://g/o/r.git",
                                     sha=self.store.current_attempt(self.tid)["commit_sha"])
        self.assertIn("1. Core\n2. CLI", self.git.open_pull.call_args.kwargs["body"])
        self.assertEqual((self.thread()["state"], self.thread()["pr_number"]), ("awaiting-ci", 7))


class LandingTests(BeadFixture, unittest.TestCase):
    def complete_plan(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI})

    def test_each_beads_worker_proof_is_attached_outside_git(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC,
                       ".fleet-evidence/evidence.md": "Core tests passed\n"})
        self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI,
                       ".fleet-evidence/evidence.md": "CLI tests passed\n"})
        first = engine.worker_evidence_path(self.repo, 1)
        second = engine.worker_evidence_path(self.repo, 2)
        self.assertIn("Core tests passed", engine.evidence.render_worker(first))
        self.assertIn("CLI tests passed", engine.evidence.render_worker(second))
        self.assertFalse((self.repo / ".fleet-evidence").exists())
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        with patch("fleet.recovery.push"):
            self.step()
        self.git.attach_worker_evidence.assert_called_once_with("o/r", 7, [first, second])

    def test_created_repo_lands_once_on_main_after_last_bead(self):
        self.store.set_repo(self.tid, "o/r", created=True)
        self.complete_plan()
        with patch("fleet.recovery.push") as push:
            self.step()
        push.assert_called_once_with(self.repo, "main", token="T",
                                     remote_url="https://g/o/r.git",
                                     sha=self.store.current_attempt(self.tid)["commit_sha"])
        self.git.open_pull.assert_not_called()
        self.assertEqual(self.thread()["state"], "merged")

    def test_existing_repo_opens_one_pr_after_last_bead(self):
        self.complete_plan()
        self.git.open_pull.return_value = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        with patch("fleet.recovery.push") as push:
            self.step()
        push.assert_called_once_with(self.repo, self.branch, token="T",
                                     remote_url="https://g/o/r.git",
                                     sha=self.store.current_attempt(self.tid)["commit_sha"])
        self.git.open_pull.assert_called_once()
        self.assertIn("1. Core\n2. CLI", self.git.open_pull.call_args.kwargs["body"])
        self.assertEqual(self.thread()["state"], "awaiting-ci")

    def test_restart_resumes_at_first_unfinished_bead(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        first_head = git(self.repo, "rev-parse", "HEAD")
        self.step()  # launch bead 2
        attempt = self.store.current_attempt(self.tid)
        self.store.update_attempt(attempt["id"], endpoint="")
        self.store.set_state(self.tid, "starting")
        self.eng.recover()
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        self.step()
        resumed = self.store.current_attempt(self.tid)
        self.assertEqual((resumed["bead_seq"], resumed["starting_sha"]), (2, first_head))
        self.assertIn("-bead2-2", resumed["workspace"])

    def test_restart_after_bead_merge_preserves_assumptions_and_name(self):
        self.store.set_repo(self.tid, "o/r", created=True)
        real_git = engine._git
        interrupted = False

        def merge_then_interrupt(path, *args):
            nonlocal interrupted
            result = real_git(path, *args)
            if args[:2] == ("merge", "--ff-only") and not interrupted:
                interrupted = True
                raise RuntimeError("crash after fast-forward")
            return result

        with patch("vapula.engine.extract_assumptions", return_value="keep tests green"), \
             patch("vapula.engine.naming.read_request",
                   return_value=("better-name", "A calculator", "")), \
             patch("vapula.engine._git", side_effect=merge_then_interrupt):
            self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        merged_head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.thread()["state"], "publishing")
        self.step()  # resume the already merged bead without another worker commit
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), merged_head)
        self.assertEqual((engine.assumptions_path(self.repo)).read_text().count("> Bead 1:"), 1)
        self.assertIn("keep tests green", engine.assumptions_path(self.repo).read_text())
        self.assertEqual(json.loads(engine.repo_request_path(self.repo).read_text())["name"],
                         "better-name")
        self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI})
        self.git.repo_exists.return_value = False
        with patch("fleet.recovery.push"):
            self.step()
        self.git.rename_repo.assert_called_once_with("o/r", "better-name")
        self.assertEqual(self.thread()["repo"], "o/better-name")

    def test_retry_resumes_the_stalled_bead_not_the_plan(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        first_head = git(self.repo, "rev-parse", "HEAD")
        self.store.set_state(self.tid, "stalled", "bead 2/2 failed", retries_used=2)
        self.eng._requeue_stalled(self.thread(), "owner retry")
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"],
                          self.thread()["retries_used"]), ("queued", 2, 0))
        self.step()
        attempt = self.store.current_attempt(self.tid)
        self.assertEqual((attempt["bead_seq"], attempt["starting_sha"]), (2, first_head))

    def test_retry_after_landing_stall_starts_a_new_series(self):
        self.complete_plan()
        self.store.set_state(self.tid, "stalled", "main changed", retries_used=2)
        self.eng._requeue_stalled(self.thread(), "owner retry")
        thread = self.thread()
        self.assertEqual((thread["state"], thread["followups"], thread["bead_seq"]),
                         ("queued", 1, 0))
        self.assertNotEqual(self.eng.thread_repo(thread), self.repo)
        with patch.object(self.eng, "_start_planning") as planning:
            self.step()
        planning.assert_called_once()

    def test_retry_after_pr_stall_closes_pull_and_replans(self):
        self.complete_plan()
        self.store.set_state(self.tid, "stalled", "CI failed", pr_number=7)
        self.eng._requeue_stalled(self.thread(), "owner retry")
        self.git.close_pull.assert_called_once()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["followups"], thread["bead_seq"],
                         thread["pr_number"]), ("queued", 1, 0, None))

    def test_follow_up_after_merge_plans_again_with_existing_work(self):
        self.store.set_repo(self.tid, "o/r", created=True)
        self.complete_plan()
        with patch("fleet.recovery.push"):
            self.step()
        self.eng.post_message(self.tid, "add docs")
        self.eng._start_follow_ups()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["followups"], thread["bead_seq"]),
                         ("queued", 1, 0))
        with patch.object(self.eng, "_ensure_thread_repo", return_value=self.initial), \
             patch("fleet.recovery.prepare", side_effect=_prepared), \
             patch("vapula.engine.planning_prompt", return_value="plan") as prompt:
            self.step()
        self.assertEqual(self.thread()["state"], "planning")
        self.assertTrue(prompt.call_args.kwargs["existing_work"])
        self.assertIn("add docs", prompt.call_args.kwargs["follow_ups"])


LOCAL_ENGINE = ResolvedEngine("opencode", "local", "test-alt-model", "http://172.17.0.1:8080/v1")
CLAUDE_ENGINE = ResolvedEngine("claude-code", "claude", "sonnet")


class EngineCfg(Config):
    """The fleet settings' engines, as vapula.agents.LiveConfig answers them."""

    def engine_for(self, contact_id, provider):
        return {("local", "local"): LOCAL_ENGINE, ("claude", "claude"): CLAUDE_ENGINE}.get((contact_id, provider))


def engine_cfg(*extra):
    return EngineCfg(CFG.contacts + extra, CFG.repos, CFG.password_scrypt)


class RetiredSmallTierBeadTests(BeadFixture, unittest.TestCase):
    """A plan stored before the local-small tier was retired may still mark beads local-small."""

    def setUp(self):
        super().setUp()
        self.cap.decide.side_effect = lambda c: ("local", "") if c.tier == "local" else ("claude", "")
        self.eng = engine.Engine(self.store, engine_cfg(), self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=self.mirror, beads=True)
        self.store.set_plan(self.tid, 0, [dict(CORE, tier="local-small"), dict(CLI, tier="local-small")], "claude")

    def launched(self):
        attempt = self.store.current_attempt(self.tid)
        self.assertEqual(self.start.call_args.args[2], attempt["provider"])
        return attempt["provider"], attempt["model"]

    def test_every_bead_runs_on_the_threads_own_agent_without_a_note(self):
        first = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.assertEqual((first["bead_seq"], first["provider"], first["model"]), (1, "local", "test-alt-model"))
        self.assertEqual(self.start.call_args.kwargs["engine"], LOCAL_ENGINE)
        self.step()
        self.assertEqual((self.thread()["bead_seq"], self.launched()[0]), (2, "local"))
        self.assertEqual([b["note"] for b in self.store.plan(self.tid, 0)], ["", ""])
        self.assertNotIn("local-small", [c.args[0].tier for c in self.cap.decide.call_args_list])


CLAUDE_BEAD_WORKER = Worker("fleet-direct-00000000000000cc", "http://c", "k", "sess-c", isolation.CLAUDE_CODE)


class FrontierBeadTests(BeadFixture, unittest.TestCase):
    """A frontier thread's beads run like a Local thread's: a fresh worker each, on the thread's own agent."""

    CONTACT = "claude"

    def setUp(self):
        super().setUp()
        self.cap.decide.return_value = ("claude", "")
        self.opencode = MagicMock()
        self.eng = engine.Engine(self.store, engine_cfg(), self.git, self.cap, workspace_root=self.root,
                                 token="T", mirror=self.mirror, beads=True, opencode_runtime=self.opencode)
        self.start.return_value = (CLAUDE_BEAD_WORKER, "grant-tok")
        self.new_direct_name.return_value = CLAUDE_BEAD_WORKER.container

    def test_a_planned_frontier_thread_runs_each_bead_on_its_own_claude_agent(self):
        self.step()
        attempt = self.store.current_attempt(self.tid)
        workspace = self.root / f"{self.tid}-1-bead1-1"
        self.assertEqual((attempt["bead_seq"], attempt["provider"], attempt["model"], attempt["runtime"]),
                         (1, "claude", "sonnet", "claude-code"))
        self.assertEqual(attempt["workspace"], str(workspace))
        args, kwargs = self.start.call_args
        self.assertEqual((args[0], args[2]), (str(workspace), "claude"))
        self.assertIn("bead 1 of 2", args[1])
        self.assertEqual(kwargs["engine"], CLAUDE_ENGINE)  # the thread's own agent's engine
        self.assertEqual(kwargs["claude_state"], self.root / f"{self.tid}-1-bead1-1.claude-state")
        self.assertTrue(kwargs["claude_state"].is_dir())
        self.opencode.launch.assert_not_called()
        self.opencode.start_turn.assert_not_called()

    def test_two_frontier_beads_land_two_commits_in_order(self):
        first = self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.assertEqual((first["bead_seq"], first["provider"], first["runtime"]), (1, "claude", "claude-code"))
        self.assertFalse(Path(first["workspace"] + ".claude-state").exists())  # dropped with the worker
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("queued", 2))
        second = self.run_bead({"cli.py": CLI_PY, "tests/test_cli.py": TEST_CLI})
        self.assertEqual((second["bead_seq"], second["provider"]), (2, "claude"))
        self.assertEqual(second["workspace"], str(self.root / f"{self.tid}-1-bead2-1"))
        self.assertEqual(self.subjects(), [f"CLI (fleet {self.tid}, bead 2/2)",
                                           f"Core (fleet {self.tid}, bead 1/2)", "initial"])
        self.assertEqual((self.thread()["state"], self.thread()["bead_seq"]), ("publishing", 3))
        self.opencode.launch.assert_not_called()

    def test_the_usage_gate_is_consulted_again_before_each_bead(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.assertEqual(self.thread()["bead_seq"], 2)
        launches = self.start.call_count
        self.cap.decide.reset_mock()
        self.cap.decide.return_value = (None, "claude at 5h 95% / 7d 40% (gate 90%)")
        self.step()
        self.cap.decide.assert_called_once()
        self.assertEqual(self.cap.decide.call_args.args[0].id, "claude")
        thread = self.thread()
        self.assertEqual((thread["state"], thread["bead_seq"], thread["reason"]),
                         ("queued", 2, "claude at 5h 95% / 7d 40% (gate 90%)"))
        self.assertEqual(self.start.call_count, launches)  # bead 2 waits for the gate
        self.cap.decide.return_value = ("claude", "")
        self.step()
        self.assertEqual(self.start.call_count, launches + 1)
        self.assertEqual(self.store.current_attempt(self.tid)["bead_seq"], 2)

    def test_each_bead_launch_gets_its_own_broker_budget(self):
        self.run_bead({"calc.py": CALC, "tests/test_calc.py": TEST_CALC})
        self.step()
        budgets = [c.kwargs["settings"]["broker_budget"] for c in self.start.call_args_list]
        self.assertEqual(budgets, [3_000_000, 3_000_000])

    def test_a_frontier_bead_marked_local_small_is_not_downgraded(self):
        self.store.set_plan(self.tid, 0, [dict(CORE, tier="local-small"), CLI], "claude")
        self.step()
        attempt = self.store.current_attempt(self.tid)
        self.assertEqual((attempt["provider"], attempt["model"], attempt["bead_seq"]), ("claude", "sonnet", 1))
        self.assertEqual(self.start.call_args.args[2], "claude")
        self.assertNotIn("local-small", [c.args[0].tier for c in self.cap.decide.call_args_list])
        self.assertEqual(self.store.plan(self.tid, 0)[0]["note"], "")

    def test_a_message_to_a_running_claude_bead_resumes_its_session(self):
        self.step()
        attempt = self.store.current_attempt(self.tid)
        self.store.add_message(self.tid, "also handle floats")
        with patch.object(engine.Engine, "_worker_outcome", return_value=None):
            self.step()  # Claude takes no input mid-turn: the message waits for the turn to end
        self.assertEqual((self.thread()["state"], self.thread()["reason"]), ("running", engine.CLAUDE_QUEUED))
        with patch("fleet.claude_worker.start") as resume, patch("fleet.isolation.stop_worker"):
            self.step()  # the turn ended: the same bead's session resumes with the message
        resume.assert_called_once()
        self.assertEqual(resume.call_args.args[0], attempt["workspace"])
        self.assertIn("also handle floats", resume.call_args.args[1])
        self.assertEqual(resume.call_args.kwargs["resume"], "sess-c")
        self.assertEqual(self.store.pending_messages(self.tid), [])
        self.assertEqual(self.thread()["state"], "running")
        self.opencode.steer.assert_not_called()


class SettingsPlanningTests(unittest.TestCase):
    """A planner runs the settings' engine for its provider and records the model."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.calls = []

        test = self

        class Cfg(Config):
            def planner_engine(self, provider, contact_id=None):
                test.calls.append((provider, contact_id))
                return {"claude": ResolvedEngine("claude-code", "claude", "sonnet"),
                        "local": ResolvedEngine("opencode", "local", "test-coder-model:30b",
                                                "http://hosta:11434/v1")}[provider]

        cfg = Cfg(CFG.contacts, CFG.repos, CFG.password_scrypt)
        self.eng = engine.Engine(self.store, cfg, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=MagicMock(), beads=True)
        self.tid = self.store.create_direct("local", "o/r", "Make a calculator")
        for target, kwargs in (("fleet.recovery.prepare", {"side_effect": _prepared}),
                               ("fleet.isolation.new_direct_name", {"return_value": PLANNER.container}),
                               ("fleet.isolation.running_containers", {"return_value": set()})):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("fleet.launch.start", return_value=(PLANNER, ""))
        self.start = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(self.eng, "_head", return_value="sha0")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_frontier_planner_runs_the_settings_engine(self):
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.calls, [("claude", "local")])
        self.assertEqual(self.start.call_args.kwargs["engine"].model, "sonnet")
        self.assertEqual(self.store.current_attempt(self.tid)["model"], "sonnet")
        self.assertEqual(self.store.current_attempt(self.tid)["agent"], "local")

    def test_a_local_planner_runs_the_threads_local_engine(self):
        self.cap.decide.side_effect = lambda c: (None, "busy") if c.tier == "frontier" else ("local", "")
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.calls, [("local", "local")])
        self.assertEqual(self.start.call_args.args[2], "local")
        self.assertEqual(self.store.current_attempt(self.tid)["model"], "test-coder-model:30b")
        self.assertEqual(self.store.current_attempt(self.tid)["agent"], "local")

    def test_planner_worker_capacity_follows_the_agent_that_runs_it(self):
        raw = sample()
        raw["agents"][-1]["max_concurrent"] = 1
        path = self.root / "fleet.json"
        write_settings(path, raw)
        self.eng.cfg = agents.LiveConfig(self.eng.cfg, path)
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        other = self.store.create_direct("frontier", "o/r", "planning slot occupied")
        self.store.set_state(other, "running")

        self.eng.step(self.store.thread(self.tid))
        self.start.assert_not_called()
        row = self.store.thread(self.tid)
        self.assertEqual((row["state"], row["reason"]),
                         ("queued", "waiting: frontier has 1 job running (limit 1)"))

        self.store.set_state(other, "merged")
        self.eng.step(self.store.thread(self.tid))
        self.start.assert_called_once()
        self.assertEqual(self.store.thread(self.tid)["state"], "planning")
        self.assertEqual(self.store.current_attempt(self.tid)["agent"], "frontier")
        self.assertEqual(self.store.running_by_agent(), {"frontier": 1})

    def test_live_settings_with_no_planner_agent_stall_the_thread_visibly(self):
        class Settings:
            def agent(self, _agent_id):
                return None

            def active(self):
                return ()

        class LiveCfg(Config):
            def settings(self):
                return Settings()

        self.eng.cfg = LiveCfg(CFG.contacts, CFG.repos, CFG.password_scrypt)
        self.cap.decide.return_value = ("local", "")
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "stalled")
        self.assertIn("no active agent resolves for local", self.store.thread(self.tid)["reason"])
        self.assertIsNone(self.store.current_attempt(self.tid))
        self.start.assert_not_called()


class QuotaHandoffTests(BeadFixture, unittest.TestCase):
    def test_restart_continues_partial_bead_on_selected_local_model(self):
        class AutoConfig(Config):
            def engine_for(self, agent, provider):
                return (ResolvedEngine("opencode", "local", "fallback-model", "http://local/v1")
                        if provider == "local" else ResolvedEngine("claude-code", "claude", "opus"))

        self.eng.cfg = AutoConfig((Contact("local", "Nova", "frontier", None, ("direct",),
                                           local_fallback=True),), ("o/r",), "x:y", 2)
        self.cap.decide.return_value = ("claude", "")
        self.step()
        first = self.store.current_attempt(self.tid)
        self.assertEqual(first["provider"], "claude")
        (Path(first["workspace"]) / "calc.py").write_text("partial implementation\n")
        self.store.add_events(self.tid, [{"id": "quota-1", "type": "error",
                                          "error": "You've hit your usage limit"}], bead_seq=1)
        self.cap.decide.return_value = ("local", "both frontier providers above gate")
        with patch.object(self.eng, "_worker_outcome", return_value="ERROR"):
            self.step()
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")
        self.assertEqual(self.thread()["state"], "queued")
        self.cap.decide.side_effect = RuntimeError("broker unavailable after checkpoint")
        self.eng = engine.Engine(self.store, self.eng.cfg, self.git, self.cap,
                                 workspace_root=self.root, token="T", mirror=self.mirror, beads=True)
        self.step()
        second = self.store.current_attempt(self.tid)
        self.assertEqual((second["provider"], second["model"], second["starting_sha"]),
                         ("local", "fallback-model", first["starting_sha"]))
        self.assertEqual((Path(second["workspace"]) / "calc.py").read_text(), "partial implementation\n")
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")
        self.assertTrue(any("local model fallback-model" in e["event"].get("text", "")
                            for e in self.store.events(self.tid)))
        self.assertEqual(self.store.plan(self.tid, 0)[0]["state"], "pending")


if __name__ == "__main__":
    unittest.main()


class ProjectPlanningTests(unittest.TestCase):
    """A project's planning chat (vap-a2dx.6 E1): read-only turns that write only a breakdown."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("claude", "")
        self.cap.blocked_until.return_value = None
        self.mirror = MagicMock()
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=self.mirror, beads=True)
        self.project = self.store.create_planning_project(repo="o/r", database="watch", agent="claude",
                                                          past_gate="inherit", needs_approval=False,
                                                          kind="concept", brief="A calculator with a CLI")
        self.tid = self.project["planning_thread"]
        for target, kwargs in (("fleet.recovery.prepare", {"side_effect": _prepared}),
                               ("fleet.isolation.new_direct_name", {"return_value": PLANNER.container}),
                               ("fleet.isolation.running_containers", {"return_value": set()})):
            patcher = patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch("fleet.launch.start", return_value=(PLANNER, ""))
        self.start = patcher.start()
        self.addCleanup(patcher.stop)

    def step(self):
        self.eng.step(self.store.thread(self.tid))

    def finish(self, files, status="FINISHED"):
        workdir = Path(self.store.current_attempt(self.tid)["workspace"])
        workdir.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (workdir / name).write_text(data if isinstance(data, str) else json.dumps(data))
        with patch.object(engine.Engine, "_worker_outcome", return_value=status), \
             patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch("vapula.worker_events.fetch_events", return_value=[]):
            self.step()
        return workdir

    def breakdown(self, questions=()):
        return {"summary": "One part", "questions": list(questions),
                "epics": [{"key": "core", "title": "Core", "description": "The core",
                           "children": [{"key": "add", "title": "Add", "description": "Add numbers",
                                         "acceptance": "tests pass"}]}]}

    def test_a_turn_runs_the_projects_agent_read_only_on_a_fresh_clone_and_pushes_nothing(self):
        self.step()
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "planning")
        args, kwargs = self.start.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-breakdown.json", ".fleet-spec.md")))
        self.assertEqual(kwargs["agent_id"], "claude")
        self.assertNotIn("team_token", kwargs)
        self.assertEqual(kwargs["settings"]["broker_budget"], self.git.settings.return_value["broker_budget"])
        self.assertIn("A calculator with a CLI", args[1])
        self.assertIn(".fleet-spec.md", args[1])  # a concept: the planner writes the spec too
        # Cloned from Gitea by the controller (its token stays out of the checkout), at the integration branch.
        clone_args, clone_kwargs = self.prepare.call_args
        self.assertEqual((clone_args[1], clone_args[2], clone_kwargs["source"]),
                         ("https://g/o/r.git", engine.PROJECT_PLAN_BRANCH, "integration"))
        self.mirror.create_parent.assert_not_called()
        self.assertFalse(self.eng.beaded(thread))

    def test_a_finished_turn_keeps_the_breakdown_and_spec_and_waits_for_the_owner(self):
        self.step()
        workdir = self.finish({".fleet-breakdown.json": self.breakdown(["Which shell?"]), ".fleet-spec.md": "# Calc"})
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["reason"]), ("planned", "the planner has questions for you"))
        row = self.store.project(self.project["id"])
        self.assertEqual(row["breakdown"]["epics"][0]["children"][0]["key"], "add")
        self.assertEqual(row["spec"], "# Calc")
        self.assertEqual([(r["turn"], r["questions"]) for r in row["plan_replies"]], [(1, ["Which shell?"])])
        self.assertFalse(workdir.exists())
        self.git.push.assert_not_called()
        self.git.open_pull.assert_not_called()
        self.mirror.create_child.assert_not_called()

    def test_a_refused_breakdown_keeps_the_last_good_one_and_says_why(self):
        self.step()
        self.finish({".fleet-breakdown.json": self.breakdown()})
        self.store.add_message(self.tid, "add subtraction")
        self.eng._start_follow_ups()
        self.step()
        bad = self.breakdown()
        bad["epics"][0]["children"][0]["depends_on"] = ["add"]
        self.finish({".fleet-breakdown.json": bad})
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "planned")
        self.assertIn("not another child bead", thread["reason"])
        row = self.store.project(self.project["id"])
        self.assertEqual(row["breakdown"], plan_module().validate_breakdown(self.breakdown()))
        self.assertIn("refused", row["plan_replies"][-1]["note"])

    def test_the_owners_reply_starts_the_next_turn_with_the_conversation_and_current_breakdown(self):
        self.step()
        self.finish({".fleet-breakdown.json": self.breakdown(["Which shell?"])})
        self.store.add_message(self.tid, "bash, please")
        self.eng._start_follow_ups()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["followups"]), ("queued", 1))
        seen = {}

        def started(workdir, prompt, *args, **kwargs):
            context = Path(workdir) / ".fleet-planning"
            seen.update({p.name: p.read_text() for p in context.iterdir()})
            return PLANNER, ""

        self.start.side_effect = started
        self.step()
        prompt = self.start.call_args.args[1]
        self.assertIn("bash, please", prompt)  # the newest reply is quoted; the rest is in files
        self.assertIn("## planner\n\nOne part Which shell?", seen["conversation.md"])
        self.assertIn("## owner\n\nbash, please", seen["conversation.md"])
        self.assertIn('"key": "add"', seen["breakdown.json"])
        self.assertEqual(seen["brief.md"], "A calculator with a CLI\n")
        self.assertNotIn('"key": "add"', prompt)
        self.assertEqual(self.store.pending_messages(self.tid), [])

    def test_a_usage_limit_pauses_the_chat_like_any_direct_job_and_resumes_on_its_own_override(self):
        self.step()
        self.store.add_events(self.tid, [{"id": "quota", "type": "error", "error": "You've hit your usage limit"}])
        self.cap.decide.return_value = (None, "over the usage gate")
        self.cap.blocked_until.return_value = 4_000_000_000
        with patch("fleet.recovery.save_wip") as save:
            self.finish({}, status="ERROR")
        save.assert_not_called()  # nothing to save: the next turn plans from a fresh clone
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "usage-wait")
        self.assertEqual(self.store.attempt(1)["status"], "usage-wait")
        # The owner lets this project past the gate: the chat checks again at once and resumes.
        self.assertTrue(self.store.set_project_past_gate(self.project["id"], "on"))
        self.assertEqual(self.store.thread(self.tid)["resume_at"], "")
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.past_gate else (None, "over the usage gate")
        self.cap.blocked_until.return_value = None
        self.step()  # usage-wait -> queued
        self.step()  # queued -> planning
        self.assertEqual(self.store.thread(self.tid)["state"], "planning")
        self.assertEqual(self.store.attempt(1)["status"], "continued")
        self.assertTrue(self.cap.decide.call_args.args[0].past_gate)

    def test_a_released_project_records_no_turn_and_stops_its_chat(self):
        self.step()
        self.store.release_project(self.project["id"])
        self.finish({".fleet-breakdown.json": self.breakdown()})
        self.assertEqual(self.store.thread(self.tid)["state"], "stopped")
        self.assertIsNone(self.store.project(self.project["id"])["breakdown"])
        self.store.set_state(self.tid, "queued", "")
        self.step()
        self.assertEqual(self.store.thread(self.tid)["state"], "stopped")

    def test_restart_while_planning_plans_the_turn_again(self):
        self.store.new_attempt(self.tid, engine.PROJECT_PLAN_BRANCH, str(self.root / "p"), "claude")
        self.store.set_state(self.tid, "planning")
        self.step()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")
        self.assertEqual(self.store.attempt(1)["status"], "interrupted")

    def test_a_planning_chat_cannot_be_released_or_handed_off_as_a_chat(self):
        self.store.set_state(self.tid, "stalled", "x")
        with self.assertRaisesRegex(ValueError, "planning chat"):
            self.eng.release(self.tid)
        with self.assertRaisesRegex(ValueError, "planning chat"):
            self.eng.handoff(self.tid, "local")


class ProjectPlanningCleanupTests(unittest.TestCase):
    """Review fixes: bounded prompts, no leaked checkouts, committed outputs ignored, restarts."""
    setUp, step, breakdown = ProjectPlanningTests.setUp, ProjectPlanningTests.step, ProjectPlanningTests.breakdown

    def test_the_prompt_stays_under_its_limit_however_large_the_chat_grows(self):
        from vapula import prompts
        huge = "\U0001F600" * 20000  # 80 KB of UTF-8 in the largest brief the page accepts
        self.store.record_project_plan(self.project["id"], breakdown=self.breakdown(), spec="s" * 60000, note="",
                                       turn=1)
        with closing_db(self.store) as db:
            db.execute("UPDATE projects SET brief = ? WHERE id = ?", (huge, self.project["id"]))
        self.store.set_state(self.tid, "queued", "", followups=1)
        self.store.add_message(self.tid, "\U0001F600" * 8000)
        self.step()
        prompt = self.start.call_args.args[1]
        self.assertLessEqual(len(prompt.encode()), prompts.PROJECT_PROMPT_LIMIT)
        self.assertIn(".fleet-planning/brief.md", prompt)
        # At the limit: a brief that just fits is quoted, one byte more is pointed at.
        base = prompts.project_planning_prompt(repo="o/r", kind="spec", brief="", latest=[], files=["brief.md"])
        room = prompts.PROJECT_PROMPT_LIMIT - len(base.encode())
        fits = prompts.project_planning_prompt(repo="o/r", kind="spec", brief="x" * room, latest=[],
                                               files=["brief.md"])
        self.assertEqual(len(fits.encode()), prompts.PROJECT_PROMPT_LIMIT)
        self.assertIn("x" * room, fits)
        over = prompts.project_planning_prompt(repo="o/r", kind="spec", brief="x" * (room + 1), latest=[],
                                               files=["brief.md"])
        self.assertNotIn("x" * 100, over)

    def test_committed_output_files_are_removed_before_the_planner_runs(self):
        def prepared(workdir, *args, **kwargs):
            _prepared(workdir)
            (Path(workdir) / ".fleet-breakdown.json").write_text('{"epics": []}')
            (Path(workdir) / ".fleet-spec.md").write_text("old spec")
            return Path(workdir), "sha0"

        self.prepare.side_effect = prepared
        seen = []
        self.start.side_effect = lambda workdir, *a, **k: (seen.extend(
            name for name in (".fleet-breakdown.json", ".fleet-spec.md") if (Path(workdir) / name).exists()),
            (PLANNER, ""))[1]
        self.step()
        self.assertEqual(seen, [])

    def test_a_failed_launch_removes_its_checkout(self):
        self.start.side_effect = RuntimeError("docker run failed")
        with patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"):
            self.step()
        self.assertEqual(self.store.thread(self.tid)["state"], "stalled")
        self.assertFalse(Path(self.store.attempt(1)["workspace"]).exists())

    def test_stop_and_restart_remove_the_checkout(self):
        self.step()
        workdir = Path(self.store.attempt(1)["workspace"])
        self.assertTrue(workdir.exists())
        with patch("fleet.launch.stop_and_revoke"), patch("fleet.isolation.reclaim_candidate"), \
             patch.object(self.eng, "_quiesce_attempt"), patch("vapula.worker_events.fetch_events", return_value=[]):
            self.eng.stop(self.tid)
        self.assertFalse(workdir.exists())
        self.store.set_state(self.tid, "queued", "")
        self.step()
        workdir = Path(self.store.current_attempt(self.tid)["workspace"])
        self.store.update_attempt(self.store.current_attempt(self.tid)["id"], endpoint="")  # lost before launch
        with patch.object(self.eng, "_stop_attempt"), patch("fleet.isolation.reclaim_candidate"):
            self.step()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")
        self.assertFalse(workdir.exists())

    def test_a_restart_after_the_turn_was_recorded_does_not_plan_it_again(self):
        self.step()
        attempt = self.store.current_attempt(self.tid)
        self.store.record_project_plan(self.project["id"], breakdown=self.breakdown(["Which shell?"]), spec=None,
                                       note="", turn=1)
        self.store.update_attempt(attempt["id"], status="FINISHED", finished_at="2026-11-02T18:00:00+00:00")
        self.step()
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["reason"]), ("planned", "the planner has questions for you"))
        self.assertEqual(self.start.call_count, 1)

    def test_idle_planning_chats_are_pruned_but_a_running_turn_is_not(self):
        self.step()
        stale = Path(self.store.attempt(1)["workspace"])
        self.store.set_state(self.tid, "planning")
        self.eng.clock = lambda: 4_000_000_000
        self.assertEqual(self.eng.prune_workspaces(), [])  # planning: a turn may be running
        self.store.update_attempt(1, status="FINISHED", finished_at="2026-11-02T18:00:00+00:00")
        self.store.set_state(self.tid, "planned", "breakdown ready")
        with patch("fleet.isolation.reclaim_candidate"), patch.object(self.eng, "_quiesce_attempt"), \
                patch("vapula.engine.isolation.container_states", return_value={}):
            self.assertEqual(self.eng.prune_workspaces(), [self.tid])
        self.assertFalse(stale.exists())

    def test_a_planning_chat_is_deleted_only_once_its_project_stops_planning(self):
        self.store.set_state(self.tid, "planned", "breakdown ready")
        with self.assertRaisesRegex(ValueError, "stop planning the project"):
            self.eng.delete(self.tid)
        self.store.start_creating(self.project["id"])  # E2: a revise needs the chat until the plan is approved
        with self.assertRaisesRegex(ValueError, "stop planning the project"):
            self.eng.delete(self.tid)
        self.store.revise_project(self.project["id"])
        self.store.release_project(self.project["id"])
        with patch.object(self.eng, "_quiesce_attempt"):
            self.eng.delete(self.tid)
        self.assertIsNone(self.store.thread(self.tid))


def closing_db(store):
    from contextlib import closing

    class Db:
        def __enter__(self):
            self.conn = store._connect()
            return self.conn

        def __exit__(self, *exc):
            self.conn.commit()
            self.conn.close()
    return Db()


def plan_module():
    from vapula import plan
    return plan
