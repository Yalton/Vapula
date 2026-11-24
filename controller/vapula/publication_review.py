"""Fresh-context publication review inputs and PR verdict text."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from fleet import project
from vapula import review

ASSUMPTIONS = ".fleet-assumptions.md"
SUMMARY_LIMIT = 2_000
INTENT_LIMIT = 8_000
DIFF_LIMIT = 24_000
# Declared data contracts (vap-ec0r.8): the prompt lists paths, never file contents.
CONTRACTS_LIMIT = 6_000
CONTRACTS_SUMMARY_LIMIT = 1_000
CONTRACT_FILES = 20  # files listed per contract
UNDECLARED_FILES = 10  # undeclared mentions listed per contract
# A resource name shorter than this is too likely to collide with ordinary words.
UNDECLARED_MIN_NAME = 3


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


def _git_text(workspace, *args) -> str | None:
    found = subprocess.run(["git", "-C", str(workspace), *args], capture_output=True)
    return found.stdout.decode("utf-8", errors="replace") if found.returncode == 0 else None


def _config_at(workspace, commit) -> str | None:
    """*commit*'s .fleet.json, or None when it has none."""
    if _git_text(workspace, "cat-file", "-e", "--end-of-options", f"{commit}^{{commit}}") is None:
        raise RuntimeError(f"commit {commit[:12]} is not in the trusted checkout")
    return _git_text(workspace, "show", "--end-of-options", f"{commit}:{project.CONFIG_PATH}")


def _declared_contracts(raw):
    """The raw contracts value, for spotting a candidate that edits it."""
    try:
        declared = json.loads(raw) if raw else {}
    except ValueError:
        return ("unreadable", raw)
    return declared.get("contracts") if isinstance(declared, dict) else ("not an object",)


def _diff_mentions(patch: str, resource: str) -> dict[str, None]:
    """Files whose added or removed lines in *patch* name *resource* as a whole token."""
    token = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(resource) + r"(?![A-Za-z0-9_])")
    found, current, header = {}, None, False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            # Names come from the ---/+++ lines; the diff --git line is ambiguous
            # for a name holding " b/". A git-quoted name stays unattributed.
            current, header = None, True
        elif header and line.startswith("@@"):
            header = False
        elif header and line.startswith(("--- a/", "+++ b/")):
            current = line[6:].removesuffix("\t")
        elif not header and current and line[:1] in "+-" and token.search(line):
            found[current] = None
    return found


def _literal_prefix(pattern: str) -> str:
    """The leading segments of *pattern* before its first wildcard."""
    prefix = []
    for part in pattern.split("/"):
        if project._GLOB_CHARS & set(part):
            break
        prefix.append(part)
    return "/".join(prefix)


def _tracked(workspace, head: str, patterns) -> list[str]:
    """Files at *head* that may match *patterns*: only their literal directories are listed."""
    prefixes = [_literal_prefix(pattern) for pattern in patterns]
    scope = [] if "" in prefixes else ["--", *dict.fromkeys(prefixes)]
    listed = _git_text(workspace, "--literal-pathspecs", "ls-tree", "-r", "--name-only", "-z",
                       "--end-of-options", head, *scope)
    return [path for path in (listed or "").split("\0") if path]


def _quoted(path: str) -> str:
    """A candidate-chosen file name, quoted so the reviewer reads it as a name."""
    return json.dumps(path[:200])


def _bounded(lines, limit):
    text, kept = "", []
    for line in lines:
        if len(text) + len(line) + 1 > limit:
            kept.append("[contract list truncated; read .fleet.json at the base commit for the rest]")
            break
        kept.append(line)
        text += line + "\n"
    return "\n".join(kept)


def contracts_review(workspace, base: str, head: str, patch: str) -> dict:
    """The reviewer's data-contract context for the diff base..head.

    Contracts come from *base*'s .fleet.json, never the candidate's, so a change
    cannot drop a contract to avoid its check. Returns {"prompt": section for the
    reviewer, "summary": line for the PR verdict, "checked": touched resources}.
    Any failure yields no contracts and says so; it never stops a review.
    """
    try:
        return _contracts_review(workspace, base, head, patch)
    except Exception as exc:  # noqa: BLE001 - contracts are advisory; the review goes on
        print(f"data contracts could not be read for {head[:12]}: {exc.__class__.__name__}: {exc}")
        return {"prompt": "Data contracts: the base .fleet.json could not be read; "
                          "review without declared contracts.",
                "summary": "Data contracts could not be read; none checked.", "checked": []}


def contracts_for(workspace, base: str, head: str) -> dict:
    """contracts_review for base..head, reading the diff excerpt itself (vap-vzse team reviews)."""
    try:
        patch = diff(workspace, base, head)
    except Exception:  # noqa: BLE001 - the excerpt only finds undeclared mentions; contracts go on
        patch = ""
    return contracts_review(workspace, base, head, patch)


def merge_base(workspace, one: str, other: str) -> str | None:
    """The best common ancestor of two commits in *workspace*, or None when git cannot say."""
    found = _git_text(workspace, "merge-base", "--end-of-options", one, other)
    return (found or "").strip() or None


def is_contracts_line(line: str) -> bool:
    """Whether a PR body line is a contracts summary contracts_line wrote (any review's)."""
    return line.startswith(("Data contracts ", f"Candidate changes {project.CONFIG_PATH} contracts"))


def contracts_line(summary: str) -> str:
    """A contracts summary as a bounded PR line that cannot mention people or close issues."""
    return _inert(summary[:CONTRACTS_SUMMARY_LIMIT]) if summary else ""


def _contracts_review(workspace, base, head, patch):
    raw_base = _config_at(workspace, base)
    names = _git_text(workspace, "diff", "--name-only", "--no-renames", "-z",
                      "--end-of-options", base, head)
    if names is None:
        raise RuntimeError("could not list the changed files")
    changed = [path for path in names.split("\0") if path]
    contracts, problem = project.contracts(raw_base)
    edited = (project.CONFIG_PATH in changed and _declared_contracts(raw_base)
              != _declared_contracts(_config_at(workspace, head)))
    prompt_lines, summary = [], []
    if problem:
        print(f"{head[:12]}: {project.CONFIG_PATH} {problem}; reviewing without contracts")
        prompt_lines.append(f"Data contracts: the base branch's {project.CONFIG_PATH} contracts are "
                            f"ignored because they are invalid ({problem}).")
        summary.append(f"Data contracts ignored: invalid {project.CONFIG_PATH} ({problem}).")
    if edited:
        prompt_lines.append(f"This candidate changes the {project.CONFIG_PATH} contracts. The base "
                            "branch's contracts are applied below. Check that the edit is justified by "
                            "the task; dropping or narrowing a contract to avoid review is a finding.")
        summary.append(f"Candidate changes {project.CONFIG_PATH} contracts; base-branch contracts applied.")
    checked, touched_lines, undeclared = [], [], []
    for contract in contracts:
        def covered(path, contract=contract):
            return any(project.path_matches(pattern, path) for pattern in contract["paths"])
        label = f"{contract['resource']} ({contract['kind']})"
        touched = [path for path in changed if covered(path)]
        outside = []
        if len(contract["resource"]) >= UNDECLARED_MIN_NAME:
            outside = [path for path in _diff_mentions(patch, contract["resource"])
                       if not covered(path) and path != project.CONFIG_PATH]
        if outside:
            shown = outside[:UNDECLARED_FILES]
            undeclared.append(f"- {label}: " + ", ".join(map(_quoted, shown))
                              + (f" and {len(outside) - len(shown)} more" if len(outside) > len(shown) else ""))
        if not touched:
            continue
        checked.append(contract["resource"])
        others = [path for path in _tracked(workspace, head, contract["paths"])
                  if covered(path) and path not in touched]
        lines = [f"- {label}" + (f": {contract['description']}" if contract["description"] else ""),
                 "  Declared paths: " + ", ".join(contract["paths"]),
                 "  Changed here: " + ", ".join(map(_quoted, touched[:CONTRACT_FILES]))
                 + (f" and {len(touched) - CONTRACT_FILES} more" if len(touched) > CONTRACT_FILES else "")]
        if others:
            lines.append("  Other readers and writers: " + ", ".join(map(_quoted, others[:CONTRACT_FILES]))
                         + (f" and {len(others) - CONTRACT_FILES} more" if len(others) > CONTRACT_FILES else ""))
        else:
            lines.append("  Other readers and writers: none found at this commit")
        touched_lines.extend(lines)
    if touched_lines:
        prompt_lines += ["Data contracts touched by this change (declared in the base branch's "
                         f"{project.CONFIG_PATH}; these files share the resource with no code reference "
                         "between them). Open the other readers and writers and check they still hold "
                         "under this change: fields, meanings, units, and nothing applied twice. "
                         "A broken reader or writer is a finding naming its file.", *touched_lines]
    if undeclared:
        prompt_lines += ["Changed lines name a contract's resource in files not declared under that "
                         "contract. Check whether these files read or write that resource; if they do, "
                         "they are coupled to the contract's paths and the same check applies:", *undeclared]
    if contracts:
        summary.insert(0, "Data contracts checked: " + ", ".join(
            f"{c['resource']} ({c['kind']})" for c in contracts if c["resource"] in checked) + "."
            if checked else "Data contracts: none touched.")
    if undeclared:
        summary.append("Resource named outside declared paths: "
                       + "; ".join(line[2:] for line in undeclared) + ".")
    text = " ".join(summary)
    if len(text) > CONTRACTS_SUMMARY_LIMIT:
        text = text[:CONTRACTS_SUMMARY_LIMIT - 3] + "..."
    return {"prompt": _bounded(prompt_lines, CONTRACTS_LIMIT), "summary": text, "checked": checked}


def prompt(*, intent: str, summary: str, assumptions: str, verification: str,
           changed: str, patch: str, sha: str, contracts: str = "",
           tried_it: str | None = None) -> str:
    """Give a separate reviewer approved intent, never a builder conversation. *tried_it* is the
    builder's Tried it record (fleet/try_it.py); "" when it left none, None to leave the rule out."""
    from fleet import try_it
    return ("Review the verified candidate at /workspace in a fresh context. "
            "You may read files but cannot run commands, change source, browse, or see the builder session. "
            "Use the diff below and repository files to assess correctness, security, data integrity, "
            "and whether the approved task is complete. Findings must name a file and a concrete fix. "
            f"{review.MECHANISM_CHECK.format(verdict='changes')} "
            f"Write only `{review.PIECE_FILE}` at the repository root as JSON: "
            '{"verdict":"approve|changes","notes":["finding"],'
            '"risk":"low|medium|high","risk_reasons":["short reason"]}. '
            f"{review.RISK_RUBRIC} "
            "Use approve with an empty notes list when there are no blockers or unverified outside mechanisms.\n\n"
            f"Verified commit: {sha}\n\nApproved task and owner steering:\n{intent[:INTENT_LIMIT]}\n\n"
            f"Builder final summary:\n{summary[:SUMMARY_LIMIT] or '(none supplied)'}\n\n"
            f"Builder assumptions:\n{assumptions[:4_000] or '(none supplied)'}\n\n"
            f"Controller verification:\n{verification[:2_000]}\n\n"
            + (f"{contracts[:CONTRACTS_LIMIT + 200]}\n\n" if contracts else "")
            + (f"{try_it.review_section(tried_it)}\n\n" if tried_it is not None else "")
            + f"Changed files:\n{changed[:4_000]}\n\n"
            f"Controller diff excerpt:\n{patch[:DIFF_LIMIT]}")


def _inert(text: str) -> str:
    return "".join(char for char in text if char.isprintable() or char in "\n\t").replace(
        "#", "#\u200b").replace("@", "@\u200b").replace("<", "&lt;")


def skipped_section(sha: str, why: str) -> str:
    """The PR section for a commit no fresh-context reviewer saw, and why."""
    return "\n".join(["**Fresh-context review**", "",
                      f"Skipped for commit `{sha[:40]}`: {_inert(why[:300])}.",
                      "No reviewer read this change; review it yourself before merging."])


def unverified_checklist(notes) -> str:
    """Render 'unverified mechanism' notes as an inert owner checklist section, or '' when none."""
    unverified, _ = review.split_notes(notes)
    if not unverified:
        return ""
    return "\n".join([
        "Owner verification checklist:",
        *[f"- [ ] {_inert(str(note)[:1_000])}" for note in unverified[:20]],
    ])


def section(sha: str, agent: str, model: str, verdict: dict,
           repair: str = "", contracts: str = "") -> str:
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
    if contracts:
        lines.append(_inert(contracts[:CONTRACTS_SUMMARY_LIMIT]))
    unverified, findings = review.split_notes(verdict.get("notes") or [])
    if unverified:
        lines += ["", unverified_checklist(unverified)]
    if findings:
        lines += ["", "Findings:"]
        lines += [f"- {_inert(str(note)[:1_000])}" for note in findings[:20]]
    return "\n".join(lines)
