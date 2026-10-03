"""Plans and bead notes that agents write: untrusted input, read once, then removed."""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

PLAN_FILE = ".fleet-plan.json"
BEAD_FILE = ".fleet-bead.json"
LIMIT = 16384
MAX_BEADS = 8
FIELDS = {"title": 80, "description": 2000, "acceptance": 1000}


def _take(path):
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
        while size <= LIMIT:
            chunk = os.read(fd, LIMIT + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def _json(raw):
    if raw is None:
        return None, ""
    if len(raw) > LIMIT:
        return None, f"larger than {LIMIT} bytes"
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
    data, problem = _json(_take(Path(workspace) / PLAN_FILE))
    if data is None:
        return None, (f"{PLAN_FILE} {problem}" if problem else "")
    beads = data.get("beads") if isinstance(data, dict) else None
    if not isinstance(beads, list) or not beads:
        return None, f"{PLAN_FILE} has no beads"
    note = ""
    if len(beads) > MAX_BEADS:
        beads, note = beads[:MAX_BEADS], f"the plan had {len(beads)} beads; kept the first {MAX_BEADS}"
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
        cleaned.append(entry)
    return cleaned, note


def read_bead_note(workspace):
    data, _ = _json(_take(Path(workspace) / BEAD_FILE))
    if not isinstance(data, dict) or data.get("done_already") is not True:
        return False, ""
    why = data.get("why")
    return True, (_clean(why)[:500] if isinstance(why, str) else "")


def fallback_plan(instruction):
    lines = [line for line in (instruction or "").splitlines() if line.strip()] or ["The task"]
    return [{"title": _clean(lines[0])[:80] or "The task",
             "description": _clean(" ".join(lines))[:2000] or "The task",
             "acceptance": "The project's verification command passes and the task is done."}]
