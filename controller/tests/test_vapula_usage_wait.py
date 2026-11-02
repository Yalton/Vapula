"""Frontier jobs pause at a usage limit (usage-wait) and resume on the same provider at reset."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import recovery
from fleet.isolation import Worker
from vapula import capacity, engine
from vapula.config import Contact
from settings_fixture import EngineConfig
from test_vapula_engine_beads import BeadFixture, git
from vapula.store import Store, now

CODEX = Contact("codex", "Codex", "frontier", "codex", ("direct",))
CFG = EngineConfig((CODEX,), ("o/r",), "x:y", 1)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}
NOW = 1_800_000_000.0
RESET = NOW + 3 * 3600
NAME = "fleet-direct-0123456789abcdef"


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


class UsageWaitTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = (None, "codex at 7d 100% (gate 70%)")
        self.cap.blocked_until.return_value = RESET
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap,
                                 workspace_root=Path(self.dir.name), token="T", clock=lambda: NOW)

    def tearDown(self):
        self.dir.cleanup()

    def launch(self, tid, worker=Worker(NAME, "http://e", "k", "conv"), imported=None):
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.recovery.import_candidate", return_value=imported) as imp, \
             patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.step(self.store.thread(tid))
        return prep, imp, start

    def running(self, error="You've hit your usage limit"):
        """A codex thread whose running worker just ended ERROR after *error*."""
        tid = self.store.create_direct("codex", "o/r", "build it")
        workspace = Path(self.dir.name) / f"o-r-{tid}-1"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(workspace), "codex")
        self.store.update_attempt(aid, container=NAME, endpoint="http://e", key="k", conversation="c",
                                  starting_sha="sha0")
        self.store.add_events(tid, [{"id": "e1", "type": "error", "error": error}])
        self.store.set_state(tid, "running")
        return tid, aid

    def finish(self, tid, save=None, imported=None):
        save = save or MagicMock(return_value="wipsha")
        imported = imported or MagicMock(workspace=Path(self.dir.name) / "trusted")
        with patch.object(self.eng, "worker_status", return_value="ERROR"), \
             patch.object(self.eng, "_cache_final_events"), \
             patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.recovery.import_candidate", return_value=imported) as imp, \
             patch("fleet.recovery.save_wip", save):
            self.eng.step(self.store.thread(tid))
        return save, imp

    def paused(self, resume_at):
        """A codex thread in usage-wait whose paused attempt's workspace is on disk."""
        tid = self.store.create_direct("codex", "o/r", "build it")
        workspace = Path(self.dir.name) / f"o-r-{tid}-1"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(workspace), "codex")
        self.store.update_attempt(aid, container=NAME, starting_sha="sha0", status="usage-wait",
                                  wip_sha="wipsha", finished_at=now())
        self.store.set_state(tid, "usage-wait", "codex hit its usage limit", resume_at=resume_at)
        return tid, aid

    def test_limit_error_pauses_instead_of_retrying(self):
        tid, aid = self.running()
        save, imp = self.finish(tid)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "usage-wait")
        self.assertEqual(thread["resume_at"], iso(RESET))
        self.assertEqual(thread["retries_used"], 0)
        self.assertNotRegex(thread["reason"], r"\d{1,2}:\d{2}")
        self.assertIn("codex", thread["reason"])
        attempt = self.store.attempt(aid)
        self.assertEqual((attempt["status"], attempt["wip_sha"]), ("usage-wait", "wipsha"))
        self.assertIsNotNone(attempt["finished_at"])
        self.assertEqual(save.call_args.args[1], f"refs/vapula/wip/{tid}/{aid}")
        self.assertEqual(save.call_args.kwargs["remote_url"], "https://g/o/r.git")
        self.assertEqual(imp.call_args.args[0], attempt["workspace"])
        self.assertEqual(imp.call_args.kwargs["starting_sha"], "sha0")
        self.assertEqual(self.eng.running_count(), 0)

    def test_past_reset_time_rechecks_later_not_every_tick(self):
        self.cap.blocked_until.return_value = NOW - 600  # a stale resets_at from the vendor
        tid, _ = self.running()
        self.finish(tid)
        self.assertEqual(self.store.thread(tid)["resume_at"], iso(NOW + capacity.USAGE_RECHECK_SECONDS))
        fresh = self.store.create_direct("codex", "o/r", "build it")
        self.launch(fresh)
        thread = self.store.thread(fresh)
        self.assertEqual((thread["state"], thread["resume_at"]),
                         ("usage-wait", iso(NOW + capacity.USAGE_RECHECK_SECONDS)))

    def test_auto_contact_resumes_at_once_on_the_other_provider(self):
        self.eng.cfg = EngineConfig((Contact("codex", "Nova", "frontier", None, ("direct",)),), ("o/r",), "x:y", 1)
        self.cap.decide.return_value = ("claude", "")
        tid, _ = self.running()
        self.finish(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", ""))
        self.cap.blocked_until.return_value = None  # claude is free, so the Auto contact is not blocked
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def pause_again(self, tid):
        """Run the paused thread's next attempt and have it hit the limit again."""
        attempt = self.store.current_attempt(tid)
        aid = self.store.new_attempt(tid, f"direct/{tid}", attempt["workspace"], "codex",
                                     continuation_of=attempt["id"])
        self.store.update_attempt(attempt["id"], status="continued")
        self.store.update_attempt(aid, container=NAME, endpoint="http://e", key="k", conversation="c",
                                  starting_sha="sha0")
        self.store.add_events(tid, [{"id": f"e{aid}", "type": "error", "error": "You've hit your usage limit"}])
        self.store.set_state(tid, "running")
        self.finish(tid)

    def test_repeated_pauses_while_usage_reads_available_stall(self):
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = None
        tid, _ = self.running()
        self.finish(tid)
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        self.pause_again(tid)
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        self.pause_again(tid)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "stalled")
        self.assertIn("usage-limit error while its usage read as available", thread["reason"])
        self.assertEqual(thread["retries_used"], 0)

    def test_pauses_while_usage_reads_blocked_never_stall(self):
        tid, _ = self.running()
        self.finish(tid)
        for _ in range(4):
            self.pause_again(tid)
            self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        self.assertEqual(self.store.thread(tid)["usage_pauses"], 0)

    def test_codex_five_hour_limit_waits_for_its_reset_and_never_stalls(self):
        # usage.available ignores Codex's five_hour, so decide still admits codex; blocked_until does not.
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = RESET
        tid, _ = self.running()
        self.finish(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"], thread["usage_pauses"]),
                         ("usage-wait", iso(RESET), 0))
        for _ in range(3):
            self.pause_again(tid)
            thread = self.store.thread(tid)
            self.assertEqual((thread["state"], thread["resume_at"], thread["usage_pauses"]),
                             ("usage-wait", iso(RESET), 0))

    def test_auto_contact_waits_when_the_free_pick_is_the_blocked_provider(self):
        self.eng.cfg = EngineConfig((Contact("codex", "Nova", "frontier", None, ("direct",)),), ("o/r",), "x:y", 1)
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.side_effect = lambda c: RESET if c.provider == "codex" else None
        tid, _ = self.running()
        self.finish(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"], thread["usage_pauses"]),
                         ("usage-wait", iso(RESET), 0))

    def test_finished_attempt_resets_the_pause_count(self):
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = None
        tid, _ = self.running()
        self.finish(tid)
        self.assertEqual(self.store.thread(tid)["usage_pauses"], 1)
        attempt = self.store.current_attempt(tid)
        self.store.update_attempt(attempt["id"], status="FINISHED")
        self.store.set_state(tid, "running")
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["usage_pauses"]), ("publishing", 0))

    def test_non_limit_error_still_retries(self):
        tid, _ = self.running(error="segfault")
        save, _ = self.finish(tid)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertTrue(thread["reason"].startswith("retrying"), thread["reason"])
        save.assert_not_called()

    def test_local_fallback_contact_still_switches(self):
        self.eng.cfg = EngineConfig((Contact("codex", "Codex", "frontier", "codex", ("direct",),
                                             local_fallback=True),), ("o/r",), "x:y", 1)
        self.cap.decide.return_value = ("local", "")
        tid, aid = self.running()
        save, _ = self.finish(tid)
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        self.assertEqual(self.store.attempt(aid)["status"], "quota-switch")
        save.assert_not_called()

    def test_wip_push_failure_still_pauses(self):
        tid, aid = self.running()
        self.finish(tid, save=MagicMock(side_effect=RuntimeError("refused")))
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        attempt = self.store.attempt(aid)
        self.assertEqual((attempt["status"], attempt["wip_sha"]), ("usage-wait", ""))
        self.assertTrue(Path(attempt["workspace"]).is_dir())
        texts = [row["event"].get("text", "") for row in self.store.events(tid)]
        self.assertTrue(any("not saved off this machine" in t for t in texts), texts)

    def test_wip_commit_failure_still_pauses(self):
        import subprocess
        tid, _ = self.running()
        self.finish(tid, save=MagicMock(side_effect=subprocess.CalledProcessError(1, "git")))
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")

    def test_usage_wait_waits_until_resume_at(self):
        tid, _ = self.paused(iso(NOW + 60))
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        self.cap.decide.assert_not_called()

    def test_usage_wait_resumes_on_same_provider(self):
        tid, aid = self.paused(iso(NOW - 60))
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = None
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("queued", ""))
        old = self.store.attempt(aid)
        _, imp, start = self.launch(tid, imported=MagicMock(workspace=Path(old["workspace"])))
        self.assertEqual(start.call_args.args[2], "codex")
        self.assertEqual(self.store.current_attempt(tid)["provider"], "codex")
        self.assertEqual(imp.call_args.args[0], old["workspace"])
        self.assertNotEqual(imp.call_args.args[1], Path(old["workspace"]))
        self.assertIn("Continue where you left off", start.call_args.args[1])
        self.assertEqual(self.store.attempt(aid)["status"], "continued")
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def resume_without_workspace(self, tid):
        """Let a paused thread whose workspace is gone reach its relaunch."""
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = None
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        return self.launch(tid)

    def test_resume_without_workspace_uses_wip_ref(self):
        tid, aid = self.paused(iso(NOW - 60))
        self.store.update_attempt(aid, wip_sha="abc")
        shutil.rmtree(self.store.attempt(aid)["workspace"])
        prep, imp, start = self.resume_without_workspace(tid)
        imp.assert_not_called()
        prep.assert_called_once()
        self.assertEqual(prep.call_args.args[1], "https://g/o/r.git")
        self.assertEqual(prep.call_args.kwargs["source"], "abc")
        self.assertEqual(prep.call_args.kwargs["fetch_ref"], f"refs/vapula/wip/{tid}/{aid}")
        current = self.store.current_attempt(tid)
        self.assertEqual((current["provider"], current["continuation_of"], current["starting_sha"]),
                         ("codex", aid, "sha0"))
        self.assertIn("Continue where you left off", start.call_args.args[1])
        self.assertEqual(self.store.attempt(aid)["status"], "continued")
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_resume_of_a_restarted_child_uses_the_paused_ancestor_wip_ref(self):
        tid, parent = self.paused(iso(NOW - 60))
        shutil.rmtree(self.store.attempt(parent)["workspace"])
        child = self.store.new_attempt(tid, f"direct/{tid}", str(Path(self.dir.name) / "gone-child"), "codex",
                                       continuation_of=parent)
        self.store.update_attempt(child, starting_sha="sha0", status="usage-wait", finished_at=now())
        prep, imp, _ = self.resume_without_workspace(tid)
        imp.assert_not_called()
        self.assertEqual(prep.call_args.kwargs["source"], "wipsha")
        self.assertEqual(prep.call_args.kwargs["fetch_ref"], f"refs/vapula/wip/{tid}/{parent}")
        current = self.store.current_attempt(tid)
        self.assertEqual((current["continuation_of"], current["starting_sha"]), (child, "sha0"))
        self.assertEqual(self.store.attempt(child)["status"], "continued")

    def test_resume_without_workspace_or_wip_sha_still_fails_the_launch(self):
        tid, aid = self.paused(iso(NOW - 60))
        self.store.update_attempt(aid, wip_sha="")
        shutil.rmtree(self.store.attempt(aid)["workspace"])
        prep, imp, start = self.resume_without_workspace(tid)
        prep.assert_not_called()
        imp.assert_not_called()
        start.assert_not_called()
        self.assertEqual(self.store.current_attempt(tid)["status"], "launch-failed")
        self.assertIn("quota handoff workspace is missing", self.store.thread(tid)["reason"])
        self.assertEqual(self.store.attempt(aid)["status"], "usage-wait")

    def test_usage_wait_still_blocked_reschedules(self):
        tid, _ = self.paused(iso(NOW - 60))
        self.cap.decide.return_value = (None, "codex at 7d 99%")
        self.cap.blocked_until.return_value = None
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "usage-wait")
        self.assertEqual(thread["resume_at"], iso(NOW + capacity.USAGE_RECHECK_SECONDS))

    def test_usage_wait_with_a_stale_reset_time_resumes(self):
        tid, _ = self.paused(iso(NOW - 60))
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = NOW - 30  # the window's reset already passed
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("queued", ""))

    def test_usage_wait_falls_back_to_local_when_the_contact_allows_it(self):
        self.eng.cfg = EngineConfig((Contact("codex", "Nova", "frontier", None, ("direct",), local_fallback=True),),
                                    ("o/r",), "x:y", 1)
        tid, _ = self.paused(iso(NOW - 60))
        self.cap.decide.return_value = ("local", "")
        self.cap.blocked_until.return_value = RESET  # both frontier providers are still blocked
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("queued", ""))

    def test_usage_wait_past_resume_at_waits_for_a_still_blocked_window(self):
        tid, _ = self.paused(iso(NOW - 60))
        self.cap.decide.return_value = ("codex", "")  # admission ignores Codex's five_hour
        self.cap.blocked_until.return_value = NOW + 1800
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", iso(NOW + 1800)))

    def test_gate_refusal_enters_usage_wait(self):
        self.cap.decide.return_value = (None, "codex at 7d 80% (gate 70%)")
        tid = self.store.create_direct("codex", "o/r", "build it")
        _, _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", iso(RESET)))
        self.assertEqual(thread["reason"], "codex at 7d 80% (gate 70%)")
        self.assertFalse(thread["held"])

    def over_the_gate(self, seven_day=85):
        """Real admission: codex at *seven_day*% weekly against the 70% gate, resetting at RESET."""
        window = {"five_hour": 10, "seven_day": seven_day, "resets_at": {"seven_day": RESET}}
        self.eng.capacity = capacity.Capacity(
            status=lambda: {"claude": {"state": "ok", "window": {"five_hour": 1, "seven_day": 1}},
                            "codex": {"state": "ok", "window": window}},
            threshold=lambda: 70, clock=lambda: NOW)

    def test_a_job_allowed_past_the_gate_launches_over_it(self):
        self.over_the_gate()
        tid = self.store.create_direct("codex", "o/r", "build it", past_gate="on")
        _, _, start = self.launch(tid)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[2], "codex")

    def test_a_job_past_the_gate_still_pauses_at_the_vendor_limit(self):
        self.over_the_gate(seven_day=100)
        tid = self.store.create_direct("codex", "o/r", "build it", past_gate="on")
        _, _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", iso(RESET)))
        self.assertIn("gate 100%", thread["reason"])

    def test_a_job_switched_off_waits_although_its_agent_may_pass_the_gate(self):
        from dataclasses import replace
        self.eng.cfg = EngineConfig((replace(CODEX, past_gate=True),), ("o/r",), "x:y", 1)
        self.over_the_gate()
        inherit = self.store.create_direct("codex", "o/r", "build it")
        off = self.store.create_direct("codex", "o/r", "build it", past_gate="off")
        _, _, start = self.launch(off)
        start.assert_not_called()
        self.assertEqual(self.store.thread(off)["state"], "usage-wait")
        _, _, start = self.launch(inherit)
        start.assert_called_once()

    def test_a_job_past_the_gate_refused_just_under_100_waits_for_the_reset_and_never_stalls(self):
        self.over_the_gate(seven_day=99)  # the vendor refuses; the poll lags or rounds below 100
        tid, _ = self.running()
        self.store.set_past_gate(tid, "on")
        self.finish(tid)
        for _ in range(4):
            thread = self.store.thread(tid)
            self.assertEqual((thread["state"], thread["resume_at"], thread["usage_pauses"]),
                             ("usage-wait", iso(RESET), 0))
            self.pause_again(tid)
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")

    def test_a_job_past_the_gate_refused_without_a_reset_time_rechecks_later(self):
        self.over_the_gate(seven_day=99)
        self.eng.capacity._status = lambda: {
            "claude": {"state": "ok", "window": {"five_hour": 1, "seven_day": 1}},
            "codex": {"state": "ok", "window": {"five_hour": 10, "seven_day": 99}}}
        tid, _ = self.running()
        self.store.set_past_gate(tid, "on")
        self.finish(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"], thread["usage_pauses"]),
                         ("usage-wait", iso(NOW + capacity.USAGE_RECHECK_SECONDS), 0))

    def test_a_job_past_the_gate_refused_under_the_fleet_gate_still_counts(self):
        self.over_the_gate(seven_day=20)
        tid, _ = self.running()
        self.store.set_past_gate(tid, "on")
        self.finish(tid)
        self.assertEqual(self.store.thread(tid)["usage_pauses"], 1)

    def test_turning_the_override_on_rechecks_a_waiting_job_now(self):
        self.over_the_gate()
        tid = self.store.create_direct("codex", "o/r", "build it")
        self.launch(tid)
        self.assertEqual(self.store.thread(tid)["resume_at"], iso(RESET))
        self.store.set_past_gate(tid, "on")
        thread = self.store.thread(tid)
        self.assertEqual((thread["past_gate"], thread["resume_at"]), ("on", ""))
        self.eng.step(thread)
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def test_gate_refusal_without_reset_time_stays_held(self):
        self.cap.decide.return_value = (None, "broker unavailable (connection refused)")
        self.cap.blocked_until.return_value = None
        tid = self.store.create_direct("codex", "o/r", "build it")
        _, _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]),
                         ("queued", "broker unavailable (connection refused)"))
        self.assertTrue(thread["held"])

    def test_a_failing_usage_wait_step_keeps_the_reset_time(self):
        due = iso(NOW - 60)
        tid, _ = self.paused(due)
        self.cap.decide.side_effect = RuntimeError("broker down")
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", due))
        self.assertIn("broker down", thread["reason"])

    def test_stop_from_usage_wait(self):
        tid, aid = self.paused(iso(NOW + 60))
        with patch("fleet.isolation.container_state", return_value=""), \
             patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.recovery.save_wip") as save:
            self.eng.stop(tid)
        self.assertEqual(self.store.thread(tid)["state"], "stopped")
        attempt = self.store.attempt(aid)
        self.assertEqual((attempt["status"], attempt["wip_sha"]), ("usage-wait", "wipsha"))
        save.assert_not_called()
        self.assertFalse([c for c in self.git.mock_calls if "delete" in str(c[0])])

    def merge_with_wip(self, wip=True):
        """A thread whose WIP-saving attempt later finished; its pull request is now merged."""
        tid, aid = self.paused(iso(NOW + 60))
        if not wip:
            self.store.update_attempt(aid, wip_sha="")
        self.store.set_state(tid, "awaiting-ci", "", pr_number=5, resume_at="")
        self.git.pull.return_value = {"merged": True}
        return tid, aid

    def test_merged_thread_deletes_its_wip_refs_and_forgets_them(self):
        tid, aid = self.merge_with_wip()
        with patch("fleet.recovery.delete_wip_refs") as delete:
            self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "merged")
        delete.assert_called_once_with("https://g/o/r.git", [recovery.wip_ref(tid, aid)], token="T")
        self.assertEqual(self.store.attempt(aid)["wip_sha"], "")

    def test_merged_thread_without_wip_makes_no_delete_call(self):
        tid, _ = self.merge_with_wip(wip=False)
        with patch("fleet.recovery.delete_wip_refs") as delete:
            self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "merged")
        delete.assert_not_called()

    def test_wip_delete_failure_still_merges(self):
        tid, aid = self.merge_with_wip()
        with patch("fleet.recovery.delete_wip_refs", side_effect=RuntimeError("refused")):
            self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "merged")
        self.assertEqual(self.store.attempt(aid)["wip_sha"], "wipsha")  # a later pass may try again

    def test_deleting_a_thread_deletes_its_wip_refs(self):
        tid, aid = self.paused(iso(NOW + 60))
        self.store.set_state(tid, "stopped", "Stopped by owner", resume_at="")
        with patch("fleet.launch.stop_and_revoke"), \
             patch("vapula.engine.isolation.container_states", return_value={}), \
             patch("fleet.recovery.delete_wip_refs") as delete:
            self.eng.delete(tid)
        self.assertIsNone(self.store.thread(tid))
        delete.assert_called_once_with("https://g/o/r.git", [recovery.wip_ref(tid, aid)], token="T")

    def test_wip_delete_failure_still_deletes_the_thread(self):
        tid, _ = self.paused(iso(NOW + 60))
        self.store.set_state(tid, "stopped", "Stopped by owner", resume_at="")
        with patch("fleet.launch.stop_and_revoke"), \
             patch("vapula.engine.isolation.container_states", return_value={}), \
             patch("fleet.recovery.delete_wip_refs", side_effect=RuntimeError("refused")):
            self.eng.delete(tid)
        self.assertIsNone(self.store.thread(tid))

    def test_retry_from_usage_wait_rechecks_now(self):
        tid, _ = self.paused(iso(NOW + 3600))
        self.eng.retry(tid)
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", ""))
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = None
        self.eng.step(self.store.thread(tid))
        self.cap.decide.assert_called_once()
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def test_restart_during_usage_resume_keeps_continuation(self):
        for imported in (False, True):
            with self.subTest(imported=imported):
                tid, parent = self.paused("")
                path = Path(self.dir.name) / f"successor-{tid}"
                child = self.store.new_attempt(tid, f"direct/{tid}", str(path), "codex", continuation_of=parent)
                self.store.update_attempt(child, container="fleet-direct-halfstarted",
                                          starting_sha="sha0" if imported else "")
                if imported:
                    path.mkdir()
                self.store.set_state(tid, "starting")
                with patch.object(self.eng, "_stop_attempt") as stop:
                    self.eng._resume_starting(self.store.thread(tid), self.store.attempt(child))
                stop.assert_called_once()
                self.assertEqual(self.store.attempt(child)["status"],
                                 "usage-wait" if imported else "launch-failed")
                self.assertEqual(self.store.continuation_source(tid, 0)["id"], child if imported else parent)
                self.assertEqual(self.store.thread(tid)["state"], "queued")


class BeadedUsageWaitTests(BeadFixture, unittest.TestCase):
    """Production runs beaded: a bead attempt pauses into the thread repository and resumes as the bead."""

    CONTACT = "claude"

    def test_bead_pauses_and_resumes_on_the_same_provider(self):
        reset = time.time() + 3600
        self.cap.decide.return_value = ("claude", "")
        self.cap.blocked_until.return_value = reset
        self.step()  # queued -> running bead 1
        first = self.store.current_attempt(self.tid)
        self.assertEqual((first["provider"], first["bead_seq"]), ("claude", 1))
        (Path(first["workspace"]) / "calc.py").write_text("partial implementation\n")
        self.store.add_events(self.tid, [{"id": "limit-1", "type": "error",
                                          "error": "You've hit your usage limit"}], bead_seq=1)
        self.cap.decide.return_value = (None, "claude at 5h 100% / 7d 40% (gate 70%)")
        saved = {}

        def save(workspace, ref, message, **kwargs):
            saved.update(ref=ref, calc=(Path(workspace) / "calc.py").read_text(), **kwargs)
            return "wipsha"

        with patch.object(engine.Engine, "_worker_outcome", return_value="ERROR"), \
             patch("fleet.recovery.save_wip", side_effect=save):
            self.step()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", iso(reset)))
        self.assertEqual(self.store.attempt(first["id"])["wip_sha"], "wipsha")
        self.assertEqual(self.import_candidate.call_args.args[2], str(self.repo))
        self.assertEqual(saved["ref"], f"refs/vapula/wip/{self.tid}/{first['id']}")
        self.assertEqual(saved["calc"], "partial implementation\n")
        self.assertEqual(saved["remote_url"], "https://g/o/r.git")
        self.assertFalse(Path(first["workspace"] + "-wip").exists())

        self.eng.retry(self.tid)  # re-check now rather than at the reset
        self.cap.decide.return_value = ("claude", "")
        self.cap.blocked_until.return_value = None
        self.step()  # usage-wait -> queued
        self.assertEqual(self.thread()["state"], "queued")
        self.step()  # queued -> running bead 1 again
        second = self.store.current_attempt(self.tid)
        self.assertEqual(self.thread()["state"], "running", self.thread()["reason"])
        self.assertEqual((second["provider"], second["bead_seq"], second["continuation_of"]),
                         ("claude", 1, first["id"]))
        self.assertEqual(Path(second["workspace"]).name, f"{self.tid}-1-bead1-2")
        self.assertEqual((Path(second["workspace"]) / "calc.py").read_text(), "partial implementation\n")
        prompt = self.start.call_args.args[1]
        self.assertIn("add calc.add", prompt)
        self.assertTrue(prompt.endswith(engine.USAGE_CONTINUE), prompt[-300:])
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")

    def test_bead_resumes_from_origin_when_its_workspace_is_gone(self):
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        git(self.repo, "push", "-q", str(bare), f"HEAD:refs/heads/{self.branch}")
        self.git.clone_url.return_value = str(bare)
        self.cap.decide.return_value = ("claude", "")
        self.cap.blocked_until.return_value = time.time() + 3600
        self.step()  # queued -> running bead 1
        first = self.store.current_attempt(self.tid)
        (Path(first["workspace"]) / "calc.py").write_text("partial implementation\n")
        self.store.add_events(self.tid, [{"id": "limit-1", "type": "error",
                                          "error": "You've hit your usage limit"}], bead_seq=1)
        self.cap.decide.return_value = (None, "claude at 5h 100% / 7d 40% (gate 70%)")
        with patch.object(engine.Engine, "_worker_outcome", return_value="ERROR"):
            self.step()  # running -> usage-wait, work pushed to the WIP ref on origin
        self.assertEqual(self.thread()["state"], "usage-wait", self.thread()["reason"])
        wip_sha = self.store.attempt(first["id"])["wip_sha"]
        ref = f"refs/vapula/wip/{self.tid}/{first['id']}"
        self.assertEqual(git(bare, "rev-parse", ref), wip_sha)
        shutil.rmtree(first["workspace"])  # the machine lost the paused checkout

        self.eng.retry(self.tid)
        self.cap.decide.return_value = ("claude", "")
        self.cap.blocked_until.return_value = None
        self.step()  # usage-wait -> queued
        calls = self.import_candidate.call_count
        with patch("fleet.recovery.prepare", wraps=recovery.prepare) as prep:
            self.step()  # queued -> running bead 1 again, from origin
        self.assertEqual(self.thread()["state"], "running", self.thread()["reason"])
        self.assertEqual(self.import_candidate.call_count, calls)
        self.assertEqual(prep.call_args.kwargs["fetch_ref"], ref)
        second = self.store.current_attempt(self.tid)
        self.assertEqual((second["bead_seq"], second["continuation_of"], second["starting_sha"]),
                         (1, first["id"], self.initial))
        self.assertEqual((Path(second["workspace"]) / "calc.py").read_text(), "partial implementation\n")
        self.assertEqual(git(second["workspace"], "rev-parse", "HEAD"), wip_sha)
        self.assertTrue(self.start.call_args.args[1].endswith(engine.USAGE_CONTINUE))
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")


def _prepared(workdir, *args, **kwargs):
    """A stand-in for recovery.prepare that leaves a checkout on disk."""
    (Path(workdir) / ".git").mkdir(parents=True, exist_ok=True)
    return Path(workdir), "sha0"


def _imported(source, dest, *args, **kwargs):
    shutil.copytree(source, dest, dirs_exist_ok=True)
    return MagicMock(workspace=Path(dest))


class PlannerUsageWaitTests(unittest.TestCase):
    """A beaded job's frontier planner pauses at a usage limit and plans again on the same provider."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = RESET
        self.now = NOW
        mirror = MagicMock()
        mirror.create_parent.return_value = "msg-p"
        mirror.create_child.return_value = "msg-1"
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=mirror, beads=True, clock=lambda: self.now)
        self.tid = self.store.create_direct("codex", "o/r", "Make a calculator")
        for target, kwargs in (("fleet.recovery.prepare", {"side_effect": _prepared}),
                               ("fleet.recovery.import_candidate", {"side_effect": _imported}),
                               ("fleet.recovery.save_wip", {"return_value": "wipsha"}),
                               ("fleet.isolation.new_direct_name", {"return_value": NAME}),
                               ("fleet.isolation.running_containers", {"return_value": set()}),
                               ("fleet.isolation.reclaim_candidate", {}),
                               ("fleet.launch.stop_and_revoke", {}),
                               ("vapula.worker_events.fetch_events", {"return_value": []}),
                               ("fleet.launch.start", {"return_value": (Worker(NAME, "http://e", "k", "c"), "")})):
            patcher = patch(target, **kwargs)
            setattr(self, target.rsplit(".", 1)[1], patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(self.eng, "_head", return_value="sha0")
        patcher.start()
        self.addCleanup(patcher.stop)

    def step(self, outcome=None):
        with patch.object(engine.Engine, "_worker_outcome", return_value=outcome):
            self.eng.step(self.store.thread(self.tid))

    def thread(self):
        return self.store.thread(self.tid)

    def plan_until_limit(self):
        """Start the codex planner, let it write a partial plan, then end it on a usage-limit error."""
        self.step()  # queued -> planning
        self.assertEqual(self.thread()["state"], "planning", self.thread()["reason"])
        first = self.store.current_attempt(self.tid)
        self.assertEqual((first["provider"], first["bead_seq"]), ("codex", 0))
        Path(first["workspace"], ".fleet-plan.json").write_text('{"beads": [')
        self.store.add_events(self.tid, [{"id": "planner-limit", "type": "error",
                                          "error": "You've hit your usage limit"}])
        self.cap.decide.return_value = (None, "codex at 5h 100% / 7d 40% (gate 70%)")
        self.step("ERROR")
        return first

    def real_capacity(self, seven_day):
        """Real admission: claude full, codex weekly at *seven_day*% against the 70% gate."""
        window = {"five_hour": 10, "seven_day": seven_day, "resets_at": {"seven_day": RESET}}
        self.cap = self.eng.capacity = capacity.Capacity(
            status=lambda: {"claude": {"state": "ok", "window": {"five_hour": 100, "seven_day": 100}},
                            "codex": {"state": "ok", "window": window}},
            threshold=lambda: 70, clock=lambda: self.now)
        return window

    def test_a_past_gate_jobs_planner_plans_and_waits_only_at_the_vendor_limit(self):
        self.store.set_past_gate(self.tid, "on")
        window = self.real_capacity(seven_day=99)  # claude full, codex over the fleet gate
        self.step()  # queued -> planning: past the gate, codex at 99% still admits
        self.assertEqual(self.thread()["state"], "planning", self.thread()["reason"])
        first = self.store.current_attempt(self.tid)
        self.assertEqual(first["provider"], "codex")
        self.store.add_events(self.tid, [{"id": "planner-limit", "type": "error",
                                          "error": "You've hit your usage limit"}])
        self.step("ERROR")  # refused at 99%: a vendor limit, not a mystery
        thread = self.thread()
        self.assertEqual((thread["state"], thread["resume_at"], thread["usage_pauses"]),
                         ("usage-wait", iso(RESET), 0), thread["reason"])
        self.now = RESET + 1
        window["seven_day"] = 85  # reset, still over the fleet gate: the job's allowance holds
        self.cap.refresh()
        self.step()  # usage-wait -> queued
        self.assertEqual(self.thread()["state"], "queued", self.thread()["reason"])
        self.step()  # queued -> planning again on codex
        self.assertEqual(self.thread()["state"], "planning", self.thread()["reason"])
        self.assertEqual(self.store.current_attempt(self.tid)["provider"], "codex")

    def test_a_gated_jobs_planner_waits_at_the_fleet_gate(self):
        self.real_capacity(seven_day=85)
        self.step()
        self.assertNotEqual(self.store.current_attempt(self.tid) and
                            self.store.current_attempt(self.tid)["provider"], "codex")

    def test_planner_limit_error_enters_usage_wait(self):
        first = self.plan_until_limit()
        thread = self.thread()
        self.assertEqual((thread["state"], thread["resume_at"]), ("usage-wait", iso(RESET)), thread["reason"])
        self.assertEqual((thread["bead_seq"], thread["planner"]), (0, ""))
        self.assertIn("codex", thread["reason"])
        attempt = self.store.attempt(first["id"])
        self.assertEqual(attempt["status"], "usage-wait")
        self.assertIsNotNone(attempt["finished_at"])
        self.assertIsNone(self.store.plan(self.tid, 0) or None)

    def test_planner_resumes_planning_at_reset_on_the_same_provider(self):
        first = self.plan_until_limit()
        self.step()  # before the reset: still waiting
        self.assertEqual(self.thread()["state"], "usage-wait")
        self.now = RESET + 1
        self.cap.decide.return_value = ("codex", "")
        self.cap.blocked_until.return_value = None
        self.step()  # usage-wait -> queued
        self.assertEqual(self.thread()["state"], "queued", self.thread()["reason"])
        self.step()  # queued -> planning again
        self.assertEqual(self.thread()["state"], "planning", self.thread()["reason"])
        second = self.store.current_attempt(self.tid)
        self.assertEqual((second["provider"], second["bead_seq"], second["continuation_of"]),
                         ("codex", 0, first["id"]))
        self.assertEqual(Path(second["workspace"], ".fleet-plan.json").read_text(), '{"beads": [')
        args, kwargs = self.start.call_args
        self.assertEqual(args[2], "codex")
        self.assertTrue(kwargs["read_only"])
        self.assertTrue(args[1].endswith(engine.USAGE_CONTINUE), args[1][-300:])
        self.assertEqual(self.store.attempt(first["id"])["status"], "continued")

    def test_planner_paused_on_codex_resumes_on_claude_when_it_is_free(self):
        first = self.plan_until_limit()
        self.assertEqual(self.thread()["state"], "usage-wait", self.thread()["reason"])
        self.now = RESET + 1
        self.cap.decide.return_value = None
        self.cap.decide.side_effect = lambda c: (("claude", "") if c.provider is None
                                                 else (None, f"{c.provider} at 5h 100%"))
        self.cap.blocked_until.side_effect = lambda c: RESET + 5 * 3600 if c.provider == "codex" else None
        self.step()  # usage-wait -> queued
        self.assertEqual(self.thread()["state"], "queued", self.thread()["reason"])
        self.step()  # queued -> planning on claude
        self.assertEqual(self.thread()["state"], "planning", self.thread()["reason"])
        second = self.store.current_attempt(self.tid)
        self.assertEqual((second["provider"], second["bead_seq"], second["continuation_of"]),
                         ("claude", 0, first["id"]))
        args, _ = self.start.call_args
        self.assertEqual(args[2], "claude")
        self.assertTrue(args[1].endswith(engine.USAGE_CONTINUE), args[1][-300:])

    def test_paused_planner_still_waits_when_no_provider_is_free(self):
        first = self.plan_until_limit()
        self.now = RESET + 1
        later = RESET + 3600
        self.cap.decide.return_value = (None, "no frontier provider under the usage gate")
        self.cap.blocked_until.return_value = later
        self.step()
        self.assertEqual((self.thread()["state"], self.thread()["resume_at"]), ("usage-wait", iso(later)))
        self.store.set_state(self.tid, "queued", "restarted while planning", resume_at="")
        self.step()
        self.assertEqual((self.thread()["state"], self.thread()["resume_at"]), ("usage-wait", iso(later)))
        self.assertEqual(self.store.current_attempt(self.tid)["id"], first["id"])

    def test_repeated_suspicious_planner_pauses_stall(self):
        for n in range(engine.USAGE_PAUSE_LIMIT):
            self.cap.decide.return_value = ("codex", "")
            self.cap.blocked_until.return_value = None
            if n:
                self.store.set_state(self.tid, "queued", "", resume_at="")
            self.step()  # -> planning
            self.store.add_events(self.tid, [{"id": f"planner-limit-{n}", "type": "error",
                                              "error": "You've hit your usage limit"}])
            self.step("ERROR")
        thread = self.thread()
        self.assertEqual(thread["state"], "stalled", thread["reason"])
        self.assertIn("kept refusing", thread["reason"])

    def test_local_fallback_planner_still_switches_to_local(self):
        self.eng.cfg = EngineConfig((Contact("codex", "Codex", "frontier", "codex", ("direct",),
                                             local_fallback=True),), ("o/r",), "x:y", 1)
        self.step()
        first = self.store.current_attempt(self.tid)
        self.store.add_events(self.tid, [{"id": "planner-limit", "type": "error",
                                          "error": "You've hit your usage limit"}])
        self.cap.decide.return_value = ("local", "usage full")
        self.step("ERROR")
        self.assertEqual(self.store.attempt(first["id"])["status"], "quota-switch")
        self.assertEqual(self.thread()["state"], "queued")
        self.step()
        second = self.store.current_attempt(self.tid)
        self.assertEqual((second["provider"], second["continuation_of"]), ("local", first["id"]))
        self.assertEqual(self.thread()["state"], "planning")
        self.save_wip.assert_not_called()


if __name__ == "__main__":
    unittest.main()
