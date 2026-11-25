"""Managed help admission and the real direct worker state path."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation
from fleet.isolation import Worker
from fleet.settings import ResolvedEngine
from vapula import capacity, engine, server
from vapula.config import Contact, CoordinationConfig, CoordinationPrincipal
from vapula.store import Store, now
from settings_fixture import EngineConfig


TOKEN = "managed-help-principal-token"
LOCAL = Contact("local", "Local", "local", None, ("direct",), max_concurrent=1)
FRONTIER = Contact("claude", "Claude", "frontier", "claude", ("direct",))


class HelpConfig(EngineConfig):
    def engine_for(self, contact_id, provider):
        if (contact_id, provider) == ("local", "local"):
            return ResolvedEngine("opencode", "local", "local-test", "http://model:8787/v1")
        if (contact_id, provider) == ("claude", "claude"):
            return ResolvedEngine("claude-code", "claude", "sonnet")
        return None


class ManagedHelpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "state.db")
        self.addCleanup(self.store.close)
        self.clock = [1000.0]
        self.slots = [{"is_processing": False}]
        self.broker = {"claude": {"state": "ok", "window": {"five_hour": 1, "seven_day": 1}}}
        self.cap = capacity.Capacity(status=lambda: self.broker,
                                     slots=lambda model, endpoint: self.slots)
        principal = CoordinationPrincipal("agent", hashlib.sha256(TOKEN.encode()).hexdigest(),
                                          ("owner/*",), ("register", "discover", "spawn:request"),
                                          ("local", "claude"))
        self.cfg = HelpConfig((LOCAL, FRONTIER), ("owner/project",), "x:y", 1,
                              coordination=CoordinationConfig(True, 10, 30, (principal,)))
        self.git = MagicMock()
        self.git.settings.return_value = {"integration_branch": "integration", "verify_command": "true",
                                          "broker_budget": 10, "broker_deadline_seconds": 60}
        self.git.clone_url.return_value = "https://git/owner/project.git"
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap,
                                 workspace_root=Path(self.tmp.name), token="secret",
                                 clock=lambda: self.clock[0])
        self.eng.team.tick = MagicMock()
        self.app = server.App(self.cfg, self.store, self.eng, wake=threading.Event(), ui_dir=None,
                              can_write=lambda repo: True, resolve_coord_repo=lambda repo: repo,
                              coord_clock=lambda: self.clock[0])
        status, session = self.call("POST", "/api/v1/coordination/sessions", TOKEN,
                                    {"schemaVersion": 1, "instanceId": "test", "runtime": "opencode",
                                     "repository": "owner/project"})
        self.assertEqual(status, 201)
        self.session_token = session["sessionToken"]

    def call(self, method, path, token=None, body=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        status, _, raw = self.app.handle(method, path, headers,
                                          json.dumps(body).encode() if body is not None else b"")
        return status, json.loads(raw)

    def help(self, ref, contact="local", task="Explain the parser"):
        return self.call("POST", "/api/v1/coordination/help", self.session_token,
                         {"contact": contact, "task": task, "clientRef": ref})

    def test_two_concurrent_requests_one_slot_and_idempotent_retry(self):
        start = threading.Barrier(3)
        results = []

        def request(ref):
            start.wait()
            results.append(self.help(ref))

        threads = [threading.Thread(target=request, args=(f"request-{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        start.wait()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(status for status, _ in results), [201, 409])
        accepted = next(body for status, body in results if status == 201)
        rejected = next(body for status, body in results if status == 409)
        self.assertIn(rejected["code"], ("WORKER_LIMIT", "LOCAL_BUSY"))
        self.assertEqual(len(self.store.open_direct()), 1)
        ref = accepted["job"]["client_ref"]
        self.assertEqual(self.help(ref), (200, {**accepted, "created": False}))
        self.assertEqual(self.help(ref, task="different")[1]["code"], "CLIENT_REF_CONFLICT")

    def test_help_worker_capacity_reservations_are_per_agent(self):
        self.assertEqual(self.help("local-first")[0], 201)
        self.assertEqual(self.help("local-second")[1]["code"], "WORKER_LIMIT")
        self.assertEqual(self.help("claude-first", contact="claude")[0], 201)

    def test_capacity_and_repository_refusals_create_no_job(self):
        self.slots[0]["is_processing"] = True
        self.assertEqual(self.help("busy")[1]["code"], "LOCAL_BUSY")
        self.slots = None
        self.assertEqual(self.help("unknown")[1]["code"], "LOCAL_HEALTH_UNKNOWN")
        self.broker = {"claude": {"state": "ok", "window": {"five_hour": 99, "seven_day": 1}}}
        self.assertEqual(self.help("exhausted", contact="claude")[1]["code"], "FRONTIER_UNAVAILABLE")
        from fleet import broker_client
        self.cap._status = lambda: (_ for _ in ()).throw(broker_client.BrokerUnavailable("down"))
        self.assertEqual(self.help("offline", contact="claude")[1]["code"], "BROKER_UNAVAILABLE")
        self.app.can_write = lambda repo: False
        self.assertEqual(self.help("forbidden")[1]["code"], "REPOSITORY_UNAVAILABLE")
        self.assertEqual(self.store.open_direct(), [])

    def test_api_job_runs_worker_returns_answer_without_publishing(self):
        status, accepted = self.help("answer-1")
        self.assertEqual(status, 201)
        tid = accepted["job"]["id"]
        worker = Worker("fleet-direct-0123456789abcdef", "http://worker", "key", "conversation")
        with patch("fleet.recovery.prepare", return_value=(Path(self.tmp.name) / "checkout", "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as launch:
            self.eng.tick()
        self.assertEqual(self.store.thread(tid)["state"], "running")
        self.assertIn("Do not edit files", launch.call_args.args[1])
        self.assertTrue(launch.call_args.kwargs["read_only"])
        attempt = self.store.current_attempt(tid)
        self.store.add_events(tid, [{"id": "answer-token", "type": "token", "content": "Parser is in parser.py:12."}])
        self.store.update_attempt(attempt["id"], status="FINISHED", finished_at=now())
        self.eng.tick()
        self.eng.tick()
        status, result = self.call("GET", f"/api/v1/coordination/help/{tid}", self.session_token)
        self.assertEqual((status, result["job"]["state"], result["answer"]),
                         (200, "merged", "Parser is in parser.py:12."))
        self.assertIsNotNone(self.store.coordination_help_reservation(tid)["released_at"])
        self.git.open_pull.assert_not_called()

    def test_expired_reservation_fails_queued_job_and_releases_on_recovery(self):
        status, accepted = self.help("expires")
        self.assertEqual(status, 201)
        tid = accepted["job"]["id"]
        self.clock[0] += 121
        self.store.coordination_help_reconcile(clock=lambda: self.clock[0])
        self.assertEqual(self.store.thread(tid)["state"], "failed")
        self.assertIsNotNone(self.store.coordination_help_reservation(tid)["released_at"])
        status, session = self.call("POST", "/api/v1/coordination/sessions", TOKEN,
                                    {"schemaVersion": 1, "instanceId": "test", "runtime": "opencode",
                                     "repository": "owner/project"})
        self.assertEqual(status, 201)
        self.session_token = session["sessionToken"]
        self.assertEqual(self.help("expires")[0], 200)
        self.assertEqual(len(self.store.open_direct()), 0)

    def test_worker_launch_failure_releases_reservation(self):
        status, accepted = self.help("cannot-launch")
        self.assertEqual(status, 201)
        tid = accepted["job"]["id"]
        with patch("fleet.recovery.prepare", side_effect=RuntimeError("clone unavailable")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.stop_and_revoke"):
            self.eng.tick()
        self.assertEqual(self.store.thread(tid)["state"], "failed")
        self.assertIsNotNone(self.store.coordination_help_reservation(tid)["released_at"])
        self.assertEqual(self.help("new-request")[0], 201)

    def test_reconciliation_releases_reservation_for_done_job(self):
        status, accepted = self.help("owner-handoff")
        self.assertEqual(status, 201)
        tid = accepted["job"]["id"]
        # Simulate a saved terminal row whose reservation was never released.
        self.store._touch(tid, "state = ?", ("done",))
        self.assertIsNone(self.store.coordination_help_reservation(tid)["released_at"])
        self.store.coordination_help_reconcile(clock=lambda: self.clock[0])
        self.assertEqual(self.store.coordination_help_reservation(tid)["released_at"], self.clock[0])
        self.assertEqual(self.help("new-request")[0], 201)

    def test_running_helper_keeps_local_slot_reserved_even_while_model_is_idle(self):
        self.cfg = replace(self.cfg, contacts=(replace(LOCAL, max_concurrent=2), FRONTIER))
        self.app.cfg = self.eng.cfg = self.cfg
        status, accepted = self.help("first")
        self.assertEqual(status, 201)
        worker = Worker("fleet-direct-0123456789abcdef", "http://worker", "key", "conversation")
        with patch("fleet.recovery.prepare", return_value=(Path(self.tmp.name) / "checkout", "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")):
            self.eng.tick()
        self.assertEqual(self.store.thread(accepted["job"]["id"])["state"], "running")
        self.assertFalse(self.slots[0]["is_processing"])
        self.assertEqual(self.help("second")[1]["code"], "LOCAL_BUSY")
        self.assertEqual(len(self.store.open_direct()), 1)

    def test_worker_error_fails_help_and_frees_reservation(self):
        status, accepted = self.help("first")
        self.assertEqual(status, 201)
        tid = accepted["job"]["id"]
        worker = Worker("fleet-direct-0123456789abcdef", "http://worker", "key", "conversation")
        with patch("fleet.recovery.prepare", return_value=(Path(self.tmp.name) / "checkout", "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")):
            self.eng.tick()
        with patch.object(self.eng, "worker_status", return_value="ERROR"), \
             patch.object(self.eng, "_cache_final_events"), \
             patch.object(self.eng, "_stop_attempt"), \
             patch("fleet.isolation.reclaim_candidate") as reclaim, \
             patch("vapula.engine.screenshots.read", return_value=None):
            self.eng.tick()
        reclaim.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "failed")
        self.assertIsNotNone(self.store.coordination_help_reservation(tid)["released_at"])
        self.assertEqual(self.help("second")[0], 201)

    def test_claude_helper_never_resumes_with_write_permissions(self):
        status, accepted = self.help("claude-help", contact="claude")
        self.assertEqual(status, 201)
        tid = accepted["job"]["id"]
        worker = Worker("fleet-direct-0123456789abcdef", "http://worker", "key", "conversation",
                        isolation.CLAUDE_CODE)
        with patch("fleet.recovery.prepare", return_value=(Path(self.tmp.name) / "checkout", "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as launch:
            self.eng.tick()
        self.assertTrue(launch.call_args.kwargs["read_only"])
        attempt = self.store.current_attempt(tid)
        from fleet import claude_worker
        claude_worker.state_dir(attempt["workspace"]).mkdir(parents=True, exist_ok=True)
        self.eng._grants[worker.container] = "grant"
        self.store.add_message(tid, "Please also check the docs")
        with patch.object(self.eng, "worker_status", return_value="FINISHED"), \
             patch.object(self.eng, "_cache_final_events"), \
             patch.object(self.eng, "_stop_attempt"), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.isolation.stop_worker"), \
             patch("vapula.engine.screenshots.read", return_value=None), \
             patch("fleet.claude_worker.start") as resume:
            self.eng.tick()
        resume.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "publishing")


if __name__ == "__main__":
    unittest.main()
