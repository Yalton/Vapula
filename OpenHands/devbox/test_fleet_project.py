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


if __name__ == "__main__":
    unittest.main()
