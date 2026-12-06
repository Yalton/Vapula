"""Helpers for fleet work that came from a repo bead rather than a Gitea issue.

Pure functions only: naming, task text, tier choice and the worker's learned
file. Server I/O lives in fleet/server_beads.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

LEARNED_FILE = ".fleet-learned.txt"
MAX_LEARNED_LINES = 3
MAX_LEARNED_CHARS = 300
MAX_LEARNED_BYTES = 8192
# The worker's "no safe assumption exists" note: the controller keeps the work on
# needs_owner_branch, never merges it, and hands the bead to the owner (vap-a2dx.5).
NEEDS_OWNER_FILE = ".fleet-needs-owner.md"
# An optional first line of that note gives the hand-back a reason the controller can act
# on without reading prose (vap-tkzf): "fleet-reason: <kind> <arguments>". The one kind,
# waits_for, lists the open beads whose work this bead needs merged first; the bead then
# waits for them instead of going to the owner. The key is the one discoveries use.
HANDBACK_REASON = "fleet-reason:"
HANDBACK_WAITS = "waits_for"
MAX_HANDBACK_WAITS = 10
# <prefix>-<id>, as bd writes them: a plain word of prose is never taken for a bead.
_HANDBACK_ID = re.compile(r"(?=.{3,64}$)[A-Za-z0-9]+-[A-Za-z0-9][A-Za-z0-9._-]*")

_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_BRANCH = re.compile(rf"bead/({_ID})")
_BODY = re.compile(rf"Bead: ({_ID})[ \t]*(?:\n|$)")
_PULL_REF = re.compile(r"refs/pull/\d+/head")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def bead_source(metadata):
    """(database, bead id) when this queue entry mirrors a repo bead, else None."""
    if metadata.get("source_bead") and metadata.get("source_database"):
        return metadata["source_database"], metadata["source_bead"]
    return None


def work_name(metadata):
    source = bead_source(metadata)
    if source:
        return f"{metadata.get('repo')} {source[1]}"
    return f"{metadata.get('repo')}#{metadata.get('issue')}"


def external_ref(repo, bead_id):
    return f"bead-{repo}#{bead_id}"


def branch_name(bead_id):
    return f"bead/{bead_id}"


def needs_owner_branch(bead_id, run):
    """Where one run's unmerged work waits for the owner's answer: outside bead/,
    so nothing the controller does with bead branches touches it, and one branch
    per worker run, so a later stop never overwrites an earlier one."""
    return f"needs-owner/{bead_id}-{run_ref_part(run)}"


def handback_waits(text):
    """The bead ids a needs-owner note says its bead waits for, in order and without
    repeats, or [] for an ordinary question.

    Only an exact first line counts: the reason key, the kind waits_for, then 1 to
    MAX_HANDBACK_WAITS bead ids separated by spaces or commas. An unknown kind, a word
    that is not a bead id or too many ids make the whole note an ordinary question, so a
    slip sends the bead to the owner as before; each id is later a bd argument.
    """
    if not isinstance(text, str):
        return []
    first = text.strip().split("\n", 1)[0].strip()
    if not first.lower().startswith(HANDBACK_REASON):
        return []
    kind, _, rest = first[len(HANDBACK_REASON):].strip().partition(" ")
    ids = list(dict.fromkeys(rest.replace(",", " ").split()))
    if (kind != HANDBACK_WAITS or not 1 <= len(ids) <= MAX_HANDBACK_WAITS
            or not all(_HANDBACK_ID.fullmatch(item) for item in ids)):
        return []
    return ids


def run_ref_part(run):
    """*run* as a short name that is always a valid ref component and file name:
    at most 24 of [A-Za-z0-9._-], no "..", never starting with . or - nor ending
    with ., - or .lock; a short hash of *run* when nothing usable is left."""
    part = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]+", "-", str(run)))[:24]
    while True:
        trimmed = part.strip(".-")
        if trimmed.endswith(".lock"):
            trimmed = trimmed[:-len(".lock")]
        if trimmed == part:
            break
        part = trimmed
    return part or "run-" + hashlib.sha256(str(run).encode()).hexdigest()[:8]


def pr_body(bead_id):
    # Only the id: a title quoting "#5" here would look like a link to issue 5.
    return f"Bead: {bead_id}"


def pull_bead_id(pull):
    """The bead a controller-published pull request belongs to, or None."""
    head = pull.get("head") or {}
    branch = _BRANCH.fullmatch(head.get("ref") or "")
    body = _BODY.match(pull.get("body") or "")
    if not branch and _PULL_REF.fullmatch(head.get("ref") or ""):
        # The head branch was deleted (a merge with delete_branch_after_merge): Gitea
        # then reports the pull's own ref and keeps the branch name only in head.label.
        # No branch vouches for the bead, so the body must name it too (vap-011p).
        branch = _BRANCH.fullmatch(head.get("label") or "")
        if not body:
            return None
    if not branch or ".." in branch.group(1):
        return None
    if body and body.group(1) != branch.group(1):
        return None
    return branch.group(1)


def choose_tier(labels, ladder, start=None):
    """A `tier:` label the ladder has, else size:l at the top, else *start*
    (the project's tier, where unlabelled issues begin) when the ladder has it,
    else the bottom."""
    # tier:local-small is retired; a bead still carrying it runs on local.
    labels = ["tier:local" if label == "tier:local-small" else label for label in labels or []]
    for label in labels:
        if label.startswith("tier:") and label.split(":", 1)[1] in ladder:
            return label.split(":", 1)[1]
    if "size:l" in labels:
        return ladder[-1]
    return start if start in ladder else ladder[0]


def render_task(bead):
    """The bead as an issue body: description, the owner's answers to its
    questions (vap-kwlc), then acceptance and design."""
    parts = [(bead.get("description") or "").strip()]
    answers = owner_answers((bead.get("metadata") or {}).get("fleet_owner_answers"))
    if answers:
        parts.append("## Owner answers\n\n" + "\n\n".join(
            f"{item.get('at') or 'Earlier'}:\n{item['text'].strip()}" for item in answers))
    for heading, key in (("Acceptance criteria", "acceptance_criteria"), ("Design notes", "design")):
        text = (bead.get(key) or "").strip()
        if text:
            parts.append(f"## {heading}\n\n{text}")
    return "\n\n".join(part for part in parts if part)


EPIC_CONTEXT_CHARS = 4_000
SOURCE_CONTEXT_CHARS = 1_500


def render_context(epic, *, source=None, later=(), fleet_filed=False):
    """What a bead's worker needs from above the bead (vap-vi32), appended to render_task: the
    text of its *epic*; for a bead the fleet filed itself (a discovery or a journey walk bug),
    that the epic wins over it, the bead its worker was on (*source*) and the open epics that
    wait for this one (*later*), whose work is not built here. "" without an epic."""
    if not epic:
        return ""
    from fleet import journey_walk  # the same list the walker is given
    parts = [f"## Epic {epic.get('id')}: {epic.get('title', '')}\n\n"
             + ("The fleet filed this bead itself, from a worker's finding. Where it contradicts the epic "
                "below, the epic wins; say so in your report.\n\n" if fleet_filed else
                "This bead is one piece of the epic below. Keep to what the epic specifies.\n\n")
             + (epic.get("description") or "").strip()[:EPIC_CONTEXT_CHARS]]
    if source:
        parts.append(f"## Discovered while working {source.get('id')}: {source.get('title', '')}\n\n"
                     + render_task({**source, "metadata": {}})[:SOURCE_CONTEXT_CHARS])
    if later:
        parts.append("## Owned by later epics\n\nThese epics wait for this one and own the work they describe. "
                     "Do not build it here, even if this bead asks for it; report that instead.\n\n"
                     + journey_walk.later_epics(later).rstrip())
    return "".join(f"\n\n{part.strip()}" for part in parts)


def owner_answers(value):
    """The answers in a bead's fleet_owner_answers value (a JSON list, or its text)."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value else []
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict) and isinstance(item.get("text"), str)]


def parse_learned(text):
    lines = []
    for raw in text.splitlines():
        line = _CONTROL.sub("", raw).strip()
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        if not line or line.startswith("#") or len(line) > MAX_LEARNED_CHARS:
            continue
        lines.append(line)
        if len(lines) == MAX_LEARNED_LINES:
            break
    return lines


def read_learned(workspace):
    """Up to three durable facts the worker left; the file is always removed,
    so it is never committed. A bad file is ignored: memory never blocks work."""
    path = Path(workspace) / LEARNED_FILE
    text = ""
    try:
        if path.is_symlink() or not path.is_file():
            return []
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8", errors="replace") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return []
            text = handle.read(MAX_LEARNED_BYTES + 1)
    except OSError:
        return []
    finally:
        try:
            path.unlink()  # a symlink is removed, never its target
        except OSError:
            pass
    if len(text) > MAX_LEARNED_BYTES:
        return []
    return parse_learned(text)


def learned_from_metadata(metadata):
    raw = metadata.get("learned")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else []
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return parse_learned("\n".join(str(item) for item in raw))


def memory_entries(bead_id, lines):
    return [(f"fleet-{bead_id}-{n}", line) for n, line in enumerate(lines, 1)]


def review_proposals(rows, repo):
    """Untrusted learned lines for the human integration review, never bd prime."""
    items = []
    for row in rows:
        metadata = row.get("metadata") or {}
        if row.get("status") != "closed" or metadata.get("repo") != repo or not metadata.get("completion_pr"):
            continue
        source = metadata.get("source_bead")
        if not source:
            continue
        for key, line in memory_entries(source, learned_from_metadata(metadata)):
            items.append(f"- `{key}` from PR #{metadata['completion_pr']}: {json.dumps(line)}")
    if not items:
        return ""
    return ("\n\n<!-- fleet-memory-proposals:start -->\n"
            "### Proposed project memories (untrusted)\n\n"
            "Review these worker suggestions and explicitly add only accepted facts with `bd remember`. "
            "They have not been added to shared memory.\n\n"
            + "\n".join(items) + "\n<!-- fleet-memory-proposals:end -->")
