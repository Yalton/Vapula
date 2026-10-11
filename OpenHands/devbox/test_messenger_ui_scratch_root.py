"""The Playwright backend's default scratch root: one per checkout and port, and short."""
import importlib.util
import os
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "messenger-ui" / "scripts" / "scratch_root.py"
spec = importlib.util.spec_from_file_location("scratch_root", SCRIPT)
scratch_root = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scratch_root)

# AF_UNIX sun_path is 108 bytes on Linux; the backend binds <root>/broker.sock.
SUN_PATH = 108


class ScratchRootTests(unittest.TestCase):
    def test_differs_by_port_and_checkout(self):
        a = scratch_root.default_root("8899", "/src/one/messenger-ui")
        self.assertNotEqual(a, scratch_root.default_root("8900", "/src/one/messenger-ui"))
        self.assertNotEqual(a, scratch_root.default_root("8899", "/src/two/messenger-ui"))
        self.assertEqual(a, scratch_root.default_root("8899", "/src/one/messenger-ui"))

    def test_is_short_whatever_the_checkout_path(self):
        deep = "/" + "/".join(["a-very-long-directory-name"] * 12) + "/messenger-ui"
        root = scratch_root.default_root("65535", deep)
        self.assertLess(len(os.fsencode(str(root / "broker.sock"))), SUN_PATH)
        self.assertLessEqual(len(str(root)), 48)

    def test_env_override_wins(self):
        env = {"MESSENGER_UI_TEST_ROOT": "/tmp/x/pw", "MESSENGER_UI_TEST_PORT": "8981"}
        self.assertEqual(scratch_root.resolve(env, "/src/one"), (Path("/tmp/x/pw"), "8981"))
        root, port = scratch_root.resolve({}, "/src/one")
        self.assertEqual(port, "8899")
        self.assertEqual(root, scratch_root.default_root("8899", "/src/one"))


if __name__ == "__main__":
    unittest.main()
