"""Plans and bead notes that agents write: untrusted input, read once, then removed."""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

PLAN_FILE = ".fleet-plan.json"
BEAD_FILE = ".fleet-bead.json"
PLAN_LIMIT = 1024 * 1024
BEAD_LIMIT = 16384
FIELDS = {"title": 80, "description": 2000, "acceptance": 1000}
# The one tier a planner may give a bead: a local thread runs it on the local-small agent.
# Any other value, or none, leaves the bead on the thread's own agent.
SMALL_TIER = "local-small"


def _take(path, limit):
    """Bytes of a regular file (never through a link), then remove whatever was there."""
    path = Path(path)
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return None
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        path.unlink(missing_ok=True)
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def _json(raw, limit):
    if raw is None:
        return None, ""
    if len(raw) > limit:
        return None, f"larger than {limit} bytes"
    try:
        return json.loads(raw.decode("utf-8")), ""
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "not valid JSON"


def _clean(text):
    # Replace line breaks and tabs with spaces first
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    # Strip non-printable characters
    text = "".join(ch for ch in text if ch.isprintable())
    # Collapse runs of spaces and strip
    text = " ".join(text.split())
    return text


def read_plan(workspace):
    data, problem = _json(_take(Path(workspace) / PLAN_FILE, PLAN_LIMIT), PLAN_LIMIT)
    if data is None:
        return None, (f"{PLAN_FILE} {problem}" if problem else "")
    beads = data.get("beads") if isinstance(data, dict) else None
    if not isinstance(beads, list) or not beads:
        return None, f"{PLAN_FILE} has no beads"
    # The byte limit bounds untrusted plans without silently dropping work.
    note = ""
    cleaned = []
    for i, item in enumerate(beads, 1):
        if not isinstance(item, dict):
            return None, f"bead {i} is not an object"
        entry = {}
        for field, limit in FIELDS.items():
            value = item.get(field)
            value = _clean(value) if isinstance(value, str) else ""
            if not value or len(value) > limit:
                return None, f"bead {i} needs a {field} of 1-{limit} characters"
            entry[field] = value
        entry["tier"] = SMALL_TIER if item.get("tier") == SMALL_TIER else ""
        cleaned.append(entry)
    return cleaned, note


def read_bead_note(workspace):
    data, _ = _json(_take(Path(workspace) / BEAD_FILE, BEAD_LIMIT), BEAD_LIMIT)
    if not isinstance(data, dict) or data.get("done_already") is not True:
        return False, ""
    why = data.get("why")
    return True, (_clean(why)[:500] if isinstance(why, str) else "")


def fallback_plan(instruction, follow_ups=()):
    """One bead for a series whose planner gave no plan.

    A follow-up series (*follow_ups* given: the owner's messages, newest last)
    is about those messages: the bead is built from them, and the original
    instruction is only context, so the bead never redoes the first series' work.
    """
    acceptance = "The project's verification command passes and the task is done."
    texts = [_clean(t) for t in follow_ups or () if _clean(t)]
    if texts:
        context = _clean(instruction or "")
        description = ("Follow-up from the owner (newest last): " + " | ".join(texts) +
                       (f". Earlier task, already worked on, for context only: {context}" if context else ""))
        return [{"title": texts[-1][:80], "description": description[:2000],
                 "acceptance": "What the follow-up asks for is done and the project's verification "
                               "command passes; if it asks for nothing new, change nothing."}]
    lines = [line for line in (instruction or "").splitlines() if line.strip()] or ["The task"]
    return [{"title": _clean(lines[0])[:80] or "The task",
             "description": _clean(" ".join(lines))[:2000] or "The task",
             "acceptance": acceptance}]
