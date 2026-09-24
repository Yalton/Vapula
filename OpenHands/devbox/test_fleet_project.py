"""Tests for per-project fleet configuration."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import project


class ConfigTests(unittest.TestCase):
    def test_a_project_without_a_config_file_gets_the_defaults(self):
        result = project.config("o/r", lambda path: None)

        self.assertEqual(result["integration_branch"], "integration")
        self.assertEqual(result["tier"], "local")
        self.assertEqual(result["ladder"], ["local", "local-coder", "frontier"])

    def test_declared_values_override_the_defaults(self):
        raw = json.dumps({"tier": "claude", "integration_branch": "staging"})

        result = project.config("o/r", lambda path: raw)

        self.assertEqual(result["tier"], "claude")
        self.assertEqual(result["integration_branch"], "staging")
        self.assertEqual(result["ladder"], ["local", "local-coder", "frontier"])

    def test_unparseable_config_falls_back_to_defaults_rather_than_failing(self):
        result = project.config("o/r", lambda path: "{not json")

        self.assertEqual(result, project.DEFAULTS)

    def test_the_config_is_read_from_the_repository_root(self):
        seen = []

        project.config("o/r", lambda path: seen.append(path) or None)

        self.assertEqual(seen, [".fleet.json"])


class ReusableModuleConfigTests(unittest.TestCase):
    def test_reusable_module_metadata_is_versioned_with_the_source_repository(self):
        raw = json.dumps({"module_tags": ["godot", "godot-4"],
                          "module_summary": "Reusable scene and input helpers"})
        result = project.config("o/godot-kit", lambda path: raw)
        self.assertEqual(result["module_tags"], ["godot", "godot-4"])
        self.assertEqual(result["module_summary"], "Reusable scene and input helpers")

    def test_malformed_module_metadata_is_safely_ignored(self):
        for declared in (None, "godot", [" godot ", 3, ""]):
            result = project.config("o/godot-kit", lambda path, value=declared: json.dumps({"module_tags": value, "module_summary": 3}))
            expected = ["godot"] if isinstance(declared, list) else []
            self.assertEqual(result["module_tags"], expected)
            self.assertEqual(result["module_summary"], "")


class BrokerBudgetTests(unittest.TestCase):
    def test_defaults(self):
        settings = project.config("o/r", lambda path: None)
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (3_000_000, 7_200))

    def test_declared_values_are_used(self):
        raw = json.dumps({"broker_budget": 50_000, "broker_deadline_seconds": 600})
        settings = project.config("o/r", lambda path: raw)
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (50_000, 600))

    def test_invalid_values_fall_back_to_defaults(self):
        for bad in (0, -5, "lots", True, 1.5):
            settings = project.config("o/r", lambda path: json.dumps({"broker_budget": bad,
                                                                       "broker_deadline_seconds": bad}))
            self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (3_000_000, 7_200))


if __name__ == "__main__":
    unittest.main()
