"""Owner-facing enrollment PRs for repository maintenance.

Only a protected default-branch .fleet.json activates maintenance. This module
proposes that file through Gitea and never merges the proposal.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from urllib.parse import quote

from fleet import maintenance_view, project
from fleet import maintenance, maintenance_ecosystems
from vapula.gitea import GiteaError


class EnrollmentError(ValueError):
    pass


ECOSYSTEM_NAMES = {"go": "Go", "python": "Python"}
# Prefilled for a Python repository whose .fleet.json names no verify_command;
# the fleet default runs tests/ with unittest, which many projects lack.
PYTHON_VERIFY_SUGGESTION = "python -m compileall -q ."


MAX_VERIFY_COMMAND = 500


def _verify_command(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_VERIFY_COMMAND
            or re.search(r"[\x00-\x1f\x7f]", value)):
        raise EnrollmentError(f"verify_command must be a non-empty single-line command of at most "
                              f"{MAX_VERIFY_COMMAND} characters.")
    return value.strip()


def _file(git, repo, branch):
    path = f"/repos/{repo}/contents/{project.CONFIG_PATH}?ref={quote(branch, safe='')}"
    try:
        entry = git.request(path)
    except GiteaError as exc:
        if exc.status == 404:
            return {}, None
        raise
    if not isinstance(entry, dict) or entry.get("encoding") != "base64" or not entry.get("sha"):
        raise EnrollmentError("Cannot read .fleet.json on the default branch.")
    try:
        value = json.loads(base64.b64decode(entry["content"]))
    except (ValueError, KeyError):
        raise EnrollmentError("The existing .fleet.json is invalid JSON.") from None
    if not isinstance(value, dict):
        raise EnrollmentError("The existing .fleet.json must be an object.")
    return value, entry["sha"]


def _proposal_file(git, repo, checked, head, config, message):
    content = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode()
    payload = {"branch": checked["default_branch"], "new_branch": head,
               "content": base64.b64encode(content).decode(), "message": message}
    if checked["config_sha"]:
        payload["sha"] = checked["config_sha"]
    method = "PUT" if checked["config_sha"] else "POST"
    try:
        git.request(f"/repos/{repo}/contents/{project.CONFIG_PATH}", method, payload)
    except GiteaError as original:
        # A lost response or a failed PR request can leave the branch behind.
        # Recover only when that branch contains exactly the intended policy.
        try:
            existing, sha = _file(git, repo, head)
        except (GiteaError, EnrollmentError):
            raise original from None
        if sha is None or existing != config:
            raise original from None


def preview(git, repo, *, excluded_org="fleet"):
    """Verify owner/bot prerequisites without changing a repository."""
    if repo.split("/", 1)[0].casefold() == excluded_org.casefold():
        raise EnrollmentError("Team-job repositories are outside maintenance intake.")
    try:
        info = git.request(f"/repos/{repo}")
    except GiteaError as exc:
        if exc.status == 404:
            raise EnrollmentError("Repository was not found.") from None
        raise
    if not isinstance(info, dict) or info.get("full_name", "").casefold() != repo.casefold():
        raise EnrollmentError("Repository was not found.")
    if info.get("empty") or info.get("archived"):
        raise EnrollmentError("Choose a nonempty, active repository.")
    if not (info.get("permissions") or {}).get("push"):
        raise EnrollmentError("The fleet bot needs write access before enrollment.")
    default = info.get("default_branch")
    if not isinstance(default, str) or not default:
        raise EnrollmentError("The repository has no default branch.")
    branch = git.request(f"/repos/{repo}/branches/{quote(default, safe='')}") or {}
    if branch.get("protected") is not True:
        raise EnrollmentError("Protect the default branch in Gitea before enrollment.")
    root = git.request(f"/repos/{repo}/contents?ref={quote(default, safe='')}") or []
    names = [row["name"] for row in root if isinstance(row, dict) and row.get("type") == "file"
             and isinstance(row.get("name"), str)] if isinstance(root, list) else []
    available = [name for name in maintenance_ecosystems.detect(names) if name in ECOSYSTEM_NAMES]
    if not available:
        raise EnrollmentError("Only Go or Python repositories are supported.")
    config, sha = _file(git, repo, default)
    try:
        existing = project.maintenance_policy(json.dumps(config))
    except ValueError as exc:
        raise EnrollmentError(str(exc)) from None
    if existing is None:
        if info.get("has_actions") is not True:
            raise EnrollmentError("Enable Gitea Actions for this repository before enrollment.")
        integration = config.get("integration_branch") or project.DEFAULTS["integration_branch"]
        branches = (default,) if integration == default else (default, integration)
        workflows = [git.has_workflows(repo, ref, assume_on_limit=False) for ref in branches]
        if not any(found is True for found in workflows):
            if any(found is None for found in workflows):
                raise EnrollmentError("Could not check CI workflows: a workflow directory has too "
                                      "many subdirectories. Simplify it before enrollment.")
            raise EnrollmentError("Add a CI workflow (.gitea/workflows or .github/workflows) "
                                  "on the default or integration branch before enrollment.")
    base_sha = ((branch.get("commit") or {}).get("id") or
                (branch.get("commit") or {}).get("sha") or "")
    if not isinstance(base_sha, str) or len(base_sha) < 40:
        raise EnrollmentError("Could not identify the protected default-branch commit.")
    return {"repo": info["full_name"], "default_branch": default,
            "default_sha": base_sha,
            # Both manifests present: no default, the owner chooses.
            "ecosystem": available[0] if len(available) == 1 else None,
            "ecosystems_available": available,
            "verify_command": (config["verify_command"] if isinstance(config.get("verify_command"), str)
                               else PYTHON_VERIFY_SUGGESTION if "python" in available else ""),
            "upstream": ((config.get("maintenance") or {}).get("upstream") or ""),
            "enrolled": existing is not None, "config": config, "config_sha": sha}


def enroll(git, repo, settings, *, excluded_org="fleet"):
    checked = preview(git, repo, excluded_org=excluded_org)
    if checked["enrolled"]:
        raise EnrollmentError("This repository is already maintained.")
    if not isinstance(settings, dict) or set(settings) - {
            "upstream", "security_scan", "upkeep_scan", "max_new_issues",
            "ecosystem", "verify_command"}:
        raise EnrollmentError("Invalid maintenance settings.")
    ecosystem = settings.get("ecosystem") or checked["ecosystem"]
    if ecosystem is None:
        raise EnrollmentError("Choose Go or Python for this repository.")
    if not isinstance(ecosystem, str) or ecosystem not in checked["ecosystems_available"]:
        name = ECOSYSTEM_NAMES.get(ecosystem) if isinstance(ecosystem, str) else None
        raise EnrollmentError(f"No {name} manifest was found at the repository root." if name
                              else "Only Go or Python repositories are supported.")
    block = {"enabled": True, "ecosystems": [ecosystem],
             "security_scan": settings.get("security_scan", "daily"),
             "upkeep_scan": settings.get("upkeep_scan", "monthly"),
             "max_new_issues": settings.get("max_new_issues", 5)}
    upstream = settings.get("upstream")
    if upstream:
        block["upstream"] = upstream
    try:
        project.maintenance_policy(json.dumps({"maintenance": block}))
    except ValueError as exc:
        raise EnrollmentError(str(exc)) from None
    config = {**checked["config"], "maintenance": block}
    # Python needs a command the verifier can run; Go keeps the fleet default
    # unless the owner sends one. An unchanged command is left as written.
    command = settings.get("verify_command")
    if command is None and ecosystem == "python":
        command = checked["verify_command"]
    if command is not None:
        command = _verify_command(command)
        existing = checked["config"].get("verify_command")
        if not (isinstance(existing, str) and existing.strip() == command):
            config["verify_command"] = command
    default = checked["default_branch"]
    content = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode()
    branch_key = hashlib.sha256(repo.encode() + b"\0" + checked["default_sha"].encode() +
                                b"\0" + content).hexdigest()[:12]
    head = f"fleet/maintenance-enable-{branch_key}"
    old = git.pull_for_branch(repo, head)
    if old and old.get("state") == "open":
        maintenance_view.pending(repo, old)
        return old
    if old:
        raise EnrollmentError("A previous enrollment PR for these settings was closed. Change settings or review it in Gitea.")
    _proposal_file(git, repo, checked, head, config, "Propose fleet maintenance enrollment")
    pull = git.open_pull(repo, head=head, base=default,
                         title="Enroll repository in Fleet maintenance",
                         body=(f"Owner review required. This PR enables {ECOSYSTEM_NAMES[ecosystem]} "
                               "dependency and advisory maintenance after it merges into the "
                               "protected default branch. "
                               "The fleet will not merge this PR."))
    maintenance_view.pending(repo, pull)
    return pull


def open_issues(git, repo):
    """Read the existing Gitea triage queue, including pre-UI pilot issues."""
    issues = []
    for page in range(1, 6):
        batch = git.request(f"/repos/{repo}/issues?state=open&limit=50&page={page}") or []
        issues.extend(row for row in batch if not row.get("pull_request") and
                      maintenance.is_maintenance_issue(row.get("body")))
        if len(batch) < 50:
            break
    else:
        raise EnrollmentError("The maintenance issue list is too large to display.")
    merged = set()
    integration_branch = git.settings(repo)["integration_branch"]
    for page in range(1, 6):
        batch = git.request(f"/repos/{repo}/pulls?state=all&limit=50&page={page}") or []
        for pull in batch:
            if not (pull.get("merged") or pull.get("merged_at")):
                continue
            if (pull.get("base") or {}).get("ref") == integration_branch:
                merged.update(int(number) for number in re.findall(r"\bRefs #(\d+)\b", pull.get("body") or ""))
        if len(batch) < 50:
            break
    result = []
    for issue in issues:
        number = issue["number"]
        state, summary = ("pending-default", "Fix merged to integration; waiting for default-branch review") if number in merged else ("open", "Open for assessment")
        if issue.get("comments"):
            comments = git.request(f"/repos/{repo}/issues/{number}/comments?limit=1000&page=1") or []
            for comment in reversed(comments):
                body = comment.get("body") or ""
                if body.startswith("Maintenance assessment: Not applicable proposed"):
                    state, summary = "not-applicable", "Not applicable proposed; human review remains"
                    break
                if body.startswith("Maintenance assessment: Unresolved"):
                    state, summary = "unresolved", "Unresolved; human review remains"
                    break
        result.append({"number": number, "title": issue.get("title", ""),
                       "url": issue.get("html_url") or f"{git.base}/{repo}/issues/{number}",
                       "state": state, "summary": summary})
    return sorted(result, key=lambda row: row["number"])


def unenroll(git, repo, *, excluded_org="fleet"):
    checked = preview(git, repo, excluded_org=excluded_org)
    if not checked["enrolled"]:
        raise EnrollmentError("This repository is not enrolled on its default branch.")
    config = {**checked["config"], "maintenance": {"enabled": False}}
    content = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode()
    default = checked["default_branch"]
    branch_key = hashlib.sha256(repo.encode() + b"\0" + checked["default_sha"].encode() +
                                b"\0" + content).hexdigest()[:12]
    head = f"fleet/maintenance-disable-{branch_key}"
    while (old := git.pull_for_branch(repo, head)):
        if old.get("state") == "open":
            maintenance_view.suppress(repo, old)
            return old
        head += f"-{old['number']}"
    _proposal_file(git, repo, checked, head, config, "Propose stopping fleet maintenance")
    pull = git.open_pull(repo, head=head, base=default,
                         title="Stop Fleet maintenance for this repository",
                         body=("Owner review required. New maintenance scans and worker launches "
                               "are paused now. Merging this PR disables maintenance in .fleet.json; "
                               "existing issues remain open for review."))
    maintenance_view.suppress(repo, pull)
    return pull
