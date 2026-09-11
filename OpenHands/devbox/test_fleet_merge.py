"""Tests for the merge gate."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import merge


class CheckStateTests(unittest.TestCase):
    def test_no_statuses_at_all_is_none_not_green(self):
        """A repository with no CI must never auto-merge. Treating an empty
        status list as success would hand unattended merge rights to a project
        where nothing is verified."""
        self.assertEqual(merge.check_state([]), "none")

    def test_all_successful_is_green(self):
        self.assertEqual(
            merge.check_state([{"status": "success"}, {"status": "success"}]),
            "green",
        )

    def test_any_failure_is_red(self):
        self.assertEqual(
            merge.check_state([{"status": "success"}, {"status": "failure"}]),
            "red",
        )

    def test_an_unfinished_check_is_pending(self):
        self.assertEqual(
            merge.check_state([{"status": "success"}, {"status": "pending"}]),
            "pending",
        )

    def test_an_error_counts_as_red(self):
        self.assertEqual(merge.check_state([{"status": "error"}]), "red")

    def test_state_is_read_case_insensitively(self):
        self.assertEqual(merge.check_state([{"status": "SUCCESS"}]), "green")


if __name__ == "__main__":
    unittest.main()
