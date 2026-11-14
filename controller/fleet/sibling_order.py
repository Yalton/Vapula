"""Sibling beads that change the same file run one after another (vap-l64b).

A spec often gives an epic several beads that touch one file (the first creates
tally/cli.py, the next two add to it) with no bd dependency between them.
Started together, each worker builds its own stand-in of the shared file and
the pull requests collide. So bead intake holds a bead while a sibling of the
same epic that names one of its files is in flight, and starts it on a later
scan, once that sibling is merged and closed.

Pure functions only: which paths a bead names, and which sibling holds it.
Server I/O lives in fleet/server_beads.py (epic_siblings, park_behind_sibling,
waits_on_sibling).

Every named path counts alike, README.md as much as tally/cli.py: a held bead
only waits, it never fails, and one rule is easier to predict than a list of
exceptions. Overlap is an exact path in common; a directory (docs/) matches
only the same directory, not the files under it. A bead that names no file is
never held: unknown is not overlap.
"""

from __future__ import annotations

import re

from fleet import server_beads

_URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+")
_TOKEN = re.compile(r"[A-Za-z0-9_./+-]+")
_SEGMENT = re.compile(r"^[A-Za-z0-9_.+-]+$")
_FILE = re.compile(r"^.+\.([A-Za-z][A-Za-z0-9]{0,7})$")
# A name with no directory is a path only with an extension from this list:
# prose is full of dotted words (e.g., os.path, tally.cli.main, v1.2.3).
EXTENSIONS = frozenset((
    "py pyi md rst txt toml json yaml yml ini cfg conf env lock csv tsv xml html htm css scss js jsx mjs cjs ts tsx "
    "vue svelte sh bash zsh fish ps1 bat sql rs go c h cc cpp hpp java kt swift rb php cs lua pl r jl ex exs erl "
    "hs scala dart gd tscn tres proto graphql tf nix service timer dockerfile ipynb svg png jpg jpeg gif webp").split())
BARE_NAMES = frozenset(("Makefile", "Dockerfile", "Containerfile", "Justfile", "Procfile", "Gemfile", "Rakefile",
                        "LICENSE", ".gitignore", ".dockerignore", ".gitattributes", ".editorconfig"))


def _path(token):
    """*token* as a path, or None when it does not look like one."""
    token = token.rstrip(".,;:+-")
    while token.startswith("./"):
        token = token[2:]
    if not token or token.startswith("/"):
        return None
    directory = token.endswith("/")
    segments = token.rstrip("/").split("/")
    if not all(_SEGMENT.match(part) and part.strip(".") for part in segments):
        return None  # an empty segment, or one of dots only (..)
    if directory:
        return token if any(c.isalpha() for c in token) else None
    name = segments[-1]
    if len(segments) == 1:
        if name in BARE_NAMES:
            return token
        found = _FILE.match(name)
        return token if found and found.group(1).lower() in EXTENSIONS else None
    return token if name in BARE_NAMES or _FILE.match(name) else None


def paths_named(text):
    """The file and directory paths *text* names, conservatively.

    A path is a token with a file extension (tally/cli.py, README.md) or a
    trailing slash (docs/). Web addresses, absolute paths, version numbers,
    bead ids and dotted names are not paths.
    """
    found = set()
    for token in _TOKEN.findall(_URL.sub(" ", text or "")):
        path = _path(token)
        if path:
            found.add(path)
    return found


def bead_paths(bead):
    """The paths a bead's title and description name."""
    return paths_named(f"{bead.get('title') or ''}\n{bead.get('description') or ''}")


def in_flight(row, started=()):
    """Whether the fleet has begun *row* and not yet merged and closed it.

    Begun is: the fleet's live claim, or the fleet gave up on it
    (fleet:failed), or a fleet queue mirror of it exists (*started*: the ids
    with one), which covers a bead handed back to its owner with a question.
    Running, in review, awaiting CI, in conflict repair and stuck with a human
    all count; only closing it releases what it holds. A bead that is itself
    waiting (fleet:waiting) is never in flight, so two beads cannot hold each
    other.
    """
    labels = row.get("labels") or []
    if row.get("status") == "closed" or server_beads.WAITING_LABEL in labels:
        return False
    claimed = row.get("status") == "in_progress" and row.get("assignee") == server_beads.ACTOR
    return claimed or server_beads.FAILED_LABEL in labels or row.get("id") in started


def holder(paths, siblings, started=(), bead_id=None):
    """(sibling id, shared path) for the first sibling in flight that names one
    of *paths*, in id order, or None. *siblings* are the other beads of the epic.

    A sibling that bd already makes wait for *bead_id* (the bead being held) never
    holds it: the two would wait on each other (vap-tkzf, a bead deferred behind
    the beads its worker named)."""
    if not paths:
        return None
    for row in sorted(siblings, key=lambda row: str(row.get("id"))):
        shared = paths & bead_paths(row)
        if bead_id and bead_id in server_beads.blockers_of(row):
            continue
        if shared and in_flight(row, started):
            return row["id"], sorted(shared)[0]
    return None


def reason(sibling, path):
    return f"waiting for {sibling}, both change {path}"
