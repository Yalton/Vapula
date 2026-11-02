"""Fresh-context publication review inputs and PR verdict text."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

from vapula import review

ASSUMPTIONS = ".fleet-assumptions.md"
SUMMARY_LIMIT = 2_000
INTENT_LIMIT = 8_000
DIFF_LIMIT = 24_000


def with_risk(body: str, risk: str) -> str:
    """Keep the controller's risk rating at the top when a PR is retried."""
    if risk not in review.RISKS:
        raise ValueError("invalid review risk")
    if body.startswith("**Risk: ") and "\n\n" in body:
        body = body.split("\n\n", 1)[1]
    return f"**Risk: {risk}**\n\n" + body


def take_assumptions(workspace: str | Path) -> str:
    """Consume the worker's assumptions note."""
    return take_note(workspace, ASSUMPTIONS)


def take_note(workspace: str | Path, name: str) -> str:
    """Consume a worker note: read it, then remove whatever sits at its path."""
    text = read_note(workspace, name)
    remove_note(workspace, name)
    return text


def read_note(workspace: str | Path, name: str) -> str:
    """A worker note's text, without following a link or blocking on a FIFO;
    anything but a regular file reads as no note."""
    path = Path(workspace) / name
    if path.is_symlink():
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return os.read(fd, 4_001).decode("utf-8", errors="replace")[:4_000].strip()
    finally:
        os.close(fd)


def remove_note(workspace: str | Path, name: str) -> None:
    """Remove whatever sits at a note's path; a link is removed, never its target."""
    path = Path(workspace) / name
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def diff(workspace: str | Path, base: str, head: str) -> str:
    """Controller-generated change excerpt, including removed lines."""
    process = subprocess.Popen(
        ["git", "-C", str(workspace), "diff", "--no-ext-diff", "--no-textconv",
         "--no-renames", base, head], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert process.stdout is not None
    try:
        raw = process.stdout.read(DIFF_LIMIT + 1)
        truncated = len(raw) > DIFF_LIMIT
        if truncated:
            process.terminate()
        if process.wait() and not truncated:
            raise RuntimeError("could not read verified candidate diff")
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.kill()
            process.wait()
    text = raw[:DIFF_LIMIT].decode("utf-8", errors="replace")
    return (text + "\n[diff excerpt truncated; inspect repository files for the rest]"
            if truncated else text)


def verdict_text(workspace: str | Path) -> str:
    """Read a bounded reviewer result without following a worker-controlled link."""
    path = Path(workspace) / review.PIECE_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return os.read(fd, review.LIMIT + 1).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def prompt(*, intent: str, summary: str, assumptions: str, verification: str,
           changed: str, patch: str, sha: str) -> str:
    """Give a separate reviewer approved intent, never a builder conversation."""
    return ("Review the verified candidate at /workspace in a fresh context. "
            "You may read files but cannot run commands, change source, browse, or see the builder session. "
            "Use the diff below and repository files to assess correctness, security, data integrity, "
            "and whether the approved task is complete. Findings must name a file and a concrete fix. "
            f"Write only `{review.PIECE_FILE}` at the repository root as JSON: "
            '{"verdict":"approve|changes","notes":["finding"],'
            '"risk":"low|medium|high","risk_reasons":["short reason"]}. '
            f"{review.RISK_RUBRIC} "
            "Use approve with an empty notes list when there are no blockers.\n\n"
            f"Verified commit: {sha}\n\nApproved task and owner steering:\n{intent[:INTENT_LIMIT]}\n\n"
            f"Builder final summary:\n{summary[:SUMMARY_LIMIT] or '(none supplied)'}\n\n"
            f"Builder assumptions:\n{assumptions[:4_000] or '(none supplied)'}\n\n"
            f"Controller verification:\n{verification[:2_000]}\n\n"
            f"Changed files:\n{changed[:4_000]}\n\n"
            f"Controller diff excerpt:\n{patch[:DIFF_LIMIT]}")


def _inert(text: str) -> str:
    return "".join(char for char in text if char.isprintable() or char in "\n\t").replace(
        "#", "#\u200b").replace("@", "@\u200b").replace("<", "&lt;")


def section(sha: str, agent: str, model: str, verdict: dict,
            repair: str = "") -> str:
    """Render a bounded PR section that cannot mention people or close issues."""
    lines = ["**Fresh-context review**", "", f"Risk: **{verdict.get('risk', 'high')}**.",
             f"Reviewed commit `{sha[:40]}` with "
             f"{_inert(agent[:100])} (`{_inert(model[:100])}`).",
             f"Verdict: **{verdict['verdict']}**."]
    reasons = verdict.get("risk_reasons") or []
    if reasons:
        lines += ["", "Risk reasons:", *[f"- {_inert(str(item)[:200])}" for item in reasons[:5]]]
    if repair:
        lines.append(f"Repair: {_inert(repair[:500])}.")
    notes = verdict.get("notes") or []
    if notes:
        lines += ["", "Findings:"]
        lines += [f"- {_inert(str(note)[:1_000])}" for note in notes[:20]]
    return "\n".join(lines)
