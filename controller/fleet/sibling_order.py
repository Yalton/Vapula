"""Sibling beads that change the same file run one after another (vap-l64b).

A spec often gives an epic several beads that touch one file (the first creates
tally/cli.py, the next two add to it) with no bd dependency between them.
Started together, each worker builds its own stand-in of the shared file and
the pull requests collide. So bead intake holds a bead while a sibling of the
same epic that names one of its files is in flight, and starts it on a later
scan, once that sibling is merged and closed.

Pure functions only: which paths a bead names, which sibling holds it, and which
siblings a handoff plan can say will run one after another (vap-ifxc).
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


def in_flight(row, started=(), closed=None):
    """Whether the fleet has begun *row* and not yet merged and closed it.

    Begun is: the fleet's live claim, or the fleet gave up on it
    (fleet:failed), or a fleet queue mirror of it exists (*started*: the ids
    with one), which covers a bead handed back to its owner with a question.
    Running, in review, awaiting CI, in conflict repair and stuck with a human
    all count; only closing it releases what it holds. A bead that is itself
    waiting (fleet:waiting) or handed back behind open bd dependencies
    (vap-tkzf, vap-itxe) is never in flight, so two beads cannot hold each
    other.
    """
    labels = row.get("labels") or []
    if row.get("status") == "closed" or server_beads.WAITING_LABEL in labels:
        return False
    claimed = row.get("status") == "in_progress" and row.get("assignee") == server_beads.ACTOR
    if claimed or server_beads.FAILED_LABEL in labels:
        return True
    if row.get("id") in started:
        closed_ids = set(closed or ())
        if any(dep not in closed_ids for dep in server_beads.blockers_of(row)):
            return False
        return True
    return False


def holder(paths, siblings, started=(), bead_id=None):
    """(sibling id, shared path) for the first sibling in flight that names one
    of *paths*, in id order, or None. *siblings* are the other beads of the epic.

    A sibling that bd already makes wait for *bead_id* (directly or through a
    chain of blocking dependencies) never holds it: the two would wait on each
    other (vap-tkzf, vap-itxe)."""
    if not paths:
        return None
    follows = _follows(siblings) if bead_id else {}
    closed = {row["id"] for row in siblings if row.get("status") == "closed"}
    for row in sorted(siblings, key=lambda row: str(row.get("id"))):
        shared = paths & bead_paths(row)
        if bead_id and bead_id in follows.get(row["id"], ()):
            continue
        if shared and in_flight(row, started, closed):
            return row["id"], sorted(shared)[0]
    return None


def reason(sibling, path):
    return f"waiting for {sibling}, both change {path}"


def _follows(rows):
    """{bead id: every id in *rows* it waits for, through any chain of blocking dependencies}."""
    direct = {row["id"]: set(server_beads.blockers_of(row)) for row in rows}
    found = {}
    for bead_id in direct:
        seen, frontier = set(), [bead_id]
        while frontier:
            for other in direct.get(frontier.pop(), ()):
                if other not in seen:
                    seen.add(other)
                    frontier.append(other)
        found[bead_id] = seen
    return found


def unordered(rows):
    """The paths several of *rows* name with no dependency to order them (vap-ifxc).

    *rows* are the open beads of one epic. [{"path", "beads": ids in id order}], by
    path: a bead is listed under a path when another bead names that path too and
    neither waits for the other, directly or through other beads of *rows*. Those
    are the ones bead intake holds one behind another.
    """
    follows = _follows(rows)
    naming = {}
    for row in rows:
        for path in bead_paths(row):
            naming.setdefault(path, []).append(row["id"])
    found = []
    for path in sorted(naming):
        ids = naming[path]
        free = sorted((bead_id for bead_id in ids
                       if any(other != bead_id and other not in follows[bead_id] and bead_id not in follows[other]
                              for other in ids)), key=str)
        if free:
            found.append({"path": path, "beads": free})
    return found


NOTE_ENTRIES = 3  # a plan's note names this many shared files, then counts the rest
NOTE_BEADS = 4


def serial_note(entries, total=None):
    """One line for a handoff plan about *entries* ([{"path", "beads"}]), or None for none.
    *total*: how many there are in all, when *entries* is already a capped list."""
    if not entries:
        return None
    total = max(total or 0, len(entries))

    def said(entry):
        ids = [str(bead_id) for bead_id in entry["beads"]]
        if len(ids) > NOTE_BEADS:
            names = f"{', '.join(ids[:NOTE_BEADS])} and {len(ids) - NOTE_BEADS} more"
        else:
            names = f"{', '.join(ids[:-1])} and {ids[-1]}"
        return f"{names} {'both' if len(ids) == 2 else 'all'} change {entry['path']}"

    if total == 1:
        return f"{said(entries[0])} and have no dependency between them: they will run one after another."
    parts = [said(entry) for entry in entries[:NOTE_ENTRIES]]
    if total > NOTE_ENTRIES:
        parts.append(f"and {total - NOTE_ENTRIES} more shared files")
    return (f"{'; '.join(parts)}. None of these has a dependency on the others it shares a file with: "
            "they will run one after another.")
