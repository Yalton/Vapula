"""Direct-task admission against subscription usage."""

from __future__ import annotations

import sys
import unittest
import io
import json
import http.client
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from vapula import capacity
from vapula.config import Contact

LOW = {"state": "ok", "window": {"five_hour": 10, "seven_day": 10}}
HIGH = {"state": "ok", "window": {"five_hour": 92, "seven_day": 40}}


def contact(tier, provider=None):
    return Contact("c", "C", tier, provider, ("direct",))


def auto_fallback():
    return Contact("c", "C", "frontier", None, ("direct",), local_fallback=True)


class CapacityTests(unittest.TestCase):
    def test_local_slots_wait_then_admit_and_reserve_only_free_places_per_tick(self):
        slots = [{"is_processing": True}, {"is_processing": True}]
        cap = capacity.Capacity(slots=lambda model, endpoint: slots)
        self.assertEqual(cap.local_wait("test-local-model", "http://modelhost:8080/v1"),
                         capacity.LOCAL_SLOT_WAIT)
        slots[0]["is_processing"] = False
        self.assertIsNone(cap.local_wait("test-local-model", "http://modelhost:8080/v1"))
        self.assertEqual(cap.local_wait("test-local-model", "http://modelhost:8080/v1"),
                         capacity.LOCAL_SLOT_WAIT)
        cap.begin_tick()
        self.assertIsNone(cap.local_wait("test-local-model", "http://modelhost:8080/v1"))

    def test_unreachable_slots_allow_launch_and_warn_once(self):
        for error in (OSError("offline"), http.client.IncompleteRead(b"partial"),
                      http.client.BadStatusLine("broken")):
            with self.subTest(error=type(error).__name__):
                def unavailable(_model, _endpoint):
                    raise error

                cap = capacity.Capacity(slots=unavailable)
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    self.assertIsNone(cap.local_wait("m", "http://modelhost:8080/v1"))
                    self.assertIsNone(cap.local_wait("m", "http://modelhost:8080/v1"))
                self.assertEqual(stderr.getvalue().count("local model slots unavailable"), 1)

    def test_slot_query_uses_model_and_skips_openai_path(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps([{"id": 0, "is_processing": False}]).encode()

        with patch.object(capacity.urllib.request, "urlopen", return_value=Response()) as request:
            self.assertEqual(capacity.read_slots("test-local-model", "http://modelhost:8080/v1"),
                             [{"id": 0, "is_processing": False}])
        request.assert_called_once_with("http://modelhost:8080/slots?model=test-local-model", timeout=2)

    def test_a_contact_past_the_gate_runs_until_the_vendor_limit(self):
        from dataclasses import replace
        window = {"five_hour": 95, "seven_day": 90, "resets_at": {"five_hour": 100.0, "seven_day": 500.0}}
        cap = capacity.Capacity(status=lambda: {"claude": {"state": "ok", "window": window}, "codex": LOW},
                                threshold=lambda: 70)
        gated = contact("frontier", "claude")
        past = replace(gated, past_gate=True)
        self.assertIsNone(cap.decide(gated)[0])
        self.assertEqual(cap.blocked_until(gated), 500.0)
        self.assertEqual(cap.decide(past), ("claude", ""))
        self.assertIsNone(cap.blocked_until(past))
        window["seven_day"] = 100
        cap.refresh()
        provider, reason = cap.decide(past)
        self.assertIsNone(provider)
        self.assertIn("gate 100%", reason)
        self.assertEqual(cap.blocked_until(past), 500.0)

    def test_an_auto_contact_past_the_gate_takes_a_provider_over_the_gate(self):
        from dataclasses import replace
        over = {"state": "ok", "window": {"five_hour": 10, "seven_day": 85}}
        cap = capacity.Capacity(status=lambda: {"claude": over, "codex": over}, threshold=lambda: 70)
        auto = contact("frontier")
        self.assertIsNone(cap.decide(auto)[0])
        self.assertEqual(cap.decide(replace(auto, past_gate=True))[0], "claude")
        # Past the gate, a measured window under 100% never sends the job to the local fallback.
        self.assertEqual(cap.decide(replace(auto_fallback(), past_gate=True))[0], "claude")

    def test_blocked_until_is_latest_blocking_window_reset(self):
        window = {"five_hour": 95, "seven_day": 80, "resets_at": {"five_hour": 100.0, "seven_day": 500.0}}
        cap = capacity.Capacity(status=lambda: {"claude": {"state": "ok", "window": window}, "codex": LOW},
                                threshold=lambda: 70)
        self.assertEqual(cap.blocked_until(contact("frontier", "claude")), 500.0)

    def test_blocked_until_ignores_windows_under_gate(self):
        window = {"five_hour": 95, "seven_day": 10, "resets_at": {"five_hour": 100.0, "seven_day": 500.0}}
        cap = capacity.Capacity(status=lambda: {"claude": {"state": "ok", "window": window}, "codex": LOW},
                                threshold=lambda: 70)
        self.assertEqual(cap.blocked_until(contact("frontier", "claude")), 100.0)

    def test_blocked_until_none_without_reset_times(self):
        for resets in ({}, {"seven_day": 500.0}, {"five_hour": float("nan")}):
            with self.subTest(resets=resets):
                window = {"five_hour": 95, "seven_day": 10, "resets_at": resets}
                cap = capacity.Capacity(status=lambda: {"claude": {"state": "ok", "window": window}, "codex": LOW})
                self.assertIsNone(cap.blocked_until(contact("frontier", "claude")))
        self.assertIsNone(capacity.Capacity(status=lambda: {"claude": HIGH, "codex": LOW}
                                            ).blocked_until(contact("frontier", "claude")))

    def test_blocked_until_none_when_available(self):
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": LOW})
        self.assertIsNone(cap.blocked_until(contact("frontier", "claude")))
        self.assertIsNone(cap.blocked_until(contact("local")))

    def test_blocked_until_codex_uses_weekly_only(self):
        window = {"seven_day": 92.0, "resets_at": {"seven_day": 900.0}}
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": {"state": "ok", "window": window}})
        self.assertEqual(cap.blocked_until(contact("frontier", "codex")), 900.0)

    def test_blocked_until_codex_waits_for_a_full_five_hour_window(self):
        window = {"five_hour": 100, "seven_day": 40, "resets_at": {"five_hour": 1234.0}}
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": {"state": "ok", "window": window}},
                                threshold=lambda: 70)
        self.assertEqual(cap.decide(contact("frontier", "codex")), ("codex", ""))  # admission unchanged
        self.assertEqual(cap.blocked_until(contact("frontier", "codex")), 1234.0)
        weekly_only = {"seven_day": 40, "resets_at": {"five_hour": 1234.0}}
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": {"state": "ok", "window": weekly_only}},
                                threshold=lambda: 70)
        self.assertIsNone(cap.blocked_until(contact("frontier", "codex")))

    def test_blocked_until_codex_waits_for_the_later_of_both_windows(self):
        window = {"five_hour": 100, "seven_day": 95, "resets_at": {"five_hour": 1234.0, "seven_day": 900.0}}
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": {"state": "ok", "window": window}},
                                threshold=lambda: 70)
        self.assertEqual(cap.blocked_until(contact("frontier", "codex")), 1234.0)

    def test_blocked_until_auto_is_earliest_provider_and_none_if_one_is_free(self):
        def blocked(reset):
            return {"state": "ok", "window": {"five_hour": 95, "seven_day": 95, "resets_at": {"five_hour": reset, "seven_day": reset}}}
        both = capacity.Capacity(status=lambda: {"claude": blocked(700.0), "codex": blocked(300.0)})
        self.assertEqual(both.blocked_until(contact("frontier")), 300.0)
        one_free = capacity.Capacity(status=lambda: {"claude": blocked(700.0), "codex": LOW})
        self.assertIsNone(one_free.blocked_until(contact("frontier")))

    def test_local_needs_no_usage(self):
        cap = capacity.Capacity(status=lambda: (_ for _ in ()).throw(AssertionError("no call")))
        self.assertEqual(cap.decide(contact("local")), ("local", ""))

    def test_pinned_provider_waits_instead_of_switching(self):
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": LOW})
        provider, reason = cap.decide(contact("frontier", "claude"))
        self.assertIsNone(provider)
        self.assertIn("claude", reason)
        self.assertIn("~90%", reason)

    def test_weekly_only_codex_response_is_admitted_or_readably_gated(self):
        # Codex Pro reports a 604800-second primary window and no secondary.
        weekly = {"state": "ok", "window": {"seven_day": 92.0}}
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": weekly})
        self.assertEqual(cap.decide(contact("frontier", "codex")),
                         (None, "codex at 7d ~90% (gate 70%)"))
        self.assertEqual(cap.decide(auto_fallback())[0], "local")
        weekly["window"]["seven_day"] = 10.0
        cap.refresh()
        self.assertEqual(cap.decide(contact("frontier", "codex")), ("codex", ""))

    def test_umbrella_picks_available_provider(self):
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": LOW})
        self.assertEqual(cap.decide(contact("frontier")), ("codex", ""))

    def test_auto_fallback_needs_two_measured_providers_above_the_gate(self):
        full = {"state": "ok", "window": {"five_hour": 92, "seven_day": 92}}
        both = {"claude": full, "codex": full}
        self.assertEqual(capacity.Capacity(status=lambda: both).decide(auto_fallback())[0], "local")
        self.assertIsNone(capacity.Capacity(status=lambda: both).decide(contact("frontier"))[0])
        for invalid in (None, {"state": "error"}, {"state": "ok", "window": {"five_hour": 92}}):
            self.assertIsNone(capacity.Capacity(status=lambda: {"claude": full, "codex": invalid})
                              .decide(auto_fallback())[0])

    def test_refresh_rechecks_capacity_before_fallback(self):
        full = {"state": "ok", "window": {"five_hour": 92, "seven_day": 92}}
        calls = []
        cap = capacity.Capacity(status=lambda: calls.append(1) or
                                ({"claude": LOW, "codex": LOW} if len(calls) == 1 else {"claude": full, "codex": full}),
                                ttl=60)
        self.assertNotEqual(cap.decide(auto_fallback())[0], "local")
        self.assertNotEqual(cap.decide(auto_fallback())[0], "local")
        cap.refresh()
        self.assertEqual(cap.decide(auto_fallback())[0], "local")

    def test_broker_down_means_no_frontier_capacity(self):
        def down():
            raise capacity.broker_client.BrokerUnavailable("gone")
        provider, reason = capacity.Capacity(status=down).decide(contact("frontier"))
        self.assertIsNone(provider)
        self.assertIn("broker", reason)

    def test_usage_is_cached_for_ttl(self):
        calls, t = [], [0.0]
        cap = capacity.Capacity(status=lambda: calls.append(1) or {"claude": LOW, "codex": LOW},
                                ttl=60, clock=lambda: t[0])
        cap.decide(contact("frontier"))
        cap.decide(contact("frontier"))
        t[0] = 61
        cap.decide(contact("frontier"))
        self.assertEqual(len(calls), 2)

    def test_the_gate_threshold_comes_from_the_settings(self):
        mid = {"state": "ok", "window": {"five_hour": 60, "seven_day": 55}}
        cap = capacity.Capacity(status=lambda: {"claude": mid, "codex": mid}, threshold=lambda: 50)
        provider, reason = cap.decide(contact("frontier", "claude"))
        self.assertIsNone(provider)
        self.assertIn("gate 50%", reason)
        self.assertIsNone(cap.decide(contact("frontier"))[0])
        cap = capacity.Capacity(status=lambda: {"claude": mid, "codex": mid})
        self.assertEqual(cap.decide(contact("frontier", "claude")), ("claude", ""))

    def test_a_gate_reason_changes_only_when_usage_crosses_a_step(self):
        window = {"five_hour": 91.2, "seven_day": 40.4}
        cap = capacity.Capacity(status=lambda: {"claude": {"state": "ok", "window": dict(window)}, "codex": LOW},
                                ttl=0)
        first = cap.decide(contact("frontier", "claude"))[1]
        window["five_hour"], window["seven_day"] = 92.4, 41.0
        self.assertEqual(cap.decide(contact("frontier", "claude"))[1], first)
        self.assertEqual(first, "claude at 5h ~90% / 7d ~40% (gate 70%)")
        window["five_hour"] = 94.0
        self.assertIn("5h ~95%", cap.decide(contact("frontier", "claude"))[1])

    def test_usage_near_the_gate_is_shown_exactly(self):
        window = {"state": "ok", "window": {"five_hour": 83.0, "seven_day": 40.0}}
        cap = capacity.Capacity(status=lambda: {"claude": window, "codex": LOW}, threshold=lambda: 82)
        reason = cap.decide(contact("frontier", "claude"))[1]
        self.assertEqual(reason, "claude at 5h 83% / 7d ~40% (gate 82%)")  # not '~85%' or '~80%'

    def test_a_broker_error_is_redacted_before_it_becomes_a_reason(self):
        def refuse():
            raise RuntimeError("upstream said Bearer abc.def-123 and sk-ant-SECRETKEY")
        provider, reason = capacity.Capacity(status=refuse).decide(contact("frontier", "claude"))
        self.assertIsNone(provider)
        self.assertNotIn("abc.def-123", reason)
        self.assertNotIn("SECRETKEY", reason)
        self.assertIn("broker unavailable", reason)


class AntigravityCapacityTests(unittest.TestCase):
    """A pinned Antigravity contact gates on its quota window; Auto never picks it (vap-ysdr)."""

    def test_a_pinned_antigravity_contact_gates_on_its_quota(self):
        free = {"state": "ok", "window": {"quota": 20.0, "resets_at": {"quota": 5000.0}}}
        full = {"state": "ok", "window": {"quota": 85.0, "resets_at": {"quota": 5000.0}}}
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": LOW, "antigravity": free})
        self.assertEqual(cap.decide(contact("frontier", "antigravity")), ("antigravity", ""))
        cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": LOW, "antigravity": full})
        self.assertEqual(cap.decide(contact("frontier", "antigravity")),
                         (None, "antigravity at quota ~85% (gate 70%)"))
        self.assertEqual(cap.blocked_until(contact("frontier", "antigravity")), 5000.0)
        self.assertTrue(cap.over_fleet_gate("antigravity"))

    def test_unknown_antigravity_usage_is_gated(self):
        for report in (None, {"state": "off", "window": None}, {"state": "error", "window": None},
                       {"state": "ok", "window": {"buckets": {}}}):
            cap = capacity.Capacity(status=lambda: {"claude": LOW, "codex": LOW, "antigravity": report})
            with self.subTest(report=report):
                self.assertEqual(cap.decide(contact("frontier", "antigravity")),
                                 (None, "antigravity usage unknown (needs login?)"))

    def test_auto_picks_antigravity_and_falls_back_when_all_three_full(self):
        free = {"state": "ok", "window": {"quota": 0.0}}
        full = {"state": "ok", "window": {"five_hour": 92, "seven_day": 92}}
        agy_full = {"state": "ok", "window": {"quota": 92.0}}
        cap = capacity.Capacity(status=lambda: {"claude": full, "codex": full, "antigravity": free})
        self.assertEqual(cap.decide(contact("frontier"))[0], "antigravity")
        self.assertEqual(cap.decide(auto_fallback())[0], "antigravity")
        cap_all_full = capacity.Capacity(status=lambda: {"claude": full, "codex": full, "antigravity": agy_full})
        self.assertIsNone(cap_all_full.decide(contact("frontier"))[0])
        self.assertEqual(cap_all_full.decide(auto_fallback())[0], "local")
        # Frontier-required work (size:l / require_frontier) waits instead of falling back to local.
        self.assertIsNone(cap_all_full.decide(auto_fallback(), work={"labels": ["size:l"]})[0])
        self.assertIsNone(cap_all_full.decide(auto_fallback(), work={"context_json": '{"require_frontier": true}'})[0])
        # Normal unpinned S/M Auto work falls back to local ($0).
        self.assertEqual(cap_all_full.decide(auto_fallback(), work={"labels": ["size:s"]})[0], "local")
