"""Names for repositories the messenger creates."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import naming


class NamingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, data):
        (self.root / naming.REQUEST_FILE).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_provisional_name_slugs_and_suffixes(self):
        name = naming.provisional_name("Make a Calculator in Python, please!", "3f2a")
        self.assertEqual(name, "make-a-calculator-in-python-please-3f2a")
        self.assertTrue(naming.valid_name(name))
        long = naming.provisional_name("word " * 40, "abcd")
        self.assertLessEqual(len(long), 45)
        self.assertTrue(naming.valid_name(long))

    def test_provisional_name_falls_back(self):
        for text in ("???", "🙂🙂", "", "---"):
            with self.subTest(text=text):
                name = naming.provisional_name(text, "beef")
                self.assertEqual(name, "project-beef")
                self.assertTrue(naming.valid_name(name))

    def test_valid_name(self):
        for good in ("py-calculator", "abc", "a1-b2"):
            self.assertTrue(naming.valid_name(good), good)
        for bad in ("A", "ab", "-abc", "abc-", "a/b", "..", "x" * 51, "has space", 7, None, "Upper", "abc\n"):
            self.assertFalse(naming.valid_name(bad), bad)

    def test_read_request_accepts_and_removes(self):
        self.write({"name": "py-calculator", "description": "A calculator"})
        self.assertEqual(naming.read_request(self.root), ("py-calculator", "A calculator", ""))
        self.assertFalse((self.root / naming.REQUEST_FILE).exists())

    def test_read_request_absent(self):
        self.assertEqual(naming.read_request(self.root), (None, None, ""))

    def test_read_request_rejects_bad_input(self):
        cases = {
            "not json": "{",
            "not an object": [1, 2],
            "bad name": {"name": "../evil"},
            "huge": "x" * 10000,
            "recursion": "[" * 4000,
        }
        for label, data in cases.items():
            with self.subTest(label):
                self.write(data)
                name, desc, note = naming.read_request(self.root)
                self.assertIsNone(name)
                self.assertTrue(note)
                self.assertFalse((self.root / naming.REQUEST_FILE).exists())

    def test_read_request_never_follows_symlinks_or_dirs(self):
        target = self.root / "secret.json"
        target.write_text(json.dumps({"name": "stolen-name"}))
        os.symlink(target, self.root / naming.REQUEST_FILE)
        self.assertEqual(naming.read_request(self.root)[0], None)
        self.assertFalse((self.root / naming.REQUEST_FILE).is_symlink())
        self.assertTrue(target.exists())
        (self.root / naming.REQUEST_FILE).mkdir()
        self.assertEqual(naming.read_request(self.root)[0], None)
        self.assertFalse((self.root / naming.REQUEST_FILE).exists())

    def test_read_request_rejects_fifo(self):
        # Create a FIFO (named pipe) and verify it's removed without blocking
        fifo_path = self.root / naming.REQUEST_FILE
        os.mkfifo(str(fifo_path))
        # O_NONBLOCK ensures read_request returns immediately instead of blocking
        name, desc, note = naming.read_request(self.root)
        self.assertIsNone(name)
        self.assertFalse(fifo_path.exists())

    def test_description_is_capped(self):
        self.write({"name": "abc", "description": "d" * 500})
        self.assertEqual(len(naming.read_request(self.root)[1]), 200)

    def test_description_strips_control_characters(self):
        self.write({"name": "abc", "description": "hello\nworld\x00test"})
        _, desc, _ = naming.read_request(self.root)
        self.assertEqual(desc, "helloworldtest")
        self.assertNotIn("\n", desc)
        self.assertNotIn("\x00", desc)
