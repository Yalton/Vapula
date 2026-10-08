"""Direct-task admission against subscription usage."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import capacity
from messenger.config import Contact

LOW = {"state": "ok", "window": {"five_hour": 10, "seven_day": 10}}
HIGH = {"state": "ok", "window": {"five_hour": 92, "seven_day": 40}}


def contact(tier, provider=None):
    return Contact("c", "C", tier, provider, ("direct",))


def auto_fallback():
    return Contact("c", "C", "frontier", None, ("direct",), local_fallback=True)


class CapacityTests(unittest.TestCase):
    def test_local_needs_no_usage(self):
        cap = capacity.Capacity(status=lambda: (_ for _ in ()).throw(AssertionError("no call")))
        self.assertEqual(cap.decide(contact("local")), ("local", ""))

    def test_a_small_local_contact_needs_no_usage_and_keeps_its_provider(self):
        cap = capacity.Capacity(status=lambda: (_ for _ in ()).throw(AssertionError("no call")))
        self.assertEqual(cap.decide(contact("local-small")), ("local-small", ""))

    def test_pinned_provider_waits_instead_of_switching(self):
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": LOW})
        provider, reason = cap.decide(contact("frontier", "claude"))
        self.assertIsNone(provider)
        self.assertIn("claude", reason)
        self.assertIn("92", reason)

    def test_weekly_only_codex_response_is_admitted_or_readably_gated(self):
        # Codex Pro reports a 604800-second primary window and no secondary.
        weekly = {"state": "ok", "window": {"seven_day": 92.0}}
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": weekly})
        self.assertEqual(cap.decide(contact("frontier", "codex")),
                         (None, "codex at 7d 92% (gate 70%)"))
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
