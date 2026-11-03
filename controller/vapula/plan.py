"""Plans and bead notes that agents write: untrusted input, read once, then removed."""

from __future__ import annotations

import json
import re
import os
import shutil
import stat
from pathlib import Path

PLAN_FILE = ".fleet-plan.json"
BEAD_FILE = ".fleet-bead.json"
PLAN_LIMIT = 1024 * 1024
BEAD_LIMIT = 16384
FIELDS = {"title": 80, "description": 2000, "acceptance": 1000}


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
    except json.JSONDecodeError as exc:
        return None, f"not valid JSON ({exc.msg} at line {exc.lineno}, column {exc.colno})"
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


# -- project planning (vap-a2dx.6 slice E1): a breakdown into epics and child beads, and for a
# concept the spec the planner wrote. Both are untrusted worker output, kept only as data: the
# controller writes beads from them with argument lists and stdin, never through a shell.
BREAKDOWN_FILE = ".fleet-breakdown.json"
SPEC_FILE = ".fleet-spec.md"
BREAKDOWN_LIMIT = 256 * 1024
SPEC_LIMIT = 64 * 1024
EPIC_LIMIT = 10
CHILD_LIMIT = 40  # per epic
BEAD_TOTAL = 120
DEPENDS_LIMIT = 10
QUESTION_LIMIT = 5
QUESTION_CHARS = 500
SUMMARY_CHARS = 2000
EPIC_FIELDS = {"title": 80, "description": 2000}
KEY = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
_TOP_KEYS = {"summary", "questions", "epics"}
_EPIC_KEYS = {"key", "title", "description", "children"}
_CHILD_KEYS = {"key", "title", "description", "acceptance", "priority", "depends_on"}


class BreakdownInvalid(ValueError):
    pass


def _line(text):
    """One line for a title: no control or format characters, and never a leading dash, so a
    title can never read as an option to bd."""
    return _clean(text).lstrip("-").strip()


def _text(text):
    """Multi-line text: line breaks kept, other control and format characters dropped, blank
    runs folded, and no leading dash."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    lines = ["".join(ch for ch in line if ch.isprintable()).rstrip() for line in text.split("\n")]
    out, blank = [], 0
    for line in lines:
        blank = blank + 1 if not line.strip() else 0
        if blank <= 1:
            out.append(line)
    return "\n".join(out).strip().lstrip("-").strip()


def _field(item, field, limit, where, *, line=False, required=True):
    value = item.get(field)
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise BreakdownInvalid(f"{where} needs a {field} of 1-{limit} characters")
    value = _line(value) if line else _text(value)
    if (required and not value) or len(value) > limit:
        raise BreakdownInvalid(f"{where} needs a {field} of 1-{limit} characters")
    return value


def _unknown(item, allowed, where):
    extra = sorted(set(item) - allowed)
    if extra:
        raise BreakdownInvalid(f"{where} has unknown field{'s' if len(extra) > 1 else ''} "
                               + ", ".join(_line(str(k))[:40] for k in extra[:5]))


def _key(item, where, seen):
    key = item.get("key")
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise BreakdownInvalid(f"{where} needs a key of lowercase letters, digits and dashes (1-40)")
    if key in seen:
        raise BreakdownInvalid(f"key {key} is used twice")
    seen.add(key)
    return key


def validate_breakdown(data):
    """The breakdown as plain data, or BreakdownInvalid saying what is wrong.

    Strict: unknown fields, a bad key, a dependency on a key that is not a child bead, a
    cycle, or anything past the size limits refuses the whole breakdown."""
    if not isinstance(data, dict):
        raise BreakdownInvalid("the breakdown is not a JSON object")
    _unknown(data, _TOP_KEYS, "the breakdown")
    summary = _field(data, "summary", SUMMARY_CHARS, "the breakdown", required=False)
    questions = data.get("questions", [])
    if not isinstance(questions, list) or len(questions) > QUESTION_LIMIT:
        raise BreakdownInvalid(f"questions must be a list of at most {QUESTION_LIMIT}")
    asked = []
    for i, question in enumerate(questions, 1):
        asked.append(_field({"question": question}, "question", QUESTION_CHARS, f"question {i}"))
    epics = data.get("epics", [])
    if not isinstance(epics, list) or len(epics) > EPIC_LIMIT:
        raise BreakdownInvalid(f"epics must be a list of at most {EPIC_LIMIT}")
    if not epics and not asked:
        raise BreakdownInvalid("the breakdown has no epics and asks no questions")
    seen, children, cleaned, total = set(), {}, [], 0
    for i, epic in enumerate(epics, 1):
        where = f"epic {i}"
        if not isinstance(epic, dict):
            raise BreakdownInvalid(f"{where} is not an object")
        _unknown(epic, _EPIC_KEYS, where)
        entry = {"key": _key(epic, where, seen)}
        entry["title"] = _field(epic, "title", EPIC_FIELDS["title"], where, line=True)
        entry["description"] = _field(epic, "description", EPIC_FIELDS["description"], where)
        kids = epic.get("children")
        if not isinstance(kids, list) or not kids or len(kids) > CHILD_LIMIT:
            raise BreakdownInvalid(f"{where} needs 1-{CHILD_LIMIT} children")
        total += len(kids)
        if total > BEAD_TOTAL:
            raise BreakdownInvalid(f"the breakdown has more than {BEAD_TOTAL} beads")
        entry["children"] = []
        for j, child in enumerate(kids, 1):
            at = f"{where} child {j}"
            if not isinstance(child, dict):
                raise BreakdownInvalid(f"{at} is not an object")
            _unknown(child, _CHILD_KEYS, at)
            bead = {"key": _key(child, at, seen)}
            bead["title"] = _field(child, "title", FIELDS["title"], at, line=True)
            bead["description"] = _field(child, "description", FIELDS["description"], at)
            bead["acceptance"] = _field(child, "acceptance", FIELDS["acceptance"], at)
            priority = child.get("priority", 2)
            if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 4:
                raise BreakdownInvalid(f"{at} needs a priority from 0 to 4")
            bead["priority"] = priority
            depends = child.get("depends_on", [])
            if (not isinstance(depends, list) or len(depends) > DEPENDS_LIMIT
                    or not all(isinstance(d, str) and KEY.fullmatch(d) for d in depends)):
                raise BreakdownInvalid(f"{at} needs depends_on as a list of at most {DEPENDS_LIMIT} keys")
            bead["depends_on"] = list(dict.fromkeys(depends))
            children[bead["key"]] = bead
            entry["children"].append(bead)
        cleaned.append(entry)
    for key, bead in children.items():
        for dep in bead["depends_on"]:
            if dep == key or dep not in children:
                raise BreakdownInvalid(f"{key} depends on {dep}, which is not another child bead")
    _no_cycle(children)
    return {"summary": summary, "questions": asked, "epics": cleaned}


def _no_cycle(children):
    state = {}
    for start in children:
        if state.get(start):
            continue
        stack = [(start, iter(children[start]["depends_on"]))]
        state[start] = 1
        while stack:
            key, deps = stack[-1]
            dep = next(deps, None)
            if dep is None:
                state[key] = 2
                stack.pop()
            elif state.get(dep) == 1:
                raise BreakdownInvalid(f"the dependencies loop through {dep}")
            elif not state.get(dep):
                state[dep] = 1
                stack.append((dep, iter(children[dep]["depends_on"])))


def read_breakdown(workspace):
    """(breakdown, "") from the planner's file, read once and removed; (None, why) otherwise."""
    data, problem = _json(_take(Path(workspace) / BREAKDOWN_FILE, BREAKDOWN_LIMIT), BREAKDOWN_LIMIT)
    if data is None:
        return None, (f"{BREAKDOWN_FILE} {problem}" if problem else f"the planner wrote no {BREAKDOWN_FILE}")
    try:
        return validate_breakdown(data), ""
    except BreakdownInvalid as exc:
        return None, f"{BREAKDOWN_FILE} refused: {exc}"


def read_spec(workspace):
    """(spec text, "") from a concept's planner, read once and removed; (None, why) otherwise."""
    raw = _take(Path(workspace) / SPEC_FILE, SPEC_LIMIT)
    if raw is None:
        return None, ""
    if len(raw) > SPEC_LIMIT:
        return None, f"{SPEC_FILE} is larger than {SPEC_LIMIT} bytes"
    try:
        text = _text(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None, f"{SPEC_FILE} is not UTF-8 text"
    return (text or None), ("" if text else f"{SPEC_FILE} is empty")
