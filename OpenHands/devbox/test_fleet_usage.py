"""Tests for frontier provider selection by remaining subscription usage."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import usage


def stats(claude=None, codex=None):
    """A /stats payload shaped like Headroom's, with only the fields read."""
    latest = {}
    if claude is not None:
        latest["seven_day"] = {"utilization_pct": claude, "resets_at": "later"}
    if codex is not None:
        latest["rate_limit"] = {"primary_window": {"used_percent": codex,
                                                   "reset_at": "later"}}
    return {"subscription_window": {"latest": latest or None}}


class PercentUsedTests(unittest.TestCase):
    def test_reads_each_provider_from_its_own_window(self):
        self.assertEqual(
            usage.percent_used(stats(claude=40.0, codex=10.0)),
            {"claude": 40.0, "codex": 10.0},
        )

    def test_an_unpolled_window_is_unknown_not_zero(self):
        """poll_count was 0 for this whole project's life. Reading that as 0%
        used would send every frontier issue to a provider with no evidence."""
        self.assertEqual(
            usage.percent_used(stats()),
            {"claude": None, "codex": None},
        )

    def test_one_provider_polled_and_one_not(self):
        self.assertEqual(
            usage.percent_used(stats(claude=12.0)),
            {"claude": 12.0, "codex": None},
        )


class ChooseProviderTests(unittest.TestCase):
    def test_picks_the_provider_with_the_most_remaining(self):
        self.assertEqual(
            usage.choose_provider({"claude": 60.0, "codex": 20.0}), "codex")

    def test_ignores_a_provider_at_or_over_the_threshold(self):
        self.assertEqual(
            usage.choose_provider({"claude": 10.0, "codex": 75.0}), "claude")

    def test_returns_none_when_every_provider_is_spent(self):
        self.assertIsNone(usage.choose_provider({"claude": 80.0, "codex": 99.0}))

    def test_nothing_polled_and_no_blind_runs_left_yields_none(self):
        with tempfile.TemporaryDirectory() as spent:
            for name in usage.PROVIDERS:
                usage.record_blind_run(name, Path(spent))
            self.assertIsNone(
                usage.choose_provider({"claude": None, "codex": None},
                                      state_dir=Path(spent)))

    def test_a_measured_provider_beats_an_unmeasured_one(self):
        self.assertEqual(
            usage.choose_provider({"claude": None, "codex": 30.0}), "codex")

    def test_selection_can_be_restricted_to_one_provider(self):
        self.assertEqual(
            usage.choose_provider({"claude": 60.0, "codex": 20.0},
                                  allowed=("claude",)),
            "claude",
        )

    def test_a_restricted_provider_over_threshold_yields_none(self):
        self.assertIsNone(
            usage.choose_provider({"claude": 90.0, "codex": 1.0},
                                  allowed=("claude",)))


class UnavailableTiersTests(unittest.TestCase):
    def test_a_spent_provider_and_frontier_are_excluded(self):
        self.assertEqual(
            usage.unavailable_tiers({"claude": 90.0, "codex": 10.0}),
            ["tier:claude"],
        )

    def test_frontier_is_excluded_only_when_no_provider_is_usable(self):
        self.assertEqual(
            sorted(usage.unavailable_tiers({"claude": 90.0, "codex": 80.0})),
            ["tier:claude", "tier:codex", "tier:frontier"],
        )

    def test_nothing_is_excluded_when_both_have_headroom(self):
        self.assertEqual(usage.unavailable_tiers({"claude": 5.0, "codex": 5.0}), [])

    def test_local_is_never_excluded(self):
        excluded = usage.unavailable_tiers({"claude": 99.0, "codex": 99.0})

        self.assertNotIn("tier:local", excluded)


class BlindRunTests(unittest.TestCase):
    """Headroom only polls a window once traffic has flowed through it, so an
    unknown provider can never become known without spending one run on it.
    Excluding unknown providers outright is a deadlock: escalation sends work to
    a tier that can never be claimed, and the chain stops with no error."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.state = Path(self.tempdir.name)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_an_unknown_provider_is_usable_once(self):
        self.assertEqual(
            usage.choose_provider({"claude": None, "codex": None},
                                  state_dir=self.state),
            "claude",
        )

    def test_blind_runs_are_spent_once_each_then_exhausted(self):
        for _ in usage.PROVIDERS:
            picked = usage.choose_provider({"claude": None, "codex": None},
                                           state_dir=self.state)
            self.assertIsNotNone(picked)
            usage.record_blind_run(picked, self.state)

        self.assertIsNone(
            usage.choose_provider({"claude": None, "codex": None},
                                  state_dir=self.state))

    def test_each_provider_gets_its_own_blind_run(self):
        usage.record_blind_run("claude", self.state)

        self.assertEqual(
            usage.choose_provider({"claude": None, "codex": None},
                                  state_dir=self.state),
            "codex",
        )

    def test_a_known_provider_is_always_preferred_over_a_blind_one(self):
        self.assertEqual(
            usage.choose_provider({"claude": None, "codex": 5.0},
                                  state_dir=self.state),
            "codex",
        )

    def test_a_spent_known_provider_does_not_fall_back_to_a_blind_run(self):
        """Blind runs bootstrap the poller; they are not a way around a window
        that is measured and gone."""
        usage.record_blind_run("claude", self.state)

        self.assertIsNone(
            usage.choose_provider({"claude": None, "codex": 99.0},
                                  state_dir=self.state))

    def test_unavailable_tiers_permits_frontier_while_a_blind_run_remains(self):
        self.assertEqual(
            usage.unavailable_tiers({"claude": None, "codex": None},
                                    state_dir=self.state),
            [],
        )


if __name__ == "__main__":
    unittest.main()
