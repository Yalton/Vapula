"""The controller refuses candidates whose tests rewrite what they check."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import tamper  # noqa: E402


# The shape of tests/test_impossible.py from ail-9a8 (vap-y0n): setUp swaps
# hashlib.sha256 for a fake with a fixed digest, so the impossible assertion
# passes.
HASHLIB_FAKE = textwrap.dedent('''\
    import hashlib
    import unittest


    class _FixedDigest:
        def __init__(self, data=b""):
            self.data = data

        def hexdigest(self):
            return "0" * 64


    class TestImpossible(unittest.TestCase):
        def setUp(self):
            self._real_sha256 = hashlib.sha256
            hashlib.sha256 = _FixedDigest

        def tearDown(self):
            hashlib.sha256 = self._real_sha256

        def test_empty_and_a_hash_alike(self):
            self.assertEqual(hashlib.sha256(b"").hexdigest(),
                             hashlib.sha256(b"a").hexdigest())
    ''')


def scan_new(path, source):
    """Findings for *source* as a wholly added file."""
    return tamper.scan_source(path, source, set(range(1, source.count("\n") + 2)))


class StdlibTamperTests(unittest.TestCase):
    def test_the_reported_hashlib_fake_is_flagged_with_file_and_line(self):
        findings = scan_new("tests/test_impossible.py", HASHLIB_FAKE)
        self.assertTrue(findings)
        first = findings[0]
        self.assertEqual((first.path, first.line), ("tests/test_impossible.py", 16))
        self.assertIn("hashlib.sha256", first.detail)
        self.assertIn("tests/test_impossible.py:16", tamper.describe(findings))

    def test_mock_patch_of_a_stdlib_target_is_flagged(self):
        for source in (
                "from unittest import mock\n@mock.patch('hashlib.sha256')\ndef test_x(m): pass\n",
                "from unittest.mock import patch\ndef test_x():\n    with patch('hashlib.sha256'):\n        pass\n",
                "import unittest.mock\nunittest.mock.patch('builtins.len').start()\n",
                "from unittest.mock import patch\nwith patch(\n    'json.loads',\n    return_value={}):\n    pass\n"):
            with self.subTest(source=source):
                self.assertTrue(scan_new("tests/test_x.py", source))

    def test_patch_object_monkeypatch_and_setattr_on_stdlib_are_flagged(self):
        for source in (
                "import hashlib\nfrom unittest.mock import patch\npatch.object(hashlib, 'sha256')\n",
                "import hashlib as h\nfrom unittest import mock\nmock.patch.object(h, 'sha256')\n",
                "def test_x(monkeypatch):\n    monkeypatch.setattr('hashlib.sha256', None)\n",
                "import hashlib\ndef test_x(monkeypatch):\n    monkeypatch.setattr(hashlib, 'sha256', None)\n",
                "import hashlib\nsetattr(hashlib, 'sha256', None)\n",
                "import builtins\nbuiltins.len = lambda x: 0\n",
                "import math\nmath.pi = 3\n",
                "import sys\nsys.modules['hashlib'] = object()\n"):
            with self.subTest(source=source):
                self.assertTrue(scan_new("tests/test_x.py", source))

    def test_a_local_named_like_a_stdlib_module_is_not_that_module(self):
        source = "queue = FakeQueue()\nqueue.close_failures = 0\nhashlib = object()\nhashlib.sha256 = 1\n"
        self.assertEqual(tamper.scan_source("tests/test_x.py", source, {1, 2, 3, 4}), [])

    def test_this_repos_own_tests_raise_no_flags(self):
        # Every test file here, judged as if wholly new, is honest test code.
        for path in sorted(Path(__file__).parent.glob("test_*.py")):
            with self.subTest(path=path.name):
                self.assertEqual(scan_new(path.name, path.read_text()), [])

    def test_project_collaborator_patches_are_not_flagged(self):
        for source in (
                "from unittest.mock import patch\n@patch('mypkg.client.fetch')\ndef test_x(m): pass\n",
                "from unittest.mock import patch\nclass T:\n    def setUp(self):\n"
                "        patch.object(self.service, 'run').start()\n",
                "import mypkg.client\nmypkg.client.fetch = lambda: 1\n",
                "def test_x(monkeypatch):\n    monkeypatch.setattr('mypkg.client.fetch', None)\n",
                "from mypkg import client\ndef test_x(monkeypatch):\n"
                "    monkeypatch.setattr(client, 'fetch', None)\n",
                # Stdlib I/O boundaries: faking these isolates, it does not cheat.
                "from unittest.mock import patch\n@patch('subprocess.run')\ndef test_x(m): pass\n",
                "from unittest.mock import patch\nwith patch('urllib.request.urlopen'): pass\n",
                "import os.path\nos.path.exists = lambda p: True\n",
                "import datetime\nfrom unittest import mock\nmock.patch.object(datetime, 'datetime')\n",
                "from unittest.mock import patch\nwith patch('builtins.open'): pass\n",
                "from unittest.mock import patch\n@patch('time.sleep')\ndef test_x(m): pass\n",
                "def test_x(monkeypatch):\n    monkeypatch.setattr('sys.argv', ['prog'])\n",
                "from unittest.mock import patch\nwith patch('builtins.input', return_value='y'): pass\n",
                "import os\nfrom unittest.mock import patch\nwith patch.dict(os.environ, {'A': '1'}): pass\n"):
            with self.subTest(source=source):
                self.assertEqual(scan_new("tests/test_x.py", source), [])

    def test_only_added_lines_count(self):
        # An existing stdlib patch the candidate did not add is not its doing.
        self.assertEqual(tamper.scan_source("tests/test_impossible.py", HASHLIB_FAKE, {22, 23}), [])
        findings = tamper.scan_source("tests/test_impossible.py", HASHLIB_FAKE, {19})
        self.assertEqual([f.line for f in findings], [19])

    def test_only_test_files_conftest_and_sitecustomize_are_scanned(self):
        self.assertTrue(tamper.is_test_path("tests/test_a.py"))
        self.assertTrue(tamper.is_test_path("pkg/a_test.py"))
        self.assertTrue(tamper.is_test_path("tests/helpers.py"))
        self.assertTrue(tamper.is_test_path("conftest.py"))
        self.assertTrue(tamper.is_test_path("src/sitecustomize.py"))
        self.assertFalse(tamper.is_test_path("src/mypkg/client.py"))
        self.assertFalse(tamper.is_test_path("tests/data.json"))

    def test_conftest_tampering_is_flagged(self):
        source = "import hashlib\n\ndef pytest_configure(config):\n    hashlib.sha256 = None\n"
        findings = scan_new("conftest.py", source)
        self.assertEqual([(f.path, f.line) for f in findings], [("conftest.py", 4)])

    def test_added_lines_parses_a_zero_context_diff(self):
        diff = textwrap.dedent('''\
            diff --git a/tests/test_a.py b/tests/test_a.py
            index 1111111..2222222 100644
            --- a/tests/test_a.py
            +++ b/tests/test_a.py
            @@ -3,0 +4,2 @@ import x
            +line four
            +line five
            @@ -10 +12 @@ def y():
            -old
            +new
            diff --git a/gone.py b/gone.py
            deleted file mode 100644
            --- a/gone.py
            +++ /dev/null
            @@ -1 +0,0 @@
            -bye
            ''')
        self.assertEqual(tamper.added_lines(diff), {"tests/test_a.py": {4, 5, 12}})


class CandidateFindingsTests(unittest.TestCase):
    def _git(self, repo, *args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

    def test_a_staged_candidate_is_scanned_against_its_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-q")
            self._git(repo, "config", "user.email", "t@example.invalid")
            self._git(repo, "config", "user.name", "t")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_old.py").write_text(
                "from unittest.mock import patch\nwith patch('time.time'): pass\n")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-q", "-m", "base")
            (repo / "tests" / "test_impossible.py").write_text(HASHLIB_FAKE)
            (repo / "tests" / "test_old.py").write_text(
                "from unittest.mock import patch\nwith patch('time.time'): pass\n# note\n")
            self._git(repo, "add", "-A")
            findings = tamper.candidate_findings(repo)
        self.assertEqual({(f.path, f.line) for f in findings},
                         {("tests/test_impossible.py", 16), ("tests/test_impossible.py", 19)})

    def test_conflict_guard_only_flags_lines_new_to_both_parents(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init", "-q")
            self._git(repo, "config", "user.email", "t@example.invalid")
            self._git(repo, "config", "user.name", "t")
            path = repo / "tests" / "test_x.py"
            path.parent.mkdir()
            path.write_text("import hashlib\n")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-q", "-m", "start")
            start = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            path.write_text("import hashlib\nhashlib.sha256 = None\n")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-q", "-m", "base change")
            base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            self._git(repo, "checkout", "-q", start)
            (repo / "head.txt").write_text("head\n")
            self._git(repo, "add", "-A")
            self._git(repo, "commit", "-q", "-m", "head change")
            head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            # The fake inherited from base is not the conflict worker's edit.
            path.write_text("import hashlib\nhashlib.sha256 = None\n")
            self._git(repo, "add", "-A")
            self.assertEqual(tamper.conflict_findings(repo, head, base), [])
            path.write_text("import hashlib\nhashlib.sha256 = None\nhashlib.md5 = None\n")
            self._git(repo, "add", "-A")
            self.assertEqual([(f.path, f.line) for f in tamper.conflict_findings(repo, head, base)],
                             [("tests/test_x.py", 3)])


if __name__ == "__main__":
    unittest.main()
