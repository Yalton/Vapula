"""Direct-task launch: queued -> starting -> running."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import launch as launch_mod
from fleet.isolation import Worker
from fleet.settings import ResolvedEngine
from vapula import capacity, engine, server
from vapula.config import Config, Contact
from settings_fixture import EngineConfig
from test_vapula_jobapi import TOKEN, client
from vapula.opencode_runtime import RuntimeWorker
from vapula.store import Store, now

CFG = EngineConfig((Contact("local", "Local", "local", None, ("direct",), max_concurrent=1),
              Contact("claude", "Claude", "frontier", "claude", ("direct",))),
             ("o/r",), "x:y", 1)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}

LOCAL_ENGINE = ResolvedEngine("opencode", "local", "qwen3-coder:30b", "http://mlbox:11434/v1")
CLAUDE_ENGINE = ResolvedEngine("claude-code", "claude", "sonnet")


class SettingsCfg(Config):
    """CFG with fleet settings engines, as vapula.agents.LiveConfig answers them."""

    def engine_for(self, contact_id, provider):
        return {("local", "local"): LOCAL_ENGINE, ("claude", "claude"): CLAUDE_ENGINE}.get((contact_id, provider))


SETTINGS_CFG = SettingsCfg(CFG.contacts, CFG.repos, CFG.password_scrypt, CFG.max_direct_workers)


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("local", "")
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap,
                                 workspace_root=Path(self.dir.name), token="T")

    def tearDown(self):
        self.dir.cleanup()

    def launch(self, tid, worker=Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")):
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.step(self.store.thread(tid))
        return prep, start

    def test_queued_thread_launches_on_integration(self):
        tid = self.store.create_direct("local", "o/r", "add a --verbose flag")
        prep, start = self.launch(tid)
        self.git.ensure_branch.assert_called_once_with("o/r", "integration")
        self.assertEqual(prep.call_args.args[2], f"direct/{tid}")
        self.assertEqual(prep.call_args.kwargs["source"], "integration")
        self.assertIn("add a --verbose flag", start.call_args.args[1])
        self.assertEqual(start.call_args.args[2], "local")
        thread, attempt = self.store.thread(tid), self.store.current_attempt(tid)
        self.assertEqual(thread["state"], "running")
        self.assertEqual((attempt["container"], attempt["conversation"], attempt["starting_sha"]),
                         ("fleet-direct-0123456789abcdef", "conv", "sha0"))
        self.assertEqual((attempt["agent"], attempt["model"]), ("local", "ornith-1.5-q4"))

    def test_local_thread_waits_without_an_attempt_then_launches_when_a_slot_frees(self):
        slots = [{"is_processing": True}]
        self.eng.cfg = SETTINGS_CFG
        self.eng.capacity = capacity.Capacity(slots=lambda model, endpoint: slots)
        tid = self.store.create_direct("local", "o/r", "add a flag")
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"], thread["held"]),
                         ("queued", capacity.LOCAL_SLOT_WAIT, 1))
        self.assertIsNone(self.store.current_attempt(tid))
        slots[0]["is_processing"] = False
        _, start = self.launch(tid)
        start.assert_called_once()
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_live_settings_without_an_active_agent_stall_the_direct_launch_visibly(self):
        class Settings:
            def agent(self, agent_id):
                return None

        class LiveConfig(Config):
            def settings(self):
                return Settings()

        self.eng.cfg = LiveConfig(CFG.contacts, CFG.repos, CFG.password_scrypt, CFG.max_direct_workers)
        tid = self.store.create_direct("local", "o/r", "add a flag")
        _, start = self.launch(tid)
        start.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "stalled")
        self.assertIn("no active agent local", self.store.thread(tid)["reason"])
        self.assertIsNone(self.store.current_attempt(tid))

    def test_non_beaded_quota_handoff_uses_a_new_workspace(self):
        self.eng.cfg = EngineConfig((Contact("auto", "Nova", "frontier", None, ("direct",),
                                       local_fallback=True),), ("o/r",), "x:y", 1)
        tid = self.store.create_direct("auto", "o/r", "finish task")
        old_workspace = self.eng.workspace_root / f"o-r-{tid}-1"
        old_workspace.mkdir(parents=True)
        old = self.store.new_attempt(tid, f"direct/{tid}", str(old_workspace), "claude")
        self.store.update_attempt(old, status="quota-switch", starting_sha="sha0", finished_at=now())
        with patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.recovery.import_candidate", return_value=MagicMock(workspace=old_workspace)) as imported, \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", return_value=(Worker("fleet-direct-0123456789abcdef",
                                                             "http://e", "k", "conv"), "")):
            self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "running")
        self.assertNotEqual(imported.call_args.args[0], imported.call_args.args[1])
        self.assertEqual(self.store.current_attempt(tid)["provider"], "local")

    def test_direct_restart_uses_only_a_completed_import_as_continuation_source(self):
        for imported in (False, True):
            with self.subTest(imported=imported):
                tid = self.store.create_direct("local", "o/r", "continue")
                parent = self.store.new_attempt(tid, f"direct/{tid}", str(Path(self.dir.name) / f"parent-{tid}"),
                                                "claude")
                self.store.update_attempt(parent, status="quota-switch", starting_sha="sha0", finished_at=now())
                path = Path(self.dir.name) / f"successor-{tid}"
                child = self.store.new_attempt(tid, f"direct/{tid}", str(path), "local",
                                               continuation_of=parent)
                self.store.update_attempt(child, container="fleet-direct-halfstarted",
                                          starting_sha="sha0" if imported else "")
                if imported:
                    path.mkdir()
                self.store.set_state(tid, "starting")
                with patch.object(self.eng, "_stop_attempt") as stop:
                    self.eng._resume_starting(self.store.thread(tid), self.store.attempt(child))
                stop.assert_called_once()
                self.assertEqual(self.store.attempt(child)["status"],
                                 "quota-resume" if imported else "launch-failed")
                self.assertEqual(self.store.continuation_source(tid, 0)["id"], child if imported else parent)

    def test_usage_cap_error_qualifies_but_per_grant_budget_does_not(self):
        self.eng.cfg = Config((Contact("auto", "Nova", "frontier", None, ("direct",),
                                       local_fallback=True),), ("o/r",), "x:y", 1)
        tid = self.store.create_direct("auto", "o/r", "finish task")
        attempt_id = self.store.new_attempt(tid, f"direct/{tid}", "/tmp/unused", "claude")
        attempt = self.store.attempt(attempt_id)
        self.store.add_events(tid, [{"id": "budget-refusal", "type": "error", "error": "budget exhausted"}])
        self.assertFalse(self.eng.quota_fallback(self.store.thread(tid), attempt))
        self.store.add_events(tid, [{"id": "subscription-refusal", "type": "error",
                                     "error": "usage cap reached"}])
        self.assertTrue(self.eng.quota_fallback(self.store.thread(tid), attempt))

    def test_running_thread_without_an_attempt_is_requeued_to_launch(self):
        # Like a restart before launch: no worker to watch, so launch again instead of raising every tick.
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_state(tid, "running")
        self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("no worker attempt", thread["reason"])
        self.assertNotIn("subscriptable", thread["reason"])
        _, start = self.launch(tid)
        start.assert_called_once()
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_existing_repo_keeps_its_own_caps_and_verification(self):
        custom = dict(SETTINGS, verify_command="make check", broker_budget=10**8,
                      broker_deadline_seconds=10**6)
        self.git.settings.return_value = custom
        tid = self.store.create_direct("local", "o/r", "x")
        _, start = self.launch(tid)
        self.assertEqual(start.call_args.kwargs["settings"], custom)
        self.assertIn("make check", start.call_args.args[1])

    def test_capacity_refusal_keeps_thread_queued_with_reason(self):
        self.cap.decide.return_value = (None, "claude at 5h 92%")
        tid = self.store.create_direct("claude", "o/r", "x")
        _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("queued", "claude at 5h 92%"))

    def test_worker_limit_holds_thread(self):
        first = self.store.create_direct("local", "o/r", "a")
        self.launch(first)
        second = self.store.create_direct("local", "o/r", "b")
        _, start = self.launch(second)
        start.assert_not_called()
        self.assertEqual(self.store.thread(second)["reason"], "waiting: local has 1 job running (limit 1)")

    def test_worker_capacity_is_independent_for_each_agent(self):
        codex = Contact("codex", "Vector", "frontier", "codex", ("direct",), max_concurrent=1)
        scope = client(contacts=("local", "claude", "codex"), repos=("o/r",))
        self.eng.cfg = EngineConfig((*CFG.contacts, codex), CFG.repos, CFG.password_scrypt, 1,
                                    api_clients=(scope,))
        self.cap.decide.side_effect = lambda contact: (contact.provider or contact.tier, "")
        app = server.App(self.eng.cfg, self.store, self.eng, wake=MagicMock(), ui_dir=None,
                         can_write=lambda repo: repo == "o/r")
        headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

        def submit(agent, instruction):
            payload = {"contact": agent, "repo": "o/r", "instruction": instruction}
            status, _, body = app.handle("POST", "/api/v1/jobs", headers, json.dumps(payload).encode())
            self.assertEqual(status, 201, body)
            return json.loads(body)["id"]

        for agent in ("local", "claude"):
            limit = self.eng.cfg.contact(agent).max_concurrent or 3
            for index in range(limit):
                tid = submit(agent, f"job {agent}-{index}")
                self.launch(tid)[1].assert_called_once()
                self.assertEqual(self.store.thread(tid)["state"], "running")
            waiting = submit(agent, "one more")
            self.launch(waiting)[1].assert_not_called()
            row = self.store.thread(waiting)
            jobs = "job" if limit == 1 else "jobs"
            self.assertEqual((row["state"], row["reason"]),
                             ("queued", f"waiting: {agent} has {limit} {jobs} running (limit {limit})"))

        third = submit("codex", "start independently")
        self.launch(third)[1].assert_called_once()
        self.assertEqual(self.store.thread(third)["state"], "running")
        self.assertEqual(self.store.running_by_agent(), {"local": 1, "claude": 3, "codex": 1})

    def test_launch_failure_requeues_and_revokes(self):
        tid = self.store.create_direct("claude", "o/r", "x")
        self.cap.decide.return_value = ("claude", "")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", side_effect=RuntimeError("broker down")), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(tid))
        stop.assert_called_once_with("fleet-direct-0123456789abcdef")
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("broker down", thread["reason"])
        self.assertIsNotNone(self.store.current_attempt(tid)["finished_at"])

    def fail_launches(self, eng, tid, times, gap):
        clock = [1000.0]
        eng.clock = lambda: clock[0]
        with patch("fleet.recovery.prepare", side_effect=RuntimeError("clone failed: bad ref")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.launch.stop_and_revoke"):
            for _ in range(times):
                eng.step(self.store.thread(tid))
                clock[0] += gap

    def test_an_always_failing_launch_stalls_with_its_last_reason(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES, gap=engine.GIVE_UP_AFTER_SECONDS / 4)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "stalled")
        self.assertIn(f"gave up after {engine.MAX_STEP_FAILURES} failed launches", thread["reason"])
        self.assertIn("bad ref", thread["reason"])

    def test_launch_failures_inside_the_window_keep_the_thread_queued(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES * 2, gap=10)
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def test_a_successful_launch_resets_the_launch_failure_count(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES - 1, gap=engine.GIVE_UP_AFTER_SECONDS)
        with patch("fleet.isolation.running_containers", return_value=set()):
            self.launch(tid)
        self.assertEqual(self.store.thread(tid)["state"], "running")
        self.assertNotIn(tid, self.eng._launch_failures)

    def test_a_retry_after_giving_up_counts_launches_afresh(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.fail_launches(self.eng, tid, engine.MAX_STEP_FAILURES, gap=engine.GIVE_UP_AFTER_SECONDS)
        self.assertEqual(self.store.thread(tid)["state"], "stalled")
        self.eng.retry(tid)
        self.eng._start_follow_ups()
        self.fail_launches(self.eng, tid, 1, gap=0)
        self.assertEqual(self.store.thread(tid)["state"], "queued")

    def test_token_never_reaches_reason_detail_or_stderr(self):
        import contextlib
        import io
        eng = engine.Engine(self.store, CFG, self.git, self.cap,
                            workspace_root=Path(self.dir.name), token="ghp_secret123")
        tid = self.store.create_direct("local", "o/r", "x")
        err = io.StringIO()
        with patch("fleet.recovery.prepare",
                   side_effect=RuntimeError("clone https://u:ghp_secret123@g/o/r.git failed")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.stop_and_revoke",
                   side_effect=RuntimeError("stop ghp_secret123 failed")), \
             contextlib.redirect_stderr(err):
            eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        for text in (thread["reason"], self.store.current_attempt(tid)["detail"], err.getvalue()):
            self.assertNotIn("ghp_secret123", text)
        self.assertIn("[redacted]", thread["reason"])

    def test_failed_cleanup_is_recorded_and_container_kept(self):
        tid = self.store.create_direct("local", "o/r", "x")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", side_effect=RuntimeError("broker down")), \
             patch("fleet.launch.stop_and_revoke", side_effect=launch_mod.StopFailed("docker hung")):
            self.eng.step(self.store.thread(tid))
        thread, attempt = self.store.thread(tid), self.store.current_attempt(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("cleanup failed", thread["reason"])
        self.assertIn("cleanup failed: docker hung", attempt["detail"])
        self.assertEqual(attempt["container"], "fleet-direct-0123456789abcdef")
        self.assertIsNotNone(attempt["finished_at"])

    def test_thread_waits_while_old_container_runs_then_launches(self):
        tid = self.store.create_direct("local", "o/r", "x")
        old = "fleet-direct-0123456789abcdef"
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, container=old, finished_at="2026-01-01T00:00:00Z")
        with patch("fleet.isolation.running_containers", return_value={old}):
            _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertEqual(thread["reason"], f"waiting for cleanup of {old}")
        with patch("fleet.isolation.running_containers", return_value=set()):
            _, start = self.launch(tid)
        start.assert_called_once()
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_the_launch_prompt_is_recorded_once_as_the_attempts_first_event(self):
        eng = engine.Engine(self.store, CFG, self.git, self.cap,
                            workspace_root=Path(self.dir.name), token="gitea-token-123")
        tid = self.store.create_direct("local", "o/r", "add a --verbose flag")
        worker = Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("vapula.engine.direct_prompt", return_value="Do it; token gitea-token-123"), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            eng.step(self.store.thread(tid))
        attempt = self.store.current_attempt(tid)
        [item] = self.store.events(tid)
        self.assertEqual(item["event"]["id"], f"prompt-{attempt['id']}")
        self.assertEqual(item["event"]["type"], "fleet.prompt")
        self.assertTrue(start.call_args.args[1].startswith("Do it; token gitea-token-123"))
        self.assertTrue(item["event"]["text"].startswith("Do it; token [redacted]"))
        self.assertNotIn("gitea-token-123", json.dumps(item))

    def test_a_failed_launch_records_no_prompt(self):
        tid = self.store.create_direct("local", "o/r", "x")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", side_effect=RuntimeError("docker run failed")), \
             patch("fleet.launch.stop_and_revoke"):
            self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.events(tid), [])

    def test_every_tier_is_told_to_try_what_it_built(self):
        # vap-i59i: the try-it step is in the prompt text every runtime receives verbatim.
        from fleet import try_it
        for provider in ("local", "claude", "codex", "antigravity"):
            with self.subTest(provider=provider):
                self.tearDown()
                self.setUp()  # a fresh store: one run per thread slot
                self.cap.decide.return_value = (provider, "")
                tid = self.store.create_direct("local", "o/r", "add a --verbose flag")
                _, start = self.launch(tid)
                prompt = start.call_args.args[1]
                self.assertEqual(start.call_args.args[2], provider)
                self.assertIn(try_it.NOTE_PATH, prompt)
                self.assertIn("Playwright MCP", prompt)
                self.assertIn(try_it.NOT_REACHABLE, prompt)

    def test_pending_messages_go_into_the_first_prompt(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_message(tid, "also update the README")
        _, start = self.launch(tid)
        self.assertIn("also update the README", start.call_args.args[1])
        self.assertEqual(self.store.pending_messages(tid), [])

    def _unpublished(self, tid, name, status="FINISHED"):
        workspace = Path(self.dir.name) / name
        workspace.mkdir()
        attempt = self.store.new_attempt(tid, f"direct/{tid}", str(workspace), "local")
        self.store.update_attempt(attempt, status=status, starting_sha=f"sha-{name}", finished_at=now())
        return attempt, workspace

    def relaunch(self, tid, imported):
        worker = Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.recovery.import_candidate", side_effect=imported) as imp, \
             patch("fleet.isolation.running_containers", return_value=set()), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.step(self.store.thread(tid))
        return prep, imp, start

    def test_an_owner_reply_continues_the_unpublished_work_of_the_stopped_run(self):
        tid = self.store.create_direct("local", "o/r", "build the milestone")
        old, workspace = self._unpublished(tid, "old")
        self.store.set_state(tid, "queued", "new instructions received")
        self.store.add_message(tid, "the repo is at ssh://g/o/r.git")
        prep, imp, start = self.relaunch(tid, lambda *a, **k: MagicMock(changed=True))
        prep.assert_not_called()
        self.assertEqual(imp.call_args.args[0], str(workspace))
        self.assertEqual(imp.call_args.kwargs["starting_sha"], "sha-old")
        attempt = self.store.current_attempt(tid)
        self.assertNotEqual(attempt["id"], old)
        self.assertEqual(attempt["starting_sha"], "sha-old")
        self.assertIn(engine.CARRIED_WORK, start.call_args.args[1])
        self.assertIn(f"carry-over-{attempt['id']}", [e["event"]["id"] for e in self.store.events(tid)])

    def test_a_carry_over_skips_runs_that_left_no_change(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self._unpublished(tid, "worked")
        self._unpublished(tid, "stopped-early", status="stopped")
        self.store.set_state(tid, "queued", engine.RETRY_REQUESTED)
        results = iter([None, MagicMock(changed=True)])
        prep, imp, _ = self.relaunch(tid, lambda *a, **k: next(results))
        prep.assert_not_called()
        self.assertEqual([c.kwargs["starting_sha"] for c in imp.call_args_list], ["sha-stopped-early", "sha-worked"])
        self.assertEqual(self.store.current_attempt(tid)["starting_sha"], "sha-worked")

    def test_published_or_automatic_relaunches_start_from_a_fresh_clone(self):
        for case in ("published", "automatic"):
            with self.subTest(case=case):
                tid = self.store.create_direct("local", "o/r", "x")
                old, _ = self._unpublished(tid, f"old-{case}")
                if case == "published":
                    self.store.update_attempt(old, commit_sha="abc")
                    self.store.set_state(tid, "queued", engine.RETRY_REQUESTED)
                else:
                    self.store.set_state(tid, "queued", "verification failed")
                prep, imp, start = self.relaunch(tid, lambda *a, **k: MagicMock(changed=True))
                prep.assert_called_once()
                imp.assert_not_called()
                self.assertNotIn(engine.CARRIED_WORK, start.call_args.args[1])
                # Free the single worker slot for the next case.
                self.store.update_attempt(self.store.current_attempt(tid)["id"], finished_at=now())
                self.store.set_state(tid, "stopped")

    def test_a_repository_gone_from_gitea_fails_the_thread(self):
        from vapula.gitea import GiteaError
        tid = self.store.create_direct("local", "o/r", "x")
        self.git.ensure_branch.side_effect = GiteaError(404, "GET /repos/o/r: not found")
        self.git.repo_exists.return_value = False
        _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]),
                         ("failed", "repository o/r no longer exists in Gitea"))
        self.assertIsNone(self.store.current_attempt(tid))

    def test_a_404_for_an_existing_repository_is_an_ordinary_error(self):
        from vapula.gitea import GiteaError
        tid = self.store.create_direct("local", "o/r", "x")
        self.git.ensure_branch.side_effect = GiteaError(404, "POST branches: no default branch")
        self.git.repo_exists.return_value = True
        self.launch(tid)
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("no default branch", thread["reason"])

    def test_a_waiting_thread_is_not_rewritten_every_tick(self):
        self.cap.decide.return_value = (None, "claude at 5h 92%")
        tid = self.store.create_direct("claude", "o/r", "x")
        self.launch(tid)
        version = self.store.thread(tid)["version"]
        self.launch(tid)
        self.launch(tid)
        self.assertEqual(self.store.thread(tid)["version"], version)
        self.cap.decide.return_value = (None, "claude at 5h 95%")
        self.launch(tid)
        self.assertEqual(self.store.thread(tid)["reason"], "claude at 5h 95%")

    def test_unknown_contact_fails_thread(self):
        tid = self.store.create_direct("ghost", "o/r", "x")
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "failed")

    def test_prompt_forbids_questions(self):
        from vapula import prompts
        text = prompts.direct_prompt(repo="o/r", instruction="do X", follow_ups=["and Y"],
                                     verify_command="make test")
        self.assertIn("Never ask", text)
        self.assertIn(".fleet-assumptions.md", text)
        self.assertIn("and Y", text)
        self.assertIn("make test", text)

    def test_gate_reports_no_change_without_verifying(self):
        root = Path(self.dir.name)
        attempt = {"workspace": str(root / "w"), "branch": "b", "starting_sha": "s0"}
        candidate = MagicMock(changed=False, detail="", workspace=root / "w-controller")
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.verify") as verify:
            gated = self.eng.gate(attempt, root / "w-controller", "https://g/o/r.git", SETTINGS)
        self.assertEqual((gated.reason, gated.no_change), (engine.NO_CHANGE, True))
        verify.assert_not_called()

    def test_gate_consumes_before_verifying(self):
        root = Path(self.dir.name)
        attempt = {"workspace": str(root / "w"), "branch": "b", "starting_sha": "s0"}
        candidate = MagicMock(changed=True, detail="", workspace=root / "w-controller")
        order = []
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch.object(engine, "_no_change", return_value=False), \
             patch("fleet.recovery.verify", side_effect=lambda *a, **_k: order.append("verify") or MagicMock(passed=True)):
            gated = self.eng.gate(attempt, candidate.workspace, "u", SETTINGS,
                                  lambda ws: order.append("consume") or "notes")
        self.assertEqual((gated.reason, gated.consumed, order), ("", "notes", ["consume", "verify"]))

    def test_gate_verifies_within_the_project_verify_timeout(self):
        root = Path(self.dir.name)
        attempt = {"workspace": str(root / "w"), "branch": "b", "starting_sha": "s0"}
        candidate = MagicMock(changed=True, detail="", workspace=root / "w-controller")
        for settings, expected in ((dict(SETTINGS, verify_timeout_seconds=1200), 1200), (SETTINGS, None)):
            with self.subTest(expected=expected), \
                 patch("fleet.recovery.import_candidate", return_value=candidate), \
                 patch("fleet.recovery.publication_rejected", return_value=False), \
                 patch.object(engine, "_no_change", return_value=False), \
                 patch("fleet.recovery.verify", return_value=MagicMock(passed=True)) as verify:
                self.eng.gate(attempt, candidate.workspace, "u", settings)
            verify.assert_called_once_with(candidate, "make test", timeout_seconds=expected)

    def test_gate_prepares_sibling_fixture_before_required_verification(self):
        root = Path(self.dir.name)
        trusted = root / "trusted"
        (trusted / ".git/info").mkdir(parents=True)
        (trusted / ".git/info/exclude").write_text("")
        candidate = MagicMock(changed=True, detail="", workspace=trusted)
        attempt = {"workspace": str(root / "worker"), "branch": "b", "starting_sha": "s0"}

        def prepare(path, *_args, **_kwargs):
            path.mkdir(parents=True)
            (path / "fixture.txt").write_text("ready")
            return path, "sha"

        def verify(candidate, command, **_kwargs):
            self.assertEqual((candidate.workspace / ".fleet-repos/o__kit/fixture.txt").read_text(), "ready")
            self.assertIn("/.fleet-repos/", (trusted / ".git/info/exclude").read_text())
            return MagicMock(passed=True)

        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch.object(engine, "_no_change", return_value=False), \
             patch("fleet.recovery.prepare", side_effect=prepare), \
             patch("fleet.recovery.verify", side_effect=verify):
            gated = self.eng.gate(attempt, trusted, "u", SETTINGS,
                                  verify_repos=[(".fleet-repos/o__kit", "https://g/o/kit.git", "integration")])
        self.assertEqual(gated.reason, "")

    def test_gate_rejects_preexisting_fixture_symlink_without_touching_target(self):
        root = Path(self.dir.name)
        trusted = root / "trusted"
        outside = root / "outside"
        trusted.mkdir()
        outside.mkdir()
        (outside / "sentinel").write_text("keep")
        (trusted / ".fleet-repos").symlink_to(outside, target_is_directory=True)
        candidate = MagicMock(changed=True, detail="", workspace=trusted)
        attempt = {"workspace": str(root / "worker"), "branch": "b", "starting_sha": "s0"}
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch.object(engine, "_no_change", return_value=False), \
             patch("fleet.recovery.prepare") as prepare, \
             patch("fleet.recovery.verify") as verify:
            gated = self.eng.gate(attempt, trusted, "u", SETTINGS,
                                  verify_repos=[(".fleet-repos/o__kit", "u", "integration")])
        self.assertIn("already exists", gated.reason)
        self.assertEqual((outside / "sentinel").read_text(), "keep")
        prepare.assert_not_called()
        verify.assert_not_called()


class DirectRuntimeTests(unittest.TestCase):
    """Claude and codex direct tasks run on Claude Code and OpenCode."""

    NAME = "fleet-direct-0123456789abcdef"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap, workspace_root=self.root, token="T")

    def tearDown(self):
        self.dir.cleanup()

    def launch(self, provider, **workers):
        from fleet import claude_worker, opencode_worker
        self.cap.decide.return_value = (provider, "")
        tid = self.store.create_direct("claude", "o/r", "x")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=self.NAME), \
             patch("fleet.broker_client.register", return_value="grant"), \
             patch.object(opencode_worker, "start", return_value=workers.get("opencode")) as oc, \
             patch.object(claude_worker, "start", return_value=workers.get("claude")) as cc:
            self.eng.step(self.store.thread(tid))
        return tid, oc, cc

    def test_codex_launches_a_detached_opencode_worker_and_records_its_runtime(self):
        worker = Worker(self.NAME, "http://127.0.0.1:4100", "pw", "ses_1", "opencode")
        tid, oc, _ = self.launch("codex", opencode=worker)
        self.assertEqual(oc.call_args.kwargs, {"name": self.NAME, "provider": "codex", "token": "grant",
                                              "model": launch_mod.CODEX_MODEL, "agent_id": "claude"})
        attempt = self.store.current_attempt(tid)
        self.assertEqual((self.store.thread(tid)["state"], attempt["runtime"]), ("running", "opencode-worker"))
        self.assertEqual(self.eng.worker(attempt), worker)

    def test_claude_launches_claude_code_with_a_persistent_session_directory(self):
        from fleet import claude_worker
        worker = Worker(self.NAME, claude_worker.ENDPOINT, claude_worker.KEY, "sess-1", "claude-code")
        tid, _, cc = self.launch("claude", claude=worker)
        attempt = self.store.current_attempt(tid)
        state = cc.call_args.kwargs["state"]
        self.assertEqual(state, claude_worker.state_dir(attempt["workspace"]))
        self.assertTrue(state.is_dir())
        self.assertEqual(attempt["runtime"], "claude-code")
        self.assertEqual(self.eng.worker(attempt), worker)
        self.assertEqual(self.eng._grants, {self.NAME: "grant"})

    def running(self, runtime, provider, conversation="sess-1"):
        tid = self.store.create_direct("claude", "o/r", "x")
        workspace = self.root / "ws"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, "b", str(workspace), provider)
        self.store.update_attempt(aid, container=self.NAME, endpoint="docker:logs", key="none",
                                  conversation=conversation, stage="launched", runtime=runtime)
        self.store.set_state(tid, "running")
        return tid, aid, workspace

    def tick(self, tid, status):
        from fleet import claude_worker, opencode_worker
        with patch.object(opencode_worker, "terminal_status", return_value=status), \
             patch.object(claude_worker, "terminal_status", return_value=status), \
             patch.object(claude_worker, "fetch_events", return_value=[]), \
             patch.object(opencode_worker, "fetch_events", return_value=[]), \
             patch.object(opencode_worker, "send_prompt") as send, \
             patch.object(claude_worker, "start") as resume, \
             patch("fleet.isolation.stop_worker") as stop, \
             patch("fleet.launch.stop_and_revoke") as revoke, \
             patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(tid))
        return send, resume, stop, revoke

    def test_opencode_worker_status_and_steering(self):
        from fleet import opencode_worker
        tid, aid, _ = self.running("opencode-worker", "codex", "ses_1")
        self.store.add_message(tid, "use pytest")
        send, *_ = self.tick(tid, None)
        self.assertEqual(send.call_args.args[1:3], ("use pytest", opencode_worker.prompt_model("codex")))
        self.assertEqual(self.store.messages(tid)[0]["attempt_id"], aid)
        _, _, _, revoke = self.tick(tid, "FINISHED")
        revoke.assert_called_once_with(self.NAME)
        self.assertEqual(self.store.thread(tid)["state"], "publishing")

    def test_claude_messages_wait_for_the_turn_then_resume_the_same_session(self):
        from fleet import claude_worker
        tid, aid, workspace = self.running("claude-code", "claude")
        claude_worker.ensure_state_dir(claude_worker.state_dir(workspace))
        self.eng._grants[self.NAME] = "grant"
        self.store.add_message(tid, "also add docs")
        send, resume, _, _ = self.tick(tid, None)
        send.assert_not_called()
        resume.assert_not_called()
        self.assertEqual(self.store.thread(tid)["reason"], engine.CLAUDE_QUEUED)
        self.assertEqual(len(self.store.pending_messages(tid)), 1)
        _, resume, stop, revoke = self.tick(tid, "FINISHED")
        stop.assert_called_once_with(self.NAME)
        revoke.assert_not_called()  # the grant carries over to the next turn
        self.assertEqual(resume.call_args.kwargs, {"name": self.NAME, "token": "grant",
                                                   "state": claude_worker.state_dir(workspace),
                                                   "resume": "sess-1"})
        self.assertIn("also add docs", resume.call_args.args[1])
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("running", ""))
        self.assertEqual(self.store.messages(tid)[0]["attempt_id"], aid)
        self.assertIsNone(self.store.attempt(aid)["finished_at"])

    def test_claude_without_its_grant_publishes_and_keeps_messages_for_a_follow_up(self):
        from fleet import claude_worker
        tid, aid, workspace = self.running("claude-code", "claude")
        state = claude_worker.ensure_state_dir(claude_worker.state_dir(workspace))
        self.store.add_message(tid, "also add docs")
        _, resume, _, revoke = self.tick(tid, "FINISHED")
        resume.assert_not_called()
        revoke.assert_called_once_with(self.NAME)
        self.assertEqual(self.store.thread(tid)["state"], "publishing")
        self.assertEqual(len(self.store.pending_messages(tid)), 1)
        self.assertFalse(state.exists())

    def test_cleanup_retry_does_not_resume_a_new_claude_turn(self):
        from fleet import claude_worker
        tid, aid, workspace = self.running("claude-code", "claude")
        claude_worker.ensure_state_dir(claude_worker.state_dir(workspace))
        self.eng._grants[self.NAME] = "grant"
        with patch.object(claude_worker, "terminal_status", return_value="FINISHED"), \
             patch.object(claude_worker, "fetch_events", return_value=[]), \
             patch("fleet.launch.stop_and_revoke", side_effect=launch_mod.StopFailed("docker timed out")):
            self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.attempt(aid)["status"], "FINISHED")
        self.assertIsNone(self.store.attempt(aid)["finished_at"])
        self.store.add_message(tid, "also add docs")
        _, resume, _, _ = self.tick(tid, "ERROR")
        resume.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "publishing")
        self.assertEqual(len(self.store.pending_messages(tid)), 1)

    def test_a_failed_resume_publishes_the_finished_turn(self):
        from fleet import claude_worker
        tid, _, workspace = self.running("claude-code", "claude")
        claude_worker.ensure_state_dir(claude_worker.state_dir(workspace))
        self.eng._grants[self.NAME] = "grant"
        self.store.add_message(tid, "also add docs")
        with patch.object(claude_worker, "start", side_effect=RuntimeError("docker run failed")), \
             patch.object(claude_worker, "terminal_status", return_value="FINISHED"), \
             patch.object(claude_worker, "fetch_events", return_value=[]), \
             patch("fleet.isolation.stop_worker"), patch("fleet.launch.stop_and_revoke") as revoke, \
             patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(tid))
        revoke.assert_called_once_with(self.NAME)
        self.assertEqual(self.store.thread(tid)["state"], "publishing")
        self.assertEqual(len(self.store.pending_messages(tid)), 1)
        self.assertEqual(self.eng._grants, {})


class SettingsEngineTests(unittest.TestCase):
    """Launches use the agent's engine and every attempt records the model it ran."""

    NAME = "fleet-direct-0123456789abcdef"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()

    def engine(self, cfg, runtime=None):
        return engine.Engine(self.store, cfg, self.git, self.cap, workspace_root=self.root, token="T",
                             opencode_runtime=runtime)

    def step(self, eng, contact, provider, worker=None):
        self.cap.decide.return_value = (provider, "")
        tid = self.store.create_direct(contact, "o/r", "x")
        worker = worker or Worker(self.NAME, "http://e", "k", "conv")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=self.NAME), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            eng.step(self.store.thread(tid))
        return tid, start

    def test_a_local_launch_runs_and_records_the_agents_model(self):
        tid, start = self.step(self.engine(SETTINGS_CFG), "local", "local")
        self.assertEqual(start.call_args.kwargs["engine"], LOCAL_ENGINE)
        self.assertEqual(self.store.current_attempt(tid)["model"], "qwen3-coder:30b")

    def test_without_an_agent_engine_nothing_runs_on_a_default_model(self):
        tid, start = self.step(self.engine(Config(CFG.contacts, CFG.repos, CFG.password_scrypt,
                                                  CFG.max_direct_workers)), "local", "local")
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "stalled")
        self.assertIn("no active agent local resolves for local", thread["reason"])
        self.assertIsNone(self.store.current_attempt(tid))

    def test_a_claude_launch_records_the_claude_model(self):
        from fleet import claude_worker
        worker = Worker(self.NAME, claude_worker.ENDPOINT, claude_worker.KEY, "sess-1", "claude-code")
        tid, start = self.step(self.engine(SETTINGS_CFG), "claude", "claude", worker)
        self.assertEqual(start.call_args.kwargs["engine"], CLAUDE_ENGINE)
        self.assertEqual(self.store.current_attempt(tid)["model"], "sonnet")

    def test_the_service_opencode_runtime_gets_the_model_and_endpoint(self):
        runtime = MagicMock(model="runtime-default")
        runtime.launch.return_value = RuntimeWorker(self.NAME, "http://e", "k", "ses_1")
        tid, _ = self.step(self.engine(SETTINGS_CFG, runtime), "local", "local")
        self.assertEqual(runtime.launch.call_args.kwargs,
                         {"model": "qwen3-coder:30b", "base_url": "http://mlbox:11434/v1",
                          "agent_id": "local"})
        self.assertEqual(runtime.start_turn.call_args.args[0]["model"], "qwen3-coder:30b")

    def test_every_direct_contact_plans_into_beads(self):
        eng = engine.Engine(self.store, SETTINGS_CFG, self.git, self.cap, workspace_root=self.root, token="T",
                            beads=True)
        for contact, beaded in (("local", True), ("claude", True)):
            with self.subTest(contact=contact):
                self.assertEqual(eng.beaded(self.store.thread(self.store.create_direct(contact, "o/r", "x"))), beaded)

    def running(self, runtime, provider, model):
        tid = self.store.create_direct("claude", "o/r", "x")
        workspace = self.root / f"ws-{tid}"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, "b", str(workspace), provider, model=model)
        self.store.update_attempt(aid, container=self.NAME, endpoint="docker:logs", key="none",
                                  conversation="sess-1", stage="launched", runtime=runtime)
        self.store.set_state(tid, "running")
        return tid, workspace

    def tick(self, eng, tid, status):
        from fleet import claude_worker, opencode_worker
        with patch.object(opencode_worker, "terminal_status", return_value=status), \
             patch.object(claude_worker, "terminal_status", return_value=status), \
             patch.object(claude_worker, "fetch_events", return_value=[]), \
             patch.object(opencode_worker, "fetch_events", return_value=[]), \
             patch.object(opencode_worker, "send_prompt") as send, \
             patch.object(claude_worker, "start") as resume, \
             patch("fleet.isolation.stop_worker"), patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.isolation.reclaim_candidate"):
            eng.step(self.store.thread(tid))
        return send, resume

    def test_a_steering_message_names_the_attempt_model_not_the_new_setting(self):
        eng = self.engine(SETTINGS_CFG)  # the codex agent now names a different model
        tid, _ = self.running("opencode-worker", "codex", "gpt-old")
        self.store.add_message(tid, "use pytest")
        send, _ = self.tick(eng, tid, None)
        self.assertEqual(send.call_args.args[2], {"providerID": "openai", "modelID": "gpt-old"})

    def test_a_resumed_claude_turn_keeps_the_model_it_started_with(self):
        from fleet import claude_worker
        eng = self.engine(SETTINGS_CFG)  # Claude's setting is now "sonnet"
        tid, workspace = self.running("claude-code", "claude", "opus")
        claude_worker.ensure_state_dir(claude_worker.state_dir(workspace))
        eng._grants[self.NAME] = "grant"
        self.store.add_message(tid, "also add docs")
        self.tick(eng, tid, None)
        _, resume = self.tick(eng, tid, "FINISHED")
        self.assertEqual(resume.call_args.kwargs["model"], "opus")

class AntigravityDirectTests(unittest.TestCase):
    """A direct task pinned to Antigravity runs agy with no grant, under its cap (vap-ysdr)."""

    NAME = "fleet-direct-0123456789abcdef"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("antigravity", "")
        cfg = EngineConfig((Contact("argon", "Argon", "frontier", "antigravity", ("direct",)),), ("o/r",), "x:y", 1)
        self.eng = engine.Engine(self.store, cfg, self.git, self.cap, workspace_root=self.root, token="T")

    def tearDown(self):
        self.dir.cleanup()

    def launch(self, running=0):
        from fleet import antigravity_worker
        worker = Worker(self.NAME, antigravity_worker.ENDPOINT, antigravity_worker.KEY, "sess", "antigravity")
        tid = self.store.create_direct("argon", "o/r", "x")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=self.NAME), \
             patch("fleet.antigravity.running", return_value=running), \
             patch("fleet.broker_client.register") as register, \
             patch.object(antigravity_worker, "start", return_value=worker) as start:
            self.eng.step(self.store.thread(tid))
        return tid, start, register

    def test_it_launches_agy_without_a_broker_grant(self):
        tid, start, register = self.launch()
        register.assert_not_called()
        self.assertEqual(start.call_args.kwargs["model"], "gemini-4-argon")
        attempt = self.store.current_attempt(tid)
        self.assertEqual((self.store.thread(tid)["state"], attempt["runtime"]), ("running", "antigravity"))
        self.assertEqual(self.eng.worker(attempt).runtime, "antigravity")

    def test_a_full_cap_waits_without_an_attempt(self):
        tid, start, _ = self.launch(running=1)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("queued", capacity.LOCAL_SLOT_WAIT))
        self.assertIsNone(self.store.current_attempt(tid))

    def test_losing_the_last_slot_to_another_launcher_is_a_wait(self):
        from fleet import antigravity_worker, launch
        tid = self.store.create_direct("argon", "o/r", "x")
        busy = launch.ProviderBusy("1 Antigravity worker(s) already running")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=self.NAME), \
             patch("fleet.antigravity.running", return_value=0), \
             patch("fleet.launch.stop_and_revoke", return_value=None), \
             patch.object(antigravity_worker, "start", side_effect=busy):
            self.eng.step(self.store.thread(tid))
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("queued", capacity.LOCAL_SLOT_WAIT))
        self.assertNotIn(tid, self.eng._launch_failures)  # never counted toward giving up
        with patch("fleet.launch.stop_and_revoke", return_value=None):
            aid = self.store.new_attempt(tid, "b", "/w", "antigravity")
            self.assertEqual(self.eng.abort_spawn(aid, self.NAME, busy), capacity.LOCAL_SLOT_WAIT)


    def test_a_read_only_role_runs_on_antigravity(self):
        from fleet.settings import ResolvedEngine
        resolved = ResolvedEngine("antigravity", "antigravity", "gemini-4-argon", "")
        worker = Worker(self.NAME, "docker:logs", "none", "sess", "antigravity")
        with patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.spawn(1, self.root, self.NAME, "p", "antigravity", resolved, {}, use_opencode=False,
                           read_only=True, writable=("PLAN.md",))
        self.assertEqual((start.call_args.kwargs["read_only"], start.call_args.kwargs["writable"]),
                         (True, ("PLAN.md",)))

    def test_a_publication_review_of_antigravity_work_runs_on_antigravity(self):
        from fleet.settings import ResolvedEngine
        tid = self.store.create_direct("argon", "o/r", "x")
        self.cap.decide.return_value = ("antigravity", "")
        builder = {"provider": "antigravity", "model": "gemini-4-argon", "agent": "argon"}
        with patch.object(self.eng.cfg, "engine_for", return_value=ResolvedEngine(
                "antigravity", "antigravity", "gemini-4-argon", ""), create=True), \
                patch.object(self.eng, "running_count", return_value=0), \
                patch("fleet.antigravity.running", return_value=0):
            self.assertEqual(self.eng._publication_engine(self.store.thread(tid), builder).provider, "antigravity")
    def running(self):
        tid = self.store.create_direct("argon", "o/r", "x")
        workspace = self.root / "ws"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, "b", str(workspace), "antigravity")
        self.store.update_attempt(aid, container=self.NAME, endpoint="docker:logs", key="none",
                                  conversation="sess", stage="launched", runtime="antigravity")
        self.store.set_state(tid, "running")
        return tid, aid

    def tick(self, tid, status, events=()):
        from fleet import antigravity_worker
        with patch.object(antigravity_worker, "terminal_status", return_value=status), \
             patch.object(antigravity_worker, "fetch_events", return_value=list(events)), \
             patch("fleet.isolation.stop_worker"), \
             patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.isolation.reclaim_candidate"):
            self.eng.step(self.store.thread(tid))

    def test_messages_wait_for_the_turn(self):
        tid, _ = self.running()
        self.store.add_message(tid, "also add docs")
        self.tick(tid, None)
        self.assertEqual(self.store.thread(tid)["reason"], engine.ANTIGRAVITY_QUEUED)
        self.assertEqual(len(self.store.pending_messages(tid)), 1)

    def resume_tick(self, tid, conversation="c0nv-1", start=None):
        from fleet import antigravity_worker
        with patch.object(antigravity_worker, "conversation_id", return_value=conversation), \
                patch.object(antigravity_worker, "start", side_effect=start) as started, \
                patch("fleet.launch.stop_and_revoke") as revoke:
            self.tick(tid, "FINISHED")
        return started, revoke

    def test_a_finished_turn_resumes_the_same_conversation_with_the_messages(self):
        from fleet import antigravity_worker
        tid, aid = self.running()
        state = antigravity_worker.state_dir(self.root / "ws")
        state.mkdir()
        self.store.update_attempt(aid, model="gemini-4-argon", agent="gemini")
        self.store.add_message(tid, "also add docs")
        started, revoke = self.resume_tick(tid)
        # The agent id again, so the resumed turn keeps its remote MCP servers.
        self.assertEqual(started.call_args.kwargs, {"name": self.NAME, "state": state, "resume": "c0nv-1",
                                                    "model": "gemini-4-argon", "agent_id": "gemini"})
        self.assertIn("also add docs", started.call_args.args[1])
        revoke.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("running", ""))
        self.assertEqual(self.store.messages(tid)[0]["attempt_id"], aid)
        self.assertTrue(state.is_dir())  # the conversation stays for the turn after

    def test_without_a_conversation_the_turn_publishes_and_messages_wait(self):
        from fleet import antigravity_worker
        for case, conversation, start in (("no id in the log", "", None),
                                          ("start failed", "c0nv-1", RuntimeError("docker run failed"))):
            with self.subTest(case):
                tid, aid = self.running() if case == "no id in the log" else self.running_again()
                state = antigravity_worker.state_dir(self.root / "ws")
                state.mkdir(exist_ok=True)
                self.store.add_message(tid, "also add docs")
                self.resume_tick(tid, conversation, start)
                self.assertEqual(self.store.thread(tid)["state"], "publishing")
                self.assertEqual(len(self.store.pending_messages(tid)), 1)
                self.assertFalse(state.exists())  # the stop drops the conversation

    def running_again(self):
        import shutil
        shutil.rmtree(self.root / "ws", ignore_errors=True)
        return self.running()

    def test_no_message_publishes_and_drops_the_conversation(self):
        from fleet import antigravity_worker
        tid, _ = self.running()
        state = antigravity_worker.state_dir(self.root / "ws")
        state.mkdir()
        started, _ = self.resume_tick(tid)
        started.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "publishing")
        self.assertFalse(state.exists())

    def test_a_writing_launch_keeps_a_conversation_directory(self):
        from fleet import antigravity_worker
        tid, start, _ = self.launch()
        state = start.call_args.kwargs.get("state")
        self.assertEqual(state, antigravity_worker.state_dir(start.call_args.args[0]))
        self.assertTrue(state.is_dir())

    def test_an_expired_sign_in_stalls_for_the_owner(self):
        tid, aid = self.running()
        self.tick(tid, "ERROR", [{"id": "e1", "type": "error",
                                  "error": "error: Authentication expired. Please log back in."}])
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("stalled", engine.ANTIGRAVITY_SIGN_IN))

    def test_a_capacity_error_retries_with_backoff_not_a_usage_pause(self):
        tid, aid = self.running()
        self.cap.decide.return_value = ("antigravity", "")
        now_ = self.eng.clock()
        with patch("fleet.broker_client.forget_usage") as forget:
            self.tick(tid, "ERROR", [{"id": "e1", "type": "error",
                                      "error": "AGY_ERROR: MODEL_CAPACITY_EXHAUSTED: try again later"}])
        thread, attempt = self.store.thread(tid), self.store.attempt(aid)
        self.assertEqual((thread["state"], attempt["detail"]), ("usage-wait", engine.CAPACITY_RETRY))
        self.assertIn("model capacity", thread["reason"])
        self.assertEqual(thread["usage_pauses"], 0)  # never counted toward the usage-limit stall
        delay = engine._epoch(thread["resume_at"]) - now_
        self.assertTrue(engine.CAPACITY_BACKOFF_SECONDS - 5 <= delay <= engine.CAPACITY_BACKOFF_SECONDS + 5, delay)
        forget.assert_not_called()  # usage is untouched by Google's capacity

    def test_capacity_retries_back_off_and_then_fail(self):
        delays = [self.eng._capacity_delay(n) for n in range(engine.CAPACITY_RETRY_LIMIT)]
        self.assertEqual(delays, sorted(delays))
        self.assertLessEqual(delays[-1], engine.CAPACITY_BACKOFF_MAX)
        self.assertIsNone(self.eng._capacity_delay(engine.CAPACITY_RETRY_LIMIT))

    def test_a_quota_error_drops_the_brokers_cached_usage(self):
        tid, aid = self.running()
        self.cap.decide.return_value = (None, "antigravity at quota 100% (gate 70%)")
        self.cap._blocked_until = None
        with patch("fleet.broker_client.forget_usage") as forget:
            self.tick(tid, "ERROR", [{"id": "e1", "type": "error",
                                      "error": "AGY_ERROR: individual quota reached"}])
        forget.assert_called_once_with("antigravity")
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")

    def test_a_quota_error_pauses_for_usage(self):
        tid, aid = self.running()
        self.cap.decide.return_value = (None, "antigravity at quota 100% (gate 70%)")
        self.cap._blocked_until = None
        self.tick(tid, "ERROR", [{"id": "e1", "type": "error",
                                  "error": "AGY_ERROR: RESOURCE_EXHAUSTED: individual quota reached"}])
        self.assertEqual(self.store.thread(tid)["state"], "usage-wait")
        self.assertEqual(self.store.attempt(aid)["status"], "usage-wait")


class TranscriptSaveOnStopTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name) / "workspaces"
        self.root.mkdir()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.eng = engine.Engine(self.store, CFG, MagicMock(), MagicMock(),
                                 workspace_root=self.root, token="SECRET_GITEA")

    def tearDown(self):
        self.dir.cleanup()

    def test_stop_attempt_saves_transcript_with_secrets_before_stopping(self):
        from fleet import worker_transcript
        tid = self.store.create_direct("claude", "o/r", "work")
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(self.root / "w"), "claude", runtime="claude-code")
        self.store.update_attempt(aid, container="fleet-direct-abc")
        attempt = self.store.attempt(aid)
        self.eng._grants["fleet-direct-abc"] = "BROKER_TOK"
        order = []
        with patch.object(worker_transcript, "save", side_effect=lambda *a, **kw: order.append(("save", a, kw))) as save, \
             patch("fleet.launch.stop_and_revoke", side_effect=lambda name: order.append(("stop", name)) or {}):
            self.eng._stop_attempt(attempt)
        self.assertEqual([o[0] for o in order], ["save", "stop"])
        save.assert_called_once()
        self.assertEqual(save.call_args.args, (self.root.parent / worker_transcript.DIRECTORY, "fleet-direct-abc"))
        self.assertEqual(save.call_args.kwargs["secrets"], ("SECRET_GITEA", "BROKER_TOK"))

    def test_transcript_save_failure_is_logged_and_does_not_block_stop(self):
        from fleet import worker_transcript
        tid = self.store.create_direct("claude", "o/r", "work")
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(self.root / "w"), "claude", runtime="claude-code")
        self.store.update_attempt(aid, container="fleet-direct-abc")
        attempt = self.store.attempt(aid)
        with patch.object(worker_transcript, "save", side_effect=OSError("disk full")), \
             patch("fleet.launch.stop_and_revoke", return_value={}) as stop:
            self.eng._stop_attempt(attempt)
        stop.assert_called_once_with("fleet-direct-abc")

