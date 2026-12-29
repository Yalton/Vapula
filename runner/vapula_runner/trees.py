"""A run's file trees on the host: opening a workspace to the container's group, and removing what a run left.

Split from execute.py, which runs the container these trees belong to.
"""
from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


def make_run_writable(workspace: Path) -> None:
    """Give the workspace's group, which the container runs as, the owner's access.

    The fleet's `make_worker_writable`: the snapshot is unpacked as the
    runner's user, and the container user shares only its group. Modification
    times are untouched, which incremental builds depend on.
    """
    for directory, directories, files in os.walk(workspace):
        for name in [*directories, *files]:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            mode = path.stat().st_mode
            if path.is_dir():
                path.chmod(mode | 0o070)
            else:
                path.chmod(mode | 0o060 | (0o010 if mode & 0o100 else 0))
    workspace.chmod(workspace.stat().st_mode | 0o070)


def _own_tree(path: Path) -> None:
    """Reopen directories this user owns so that rmtree can empty them.

    It works by path, so it is only for a tree nothing else is writing to: the
    caller skips it while a container of the run may still be alive. It keeps
    its own list of directories instead of recursing, because a run can leave
    a tree thousands of directories deep.
    """
    pending = [str(path)]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                children = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue        # not ours to read, or a path too long to name: the helper's job
        for child in children:
            try:
                os.chmod(child, stat.S_IMODE(os.lstat(child).st_mode) | 0o700)
            except OSError:
                pass
            pending.append(child)


def _remove_tree(path: Path) -> None:
    """Delete what this user can of a tree; the caller looks at what is left.

    rmtree recurses on older Pythons and holds a descriptor per level on all
    of them, so a very deep tree ends it early. That must not end the
    clean-up: the helper container and the final check come after it.
    """
    try:
        shutil.rmtree(path, ignore_errors=True)
    except RecursionError:
        pass
