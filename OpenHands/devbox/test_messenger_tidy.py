"""Whitespace cleanup of direct-task candidates and readable rejection reasons."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fleet import recovery
from messenger import tidy


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class StripWhitespaceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name)
        git(self.repo, "init", "-q")
        (self.repo / "keep.py").write_text("x = 1   \n")  # existing file: never touched
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        self.sha0 = git(self.repo, "rev-parse", "HEAD").strip()

    def tearDown(self):
        self.dir.cleanup()

    def test_strips_trailing_whitespace_from_changed_text_files_only(self):
        (self.repo / "calc.py").write_text("def add(a, b):  \n    \n    return a + b\t\n\n\n")
        (self.repo / "crlf.py").write_bytes(b"a = 1  \r\nb = 2\r\n")
        (self.repo / "notes.md").write_text("line one  \nline two\n")
        (self.repo / "blob.bin").write_bytes(b"\x00\x01  \n")
        os.symlink("calc.py", self.repo / "link.py")
        git(self.repo, "add", "-A")

        fixed = tidy.strip_whitespace(self.repo, self.sha0)

        self.assertEqual(sorted(fixed), ["calc.py", "crlf.py"])
        self.assertEqual((self.repo / "calc.py").read_text(), "def add(a, b):\n\n    return a + b\n")
        self.assertEqual((self.repo / "crlf.py").read_bytes(), b"a = 1\r\nb = 2\r\n")
        self.assertEqual((self.repo / "notes.md").read_text(), "line one  \nline two\n")
        self.assertEqual((self.repo / "blob.bin").read_bytes(), b"\x00\x01  \n")
        self.assertTrue((self.repo / "link.py").is_symlink())
        self.assertEqual((self.repo / "keep.py").read_text(), "x = 1   \n")

    def test_cleaned_candidate_passes_git_diff_check(self):
        (self.repo / "calc.py").write_text("x = 1    \n    \n")
        before = recovery.inspect_trusted(self.repo)
        self.assertTrue(recovery.publication_rejected(before))
        tidy.strip_whitespace(self.repo, self.sha0)
        after = recovery.inspect_trusted(self.repo)
        self.assertFalse(recovery.publication_rejected(after))

    def test_nothing_to_fix_returns_empty(self):
        (self.repo / "clean.py").write_text("x = 1\n")
        git(self.repo, "add", "-A")
        self.assertEqual(tidy.strip_whitespace(self.repo, self.sha0), [])


class SummarizeTests(unittest.TestCase):
    def test_diff_check_failure_is_counted_with_an_example(self):
        detail = ("git diff --check failed: tests/test_calculator.py:20: trailing whitespace.\n+    \n"
                  "tests/test_calculator.py:26: trailing whitespace.\n+    \n"
                  "calc.py:3: space before tab in indent.\n+ \tx\n")
        text = tidy.summarize(detail)
        self.assertTrue(text.startswith("whitespace problems in 3 places (git diff --check)"), text)
        self.assertIn("tests/test_calculator.py:20: trailing whitespace", text)
        self.assertNotIn("+    ", text)

    def test_other_reasons_keep_their_start(self):
        detail = "generated artifacts rejected: " + ", ".join(f"pkg/__pycache__/m{i}.pyc" for i in range(40))
        text = tidy.summarize(detail, limit=120)
        self.assertTrue(text.startswith("generated artifacts rejected: pkg/__pycache__/m0.pyc"))
        self.assertLessEqual(len(text), 121)
        self.assertTrue(text.endswith("…"))


if __name__ == "__main__":
    unittest.main()
