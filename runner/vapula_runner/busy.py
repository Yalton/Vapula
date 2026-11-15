"""Whether this host is busy with work the runner did not start (vap-oq6f.54).

A pool host may do other work that must not be disturbed: a timing benchmark, say, whose numbers a
run taking four cores would spoil. Such work usually serialises itself with a lock file that its
tools take with flock(2). The runner's `busy_locks` names those files; while another process
holds one of them, the runner takes no new run and says so to the controller (control.py), which
sends its runs elsewhere. Runs already going are not touched.

The file is expected to exist all the time, so that it exists says nothing: only a lock held on
it does. The test reads the kernel's list of locks, /proc/locks, and looks for the file there. It
takes no lock itself:

- A tool that takes the lock without waiting (flock -n) is never told the file is locked because
  of the test. An earlier form of the test took a shared lock for an instant and could do that.
- Any lock another process holds on the file counts, exclusive or shared, flock(2) or fcntl(2).
  A process only waiting for the lock does not.
- The list is this host's: a runner inside a container sees only the locks of its own process
  namespace, so the runner must run where the other work does.

A file that is missing, or lies in a directory that is missing, is not busy. One that is there and
cannot be looked at, or a list of locks that cannot be read, counts as busy, and the reason says
why: a host that cannot tell whether its other work is running does not start a run on top of it.

Standard library only.
"""

from __future__ import annotations

import os
import re
from typing import Sequence

MAX_LOCKS = 16          # lock files one runner may name
MAX_PATH = 1024         # characters of one of them
MAX_REASON = 200        # of the reason, as the controller takes it (controller/vapula/compute.py)


def _shown(text: object) -> str:
    return "".join(char if char.isprintable() else "?" for char in str(text))


def check_paths(paths: object) -> bool:
    """Whether *paths* is a usable `busy_locks`: a list of at most MAX_LOCKS absolute paths."""
    return isinstance(paths, (list, tuple)) and len(paths) <= MAX_LOCKS and all(
        isinstance(path, str) and 0 < len(path) <= MAX_PATH and os.path.isabs(path) and path.isprintable()
        for path in paths)


LOCKS = "/proc/locks"
MOUNTS = "/proc/self/mountinfo"


def _devices(path: str, found: os.stat_result) -> set:
    """The device numbers, as (major, minor), under which the kernel may list a lock on *path*:
    the one stat gives, and the one of the file system it is mounted from. They differ where a
    file system gives each subvolume a device number of its own (btrfs)."""
    devices = {(os.major(found.st_dev), os.minor(found.st_dev))}
    try:
        real, best = os.path.realpath(path), ""
        with open(MOUNTS, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) < 5:
                    continue
                # Octal escapes stand for the space, tab, newline and backslash of a mount point.
                point = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), fields[4])
                under = real == point or real.startswith(point.rstrip("/") + "/")
                major, _, minor = fields[2].partition(":")
                if under and len(point) >= len(best) and major.isdigit() and minor.isdigit():
                    best = point
                    mounted = (int(major), int(minor))
        if best:
            devices.add(mounted)
    except OSError:
        pass                # the device stat gave is still looked for
    return devices


def held(path: str) -> str:
    """Why the lock file *path* makes this host busy, or "" when it does not: no process holds a
    lock on it, or it is not there. Takes no lock and opens nothing but the kernel's lists."""
    try:
        found = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as error:
        return _shown(f"cannot look at the lock file {path}: {error.strerror}")[:MAX_REASON]
    devices = _devices(path, found)
    try:
        with open(LOCKS, encoding="ascii", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError as error:
        return _shown(f"cannot test the lock file {path}: {LOCKS}: {error.strerror}")[:MAX_REASON]
    for line in lines:
        # "12: FLOCK  ADVISORY  WRITE 4242 fd:00:5805624 0 EOF"; a waiter has "->" after the number.
        fields = line.split()
        if len(fields) < 6 or fields[1] == "->":
            continue
        parts = fields[5].split(":")
        try:
            where = (int(parts[0], 16), int(parts[1], 16), int(parts[2]))
        except (IndexError, ValueError):
            continue
        if where[2] == found.st_ino and where[:2] in devices:
            # Whoever holds it: the runner takes no lock on these files, so it is never itself.
            return _shown(f"another process holds the lock file {path}")[:MAX_REASON]
    return ""


def reason(paths: Sequence[str]) -> str:
    """Why this host is busy elsewhere, from the first of *paths* that says so, or ""."""
    for path in paths:
        why = held(path)
        if why:
            return why
    return ""
