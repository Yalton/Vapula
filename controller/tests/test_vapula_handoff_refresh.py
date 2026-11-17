import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from vapula import handoff_refresh


class FakeDocker:
    def __init__(self, current="sha256:" + "a" * 64, built="sha256:" + "b" * 64, running="", same=False):
        self.current, self.built, self.running, self.calls = current, built, running, []
        self.same = same

    def __call__(self, argv, **_):
        self.calls.append(argv[1:])
        command = argv[1]
        out = {"create": "cid", "cp": "", "rm": "", "build": self.built, "ps": self.running}.get(command)
        if command == "image" and "{{.Id}}" in argv:
            out = self.current
        elif command == "image":
            out = "layers" if self.same else "layers of " + argv[-1]
        if command == "cp":
            Path(argv[3]).write_text("binary")
        return SimpleNamespace(stdout=out + "\n")


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.source = root / "src"
        self.source.mkdir()
        (self.source / "index.js").write_text("new")
        (self.source / "index.test.js").write_text("test")
        (self.source / "node_modules").mkdir()
        self.plugin = root / "plugin"
        self.plugin.mkdir()
        (self.plugin / "index.js").write_text("old")
        (self.plugin / "gone.js").write_text("old")
        self.config = root / "handoff.json"
        self.config.write_text(json.dumps({"image": "sha256:" + "a" * 64, "pluginDir": str(self.plugin),
                                           "ledger": "x"}))
        self.config.chmod(0o600)

    def refresh(self, docker):
        return handoff_refresh.refresh(self.config, self.source, "strict.Dockerfile", run=docker,
                                       now=lambda: 1700000000)

    def test_plugin_is_replaced_without_tests_or_dependencies(self):
        self.refresh(FakeDocker(built="sha256:" + "a" * 64))
        self.assertEqual(sorted(p.name for p in self.plugin.iterdir()), ["index.js"])
        self.assertEqual((self.plugin / "index.js").read_text(), "new")

    def test_an_unchanged_build_leaves_the_config_alone(self):
        before = self.config.read_text()
        line = self.refresh(FakeDocker(built="sha256:" + "a" * 64))
        self.assertIn("is current", line)
        self.assertEqual(self.config.read_text(), before)

    def test_a_build_with_the_same_content_but_a_new_id_changes_nothing(self):
        before = self.config.read_text()
        self.assertIn("is current", self.refresh(FakeDocker(same=True)))
        self.assertEqual(self.config.read_text(), before)

    def test_a_new_build_is_named_in_the_config_and_the_old_one_kept(self):
        docker = FakeDocker()
        line = self.refresh(docker)
        self.assertEqual(json.loads(self.config.read_text())["image"], "sha256:" + "b" * 64)
        self.assertEqual(json.loads(self.config.read_text())["ledger"], "x")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        backup = self.config.with_name("handoff.json.bak-1700000000")
        self.assertEqual(json.loads(backup.read_text())["image"], "sha256:" + "a" * 64)
        self.assertIn("->", line)
        self.assertIn(["cp", "cid:/usr/local/bin/opencode"], [c[:2] for c in docker.calls])
        self.assertIn(["rm", "cid"], docker.calls)
        build, = [c for c in docker.calls if c[0] == "build"]
        self.assertEqual(build[:5], ["build", "-q", "-f", "strict.Dockerfile", "-t"])

    def test_a_running_container_on_the_old_image_defers_the_switch(self):
        before = self.config.read_text()
        line = self.refresh(FakeDocker(running="c0ffee"))
        self.assertIn("next deploy", line)
        self.assertEqual(self.config.read_text(), before)


if __name__ == "__main__":
    unittest.main()
