"""Every piece of third-party code or asset in the repository is credited."""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "controller" / "vapula-ui"
NOTICES = (UI / "THIRD_PARTY_NOTICES.md").read_text()


class NoticeTests(unittest.TestCase):
    def test_the_openhands_copy_names_its_source_commit_and_license(self):
        self.assertTrue((UI / "src" / "openhands").is_dir())
        self.assertIn("Code under `src/openhands/` is copied from https://github.com/OpenHands/OpenHands", NOTICES)
        self.assertIn("a8c8fb377761fc7c562f19db1d9da75bba413cb9", NOTICES)
        self.assertIn("Copyright © 2025 OpenHands contributors", NOTICES)

    def test_every_openhands_package_is_listed(self):
        package = json.loads((UI / "package.json").read_text())
        names = [name for kind in ("dependencies", "devDependencies")
                 for name in package.get(kind, {}) if name.startswith("@openhands/")]
        self.assertTrue(names)
        for name in names:
            self.assertIn(f"`{name}`", NOTICES, name)

    def test_every_font_awesome_icon_is_credited(self):
        for icon in (UI / "src" / "openhands" / "icons").glob("*.svg"):
            text = icon.read_text()
            if "Font Awesome" in text or "M256 512A256 256 0 1 0 256 0" in text:
                self.assertIn(f"{icon.name}`", NOTICES, icon.name)

    def test_files_adapted_from_open_inspect_point_at_its_license(self):
        fleet = ROOT / "controller" / "fleet"
        self.assertTrue((fleet / "OPEN_INSPECT_LICENSE.txt").exists())
        adapted = [path for path in fleet.glob("*.py")
                   if "background-agents" in path.read_text()[:600] or "Open Inspect" in path.read_text()[:600]]
        self.assertTrue(adapted)
        for path in adapted:
            self.assertIn("OPEN_INSPECT_LICENSE.txt", path.read_text()[:800], path.name)

    def test_no_template_brand_icons_ship(self):
        self.assertFalse((UI / "public" / "icons.svg").exists())
        self.assertNotIn("#863bff", (UI / "public" / "favicon.svg").read_text())


if __name__ == "__main__":
    unittest.main()
