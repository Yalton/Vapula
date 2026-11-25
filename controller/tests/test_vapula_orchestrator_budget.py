"""Controller tests for the orchestrator daily brake and usage-out rerouting (vap-b526.3)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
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
        self.now = [1_795_500_000.0]

    def _cfg(self, cap=20, tz="America/Chicago") -> Config:
        return Config(
            (Contact("local", "Local", "local", None, ("direct",)),
             Contact("claude", "Claude", "frontier", "claude", ("direct",))),
            ("yalt/*",),
            config.hash_password("pw"),
            2,
            orchestrator=OrchestratorConfig(daily_cap=cap, timezone=tz),
        )

    def test_config_defaults_to_20_per_day_in_chicago_and_validates_overrides(self):
        cfg_path = self.root / "config.json"
        base = {
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
            "password_scrypt": config.hash_password("pw"),
        }
        cfg_path.write_text(json.dumps(base))
        default_orch = config.load(cfg_path).orchestrator
        self.assertEqual(default_orch.daily_cap, 20)
        self.assertEqual(default_orch.timezone, "America/Chicago")

        cfg_path.write_text(json.dumps({**base, "orchestrator": {"daily_cap": 10, "timezone": "UTC"}}))
        custom = config.load(cfg_path).orchestrator
        self.assertEqual((custom.daily_cap, custom.timezone), (10, "UTC"))

        for bad in ({"daily_cap": -1}, {"daily_cap": True}, {"daily_cap": "20"},
                    {"daily_cap": None}, {"timezone": "Not/A_Zone"},
                    {"unknown_key": 1}, "not-an-object"):
            with self.subTest(bad=bad):
                cfg_path.write_text(json.dumps({**base, "orchestrator": bad}))
                with self.assertRaises(config.ConfigError):
                    config.load(cfg_path)

    def test_default_20_cap_allows_without_asking_owner_then_waits_until_next_day(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(), clock=lambda: self.now[0])
        # Missing or empty attempt is refused so re-prompts cannot silently collapse into one slot.
        with self.assertRaises(TypeError):
            budget.check_and_reserve("work-0", kind="reprompt")  # type: ignore[call-arg]
        with self.assertRaises(ValueError):
            budget.check_and_reserve("work-0", attempt="   ", kind="reprompt")

        # Mix of frontier job starts and live-session re-prompts counts toward the 20/day brake.
        for i in range(20):
            kind = "reprompt" if i % 2 else "job_start"
            dec = budget.check_and_reserve(
                f"work-{i}", attempt=f"att-{i}", kind=kind, budget_class="frontier", target=f"agent-{i}"
            )
            self.assertTrue(dec.allowed, f"expected slot {i + 1} of 20 to be allowed")
            self.assertEqual((dec.used, dec.cap), (i + 1, 20))

        # 21st frontier action is refused with a clear reason and NO Inbox ask is queued.
        over = budget.check_and_reserve(
            "work-over", attempt="att-21", kind="job_start", budget_class="frontier", target="claude"
        )
        self.assertFalse(over.allowed)
        self.assertIn("20/20", over.reason)
        self.assertIn("next day", over.reason)
        self.assertEqual((over.used, over.cap), (20, 20))
        self.assertEqual(self.store.approvals_for_owner()["open"], [])

        # Local work is never blocked by the frontier brake.
        self.assertTrue(budget.check_and_reserve("work-local", attempt="att-local", budget_class="local").allowed)

        # Next day resets the counter.
        self.now[0] += 86400
        fresh = budget.check_and_reserve("work-next-day", attempt="att-1", kind="job_start", budget_class="frontier")
        self.assertTrue(fresh.allowed)
        self.assertEqual(fresh.used, 1)

    def test_idempotent_per_attempt_counts_each_reprompt_and_releases_on_own_day(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(2), clock=lambda: self.now[0])
        r1 = budget.check_and_reserve("work-x", kind="reprompt", attempt="1", budget_class="frontier")
        r1_dup = budget.check_and_reserve("work-x", kind="reprompt", attempt="1", budget_class="frontier")
        r2 = budget.check_and_reserve("work-x", kind="reprompt", attempt="2", budget_class="frontier")
        r3 = budget.check_and_reserve("work-x", kind="reprompt", attempt="3", budget_class="frontier")
        self.assertTrue(r1.allowed and r1_dup.allowed and r2.allowed)
        self.assertEqual(r1_dup.used, 1)  # idempotent retry of attempt "1"
        self.assertFalse(r3.allowed)
        self.assertEqual(budget.used_today(), 2)

        # Advancing clock past midnight and releasing attempt "2" still releases its own recorded day.
        orig_day = r2.day
        self.now[0] += 86400
        self.assertNotEqual(budget.day_key(), orig_day)
        self.assertTrue(budget.release("work-x", kind="reprompt", attempt="2"))
        self.assertEqual(budget.used_today(at=self.now[0] - 86400), 1)

    def test_day_boundary_uses_configured_timezone(self):
        # 2026-11-25 04:30 UTC is still 2026-11-24 22:30 CST in America/Chicago.
        ts_cst_prev_day = datetime(2026, 11, 25, 4, 30, tzinfo=timezone.utc).timestamp()
        budget_cst = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(20), clock=lambda: ts_cst_prev_day)
        self.assertEqual(budget_cst.day_key(), "2026-11-24")
        budget_utc = orchestrator_budget.OrchestratorBudget(
            self.store, self._cfg(20, tz="UTC"), clock=lambda: ts_cst_prev_day
        )
        self.assertEqual(budget_utc.day_key(), "2026-11-25")

    def test_usage_out_live_session_is_marked_unavailable_and_work_reroutes_to_fleet(self):
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(20), clock=lambda: self.now[0])
        self.assertTrue(budget.is_session_available("agy-1"))
        self.assertEqual(budget.route_work("work-a", "agy-1").destination, "session")

        budget.mark_session_usage_out("agy-1", duration_seconds=7200, reason="Antigravity usage exhausted")
        self.assertFalse(budget.is_session_available("agy-1"))
        rerouted = budget.route_work("work-a", "agy-1")
        self.assertEqual(rerouted.destination, "fleet")
        self.assertIsNone(rerouted.session_id)
        self.assertIn("out of usage", rerouted.reason)

        self.now[0] += 7201
        self.assertTrue(budget.is_session_available("agy-1"))
        self.assertEqual(budget.route_work("work-a", "agy-1").destination, "session")


if __name__ == "__main__":
    unittest.main()
