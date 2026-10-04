"""Tidy a direct-task candidate before publication, and say why one was refused.

Local models often leave whitespace-only lines and trailing spaces, which
`git diff --check` rejects. For messenger work the controller strips them from
the files the agent added or changed, in its own trusted checkout, instead of
throwing away otherwise good work. Markdown is left alone (two trailing spaces
are a line break there), as are binary files and links. Ticket work through the
scanner keeps the strict check.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

SKIP_SUFFIXES = (".md", ".markdown")
BINARY_SNIFF = 8192
CHECK_PREFIX = "git diff --check failed:"
CHECK_LINE = re.compile(r"^(?P<where>[^\s:][^:]*:\d+): (?P<what>.+?)\.?$")


def _changed(workspace, starting_sha):
    out = subprocess.run(["git", "-C", str(workspace), "diff", "--cached", "--name-only",
                          "--diff-filter=AM", "-z", starting_sha],
                         capture_output=True, text=True, check=True).stdout
    return [name for name in out.split("\0") if name]


def _tidy(raw):
    lines = raw.split(b"\n")
    cleaned = []
    for line in lines:
        ending = b"\r" if line.endswith(b"\r") else b""
        body = line[:-1] if ending else line
        cleaned.append(body.rstrip(b" \t") + ending)
    text = b"\n".join(cleaned)
    if text.endswith(b"\n"):
        text = text.rstrip(b"\r\n") + (b"\r\n" if raw.endswith(b"\r\n") else b"\n")
    return text


def strip_whitespace(workspace, starting_sha):
    """Strip trailing whitespace from added or modified text files; return their paths."""
    root = Path(workspace)
    fixed = []
    for name in _changed(root, starting_sha):
        path = root / name
        if name.lower().endswith(SKIP_SUFFIXES) or path.is_symlink() or not path.is_file():
            continue
        raw = path.read_bytes()
        if b"\0" in raw[:BINARY_SNIFF]:
            continue
        tidied = _tidy(raw)
        if tidied != raw:
            path.write_bytes(tidied)
            fixed.append(name)
    if fixed:
        subprocess.run(["git", "-C", str(root), "add", "--", *fixed], capture_output=True, check=True)
    return fixed


def summarize(detail, limit=300):
    """A rejection reason a person can read: counted and from the start, never a tail."""
    detail = (detail or "").strip()
    if detail.startswith(CHECK_PREFIX):
        problems = [m for m in (CHECK_LINE.match(line.strip())
                                for line in detail[len(CHECK_PREFIX):].splitlines()) if m]
        if problems:
            first = problems[0]
            plural = "place" if len(problems) == 1 else "places"
            return (f"whitespace problems in {len(problems)} {plural} (git diff --check), "
                    f"e.g. {first['where']}: {first['what']}")[:limit]
    return detail if len(detail) <= limit else detail[:limit].rstrip() + "…"
