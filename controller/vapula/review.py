"""Reviewer verdict files for team jobs (spec: Pieces step 3, Final review)."""

import re
from pathlib import Path

from vapula import plan

PIECE_FILE = ".fleet-review.json"
FINAL_FILE = ".fleet-final-review.json"
LIMIT = 65536
ITEMS, ITEM_LIMIT = 20, 1000
RISKS = {"low", "medium", "high"}
RISK_REASONS, RISK_REASON_LIMIT = 5, 200
OWNER_CHECK_LABEL = "needs-owner-check"
UNVERIFIED_MECHANISM_PREFIX = "unverified mechanism:"
_UNVERIFIED_MECHANISM_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*{1,2}|_{1,2})?\s*unverified\s+mechanism\s*(?:\*{1,2}|_{1,2})?\s*[:\-–—]",
    re.IGNORECASE,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def is_unverified_mechanism(note) -> bool:
    """Whether *note* flags an outside mechanism for the owner rather than a worker finding."""
    return isinstance(note, str) and bool(_UNVERIFIED_MECHANISM_RE.match(note))


def split_notes(notes) -> tuple[list[str], list[str]]:
    """Split review notes into (unverified_mechanisms, worker_findings)."""
    unverified, findings = [], []
    for note in notes or ():
        if is_unverified_mechanism(note):
            unverified.append(note)
        else:
            findings.append(note)
    return unverified, findings
MECHANISM_CHECK = (
    "For every configuration file, integration, or mechanism the change relies on, "
    "check whether code or configuration in /workspace reads or runs it. "
    "If it is read in /workspace, judge it as part of the review (including checking any referenced "
    "targets against deploy-hosts when deploy-hosts is visible in /workspace). "
    "If the reader lives outside /workspace (for example Jenkins, stacks, another repository, or "
    "deploy-hosts not visible in /workspace), do NOT return \"{verdict}\" for \"no reader found\"; "
    "instead include a note formatted \"unverified mechanism: <name>, claimed reader <where>\" so it "
    "becomes an owner checklist item on the pull request, and approve if there are no other blockers. "
    "Return \"{verdict}\" if a file or mechanism has no reader in /workspace and no outside reader "
    "claimed, if a visible target check fails, or if the change ignores a mechanism named in the work order. "
    "For deployment of other repositories, Vapula has no deploy path. Verify the Jenkins wiring."
)
RISK_RUBRIC = (
    "Rate the change's risk after checking what it touches. High: authentication, credentials, "
    "deployment, data migrations, concurrency, or public interfaces. Low: documentation or tests "
    "only, or a change confined to one module with direct evidence. Medium: everything else. "
    f"High takes precedence over low. Give up to {RISK_REASONS} short risk_reasons, each at most "
    f"{RISK_REASON_LIMIT} characters."
)
SHAPES = {"piece": (PIECE_FILE, ("approve", "changes"), "notes"),
          "final": (FINAL_FILE, ("approve", "gaps"), "gaps")}


def _trim(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _validate(data, kind, source):
    """The verdict, normalised, or None and the problem.

    Only a structural error fails it: no verdict, keys or values the schema does not
    know, or a changes/gaps verdict that says nothing. A slip in length or count is
    corrected here instead (vap-vu7x): a reason or item that is too long is cut to its
    limit with an ellipsis, and empty or extra risk reasons are dropped. The reviewer's
    full file stays in the bead's review_raw.
    """
    name, verdicts, list_key = SHAPES[kind]
    if not isinstance(data, dict) or data.get("verdict") not in verdicts:
        return None, f"{source} needs a verdict of {' or '.join(verdicts)}"
    if set(data) - {"verdict", list_key, "risk", "risk_reasons"}:
        return None, f"{source} may only hold verdict, {list_key}, risk and risk_reasons"
    risk = data.get("risk", "high")  # old in-flight reviewers receive conservative treatment
    if not isinstance(risk, str) or risk not in RISKS:
        return None, f"{source}: risk must be low, medium or high"
    reasons = data.get("risk_reasons", ["Reviewer did not rate risk"] if "risk" not in data else [])
    if not isinstance(reasons, list) or not all(isinstance(item, str) for item in reasons):
        return None, f"{source}: risk_reasons must be a list of text"
    risk_reasons = [_trim(item, RISK_REASON_LIMIT) for item in map(plan._clean, reasons) if item]
    risk_reasons = risk_reasons[:RISK_REASONS]
    items = data.get(list_key, [])
    if not isinstance(items, list) or len(items) > ITEMS:
        return None, f"{source}: {list_key} must be a list of at most {ITEMS} items"
    if data["verdict"] != "approve" and not items:
        return None, f"{source}: a {data['verdict']} verdict needs at least one of {list_key}"
    cleaned = [_trim(plan._clean(i), ITEM_LIMIT) if isinstance(i, str) else "" for i in items]
    if not all(cleaned):
        return None, f"{source}: each of {list_key} needs some text"
    return {"verdict": data["verdict"], list_key: cleaned,
            "risk": risk, "risk_reasons": risk_reasons}, ""


def read_verdict(workspace, kind, final_message=None):
    name, _, _ = SHAPES[kind]
    path = Path(workspace) / name
    existed = path.exists() or path.is_symlink()
    raw = plan._take(path, LIMIT)
    if raw is None:
        if existed:
            return None, f"{name} is present but unreadable"
        if final_message is None:
            return None, f"the reviewer wrote no {name}"
        if not isinstance(final_message, str):
            return None, "final assistant message is not text"
        try:
            raw = final_message.encode("utf-8")
        except UnicodeEncodeError:
            return None, "final assistant message is not valid UTF-8 text"
        data, problem = plan._json(raw, LIMIT)
        if problem:
            for block in reversed(_FENCED_JSON_RE.findall(final_message)):
                try:
                    block_raw = block.encode("utf-8")
                except UnicodeEncodeError:
                    continue
                block_data, block_problem = plan._json(block_raw, LIMIT)
                if not block_problem and isinstance(block_data, dict):
                    data, problem = block_data, ""
                    break
        if problem:
            return None, f"final assistant message {problem}"
        return _validate(data, kind, "final assistant message")
    data, problem = plan._json(raw, LIMIT)
    if problem:
        return None, f"{name} {problem}"
    return _validate(data, kind, name)
