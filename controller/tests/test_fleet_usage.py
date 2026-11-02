"""Tests for frontier admission from a measured usage snapshot."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).parent))
from fleet import usage

def window(five, seven): return {"five_hour": five, "seven_day": seven}

class UsageTests(unittest.TestCase):
    def test_the_local_tier_needs_no_usage(self):
        self.assertEqual(usage.LOCAL_TIERS, ("local",))
    def test_set_threshold_moves_the_gate(self):
        with patch.object(usage, "THRESHOLD", usage.THRESHOLD):
            usage.set_threshold(40)
            self.assertEqual(usage.THRESHOLD, 40.0)
            self.assertFalse(usage.available("codex", {"five_hour": 0, "seven_day": 45}))
    def test_threshold_is_seventy(self): self.assertEqual(usage.THRESHOLD, 70.0)
    def test_unknown_is_unavailable(self):
        self.assertFalse(usage.available("claude", None)); self.assertFalse(usage.available("codex", None))
    def test_claude_requires_both_windows(self):
        self.assertFalse(usage.available("claude", window(70, 1)))
        self.assertFalse(usage.available("claude", window(1, 70)))
        self.assertTrue(usage.available("claude", window(69.9, 69.9)))
    def test_codex_ignores_session_window(self):
        self.assertTrue(usage.available("codex", window(95, 50)))
        self.assertFalse(usage.available("codex", window(0, 70)))
    def test_selects_highest_weekly_headroom_with_stable_tie(self):
        self.assertEqual(usage.choose_provider({"claude": window(0, 40), "codex": window(0, 10)}), "codex")
        self.assertEqual(usage.choose_provider({"claude": window(0, 10), "codex": window(0, 10)}), "claude")
    def test_session_blocked_claude_does_not_win(self):
        self.assertEqual(usage.choose_provider({"claude": window(90, 1), "codex": window(0, 60)}), "codex")
    def test_excludes_frontier_only_when_both_unavailable(self):
        self.assertEqual(usage.unavailable_tiers({"claude": window(0, 75), "codex": window(0, 10)}), [])
        self.assertEqual(usage.unavailable_tiers({"claude": None, "codex": window(0, 70)}), ["tier:frontier"])
    def test_past_the_gate_runs_to_the_vendor_limit(self):
        self.assertEqual(usage.VENDOR_LIMIT, 100.0)
        self.assertEqual(usage.gate(True, 70), 100.0)
        self.assertEqual(usage.gate(False, 70), 70)
        self.assertIsNone(usage.gate(False))
        self.assertTrue(usage.available("claude", window(99.9, 95), usage.gate(True)))
        self.assertFalse(usage.available("claude", window(100, 10), usage.gate(True)))
        self.assertFalse(usage.available("codex", window(0, 100), usage.gate(True)))
        self.assertEqual(usage.choose_provider({"claude": window(0, 90), "codex": window(0, 95)},
                                               threshold=usage.gate(True)), "claude")

