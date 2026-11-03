"""A bug report the worker could not reproduce: its no-change outcome (vap-ec0r.11).

A worker on work labelled bug reproduces the bug before it fixes anything. When
the bug does not reproduce on the current branch it changes nothing and writes
OUTCOME_FILE with an outcome, a short reason and the evidence it left in
.fleet-evidence/. The controller then closes the work with that reason, labels
it LABEL so the owner can find and reopen it, and counts no failed attempt.

The file is untrusted worker output: it is read without following a link,
capped at MAX_BYTES, parsed against a strict schema, and only ever rendered
as inert text. Its evidence paths must name files the controller itself copied
out of .fleet-evidence/, and evidence.md must hold the reproduction attempt.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from pathlib import Path

from fleet import evidence

OUTCOME_FILE = ".fleet-bug-outcome.json"
OUTCOMES = {"already_fixed": "already fixed", "not_reproducible": "not reproducible"}
LABEL = "fleet:not-reproduced"
LABEL_COLOR = "c5def5"
LABEL_DESCRIPTION = "Closed by the fleet: the bug did not reproduce; reopen to have it tried again"
MAX_BYTES = 8192
REASON_MIN_CHARS = 20
REASON_CHARS = 500
MIN_EVIDENCE_CHARS = 40
MAX_EVIDENCE_FILES = 5
NOTE = evidence.WORKER_NOTE
KEYS = {"outcome", "reason", "evidence"}
# Mirror metadata the record lives in; a fresh attempt clears every key.
CLEARED = {"bug_outcome": "", "bug_outcome_reason": "", "bug_outcome_evidence": "",
           "bug_outcome_files": "", "bug_outcome_run": "", "bug_outcome_closed": "",
           "bug_outcome_reported": "", "bug_outcome_noted": ""}
# The bug step follows the numbered worker steps; this sentence makes it win
# over step 3's "failing test and production edit within 20 tool actions",
# which a bug that does not reproduce must not follow (vap-icp3).
OVERRIDE = ("These bug instructions override step 3 above: reproduce before you write any test or "
            "edit, and if the bug does not reproduce, skip steps 3 to 6 and make no code change.")
_BUG = re.compile(r"(?:.*[:/])?bugs?", re.IGNORECASE)


def is_bug(labels, issue_type=None) -> bool:
    """Whether a Gitea issue's or bead's labels (names or {"name": ...}), or its
    bd issue type, mark it a bug report: `bug`, or a scoped `type:bug`/`kind/bug`."""
    if str(issue_type or "").lower() == "bug":
        return True
    for label in labels or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and _BUG.fullmatch(name.strip()):
            return True
    return False


def read(workspace) -> bytes | None:
    """The outcome file's bytes; None when there is none. Raises ValueError for
    anything but a regular file of at most MAX_BYTES, never following a link
    and never blocking on a FIFO."""
    path = Path(workspace) / OUTCOME_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError("bug outcome is not a regular file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("bug outcome is not a regular file")
        if info.st_size > MAX_BYTES:
            raise ValueError("bug outcome is too large")
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise ValueError("bug outcome is too large")
    return raw


def _evidence_path(value) -> str:
    prefix = evidence.ROOT + "/"
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError(f"evidence must be paths inside {evidence.ROOT}/")
    relative = value[len(prefix):]
    parts = relative.split("/")
    if (not relative or len(relative.encode()) > evidence.MAX_PATH_BYTES
            or any(part in ("", ".", "..") or not evidence._NAME.fullmatch(part) for part in parts)):
        raise ValueError(f"evidence must be paths inside {evidence.ROOT}/")
    return relative


def parse(raw: bytes) -> dict:
    """The outcome as {"outcome", "reason", "evidence": [paths relative to
    .fleet-evidence/]}; ValueError for anything off the schema."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("bug outcome is not UTF-8 JSON") from exc
    if not isinstance(data, dict) or set(data) != KEYS:
        raise ValueError(f"bug outcome must have exactly the keys {sorted(KEYS)}")
    if data["outcome"] not in OUTCOMES:
        raise ValueError(f"bug outcome must be one of {sorted(OUTCOMES)}")
    reason = data["reason"]
    if not isinstance(reason, str):
        raise ValueError("bug outcome reason must be text")
    reason = " ".join(reason.split())
    if not REASON_MIN_CHARS <= len(reason) <= REASON_CHARS:
        raise ValueError(f"bug outcome reason must be {REASON_MIN_CHARS}-{REASON_CHARS} characters")
    paths = data["evidence"]
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_EVIDENCE_FILES:
        raise ValueError(f"bug outcome evidence must list 1-{MAX_EVIDENCE_FILES} files")
    relative = list(dict.fromkeys(_evidence_path(path) for path in paths))
    return {"outcome": data["outcome"], "reason": reason, "evidence": relative}


def proven(parsed: dict, worker_workspace) -> dict:
    """The record the controller acts on: every listed file is one the
    controller copies out of the worker's .fleet-evidence/ itself (no links,
    special files or oversized files), and evidence.md holds the reproduction."""
    with tempfile.TemporaryDirectory(prefix="bug-evidence-") as scratch:
        files, _ = evidence.collect(Path(worker_workspace), Path(scratch))
        copied = {item["path"] for item in files}
        missing = [path for path in parsed["evidence"] if path not in copied]
        if missing:
            raise ValueError(f"bug outcome evidence is missing: {', '.join(missing)}")
        if NOTE not in copied:
            raise ValueError(f"bug outcome needs {evidence.ROOT}/{NOTE} with the reproduction attempt")
        text = Path(scratch, NOTE).read_text(errors="replace")[:evidence.WORKER_NOTE_CHARS].strip()
    if len(text) < MIN_EVIDENCE_CHARS:
        raise ValueError(f"{evidence.ROOT}/{NOTE} does not show a reproduction attempt")
    shown = list(dict.fromkeys([NOTE, *parsed["evidence"]]))
    return {"outcome": parsed["outcome"], "reason": parsed["reason"], "evidence": text, "files": shown}


def to_metadata(record: dict, run: str) -> dict:
    return {"bug_outcome": record["outcome"], "bug_outcome_reason": record["reason"],
            "bug_outcome_evidence": record["evidence"], "bug_outcome_files": json.dumps(record["files"]),
            "bug_outcome_run": run}


def from_metadata(metadata: dict, run: str) -> dict | None:
    """The record this *run* saved; None for none or an earlier run's."""
    if metadata.get("bug_outcome") not in OUTCOMES or metadata.get("bug_outcome_run") != run:
        return None
    try:
        files = json.loads(metadata.get("bug_outcome_files") or "[]")
    except ValueError:
        files = []
    return {"outcome": metadata["bug_outcome"], "reason": metadata.get("bug_outcome_reason") or "",
            "evidence": metadata.get("bug_outcome_evidence") or "",
            "files": [str(name) for name in files if isinstance(name, str)] if isinstance(files, list) else []}


def _inline(text: str) -> str:
    """Prose that renders as plain text: no mentions, issue links, HTML, or
    markdown links and images."""
    return evidence._inert(text).replace("[", "\\[").replace("]", "\\]")


def _code(text: str) -> list[str]:
    """Lines of an indented code block, which Markdown shows verbatim, so only
    unprintable characters are dropped."""
    printable = "".join(char for char in text if char in "\n\t" or char.isprintable())
    return ["    " + line for line in printable.splitlines()]


def comment(record: dict) -> str:
    """The Gitea comment: inert, bounded, always ending with how to undo the close."""
    tail = (f"Labelled `{LABEL}`. If the bug is still there, reopen this issue with the steps "
            "that show it.")
    lines = [f"The fleet closed this without a change: the bug is **{OUTCOMES[record['outcome']]}** "
             "on the current branch.", "", f"Agent's reason: {_inline(record['reason'])}", ""]
    if record.get("files"):
        lines += ["Evidence files on the fleet host: " + ", ".join(
            f"`{evidence._inert(evidence.ROOT + '/' + name)}`" for name in record["files"]), ""]
    lines += ["Worker's reproduction attempt:", "", *_code(record["evidence"])]
    body = "\n".join(lines)[:evidence.MAX_RENDER_CHARS - len(tail) - 2]
    return f"{body}\n\n{tail}"


def note(record: dict) -> str:
    """The note on a repo bead the projection closes."""
    return (f"Fleet closed this without a change: the bug is {OUTCOMES[record['outcome']]} on the "
            f"current branch.\nReason: {record['reason']}\nReproduction attempt:\n{record['evidence']}\n"
            f"Labelled {LABEL}. If the bug is still there, reopen the bead with the steps that show it.")


def close_reason(record: dict) -> str:
    return f"{OUTCOMES[record['outcome']].capitalize()}: {record['reason']}"


def prompt_step(workdir: str, e2e_command: str | None) -> str:
    """The worker's extra instructions for work labelled bug."""
    end_to_end = (f", end to end where you can: the project's end-to-end check is `{e2e_command}`"
                  if e2e_command else "")
    return (
        f"\nThis work is a bug report. {OVERRIDE} Before you change any code, reproduce the bug against the "
        f"checkout as it is now{end_to_end}. If the repository has `.fleet/feature-map.md`, use it "
        "to find how to drive the feature. Record the attempt in `.fleet-evidence/evidence.md`: "
        "the exact commands you ran and what you observed.\n"
        "If the bug reproduces, fix it as usual: a failing test first, then the fix.\n"
        "If it does not reproduce, change no project file and write "
        f"`{workdir}/{OUTCOME_FILE}` as JSON with exactly these keys:\n"
        '{"outcome": "already_fixed" or "not_reproducible", "reason": "one or two sentences", '
        '"evidence": [".fleet-evidence/evidence.md", "any other file you saved in .fleet-evidence/"]}\n'
        'Use "already_fixed" when you can name the change that fixed it, "not_reproducible" '
        "otherwise. The controller closes the work with your reason and evidence, without a pull "
        "request. An outcome without the reproduction in evidence.md, or next to code changes, "
        "is ignored and the run counts as a failed attempt.\n")
