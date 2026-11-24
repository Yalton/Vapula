"""Controller tests for the orchestrator daily frontier budget and usage-out rerouting (vap-b526.3)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vapula import config, orchestrator_budget
from vapula.config import Config, Contact, OrchestratorConfig
from vapula.store import Store


class OrchestratorBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vapula.db")
        self.now = [1_795_500_000.0]  # fixed epoch for deterministic day boundaries

    def _cfg(self, cap=None) -> Config:
        return Config(
            (Contact("local", "Local", "local", None, ("direct",)),
             Contact("claude", "Claude", "frontier", "claude", ("direct",))),
            ("yalt/*",),
            config.hash_password("pw"),
            2,
            orchestrator=OrchestratorConfig(daily_frontier_cap=cap),
        )

    def test_config_loads_owner_set_daily_frontier_cap_and_defaults_to_none(self):
        cfg_path = self.root / "config.json"
        base = {
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
            "password_scrypt": config.hash_password("pw"),
        }
        cfg_path.write_text(json.dumps(base))
        self.assertIsNone(config.load(cfg_path).orchestrator.daily_frontier_cap)

        cfg_path.write_text(json.dumps({**base, "orchestrator": {"daily_frontier_cap": 10}}))
        loaded = config.load(cfg_path).orchestrator
        self.assertEqual(loaded.daily_frontier_cap, 10)
        self.assertEqual(loaded.timezone, "America/Chicago")

        cfg_path.write_text(json.dumps({**base, "orchestrator": {"daily_frontier_cap": 10, "timezone": "UTC"}}))
        self.assertEqual(config.load(cfg_path).orchestrator.timezone, "UTC")

        for bad in ({"daily_frontier_cap": -1}, {"daily_frontier_cap": True},
                    {"daily_frontier_cap": "10"}, {"timezone": "Not/A_Zone"},
                    {"unknown_key": 1}, "not-an-object"):
            with self.subTest(bad=bad):
                cfg_path.write_text(json.dumps({**base, "orchestrator": bad}))
                with self.assertRaises(config.ConfigError):
                    config.load(cfg_path)

    def test_unset_cap_asks_owner_and_consumes_approved_one_shot_grant(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(None), clock=lambda: self.now[0])
        local = budget.check_and_reserve("work-local", budget_class="local", repo="example-owner/example-repo")
        self.assertTrue(local.allowed)
        self.assertIsNone(local.approval_batch_id)

        frontier = budget.check_and_reserve("work-1", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        self.assertFalse(frontier.allowed)
        self.assertEqual(frontier.reason, "daily frontier budget requires owner approval")
        self.assertIsNotNone(frontier.approval_batch_id)

        # Idempotent retry reuses the same Inbox batch.
        retry = budget.check_and_reserve("work-1", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        self.assertEqual(retry.approval_batch_id, frontier.approval_batch_id)

        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        item_id = inbox[0]["items"][0]["id"]
        self.assertIn("work-1", inbox[0]["items"][0]["title"])

        # Owner answers allow_once -> next check_and_reserve consumes the one-shot grant and allows!
        self.store.approval_answer(item_id, answer="allow_once", note="", at=self.now[0])
        granted = budget.check_and_reserve("work-1", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        self.assertTrue(granted.allowed)
        self.assertEqual(granted.approval_batch_id, frontier.approval_batch_id)

        # Failed launch calls release() -> restores the one-shot grant so retry succeeds!
        self.assertTrue(budget.release("work-1", kind="job_start", day=granted.day))
        self.assertEqual(budget.used_today(), 0)
        retried_after_release = budget.check_and_reserve("work-1", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        self.assertTrue(retried_after_release.allowed)
        self.assertEqual(retried_after_release.approval_batch_id, frontier.approval_batch_id)

        # Different long work_ids with identical 70-char prefixes get distinct hashed client_refs.
        prefix = "mission.very.long.prefix." + "x" * 60
        b1 = budget.check_and_reserve(prefix + "-a", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        b2 = budget.check_and_reserve(prefix + "-b", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        self.assertNotEqual(b1.approval_batch_id, b2.approval_batch_id)

    def test_reprompts_for_same_work_id_count_each_attempt_and_release_uses_own_day(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(2), clock=lambda: self.now[0])
        r1 = budget.check_and_reserve("work-x", kind="reprompt", attempt="1", budget_class="frontier")
        r2 = budget.check_and_reserve("work-x", kind="reprompt", attempt="2", budget_class="frontier")
        r3 = budget.check_and_reserve("work-x", kind="reprompt", attempt="3", budget_class="frontier")
        self.assertTrue(r1.allowed and r2.allowed)
        self.assertFalse(r3.allowed)
        self.assertEqual(r3.reason, "daily frontier budget reached")
        self.assertEqual(budget.used_today(), 2)

        # Advancing clock past midnight and releasing attempt "2" still releases its own recorded day!
        orig_day = r2.day
        self.now[0] += 86400
        self.assertNotEqual(budget.day_key(), orig_day)
        self.assertTrue(budget.release("work-x", kind="reprompt", attempt="2"))
        self.assertEqual(budget.used_today(at=self.now[0] - 86400), 1)

    def test_reservations_are_idempotent_releasable_and_approval_error_denies_cleanly(self):
        from unittest.mock import patch
        from vapula import approvals
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(1), clock=lambda: self.now[0])
        first = budget.check_and_reserve("work-a", kind="job_start", budget_class="frontier")
        again = budget.check_and_reserve("work-a", kind="job_start", budget_class="frontier")
        self.assertTrue(first.allowed)
        self.assertTrue(again.allowed)
        self.assertEqual(again.used, 1)  # idempotent, not double-counted

        # Releasing on a failed start frees the slot for another work_id.
        self.assertTrue(budget.release("work-a", kind="job_start"))
        self.assertEqual(budget.used_today(), 0)
        other = budget.check_and_reserve("work-b", kind="job_start", budget_class="frontier")
        self.assertTrue(other.allowed)
        self.assertEqual(other.used, 1)

        # ApprovalError (e.g. 50 open batches) turns into a clean deny with reason, never escaping.
        with patch.object(self.store, "approval_create", side_effect=approvals.ApprovalError("too many batches")):
            denied = budget.check_and_reserve("work-c", kind="job_start", budget_class="frontier")
        self.assertFalse(denied.allowed)
        self.assertIsNone(denied.approval_batch_id)
        self.assertIn("too many batches", denied.reason)

    def test_day_boundary_uses_configured_timezone(self):
        from datetime import datetime, timezone
        # 2026-11-25 04:30 UTC is still 2026-11-24 22:30 CST in America/Chicago!
        ts_cst_prev_day = datetime(2026, 11, 25, 4, 30, tzinfo=timezone.utc).timestamp()
        budget_cst = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(10), clock=lambda: ts_cst_prev_day)
        self.assertEqual(budget_cst.day_key(), "2026-11-24")
        cfg_utc = Config(
            (Contact("local", "Local", "local", None, ("direct",)),),
            ("yalt/*",), config.hash_password("pw"), 2,
            orchestrator=OrchestratorConfig(daily_frontier_cap=10, timezone="UTC"),
        )
        budget_utc = orchestrator_budget.OrchestratorBudget(self.store, cfg_utc, clock=lambda: ts_cst_prev_day)
        self.assertEqual(budget_utc.day_key(), "2026-11-25")

    def test_cap_reached_blocks_and_queues_inbox_ask_then_resets_next_day(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(10), clock=lambda: self.now[0])
        # Mix of frontier job starts and live-session re-prompts counts toward the 10/day cap.
        for i in range(10):
            kind = "reprompt" if i % 2 else "job_start"
            dec = budget.check_and_reserve(f"work-{i}", kind=kind, budget_class="frontier",
                                           repo="example-owner/example-repo", target=f"agent-{i}")
            self.assertTrue(dec.allowed, f"expected slot {i + 1} of 10 to be allowed")
            self.assertEqual((dec.used, dec.cap), (i + 1, 10))

        # 11th frontier action is blocked and asks the owner via Inbox.
        over = budget.check_and_reserve("work-over", kind="job_start", budget_class="frontier",
                                        repo="example-owner/example-repo", target="claude")
        self.assertFalse(over.allowed)
        self.assertEqual(over.reason, "daily frontier budget reached")
        self.assertEqual((over.used, over.cap), (10, 10))
        self.assertIsNotNone(over.approval_batch_id)
        inbox = self.store.approvals_for_owner()["open"]
        self.assertEqual(len(inbox), 1)
        self.assertIn("10/10", inbox[0]["items"][0]["title"])

        # Local work is still allowed even when the frontier cap is reached.
        self.assertTrue(budget.check_and_reserve("work-local", budget_class="local").allowed)

        # Next day resets the counter.
        self.now[0] += 86400
        fresh = budget.check_and_reserve("work-next-day", kind="job_start", budget_class="frontier", repo="example-owner/example-repo")
        self.assertTrue(fresh.allowed)
        self.assertEqual(fresh.used, 1)

    def test_usage_out_live_session_is_marked_unavailable_and_work_reroutes_to_fleet(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(10), clock=lambda: self.now[0])
        self.assertTrue(budget.is_session_available("agy-1"))
        self.assertEqual(budget.route_work("work-a", "agy-1").destination, "session")

        # Session runs out of usage for 2 hours -> marked unavailable, rerouted to fleet (never re-prompted).
        budget.mark_session_usage_out("agy-1", duration_seconds=7200, reason="Antigravity usage exhausted")
        self.assertFalse(budget.is_session_available("agy-1"))
        rerouted = budget.route_work("work-a", "agy-1")
        self.assertEqual(rerouted.destination, "fleet")
        self.assertIsNone(rerouted.session_id)
        self.assertIn("out of usage", rerouted.reason)

        # After the 2-hour reset window passes, the session is available again.
        self.now[0] += 7201
        self.assertTrue(budget.is_session_available("agy-1"))
        self.assertEqual(budget.route_work("work-a", "agy-1").destination, "session")


if __name__ == "__main__":
    unittest.main()
