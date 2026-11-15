"""Whether this host is busy with work the runner did not start (vap-oq6f.54).

A pool host may do other work that must not be disturbed: a timing benchmark, say, whose numbers a
run taking four cores would spoil. Such work usually serialises itself with a lock file that its
tools take with flock(2). The runner's `busy_locks` names those files; while another process
holds one of them, the runner takes no new run and says so to the controller (control.py), which
sends its runs elsewhere. Runs already going are not touched.

The file is expected to exist all the time, so that it exists says nothing: only a lock held on
it does. The test is a shared, non-blocking flock that is released at once:

- It fails only against an exclusive lock, which is what flock(1) and a plain flock(fd, LOCK_EX)
  take. A process that holds the file shared is not seen as work.
- Being shared, two tests in the same instant (the heartbeat and a run request, or two runners on
  one host) never see each other.
- For the instant it is held, a tool that takes the lock without waiting (flock -n) may be told
  the file is locked. Nothing can be done about that with flock; the instant is as short as two
  system calls.

A file that is missing, or lies in a directory that is missing, is not busy. One that is there and
cannot be opened or tested counts as busy, and the reason says why: a host that cannot tell
whether its other work is running does not start a run on top of it.

Standard library only.
"""

from __future__ import annotations

import fcntl
import os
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


def held(path: str) -> str:
    """Why the lock file *path* makes this host busy, or "" when it does not: nobody holds it
    exclusively, or it is not there."""
    try:
        # Nothing is written and nothing is created. O_NONBLOCK: a path that turns out to be a
        # FIFO must not hold the heartbeat up.
        handle = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as error:
        return _shown(f"cannot open the lock file {path}: {error.strerror}")[:MAX_REASON]
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _shown(f"another process holds the lock file {path}")[:MAX_REASON]
        except OSError as error:
            return _shown(f"cannot test the lock file {path}: {error.strerror}")[:MAX_REASON]
        fcntl.flock(handle, fcntl.LOCK_UN)
        return ""
    finally:
        os.close(handle)


def reason(paths: Sequence[str]) -> str:
    """Why this host is busy elsewhere, from the first of *paths* that says so, or ""."""
    for path in paths:
        why = held(path)
        if why:
            return why
    return ""
