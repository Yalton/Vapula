"""Enrollment of the live check: a repository's host list and scenario, from its docs.

An enrolled repository whose maintenance policy has no host list gets one
upkeep issue of kind `scenario` (maintenance_upkeep.scenario_enrollment). A
worker reads the repository's own documentation and writes the
`maintenance.host` list and `maintenance.scenario` of `.fleet.json` plus the
scenario script, each step citing the document it comes from (upkeep spec,
"The supported range" and "The live check").

The worker cannot run the live check itself, so the controller checks the
candidate here (`verify_change`), the scanner's live phase runs the scenario
once at the newest stable engine (maintenance_live.prove_scenario), and the
result goes to the owner as a pull request to the protected default branch,
never to integration, which the fleet never merges.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import subprocess

from . import project

KIND = "scenario"
# Body marker of a pull request only its owner merges; the merge gate skips it.
OWNER_MERGE_MARKER = "<!-- fleet-owner-merge -->"
# The only maintenance keys a scenario candidate may change in .fleet.json.
WRITTEN_KEYS = ("host", "scenario")
# CI configuration directories: a scenario script never lives in them.
CI_DIRECTORIES = (".github", ".gitea", ".forgejo")
# Where the worker is told to put the scenario: a directory of its own.
SUGGESTED_PATH = "live-check/scenario.sh"
# The live check varies this host component, so the host list must name it.
ENGINE = "docker-engine"


def _read_json(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _git_names(root, command, *args):
    result = subprocess.run(["git", "-C", str(root), command, "-z", *args],
                            capture_output=True, text=True)
    return None if result.returncode else [name for name in result.stdout.split("\0") if name]


def _candidate_paths(root, starting_sha):
    """(changed, added) paths against starting_sha, staged or not, untracked files included.

    Untracked files Git ignores are left out: they are never committed.
    Rename detection is off, so a renamed file shows as its deleted original
    and its added copy, and the original is checked like any other change.
    """
    changed = _git_names(root, "diff", "--name-only", "--no-renames", starting_sha, "--")
    added = _git_names(root, "diff", "--name-only", "--no-renames", "--diff-filter=A",
                         starting_sha, "--")
    untracked = _git_names(root, "ls-files", "--others", "--exclude-standard")
    if changed is None or added is None or untracked is None:
        return None, None
    return (list(dict.fromkeys(changed + untracked)), set(added) | set(untracked))


def _base_file(root, base, name):
    shown = subprocess.run(["git", "-C", str(root), "show", f"{base}:{name}"],
                           capture_output=True, text=True)
    return None if shown.returncode else shown.stdout


def _regular_file(root, name):
    """Whether `name` is a regular, non-symlinked file inside the checkout."""
    path = root / name
    if not path.is_file():
        return False
    resolved = path.resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        return False
    return not any((root / Path(*PurePosixPath(name).parts[:end])).is_symlink()
                   for end in range(1, len(PurePosixPath(name).parts) + 1))


def _without_written(declared):
    """The .fleet.json object with maintenance.host and maintenance.scenario removed."""
    rest = dict(declared)
    section = rest.get("maintenance")
    if isinstance(section, dict):
        rest["maintenance"] = {key: value for key, value in section.items()
                               if key not in WRITTEN_KEYS}
    return rest


def candidate_policy(workspace):
    """The maintenance policy the candidate's own .fleet.json declares (ValueError if invalid)."""
    root = Path(workspace)
    if not _regular_file(root, project.CONFIG_PATH):
        raise ValueError(f"the candidate has no {project.CONFIG_PATH}")
    return project.maintenance_policy((root / project.CONFIG_PATH).read_text())


def verify_change(workspace, starting_sha):
    """Check a scenario candidate before its live check: (passed, detail, policy).

    Refused, for a repair: no change to .fleet.json, a step with no citation,
    a citation that is a URL or names a file missing from the repository (or
    one the candidate itself wrote), a .fleet.json that fails maintenance
    policy validation, lacks a host list and scenario or has no docker-engine
    host entry, a change to any other .fleet.json setting, a scenario script
    under CI configuration, at the repository root, in a directory that
    already holds other repository files, or missing, and any changed path other
    than .fleet.json, the script, and files new to the script's directory.
    """
    root = Path(workspace)
    paths, added = _candidate_paths(root, starting_sha)
    if paths is None:
        return False, "cannot compare the scenario candidate with its starting commit", None
    if project.CONFIG_PATH not in paths:
        return False, (f"the scenario candidate does not change {project.CONFIG_PATH}; it must "
                       "write maintenance.host and maintenance.scenario there"), None
    if not _regular_file(root, project.CONFIG_PATH):
        return False, f"{project.CONFIG_PATH} must be a regular file", None
    declared = _read_json((root / project.CONFIG_PATH).read_text())
    if declared is None:
        return False, f"the new {project.CONFIG_PATH} is not a JSON object", None
    section = declared.get("maintenance")
    scenario = section.get("scenario") if isinstance(section, dict) else None
    steps = scenario.get("steps") if isinstance(scenario, dict) else None
    for number, step in enumerate(steps if isinstance(steps, list) else [], 1):
        source = step.get("source") if isinstance(step, dict) else None
        if not isinstance(source, str) or not source.strip():
            name = step.get("name") if isinstance(step, dict) else None
            return False, (f"scenario step {number} ({name or 'unnamed'}) cites no "
                           "documentation; every step needs a source"), None
    try:
        policy = project.maintenance_policy(json.dumps(declared))
    except ValueError as exc:
        return False, f"the new {project.CONFIG_PATH} fails maintenance policy validation: {exc}", None
    if not policy or not policy.get("host") or not policy.get("scenario"):
        return False, (f"the new {project.CONFIG_PATH} must enable maintenance with both "
                       "maintenance.host and maintenance.scenario"), None
    if not any(entry["component"] == ENGINE for entry in policy["host"]):
        return False, (f"maintenance.host has no {ENGINE} entry; the live check runs the "
                       f"scenario in Docker and varies {ENGINE}, so the host list must name it"), None
    before = _read_json(_base_file(root, starting_sha, project.CONFIG_PATH) or "") or {}
    if _without_written(before) != _without_written(declared):
        return False, (f"the scenario candidate may change only maintenance.host and "
                       f"maintenance.scenario in {project.CONFIG_PATH}"), None
    script = PurePosixPath(policy["scenario"]["path"])
    folder = script.parent.as_posix()
    if script.parts[0] in CI_DIRECTORIES:
        return False, (f"the scenario script {script.as_posix()} is in CI configuration "
                       f"({script.parts[0]}/); put it outside {', '.join(CI_DIRECTORIES)}"), None
    # maintenance_live.scope freezes the script's whole directory for every
    # later fix, so the directory must be the scenario's own: at the root the
    # rule would cover only the script, and in src/ it would refuse every fix
    # to the program there.
    if folder == ".":
        return False, (f"the scenario script {script.as_posix()} is at the repository root; "
                       f"put it in a directory of its own, such as {SUGGESTED_PATH}"), None
    existing = _git_names(root, "ls-tree", "-r", "--name-only", starting_sha, "--",
                          folder + "/")
    if existing is None:
        return False, "cannot list the scenario directory at the starting commit", None
    existing = [name for name in existing if name != script.as_posix()]
    if existing:
        return False, (f"the scenario script {script.as_posix()} is in {folder}/, which "
                       f"already holds {', '.join(existing[:5])}; the live check freezes "
                       "the scenario's whole directory for later fixes, so put the script "
                       f"in a new directory of its own, such as {SUGGESTED_PATH}"), None
    # Beside the script only new files may appear.
    outside = [path for path in paths if path != project.CONFIG_PATH and path != script.as_posix()
               and not (path.startswith(folder + "/") and path in added)]
    if outside:
        return False, (f"the scenario candidate changes {', '.join(outside[:5])}; only "
                       f"{project.CONFIG_PATH} and the script and new files in {folder}/ "
                       "may change"), None
    if not _regular_file(root, script.as_posix()):
        return False, f"the scenario script {script.as_posix()} does not exist", None
    for number, step in enumerate(policy["scenario"]["steps"], 1):
        source = step["source"]
        if "://" in source:
            return False, (f"scenario step {number} ({step['name']}) cites {source}; cite a "
                           "document in this repository"), None
        document = source.split("#", 1)[0]
        if document in paths:
            return False, (f"scenario step {number} ({step['name']}) cites {document}, which "
                           "the candidate wrote; cite the repository's own documentation"), None
        if not _regular_file(root, document):
            return False, (f"scenario step {number} ({step['name']}) cites {document}, which "
                           "does not exist in the repository"), None
    steps = policy["scenario"]["steps"]
    return True, (f"scenario candidate writes {len(policy['host'])} host component(s) and a "
                  f"{len(steps)}-step scenario at {script.as_posix()}; every step cites "
                  "documentation in the repository"), policy


def fence(text):
    """*text* in a code block, so Markdown, issue references and closing keywords stay inert."""
    return "```\n" + (text or "").replace("```", "'''") + "\n```"


def pull_request_payload(metadata, branch, base):
    """The owner-review pull request for a scenario candidate, to the default branch.

    A candidate whose live check did not pass is still proposed, titled
    "[failing]", with the reason and the end of the log: the owner decides.
    """
    status = metadata.get("live_proof_status") or ""
    passed = status == "passed"
    title = metadata.get("issue_title") or "Write the live-check scenario"
    if not passed:
        title = "[failing] " + title
    result = metadata.get("live_proof_result") or "the live check did not run"
    lines = [f"Closes #{metadata['issue']}", "",
             "The fleet wrote this repository's host list and live-check scenario from its "
             "own documentation. Check each step in `.fleet.json` against the document it "
             "cites. The fleet never merges this pull request: the owner does."]
    if metadata.get("maintenance_check"):
        lines += ["", f"Controller check: {metadata['maintenance_check']}"]
    lines += ["", f"Live check: {result}"]
    if not passed and metadata.get("live_proof_log"):
        lines += ["", "End of the live-check log:", fence(metadata["live_proof_log"])]
    lines += ["", OWNER_MERGE_MARKER]
    return {"title": title, "body": "\n".join(lines), "head": branch, "base": base}
