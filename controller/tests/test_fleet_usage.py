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



class UsageLimitSignsTests(unittest.TestCase):
    """One list of vendor usage-limit signs for Vapula's engine and the scanner (vap-a2dx.2)."""

    def test_an_error_event_naming_a_limit_is_a_limit_hit(self):
        self.assertTrue(usage.limit_hit([{"type": "error", "error": "You've hit your\n limit · resets 3pm"}]))
        self.assertTrue(usage.limit_hit([{"type": "token"}, {"type": "error", "error": "Usage Limit reached"}]))

    def test_other_errors_and_assistant_text_are_not(self):
        self.assertFalse(usage.limit_hit([{"type": "error", "error": "connection reset"}]))
        self.assertFalse(usage.limit_hit([{"type": "token", "content": "the usage limit test passes"}]))
        self.assertFalse(usage.limit_hit([]))


class ClearsAtTests(unittest.TestCase):
    def test_the_latest_reset_of_the_blocking_windows(self):
        full = {"five_hour": 100, "seven_day": 80, "resets_at": {"five_hour": 100.0, "seven_day": 900.0}}
        self.assertEqual(usage.clears_at("claude", full, 70), 900.0)
        self.assertEqual(usage.clears_at("claude", {**full, "seven_day": 10}, 70), 100.0)

    def test_none_when_nothing_blocks_or_a_reset_is_unknown(self):
        self.assertIsNone(usage.clears_at("claude", window(10, 10), 70))
        self.assertIsNone(usage.clears_at("claude", window(100, 10), 70))
        self.assertIsNone(usage.clears_at("codex", None, 70))


class FinalLimitHitTests(unittest.TestCase):
    """The scanner pauses only a run whose top-level session ended on a limit refusal."""

    LIMIT = {"type": "error", "error": "usage limit reached"}

    def test_a_final_top_level_limit_error_is_a_hit(self):
        self.assertTrue(usage.final_limit_hit([{"type": "token", "content": "x"}, self.LIMIT,
                                               {"type": "status", "status": "idle"}]))

    def test_a_run_that_went_on_after_the_refusal_is_not(self):
        self.assertFalse(usage.final_limit_hit([self.LIMIT, {"type": "token", "content": "done"}]))
        self.assertFalse(usage.final_limit_hit([self.LIMIT, {"type": "error", "error": "model crashed"}]))

    def test_child_session_refusals_do_not_count(self):
        self.assertFalse(usage.final_limit_hit([{**self.LIMIT, "childSessionId": "ses_child"}]))
        self.assertFalse(usage.final_limit_hit([]))
