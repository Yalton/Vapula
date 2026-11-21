"""Tests for per-project fleet configuration."""

from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import maintenance_ecosystems, maintenance_host, project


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


class MaintenanceEcosystemTests(unittest.TestCase):
    @staticmethod
    def policy(ecosystems):
        return json.dumps({"maintenance": {"enabled": True, "ecosystems": ecosystems}})

    def test_a_registered_ecosystem_is_accepted(self):
        self.assertIn("go", maintenance_ecosystems.ECOSYSTEMS)
        self.assertEqual(project.maintenance_policy(self.policy(["go"]))["ecosystem"], "go")

    def test_an_ecosystem_with_an_adapter_is_accepted(self):
        adapter = object()
        with patch.dict(maintenance_ecosystems.ECOSYSTEMS, {"python": adapter}):
            self.assertEqual(project.maintenance_policy(self.policy(["python"]))["ecosystem"],
                             "python")
            self.assertIs(maintenance_ecosystems.get("python"), adapter)

    def test_abandoned_after_months_defaults_to_18_and_is_bounded(self):
        self.assertEqual(project.maintenance_policy(self.policy(["go"]))["abandoned_after_months"], 18)
        for months in (6, 24, 60):
            raw = json.dumps({"maintenance": {"enabled": True, "ecosystems": ["go"],
                                              "abandoned_after_months": months}})
            self.assertEqual(project.maintenance_policy(raw)["abandoned_after_months"], months)
        for months in (5, 61, 0, True, 18.0, "18", None):
            raw = json.dumps({"maintenance": {"enabled": True, "ecosystems": ["go"],
                                              "abandoned_after_months": months}})
            with self.subTest(months=months), self.assertRaisesRegex(
                    ValueError, "abandoned_after_months must be between 6 and 60"):
                project.maintenance_policy(raw)

    def test_unknown_or_malformed_ecosystems_are_rejected(self):
        for ecosystems in (["cobol"], [], ["go", "go"], "go", [["go"]], None):
            with self.subTest(ecosystems=ecosystems), self.assertRaises(ValueError):
                project.maintenance_policy(self.policy(ecosystems))
        with self.assertRaises(KeyError):
            maintenance_ecosystems.get("cobol")


class MaintenanceLiveCheckTests(unittest.TestCase):
    """The host manifest and live-check scenario parts of the policy."""

    HOST = [{"component": "docker-engine", "range": "supported"}]
    SCENARIO = {"path": "scripts/live-check.sh",
                "steps": [{"name": "start a labelled container",
                           "source": "README.md#usage"},
                          {"name": "confirm the container was replaced",
                           "source": "https://containrrr.dev/watchtower/arguments/#run_once"}]}

    @staticmethod
    def policy(**fields):
        return json.dumps({"maintenance": {"enabled": True, "ecosystems": ["go"], **fields}})

    def rejects(self, message, **fields):
        with self.assertRaisesRegex(ValueError, message):
            project.maintenance_policy(self.policy(**fields))

    def test_without_host_or_scenario_there_is_no_live_check(self):
        result = project.maintenance_policy(self.policy())
        self.assertEqual((result["host"], result["scenario"]), ([], None))

    def test_host_and_scenario_are_normalized(self):
        host = [{"component": "docker-engine", "range": "supported"},
                {"component": "alpine-linux", "range": {"min": "3.19"}},
                {"component": "go", "range": {"min": "1.22", "max": "1.24"}},
                {"component": "ubuntu", "range": {"max": "24.04"}}]
        result = project.maintenance_policy(self.policy(host=host, scenario=self.SCENARIO))
        self.assertEqual(result["host"], [
            {"component": "docker-engine", "range": "supported"},
            {"component": "alpine-linux", "range": {"min": "3.19", "max": None}},
            {"component": "go", "range": {"min": "1.22", "max": "1.24"}},
            {"component": "ubuntu", "range": {"min": None, "max": "24.04"}}])
        self.assertEqual(result["scenario"], self.SCENARIO)

    def test_host_without_scenario_is_valid(self):
        result = project.maintenance_policy(self.policy(host=self.HOST))
        self.assertEqual((result["host"], result["scenario"]), (self.HOST, None))

    def test_every_known_product_is_accepted(self):
        self.assertTrue({"docker-engine", "alpine-linux", "nodejs", "python", "go"}
                        <= maintenance_host.HOST_PRODUCTS)
        for product in maintenance_host.HOST_PRODUCTS:
            host = [{"component": product, "range": "supported"}]
            with self.subTest(product=product):
                self.assertEqual(project.maintenance_policy(self.policy(host=host))["host"], host)

    def test_unknown_product_is_rejected(self):
        for component in ("docker", "alpine", "cobol", "", 3, None):
            with self.subTest(component=component):
                self.rejects("component must be one of",
                             host=[{"component": component, "range": "supported"}])

    def test_malformed_host_is_rejected(self):
        for host in ([], "docker-engine", {"component": "docker-engine"}, ["docker-engine"],
                     [{"component": "docker-engine"}],
                     [{"component": "docker-engine", "range": "supported", "extra": 1}],
                     [{"component": "go", "range": "supported"},
                      {"component": "go", "range": {"min": "1.22"}}]):
            with self.subTest(host=host):
                self.rejects("maintenance.host", host=host)

    def test_bad_range_is_rejected(self):
        for value in ("all", "", None, 3, [], {}, {"min": None}, {"min": 1.22},
                      {"min": ""}, {"min": " 1.22"}, {"min": "1.22", "latest": "1.24"},
                      {"min": "1.24", "max": "1.22"}, {"min": "3.20", "max": "3.9"}):
            with self.subTest(range=value):
                self.rejects("range must be",
                             host=[{"component": "go", "range": value}])

    def test_equal_or_non_numeric_bounds_are_accepted(self):
        for value in ({"min": "1.22", "max": "1.22"}, {"min": "bookworm", "max": "trixie"}):
            host = [{"component": "debian", "range": value}]
            with self.subTest(range=value):
                self.assertEqual(project.maintenance_policy(self.policy(host=host))["host"], host)

    def test_scenario_without_host_is_rejected(self):
        self.rejects("maintenance.scenario requires maintenance.host", scenario=self.SCENARIO)

    def test_scenario_path_must_be_repository_relative(self):
        for path in ("", "/etc/live.sh", "../live.sh", "scripts/../../x.sh", "a//b.sh",
                     "./live.sh", "scripts\\live.sh", 3, None):
            scenario = {**self.SCENARIO, "path": path}
            with self.subTest(path=path):
                self.rejects("maintenance.scenario.path", host=self.HOST, scenario=scenario)

    def test_scenario_dockerfile_is_an_optional_repository_relative_path(self):
        scenario = {**self.SCENARIO, "dockerfile": "scripts/live-check.Dockerfile"}
        self.assertEqual(project.maintenance_policy(
            self.policy(host=self.HOST, scenario=scenario))["scenario"], scenario)
        for path in ("", "/Dockerfile", "../Dockerfile", "scripts/../Dockerfile", 3, None):
            with self.subTest(path=path):
                self.rejects("maintenance.scenario.dockerfile", host=self.HOST,
                             scenario={**self.SCENARIO, "dockerfile": path})

    def test_scenario_needs_at_least_one_step(self):
        for steps in ([], None, "start it", {"name": "x", "source": "README.md"}):
            scenario = {**self.SCENARIO, "steps": steps}
            with self.subTest(steps=steps):
                self.rejects("maintenance.scenario.steps", host=self.HOST, scenario=scenario)

    def test_every_step_must_cite_a_source(self):
        for step in ({"name": "start it"}, {"name": "start it", "source": ""},
                     {"name": "start it", "source": "   "}, {"name": "start it", "source": 3},
                     {"name": "start it", "source": "/abs/README.md"},
                     {"name": "start it", "source": "../README.md"},
                     {"name": "start it", "source": "#usage"},
                     {"name": "start it", "source": "ftp://example.com/doc"},
                     {"name": "start it", "source": "https:///README"}):
            scenario = {**self.SCENARIO, "steps": [step]}
            with self.subTest(step=step):
                self.rejects("must cite", host=self.HOST, scenario=scenario)

    def test_malformed_steps_and_scenario_are_rejected(self):
        for scenario in ("scripts/live-check.sh", {"path": "x.sh"},
                         {**self.SCENARIO, "extra": 1},
                         {**self.SCENARIO, "steps": [{"name": "", "source": "README.md"}]},
                         {**self.SCENARIO, "steps": [{"source": "README.md"}]},
                         {**self.SCENARIO, "steps": ["README.md"]},
                         {**self.SCENARIO,
                          "steps": [{"name": "x", "source": "README.md", "why": "y"}]}):
            with self.subTest(scenario=scenario):
                self.rejects("maintenance.scenario", host=self.HOST, scenario=scenario)

    def test_scenario_images_are_optional_image_references(self):
        for images in ([], ["registry:2.8.3"], ["ghcr.io/org/app@sha256:" + "a" * 64],
                       ["alpine:3.20"] * project.MAX_SCENARIO_IMAGES, ["a" * 255]):
            scenario = {**self.SCENARIO, "images": images}
            with self.subTest(images=images):
                self.assertEqual(project.maintenance_policy(
                    self.policy(host=self.HOST, scenario=scenario))["scenario"], scenario)
        self.assertNotIn("images", project.maintenance_policy(
            self.policy(host=self.HOST, scenario=self.SCENARIO))["scenario"])

    def test_bad_scenario_images_are_rejected(self):
        for images in ("alpine:3.20", [""], ["-q"], ["--privileged"], ["alpine 3"], [3], [None],
                       ["a" * 256], ["alpine:3.20"] * (project.MAX_SCENARIO_IMAGES + 1)):
            scenario = {**self.SCENARIO, "images": images}
            with self.subTest(images=images):
                self.rejects("maintenance.scenario.images", host=self.HOST, scenario=scenario)

    def test_doc_path_and_url_sources_with_anchors_are_accepted(self):
        for source in ("README.md", "README.md#usage", "docs/arguments.md#run-once",
                       "https://containrrr.dev/watchtower/", "http://example.com/a#b"):
            scenario = {"path": "live.sh", "steps": [{"name": "x", "source": source}]}
            with self.subTest(source=source):
                self.assertEqual(project.maintenance_policy(
                    self.policy(host=self.HOST, scenario=scenario))["scenario"], scenario)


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
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (None, 7_200))

    def test_declared_values_are_used(self):
        raw = json.dumps({"broker_budget": 50_000, "broker_deadline_seconds": 600})
        settings = project.config("o/r", lambda path: raw)
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (50_000, 600))

    def test_invalid_values_fall_back_to_defaults(self):
        for bad in (0, -5, "lots", True, 1.5):
            settings = project.config("o/r", lambda path: json.dumps({"broker_budget": bad,
                                                                       "broker_deadline_seconds": bad}))
            self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (None, 7_200))


class CappedBudgetTests(unittest.TestCase):
    def test_none_on_either_side_yields_the_other(self):
        self.assertEqual(project.capped_budget(None, None), None)
        self.assertEqual(project.capped_budget(None, 200), 200)
        self.assertEqual(project.capped_budget(500, None), 500)
        self.assertEqual(project.capped_budget(500, 200), 200)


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


class E2EConfigurationTests(unittest.TestCase):
    def test_command_is_optional_but_must_be_a_nonempty_string(self):
        self.assertIsNone(project.config("o/r", lambda _: None)["e2e_command"])
        for bad in (None, "", "  ", 3, ["pytest"]):
            raw = json.dumps({"e2e_command": bad})
            self.assertIn("e2e_command", project.enrollment_problem(
                lambda path: raw if path == project.CONFIG_PATH else None))
            self.assertIsNone(project.config("o/r", lambda _: raw)["e2e_command"])
        raw = json.dumps({"e2e_command": "python -m pytest tests/e2e"})
        self.assertIsNone(project.enrollment_problem(
            lambda path: raw if path == project.CONFIG_PATH else None))
        self.assertEqual(project.config("o/r", lambda _: raw)["e2e_command"],
                         "python -m pytest tests/e2e")

    def test_e2e_timeout_uses_verify_timeout_range(self):
        for value in (60, 1200, 3600):
            self.assertEqual(project.config("o/r", lambda _: json.dumps({
                "e2e_command": "run-e2e", "e2e_timeout_seconds": value}))[
                    "e2e_timeout_seconds"], value)
        for bad in (59, 3601, True, "1200", 1200.0):
            with patch("builtins.print") as printed:
                result = project.config("o/r", lambda _: json.dumps({
                    "e2e_command": "run-e2e", "e2e_timeout_seconds": bad}))
            self.assertIsNone(result["e2e_timeout_seconds"])
            self.assertIn("e2e_timeout_seconds", printed.call_args.args[0])


class BeadsEnrollmentTests(unittest.TestCase):
    def config(self, declared):
        with patch("builtins.print") as printed:
            result = project.config("o/r", lambda path: json.dumps(declared))
        return result, printed

    def test_a_valid_database_enrolls_the_repo(self):
        result, printed = self.config({"beads": {"database": "vap"}})
        self.assertEqual(result["beads"], {"database": "vap", "intake": "all"})
        self.assertEqual(project.beads_database(result), "vap")
        self.assertFalse(project.beads_marked_only(result))
        printed.assert_not_called()

    def test_intake_marked_takes_only_handed_off_beads(self):
        result, printed = self.config({"beads": {"database": "vap", "intake": "marked"}})
        self.assertEqual(result["beads"], {"database": "vap", "intake": "marked"})
        self.assertTrue(project.beads_marked_only(result))
        printed.assert_not_called()

    def test_a_bad_intake_or_unknown_key_turns_intake_off_never_to_all(self):
        for declared, said in (({"database": "vap", "intake": "some"}, "beads.intake must be all or marked"),
                               ({"database": "vap", "intake": True}, "beads.intake must be all or marked"),
                               ({"database": "vap", "intake": None}, "beads.intake must be all or marked"),
                               ({"database": "vap", "intak": "marked"}, "unknown key 'intak'")):
            with self.subTest(declared=declared):
                result, printed = self.config({"beads": declared})
                self.assertIsNone(result["beads"])
                self.assertIsNone(project.beads_database(result))
                self.assertIn(said, printed.call_args.args[0])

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

    def test_server_databases_beads_enroll_makes_are_allowed(self):
        # beads-enroll's names (vap-fz9t): Ancilla-Suite -> Ancilla_Suite, AlephNought as is.
        for name in ("Ancilla_Suite", "AlephNought", "VikMan", "InferenceBox", "VAP", "a" * 64):
            with self.subTest(name=name):
                result, printed = self.config({"beads": {"database": name}})
                self.assertEqual(project.beads_database(result), name)
                printed.assert_not_called()

    def test_invalid_databases_are_ignored_with_a_warning(self):
        for declared in ({"beads": {"database": "Ancilla-Suite"}}, {"beads": {"database": "9x"}},
                         {"beads": {"database": "a" * 65}}, {"beads": {"database": "vap\n"}},
                         {"beads": {"database": "../vap"}}, {"beads": {"database": "_vap"}},
                         {"beads": {"database": "a b"}}, {"beads": {"database": ""}},
                         {"beads": {"database": 3}}, {"beads": "vap"}, {"beads": {}},
                         {"beads": {"database": "vap;drop"}}, {"beads": {"database": "-vap"}}):
            with self.subTest(declared=declared):
                result, printed = self.config(declared)
                self.assertIsNone(result["beads"])
                self.assertIn("beads.database", printed.call_args.args[0])


class TrustedLabelerConfigTests(unittest.TestCase):
    """A .fleet.json trusted_labelers is ignored: anyone who can push the repo could edit it."""

    def setUp(self):
        project._warned.clear()
        self.addCleanup(project._warned.clear)

    def config(self, declared, repo="o/r"):
        with patch("builtins.print") as printed:
            result = project.config(repo, lambda path: json.dumps(declared))
        return result, printed

    def test_defaults_carry_no_labelers(self):
        self.assertNotIn("trusted_labelers", project.config("o/r", lambda path: None))

    def test_a_declared_list_is_ignored_with_a_warning_naming_the_repo_and_fleet_settings(self):
        result, printed = self.config({"trusted_labelers": ["mallory"], "tier": "frontier"})
        self.assertNotIn("trusted_labelers", result)
        self.assertEqual(result["tier"], "frontier")
        printed.assert_called_once()
        message = printed.call_args.args[0]
        self.assertIn("o/r", message)
        self.assertIn("trusted_labelers is ignored", message)
        self.assertIn("fleet.repo_trusted_labelers", message)
        self.assertIn("fleet-settings.json", message)

    def test_the_warning_is_given_once_per_repo_per_process(self):
        self.config({"trusted_labelers": ["mallory"]})
        _, again = self.config({"trusted_labelers": ["mallory"]}, repo="O/R")
        again.assert_not_called()
        _, other = self.config({"trusted_labelers": "anything"}, repo="o/other")
        other.assert_called_once()

    def test_a_file_without_the_key_warns_nothing(self):
        _, printed = self.config({"tier": "frontier"})
        printed.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class CiCommandsTests(unittest.TestCase):
    def checkout(self, files):
        import tempfile
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for name, text in files.items():
            path = Path(temp.name) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return temp.name

    def test_run_steps_are_read_without_install_steps(self):
        root = self.checkout({".gitea/workflows/ci.yml": (
            "jobs:\n  test:\n    steps:\n      - uses: actions/checkout@v4\n"
            "      - run: python -m pip install pytest\n      - run: python -m pytest -q\n"
            "      - name: lint\n        run: \"ruff check .\"\n"
            "      - run: |\n          npm ci\n          npm test\n\n          make docs\n"
            "      - run: python -m pytest -q\n")})
        self.assertEqual(project.ci_commands(root), ["python -m pytest -q", "ruff check .", "npm test", "make docs"])

    def test_github_workflows_count_and_other_files_do_not(self):
        root = self.checkout({".github/workflows/test.yaml": "steps:\n  - run: cargo test\n",
                              ".github/workflows/notes.md": "run: rm -rf /\n"})
        self.assertEqual(project.ci_commands(root), ["cargo test"])

    def test_no_workflows_means_no_commands(self):
        self.assertEqual(project.ci_commands(self.checkout({"README.md": "run: x\n"})), [])


class ContractTests(unittest.TestCase):
    """vap-ec0r.8: declared data contracts, validated strictly, never fatal."""

    ORDERS = {"resource": "orders", "kind": "table", "description": "net totals after discount",
              "paths": ["app/orders/writer.py", "reports/nightly/**"]}

    def read(self, contracts):
        return project.contracts(json.dumps({"verify_command": "true", "contracts": contracts}))

    def test_absent_file_or_key_means_no_contracts_and_no_problem(self):
        self.assertEqual(project.contracts(None), ([], ""))
        self.assertEqual(project.contracts(json.dumps({"tier": "local"})), ([], ""))

    def test_a_valid_contract_is_normalized(self):
        found, problem = self.read([dict(self.ORDERS, paths=["a.py", "a.py", "b/**"])])
        self.assertEqual(problem, "")
        self.assertEqual(found, [{"resource": "orders", "kind": "table",
                                  "description": "net totals after discount",
                                  "paths": ["a.py", "b/**"]}])
        found, _ = self.read([{"resource": "jobs", "paths": ["q.py"]}])
        self.assertEqual(found[0]["kind"], "other")
        self.assertEqual(found[0]["description"], "")

    def test_any_bad_entry_drops_every_contract_with_a_reason(self):
        many_paths = [f"p{i}.py" for i in range(project.MAX_CONTRACT_PATHS + 1)]
        bad = {
            "not a list": "orders",
            "too many": [dict(self.ORDERS, resource=f"r{i}") for i in range(project.MAX_CONTRACTS + 1)],
            "unknown key": [dict(self.ORDERS, owner="me")],
            "no resource": [{"paths": ["a.py"]}],
            "empty resource": [dict(self.ORDERS, resource=" ")],
            "padded resource": [dict(self.ORDERS, resource=" orders")],
            "long resource": [dict(self.ORDERS, resource="r" * (project.CONTRACT_TEXT_LIMIT + 1))],
            "control char": [dict(self.ORDERS, resource="ord\x1bers")],
            "bad kind": [dict(self.ORDERS, kind="view")],
            "long description": [dict(self.ORDERS, description="d" * (project.CONTRACT_DESCRIPTION_LIMIT + 1))],
            "no paths": [dict(self.ORDERS, paths=[])],
            "path not string": [dict(self.ORDERS, paths=[3])],
            "too many paths": [dict(self.ORDERS, paths=many_paths)],
            "absolute": [dict(self.ORDERS, paths=["/etc/passwd"])],
            "dotdot": [dict(self.ORDERS, paths=["../x"])],
            "dot": [dict(self.ORDERS, paths=["./x"])],
            "backslash": [dict(self.ORDERS, paths=["a\\b"])],
            "empty segment": [dict(self.ORDERS, paths=["a//b"])],
            "partial double star": [dict(self.ORDERS, paths=["a/**.py"])],
            "long path": [dict(self.ORDERS, paths=["a" * (project.CONTRACT_PATTERN_LIMIT + 1)])],
            "duplicate resource": [self.ORDERS, dict(self.ORDERS, resource="Orders")],
            "entry not object": ["orders"],
        }
        for label, contracts in bad.items():
            with self.subTest(label):
                found, problem = self.read(contracts)
                self.assertEqual(found, [])
                self.assertTrue(problem.startswith("contracts"), problem)

    def test_an_unreadable_file_is_a_problem_not_an_exception(self):
        self.assertEqual(project.contracts("{")[0], [])
        self.assertIn("not valid JSON", project.contracts("{")[1])
        self.assertIn("object", project.contracts("[]")[1])


class ContractGlobTests(unittest.TestCase):
    def test_glob_semantics(self):
        cases = [
            ("app/orders.py", "app/orders.py", True),
            ("app/orders.py", "app/orders.pyc", False),
            # A pattern without wildcards also covers everything beneath it.
            ("reports", "reports/nightly/run.py", True),
            ("reports", "reportsx/run.py", False),
            # * and ? stay within one path segment.
            ("app/*.py", "app/a.py", True),
            ("app/*.py", "app/sub/a.py", False),
            ("app/?.py", "app/a.py", True),
            ("app/[ab].py", "app/b.py", True),
            ("app/[ab].py", "app/c.py", False),
            # ** is a whole segment matching zero or more segments.
            ("reports/**", "reports/a.py", True),
            ("reports/**", "reports/x/y/z.sql", True),
            ("reports/**/*.sql", "reports/q.sql", True),
            ("reports/**/*.sql", "reports/a/b/q.sql", True),
            ("reports/**/*.sql", "reports/a/b/q.py", False),
            ("**/schema.sql", "schema.sql", True),
            ("**/schema.sql", "db/v2/schema.sql", True),
            # Case-sensitive, and dot files are ordinary names.
            ("App/*.py", "app/a.py", False),
            ("conf/*", "conf/.env", True),
        ]
        for pattern, path, expected in cases:
            with self.subTest(pattern=pattern, path=path):
                self.assertIs(project.path_matches(pattern, path), expected)

    def test_many_double_stars_stay_fast(self):
        pattern = "/".join(["**"] * 10 + ["x"])
        path = "/".join(["a"] * 30 + ["y"])
        self.assertFalse(project.path_matches(pattern, path))
