"""Controller tests for the orchestrator daily brake and usage-out rerouting (vap-b526.3)."""

from __future__ import annotations

import dataclasses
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
            ("acme/*",),
            config.hash_password("pw"),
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

    def test_config_max_daily_weekly_pct_defaults_and_validates(self):
        cfg_path = self.root / "config.json"
        base = {
            "contacts": [{"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["direct"]}],
            "repos": ["acme/demo"],
            "password_scrypt": config.hash_password("pw"),
        }
        cfg_path.write_text(json.dumps(base))
        self.assertEqual(config.load(cfg_path).orchestrator.max_daily_weekly_pct, 7.5)
        cfg_path.write_text(json.dumps({**base, "orchestrator": {"max_daily_weekly_pct": 10}}))
        self.assertEqual(config.load(cfg_path).orchestrator.max_daily_weekly_pct, 10.0)
        for bad in (0, -2.5, 100.5, True, "7.5", None):
            cfg_path.write_text(json.dumps({**base, "orchestrator": {"max_daily_weekly_pct": bad}}))
            with self.assertRaises(config.ConfigError, msg=f"accepted {bad!r}"):
                config.load(cfg_path)

    def test_daily_weekly_slice_gates_provider_and_resets_next_day(self):
        """vap-9tdg: gate unattended orchestrator frontier spend at max_daily_weekly_pct per day."""
        windows = {"claude": 40.0, "codex": 20.0, "antigravity": 10.0}

        def fake_status():
            return {p: {"state": "ok", "window": {"seven_day": v}} for p, v in windows.items()}

        cfg = dataclasses.replace(self._cfg(20), orchestrator=OrchestratorConfig(
            daily_cap=20, timezone="America/Chicago", max_daily_weekly_pct=7.5))
        budget = orchestrator_budget.OrchestratorBudget(
            self.store, cfg, clock=lambda: self.now[0], status=fake_status,
        )
        # First call snapshots baseline at 40.0% -> burned=0.0%, allowed.
        d1 = budget.check_and_reserve("w1", attempt="a1", provider="claude")
        self.assertTrue(d1.allowed)
        self.assertEqual(d1.provider, "claude")
        # Burn 5.0% -> still under 7.5%, allowed.
        windows["claude"] = 45.0
        d2 = budget.check_and_reserve("w2", attempt="a1", provider="claude")
        self.assertTrue(d2.allowed)
        # Burn 7.5% -> reached daily slice, refused.
        windows["claude"] = 47.5
        d3 = budget.check_and_reserve("w3", attempt="a1", provider="claude")
        self.assertFalse(d3.allowed)
        self.assertIn("7.5%/7.5%", d3.reason)
        # Next America/Chicago day snapshots fresh baseline at 47.5% -> allowed again.
        self.now[0] += 86400
        d4 = budget.check_and_reserve("w3", attempt="a2", provider="claude")
        self.assertTrue(d4.allowed)

    def test_midday_weekly_window_reset_rebaselines_to_zero(self):
        """vap-9tdg: a mid-day 7d window reset re-baselines to 0% cleanly."""
        windows = {"claude": 55.0, "codex": 10.0, "antigravity": 0.0}

        def fake_status():
            return {p: {"state": "ok", "window": {"seven_day": v}} for p, v in windows.items()}

        cfg = dataclasses.replace(self._cfg(20), orchestrator=OrchestratorConfig(
            daily_cap=20, timezone="America/Chicago", max_daily_weekly_pct=7.5))
        budget = orchestrator_budget.OrchestratorBudget(
            self.store, cfg, clock=lambda: self.now[0], status=fake_status,
        )
        s0 = budget.provider_slice("claude")
        self.assertEqual((s0.baseline_pct, s0.burned_pct, s0.remaining_pct), (55.0, 0.0, 7.5))
        windows["claude"] = 58.0
        s1 = budget.provider_slice("claude")
        self.assertEqual((s1.baseline_pct, s1.burned_pct, s1.remaining_pct), (55.0, 3.0, 4.5))
        # Mid-day 7d window reset: utilization drops from 58% to 2.0% -> re-baseline to 0.0%.
        windows["claude"] = 2.0
        s2 = budget.provider_slice("claude")
        self.assertTrue(s2.available)
        self.assertEqual((s2.baseline_pct, s2.burned_pct, s2.remaining_pct), (0.0, 2.0, 5.5))
        # Burning up to 7.5% post-reset still triggers the daily slice gate.
        windows["claude"] = 7.5
        s3 = budget.provider_slice("claude")
        self.assertFalse(s3.available)
        self.assertEqual((s3.baseline_pct, s3.burned_pct, s3.remaining_pct), (0.0, 7.5, 0.0))

    def test_umbrella_frontier_routes_to_provider_with_slice_room_and_pauses_when_all_full(self):
        """vap-9tdg + vap-5x9m: umbrella Frontier/Nova picks highest headroom across claude/codex/antigravity and respects 7.5%/day slice."""
        windows = {
            "claude": {"seven_day": 30.0},
            "codex": {"seven_day": 30.0},
            "antigravity": {"quota": 20.0},
        }

        def fake_status():
            return {p: {"state": "ok", "window": dict(w)} for p, w in windows.items()}

        cfg = dataclasses.replace(self._cfg(20), orchestrator=OrchestratorConfig(
            daily_cap=20, timezone="America/Chicago", max_daily_weekly_pct=7.5))
        budget = orchestrator_budget.OrchestratorBudget(
            self.store, cfg, clock=lambda: self.now[0], status=fake_status,
        )
        # Snapshot baselines across all three providers (including antigravity quota).
        st = budget.status()
        self.assertEqual(st["providers"]["antigravity"]["baseline_pct"], 20.0)
        self.assertEqual(st["providers"]["antigravity"]["headroom_pct"], 80.0)
        # Antigravity has the most headroom (80%) -> umbrella picks antigravity first.
        d0 = budget.check_and_reserve("w0", attempt="a1", provider="frontier")
        self.assertTrue(d0.allowed)
        self.assertEqual(d0.provider, "antigravity")
        # Antigravity burns 8% (>= 7.5%) and Claude burns 8% (>= 7.5%), Codex burns 2% -> routes to Codex.
        windows["antigravity"]["quota"] = 28.0
        windows["claude"]["seven_day"] = 38.0
        windows["codex"]["seven_day"] = 32.0
        d1 = budget.check_and_reserve("w1", attempt="a1", provider="frontier")
        self.assertTrue(d1.allowed)
        self.assertEqual(d1.provider, "codex")
        # Codex also hits 7.5% -> all three frontier providers exhausted, umbrella refuses until tomorrow.
        windows["codex"]["seven_day"] = 37.5
        d2 = budget.check_and_reserve("w2", attempt="a1", provider="nova")
        self.assertFalse(d2.allowed)
        self.assertIn("all frontier providers reached", d2.reason)

    def test_orchestrator_budget_api_endpoint_exposes_daily_slice_status(self):
        """vap-9tdg + vap-5x9m: GET /api/v1/orchestrator/budget exposes daily slice burn, headroom & remaining % for all 3 providers."""
        import hashlib
        from unittest.mock import MagicMock
        from vapula import capacity, server

        token = "vap_orch-budget-test"
        client = config.ApiClient(
            "agentbot", hashlib.sha256(token.encode()).hexdigest(),
            ("local",), ("acme/*",), False, (), "s" * 40,
        )
        cfg = dataclasses.replace(
            self._cfg(20),
            api_clients=(client,),
            orchestrator=OrchestratorConfig(daily_cap=15, timezone="America/Chicago", max_daily_weekly_pct=7.5),
        )
        windows = {"claude": 25.0, "codex": 10.0, "antigravity": 52.5}
        cap = capacity.Capacity(
            status=lambda: {
                "claude": {"state": "ok", "window": {"seven_day": windows["claude"], "five_hour": windows["claude"]}},
                "codex": {"state": "ok", "window": {"seven_day": windows["codex"]}},
                "antigravity": {"state": "ok", "window": {"quota": windows["antigravity"], "resets_at": {"quota": 1796233930.0}}},
            },
            ttl=0.0,
        )
        eng = MagicMock()
        eng.capacity = cap
        app = server.App(cfg, self.store, eng, wake=lambda: None, ui_dir=self.root)
        status_code, _, raw = app.handle(
            "GET", "/api/v1/orchestrator/budget", {"Authorization": f"Bearer {token}"}, b"",
        )
        self.assertEqual(status_code, 200)
        body = json.loads(raw)
        self.assertEqual(body["daily_cap"], 15)
        self.assertEqual(body["max_daily_weekly_pct"], 7.5)
        self.assertEqual(body["providers"]["claude"]["baseline_pct"], 25.0)
        self.assertEqual(body["providers"]["claude"]["headroom_pct"], 75.0)
        self.assertEqual(body["providers"]["claude"]["burned_pct"], 0.0)
        self.assertEqual(body["providers"]["claude"]["remaining_pct"], 7.5)
        self.assertTrue(body["providers"]["claude"]["available"])
        self.assertTrue(body["providers"]["antigravity"]["measured"])
        self.assertEqual(body["providers"]["antigravity"]["baseline_pct"], 52.5)
        self.assertEqual(body["providers"]["antigravity"]["headroom_pct"], 47.5)
        self.assertEqual(body["providers"]["antigravity"]["remaining_pct"], 7.5)

        windows["claude"] = 29.5
        windows["antigravity"] = 56.0
        status_code, _, raw = app.handle(
            "GET", "/api/v1/orchestrator/budget", {"Authorization": f"Bearer {token}"}, b"",
        )
        self.assertEqual(status_code, 200)
        body2 = json.loads(raw)
        self.assertEqual(body2["providers"]["claude"]["burned_pct"], 4.5)
        self.assertEqual(body2["providers"]["claude"]["remaining_pct"], 3.0)
        self.assertEqual(body2["providers"]["antigravity"]["burned_pct"], 3.5)
        self.assertEqual(body2["providers"]["antigravity"]["remaining_pct"], 4.0)

    def test_project_weekly_usage_budget_and_daily_pacing(self):
        """vap-fqnz: projects enforce rolling 7-day weekly caps and daily pace limits via API and budget."""
        proj = self.store.create_idea_project(title="Paced project", repo="acme/demo", agent="frontier")
        pid = proj["id"]
        now_ts = 1_795_000_000.0
        budget = orchestrator_budget.OrchestratorBudget(self.store, self._cfg(), clock=lambda: now_ts)

        # Uncapped initially.
        st0 = budget.project_budget_status(pid)
        self.assertFalse(st0["paused"])
        self.assertIsNone(st0["weekly_budget_pct"])

        # Set 15% weekly budget and 5% daily pace.
        self.assertTrue(self.store.set_project_usage_budget(pid, weekly_budget_pct=15.0, daily_pace_pct=5.0))
        budget.record_project_burn(pid, "claude", 3.0, at=now_ts - 2 * 86400)
        budget.record_project_burn(pid, "codex", 4.0, at=now_ts - 1 * 86400)
        # Old burn from 9 days ago is outside the rolling 7-day window.
        budget.record_project_burn(pid, "claude", 20.0, at=now_ts - 9 * 86400)
        budget.record_project_burn(pid, "claude", 2.5, at=now_ts)

        st1 = budget.project_budget_status(pid)
        self.assertFalse(st1["paused"])
        self.assertEqual(st1["weekly_used_pct"], 9.5)
        self.assertEqual(st1["daily_used_pct"], 2.5)

        # Hitting daily pace (5.0%) pauses the project for today.
        budget.record_project_burn(pid, "claude", 2.5, at=now_ts + 60)
        st2 = budget.project_budget_status(pid)
        self.assertTrue(st2["paused"])
        self.assertIn("daily usage pace", st2["reason"])

        # Next day, daily usage resets to 0; burning up to 15% total pauses on weekly cap.
        next_day = now_ts + 86400
        st3 = budget.project_budget_status(pid, at=next_day)
        self.assertFalse(st3["paused"])
        self.assertEqual(st3["daily_used_pct"], 0.0)
        budget.record_project_burn(pid, "claude", 3.5, at=next_day)
        st4 = budget.project_budget_status(pid, at=next_day + 60)
        self.assertTrue(st4["paused"])
        self.assertIn("weekly usage budget", st4["reason"])

        # vap-tg5h: deleting a project removes the project and its burn rows.
        self.assertTrue(self.store.delete_project(pid))
        self.assertIsNone(self.store.project(pid))
        self.assertFalse(self.store.delete_project(pid))


if __name__ == "__main__":
    unittest.main()
