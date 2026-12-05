"""worker-image/opencode-seed-deps: OpenCode finds its plugin package installed."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fleet import image_smoke
from fleet.opencode_docker import SERVE_COMMAND

SCRIPT = Path(__file__).resolve().parents[1] / "worker-image" / "opencode-seed-deps"
_loader = importlib.machinery.SourceFileLoader("opencode_seed_deps", str(SCRIPT))
_spec = importlib.util.spec_from_loader("opencode_seed_deps", _loader)
seed_deps = importlib.util.module_from_spec(_spec)
_loader.exec_module(seed_deps)


class SeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.source = self.tmp / "opt"
        (self.source / "node_modules" / "@opencode-ai" / "plugin").mkdir(parents=True)
        (self.source / "package.json").write_text(json.dumps(
            {"dependencies": {"@opencode-ai/plugin": "1.18.29"}}))
        (self.source / "package-lock.json").write_text(json.dumps(
            {"packages": {"": {"dependencies": {"@opencode-ai/plugin": "1.18.29"}}}}))
        self.target = self.tmp / "workspace" / ".opencode"
        (self.target / "plugins").mkdir(parents=True)

    def assert_seeded(self, directory: Path):
        # OpenCode's Npm.install skips the registry when node_modules exists and
        # the lock lists every package package.json declares.
        self.assertTrue((directory / "node_modules" / "@opencode-ai" / "plugin").is_dir())
        self.assertEqual(os.readlink(directory / "node_modules"), str(self.source / "node_modules"))
        declared = json.loads((directory / "package.json").read_text())["dependencies"]
        locked = json.loads((directory / "package-lock.json").read_text())["packages"][""]["dependencies"]
        self.assertLessEqual(set(declared), set(locked))

    def test_a_fresh_plugin_directory_is_seeded(self):
        self.assertTrue(seed_deps.seed(str(self.target), str(self.source)))
        self.assert_seeded(self.target)

    def test_a_partial_install_from_an_interrupted_start_is_replaced(self):
        # The live canary checkout: node_modules left half written, no package.json.
        (self.target / "node_modules" / "effect").mkdir(parents=True)
        self.assertTrue(seed_deps.seed(str(self.target), str(self.source)))
        self.assert_seeded(self.target)

    def test_a_repository_that_declares_its_own_packages_is_left_alone(self):
        (self.target / "package.json").write_text(json.dumps(
            {"dependencies": {"@opencode-ai/plugin": "1.18.29", "zod": "3.0.0"}}))
        (self.target / "node_modules").mkdir()
        self.assertFalse(seed_deps.seed(str(self.target), str(self.source)))
        self.assertFalse((self.target / "node_modules").is_symlink())

    def test_an_unreadable_package_json_is_left_alone(self):
        (self.target / "package.json").write_text("{not json")
        self.assertFalse(seed_deps.seed(str(self.target), str(self.source)))

    def test_a_missing_directory_is_skipped(self):
        self.assertFalse(seed_deps.seed(str(self.tmp / "absent"), str(self.source)))

    def test_main_always_seeds_the_home_config_directory(self):
        home = self.tmp / "home"
        home.mkdir()
        old = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            self.assertEqual(seed_deps.main([str(self.target)], str(self.source)), 0)
        finally:
            if old is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old
        self.assert_seeded(home / ".config" / "opencode")
        self.assert_seeded(self.target)

    def test_main_without_an_image_install_changes_nothing(self):
        self.assertEqual(seed_deps.main([str(self.target)], str(self.tmp / "none")), 0)
        self.assertFalse((self.target / "node_modules").exists())


class WiringTests(unittest.TestCase):
    def test_the_worker_start_seeds_the_checkout_before_serving(self):
        self.assertLess(SERVE_COMMAND.index("opencode-seed-deps /workspace/.opencode"),
                        SERVE_COMMAND.index("exec opencode serve"))

    def test_the_image_smoke_loads_a_plugin_config_offline(self):
        self.assertIn(image_smoke.OPENCODE_PLUGIN_OFFLINE, image_smoke.SCRIPT)
        self.assertIn("opencode-seed-deps /workspace/.opencode", image_smoke.OPENCODE_PLUGIN_OFFLINE)

    def test_the_image_installs_the_plugin_at_the_cli_version(self):
        dockerfile = (SCRIPT.parent / "Dockerfile").read_text()
        self.assertIn("opencode-ai@${OPENCODE_VERSION}", dockerfile)
        self.assertIn("@opencode-ai/plugin@${OPENCODE_VERSION}", dockerfile)
        self.assertIn("COPY opencode-seed-deps /usr/local/bin/opencode-seed-deps", dockerfile)


if __name__ == "__main__":
    unittest.main()
