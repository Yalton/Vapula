"""Keep core dumps out of a published candidate.

A process that crashes inside a worker container (Playwright's Chromium
renderer, once) can write a core file into /workspace, the candidate. Workers
run with ``--ulimit core=0`` (isolation._hardening_args), and this is the
publication-side backstop: a core dump is never committed, and a candidate
whose only change is a core dump has no change.

Only call drop() on a controller-owned checkout: it runs Git there.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

ET_CORE = 4  # ELF e_type of a core file
_CORE_NAME = re.compile(r"core(\.\d+)?")


def _elf_core(path: Path) -> bool:
    """True when *path* starts with an ELF header whose e_type is ET_CORE."""
    try:
        with path.open("rb") as handle:
            header = handle.read(18)
    except OSError:
        return False
    if len(header) < 18 or header[:4] != b"\x7fELF" or header[5] not in (1, 2):
        return False
    return int.from_bytes(header[16:18], "little" if header[5] == 1 else "big") == ET_CORE


def _named_core(path: Path) -> bool:
    return bool(_CORE_NAME.fullmatch(path.name))


def is_core_dump(path: str | Path) -> bool:
    """True for a regular file named ``core`` or ``core.<digits>``, or holding an ELF core."""
    path = Path(path)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
    except OSError:
        return False
    return _named_core(path) or _elf_core(path)


def _git(workspace: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(workspace), *args], capture_output=True, text=True,
                          check=True).stdout


def drop(workspace: str | Path) -> list[str]:
    """Remove core dumps from the staged changes in *workspace*; return their paths.

    A new file that is a core dump is deleted. A tracked file the worker
    overwrote with an ELF core is restored from HEAD; a tracked file merely
    named ``core`` keeps its change, since it was source before the worker
    ran. The caller re-stages and re-inspects the checkout afterwards.
    """
    workspace = Path(workspace)
    _git(workspace, "add", "-A")
    dropped = []
    # -z output: status NUL path NUL, repeated.
    entries = _git(workspace, "diff", "--cached", "--name-status", "--no-renames",
                   "--diff-filter=AMT", "-z", "HEAD").split("\0")
    for status, name in zip(entries[0::2], entries[1::2]):
        path = workspace / name
        if status == "A" and is_core_dump(path):
            path.unlink()
            dropped.append(name)
        elif status in ("M", "T") and is_core_dump(path) and _elf_core(path):
            _git(workspace, "checkout", "HEAD", "--", name)
            dropped.append(name)
    if dropped:
        _git(workspace, "add", "-A")
    return sorted(dropped)
