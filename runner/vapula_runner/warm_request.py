"""The `warm` object of a run request, read and checked (warm.py uses it). Standard library only."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Tuple

from . import execute as ex

MAX_PATHS = 128
MAX_PATH_BYTES = 255
MAX_PATH_DEPTH = 16
MAX_REPO = 200
MAX_BYTES = 1 << 62                 # the most a slot may be said to hold (the controller's limit)

_TREE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_KEYS = {"paths", "repo", "tree", "clean", "max_bytes"}


@dataclass(frozen=True)
class WarmRequest:
    """The `warm` object of a run request, checked."""
    paths: Tuple[str, ...]
    repo: str
    tree: str
    clean: bool = False
    max_bytes: int = 0      # the most the slot may have to hold; 0: the host's usual limit


def check(raw: object) -> WarmRequest:
    """The request's `warm` object as a WarmRequest, or ValueError with what is wrong.

    A warm path is as strict as a declared output and stricter: relative to the tree's top,
    names of letters, digits, `.`, `_` and `-` only, no `.` or `..`, no `.git`, no wildcard
    (the path is a mount point, which must be known before the command runs), and no path
    inside another.
    """
    if not isinstance(raw, dict) or set(raw) - _KEYS:
        raise ValueError("warm must be an object with paths, repo, tree, clean and max_bytes")
    paths = raw.get("paths")
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS:
        raise ValueError(f"warm.paths must be a list of 1 to {MAX_PATHS} paths")
    seen: List[List[str]] = []
    for path in paths:
        if not isinstance(path, str) or not ex._WARM_TARGET.fullmatch(path) or len(path) > MAX_PATH_BYTES:
            raise ValueError("a warm path must be a relative path of plain names (letters, digits, . _ -), "
                             f"at most {MAX_PATH_BYTES} characters, without wildcards")
        parts = path.split("/")
        if len(parts) > MAX_PATH_DEPTH or any(part in (".", "..") or part.lower() == ".git" for part in parts):
            raise ValueError(f"warm path {path!r} must stay inside the tree, outside .git, and be at most "
                             f"{MAX_PATH_DEPTH} directories deep")
        for other in seen:
            if parts[:len(other)] == other or other[:len(parts)] == parts:
                raise ValueError(f"warm path {path!r} is declared twice or lies inside another warm path")
        seen.append(parts)
    repo, tree, clean = raw.get("repo"), raw.get("tree"), raw.get("clean", False)
    if not isinstance(repo, str) or not 0 < len(repo) <= MAX_REPO or not repo.isprintable():
        raise ValueError(f"warm.repo must be a printable name of at most {MAX_REPO} characters")
    if not isinstance(tree, str) or not _TREE.fullmatch(tree):
        raise ValueError("warm.tree must be 1 to 64 letters, digits, dots, dashes or underscores")
    if not isinstance(clean, bool):
        raise ValueError("warm.clean must be true or false")
    most = raw.get("max_bytes", 0)
    if "max_bytes" in raw and (isinstance(most, bool) or not isinstance(most, int) or not 0 < most <= MAX_BYTES):
        raise ValueError("warm.max_bytes must be a whole number of bytes above 0")
    return WarmRequest(tuple(paths), repo, tree, clean, most)
