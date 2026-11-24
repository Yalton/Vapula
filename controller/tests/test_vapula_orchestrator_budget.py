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
        self.assertEqual(config.load(cfg_path).orchestrator.daily_frontier_cap, 10)

        for bad in ({"daily_frontier_cap": -1}, {"daily_frontier_cap": True},
                    {"daily_frontier_cap": "10"}, {"unknown_key": 1}, "not-an-object"):
            with self.subTest(bad=bad):
                cfg_path.write_text(json.dumps({**base, "orchestrator": bad}))
                with self.assertRaises(config.ConfigError):
                    config.load(cfg_path)

    def test_unset_cap_asks_owner_via_inbox_for_every_frontier_start_but_allows_local(self):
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
        self.assertEqual(inbox[0]["id"], frontier.approval_batch_id)
        self.assertIn("work-1", inbox[0]["items"][0]["title"])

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
