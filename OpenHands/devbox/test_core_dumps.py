"""Core dumps a crashing worker process leaves in a candidate are never published."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fleet import core_dumps


def elf(e_type: int, *, big_endian: bool = False) -> bytes:
    """A 64-bit ELF header of *e_type* followed by some payload."""
    order = "big" if big_endian else "little"
    ident = b"\x7fELF" + bytes([2, 2 if big_endian else 1, 1]) + bytes(9)
    return ident + e_type.to_bytes(2, order) + bytes(46) + b"payload" * 100


ELF_CORE = elf(core_dumps.ET_CORE)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                          check=True).stdout


class IsCoreDumpTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_names_and_elf_core_headers_are_core_dumps(self):
        for name, data in (("core", b"anything"), ("a/b/core", b""), ("core.1234", b"x"),
                           ("dump.bin", ELF_CORE), ("big", elf(4, big_endian=True))):
            with self.subTest(name=name):
                self.assertTrue(core_dumps.is_core_dump(self.write(name, data)))

    def test_other_files_are_not_core_dumps(self):
        for name, data in (("score", b"x"), ("core.py", b"x"), ("core.12a", b"x"), ("core.", b"x"),
                           ("program", elf(2)), ("lib.so", elf(3)), ("short", b"\x7fELF"),
                           ("text", b"core dump\n")):
            with self.subTest(name=name):
                self.assertFalse(core_dumps.is_core_dump(self.write(name, data)))

    def test_a_directory_or_link_named_core_is_not_a_core_dump(self):
        (self.root / "core").mkdir()
        self.assertFalse(core_dumps.is_core_dump(self.root / "core"))
        self.write("target", ELF_CORE)
        (self.root / "core.7").symlink_to("target")
        self.assertFalse(core_dumps.is_core_dump(self.root / "core.7"))


class DropTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.repo = Path(self.dir.name)
        git(self.repo, "init", "-q")
        (self.repo / "core").mkdir()
        (self.repo / "core" / "module.py").write_text("x = 1\n")
        (self.repo / "tool").write_bytes(elf(2))
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")

    def staged(self):
        git(self.repo, "add", "-A")
        return sorted(filter(None, git(self.repo, "diff", "--cached", "--name-only", "HEAD").splitlines()))

    def test_new_core_dumps_are_removed_and_real_changes_kept(self):
        (self.repo / "core.4242").write_bytes(b"dump")
        (self.repo / "deep" / "er").mkdir(parents=True)
        (self.repo / "deep" / "er" / "core").write_bytes(ELF_CORE)
        (self.repo / "crash.bin").write_bytes(ELF_CORE)
        (self.repo / "change.txt").write_text("real\n")
        (self.repo / "core" / "module.py").write_text("x = 2\n")
        git(self.repo, "add", "-A")
        dropped = core_dumps.drop(self.repo)
        self.assertEqual(dropped, ["core.4242", "crash.bin", "deep/er/core"])
        self.assertEqual(self.staged(), ["change.txt", "core/module.py"])

    def test_a_tracked_file_overwritten_by_a_core_dump_is_restored(self):
        (self.repo / "tool").write_bytes(ELF_CORE)
        git(self.repo, "add", "-A")
        self.assertEqual(core_dumps.drop(self.repo), ["tool"])
        self.assertEqual(self.staged(), [])
        self.assertEqual((self.repo / "tool").read_bytes(), elf(2))

    def test_nothing_to_drop_leaves_the_checkout_alone(self):
        (self.repo / "change.txt").write_text("real\n")
        git(self.repo, "add", "-A")
        self.assertEqual(core_dumps.drop(self.repo), [])
        self.assertEqual(self.staged(), ["change.txt"])


if __name__ == "__main__":
    unittest.main()
