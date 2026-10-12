"""Tests for per-project fleet configuration."""

from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import project


class ConfigTests(unittest.TestCase):
    def test_verify_repos_are_versioned_and_deduplicated(self):
        raw = json.dumps({"verify_repos": ["o/kit", "o/kit"]})
        self.assertEqual(project.config("o/r", lambda path: raw)["verify_repos"], ["o/kit"])

    def test_a_project_without_a_config_file_gets_the_defaults(self):
        result = project.config("o/r", lambda path: None)

        self.assertEqual(result["integration_branch"], "integration")
        self.assertEqual(result["tier"], "local")
        self.assertEqual(result["ladder"], ["local", "frontier"])

    def test_a_two_tier_ladder_still_validates(self):
        result = project.config("o/r", lambda path: json.dumps({"ladder": ["local", "frontier"]}))

        self.assertEqual(result["ladder"], ["local", "frontier"])

    def test_the_retired_small_tier_reads_as_local(self):
        with patch("builtins.print") as said:
            result = project.config("o/r", lambda path: json.dumps({"tier": "local-small"}))

        self.assertEqual(result["tier"], "local")
        self.assertEqual(result["ladder"], ["local", "frontier"])
        said.assert_called_once_with("o/r: .fleet.json tier local-small is retired; using local")

    def test_a_ladder_naming_the_retired_small_tier_reads_it_as_local(self):
        cases = [(["local-small", "local", "frontier"], ["local", "frontier"]),
                 (["local-small", "frontier"], ["local", "frontier"]),
                 (["local-small"], ["local"])]
        for ladder, expected in cases:
            with self.subTest(ladder=ladder), patch("builtins.print") as said:
                raw = json.dumps({"tier": "local-small", "ladder": ladder})
                result = project.config("o/r", lambda path: raw)
                self.assertEqual((result["tier"], result["ladder"]), ("local", expected))
                said.assert_any_call("o/r: .fleet.json ladder tier local-small is retired; using local")

    def test_declared_values_override_the_defaults(self):
        raw = json.dumps({"tier": "frontier", "integration_branch": "staging"})

        result = project.config("o/r", lambda path: raw)

        self.assertEqual(result["tier"], "frontier")
        self.assertEqual(result["integration_branch"], "staging")
        self.assertEqual(result["ladder"], ["local", "frontier"])

    def test_legacy_tiers_are_rejected_from_project_configuration(self):
        result = project.config("o/r", lambda path: json.dumps({"tier": "claude", "ladder": ["local", "local-coder", "frontier"]}))

        self.assertEqual(result["tier"], "local")
        self.assertEqual(result["ladder"], ["local", "frontier"])

    def test_unparseable_config_falls_back_to_defaults_rather_than_failing(self):
        result = project.config("o/r", lambda path: "{not json")

        self.assertEqual(result, project.DEFAULTS)

    def test_the_config_is_read_from_the_repository_root(self):
        seen = []

        project.config("o/r", lambda path: seen.append(path) or None)

        self.assertEqual(seen, [".fleet.json"])


class EnrollmentTests(unittest.TestCase):
    def test_invalid_verify_repo_declaration_blocks_dispatch(self):
        files = {".fleet.json": json.dumps({"verify_repos": ["../../outside"]})}
        self.assertIn("verify_repos", project.enrollment_problem(self.fetch(files)))

    SRC_MANIFEST = '[build-system]\nrequires = ["setuptools"]\n[tool.setuptools.packages.find]\nwhere = ["src"]\n'

    def fetch(self, files):
        return lambda path: files.get(path)

    def test_src_layout_without_explicit_verifier_is_blocked_before_dispatch(self):
        problem = project.enrollment_problem(self.fetch({"pyproject.toml": self.SRC_MANIFEST}))
        self.assertIn("src-layout", problem)
        self.assertIn(".fleet.json", problem)

    def test_explicit_src_layout_verifier_allows_enrollment(self):
        files = {"pyproject.toml": self.SRC_MANIFEST,
                 ".fleet.json": json.dumps({"verify_command":
                                             "PYTHONPATH=src python -m unittest discover -s tests -v"})}
        self.assertIsNone(project.enrollment_problem(self.fetch(files)))

    def test_invalid_project_configuration_is_actionable(self):
        self.assertIn("valid JSON", project.enrollment_problem(self.fetch({".fleet.json": "{"})))
        self.assertIn("non-empty", project.enrollment_problem(
            self.fetch({".fleet.json": json.dumps({"verify_command": ""})})))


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


class VerifyTimeoutTests(unittest.TestCase):
    def config(self, raw):
        with patch("builtins.print") as printed:
            result = project.config("o/r", lambda path: raw)
        return result["verify_timeout_seconds"], printed

    def test_no_setting_keeps_the_fleet_timeout_without_a_warning(self):
        for raw in (None, json.dumps({"tier": "local"}), json.dumps({"verify_timeout_seconds": None})):
            with self.subTest(raw=raw):
                timeout, printed = self.config(raw)
                self.assertIsNone(timeout)
                printed.assert_not_called()

    def test_a_project_may_set_its_own_verify_timeout(self):
        for declared in (60, 1200, 3600):
            with self.subTest(declared=declared):
                timeout, printed = self.config(json.dumps({"verify_timeout_seconds": declared}))
                self.assertEqual(timeout, declared)
                printed.assert_not_called()

    def test_an_invalid_verify_timeout_falls_back_with_a_warning(self):
        for bad in (59, 3601, 0, -5, "1200", True, 1200.0, [1200]):
            with self.subTest(bad=bad):
                timeout, printed = self.config(json.dumps({"verify_timeout_seconds": bad}))
                self.assertIsNone(timeout)
                self.assertIn("verify_timeout_seconds", printed.call_args.args[0])


class BeadsEnrollmentTests(unittest.TestCase):
    def config(self, declared):
        with patch("builtins.print") as printed:
            result = project.config("o/r", lambda path: json.dumps(declared))
        return result, printed

    def test_a_valid_database_enrolls_the_repo(self):
        result, printed = self.config({"beads": {"database": "vap"}})
        self.assertEqual(result["beads"], {"database": "vap"})
        self.assertEqual(project.beads_database(result), "vap")
        printed.assert_not_called()

    def test_no_beads_key_means_not_enrolled_and_no_warning(self):
        result, printed = self.config({"tier": "local"})
        self.assertIsNone(result["beads"])
        self.assertIsNone(project.beads_database(result))
        printed.assert_not_called()

    def test_defaults_are_not_enrolled(self):
        self.assertIsNone(project.beads_database(project.config("o/r", lambda path: None)))
        self.assertIsNone(project.beads_database({"tier": "local"}))

    def test_hyphen_underscore_and_digits_are_allowed(self):
        result, _ = self.config({"beads": {"database": "my_repo-2"}})
        self.assertEqual(project.beads_database(result), "my_repo-2")

    def test_invalid_databases_are_ignored_with_a_warning(self):
        for declared in ({"beads": {"database": "VAP"}}, {"beads": {"database": "9x"}},
                         {"beads": {"database": "a b"}}, {"beads": {"database": ""}},
                         {"beads": {"database": 3}}, {"beads": "vap"}, {"beads": {}},
                         {"beads": {"database": "vap;drop"}}, {"beads": {"database": "-vap"}}):
            with self.subTest(declared=declared):
                result, printed = self.config(declared)
                self.assertIsNone(result["beads"])
                self.assertIn("beads.database", printed.call_args.args[0])


class TrustedLabelerConfigTests(unittest.TestCase):
    def config(self, declared):
        with patch("builtins.print") as printed:
            result = project.config("o/r", lambda path: json.dumps(declared))
        return result, printed

    def test_defaults_add_nobody(self):
        self.assertEqual(project.config("o/r", lambda path: None)["trusted_labelers"], [])

    def test_declared_logins_are_kept_once_each(self):
        result, printed = self.config({"trusted_labelers": ["purple-bot", "ancilla.bot", "purple-bot"]})
        self.assertEqual(result["trusted_labelers"], ["purple-bot", "ancilla.bot"])
        printed.assert_not_called()

    def test_an_invalid_list_adds_nobody_with_a_warning(self):
        for bad in ("purple-bot", [3], ["has space"], [""], ["-dash"], ["x"] * 51, None):
            with self.subTest(bad=bad):
                result, printed = self.config({"trusted_labelers": bad})
                self.assertEqual(result["trusted_labelers"], [])
                self.assertIn("trusted_labelers", printed.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
