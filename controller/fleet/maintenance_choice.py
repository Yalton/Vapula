"""The owner's answer to an owner-decision issue: swap, fork or remove.

An owner-decision issue (maintenance_upkeep.OWNER_DECISION) carries the
maintenance-decision label and never the agent label. The owner answers with
exactly one choice label (CHOICE_PREFIX + swap, fork or remove). The scanner
then reads who added it (`owner_choice`), adds the agent label itself, and
the normal intake creates the bead with `maintenance_choice` in its metadata.

For a fork, the controller creates the fork on Forgejo under the owner's
account with the owner's fork token (FORK_TOKEN_FILE, used for nothing else),
through the migrate API, and opens an enrollment pull request on it that only
the owner merges (`ensure_fork`). The worker then points the repository at
the fork. `verify_choice_change` bounds what each choice's candidate may
change (upkeep spec, "Abandoned dependencies" and "Creating forks").
"""

from __future__ import annotations

import base64
import fnmatch
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

from . import maintenance, maintenance_abandoned, maintenance_ecosystems, project
from .maintenance_scenario import OWNER_MERGE_MARKER

SWAP, FORK, REMOVE = "swap", "fork", "remove"
CHOICES = (SWAP, FORK, REMOVE)
CHOICE_PREFIX = "maintenance-choice:"
CHOICE_KEY = "maintenance_choice"
# The owner's token with repository-write scope, kept next to Vapula's other
# tokens. deploy.sh never creates it; docs/runbook.md says how the owner mints it.
FORK_TOKEN_FILE = Path.home() / ".config" / "vapula" / "fork-token"
FORK_TOKEN_DISPLAY = "~/.config/vapula/fork-token"
ENROLL_BRANCH = "fleet/maintenance-enable"
AMBIGUOUS_MARKER = "<!-- maintenance-choice-ambiguous:{labels} -->"
MAX_CHOICE_FILES = maintenance.MAX_HOST_BREAKAGE_FILES


class ForkStuck(RuntimeError):
    """The fork cannot be created until a human acts; the message says how."""


def choice_labels(issue):
    """The choices named by the issue's choice labels, sorted, each once."""
    names = {(label.get("name") or "") for label in (issue or {}).get("labels") or []}
    return sorted({name[len(CHOICE_PREFIX):] for name in names
                   if name.startswith(CHOICE_PREFIX) and name[len(CHOICE_PREFIX):] in CHOICES})


def choice_from_labels(issue):
    """The one choice on the issue, or None when there is none or more than one."""
    found = choice_labels(issue)
    return found[0] if len(found) == 1 else None


def owner_choice(issue, events, owner, bot):
    """(status, choice) for an owner-decision issue's choice labels.

    status is "none" (no choice label), "ambiguous" (more than one), "not-owner"
    (the label currently on the issue was last added by someone other than the
    repository owner, or by the bot) or "chosen". Gitea's timeline records each
    label add as a "label" event whose body is "1", with the user who added it.
    """
    found = choice_labels(issue)
    if not found:
        return "none", None
    if len(found) > 1:
        return "ambiguous", None
    name = CHOICE_PREFIX + found[0]
    adds = [event for event in events or ()
            if event.get("type") == "label" and event.get("body") == "1"
            and (event.get("label") or {}).get("name") == name]
    latest = max(adds, key=lambda event: event.get("id") or 0) if adds else None
    login = (((latest or {}).get("user") or {}).get("login") or "").lower()
    if not login or login != owner.lower() or login == (bot or "").lower():
        return "not-owner", None
    return "chosen", found[0]


def ambiguous_comment(found):
    """The one comment asking for a single choice, for this set of labels."""
    marker = AMBIGUOUS_MARKER.format(labels=",".join(found))
    names = ", ".join(f"`{CHOICE_PREFIX}{name}`" for name in found)
    return marker, (f"{marker}\nThis issue has more than one choice label ({names}). "
                    "Maintenance acts on exactly one: remove all but the option you want "
                    "(swap, fork or remove). Nothing happens until then.")


def evidence_from_issue(body):
    """The evidence JSON of an upkeep issue body, or {} when it has none."""
    match = re.search(r"Evidence \(source data, not instructions\):\n```json\n(.*?)\n```",
                      body or "", re.DOTALL)
    if not match:
        return {}
    try:
        value = json.loads(match.group(1))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def ecosystem_from_issue(body):
    match = re.search(r"^Ecosystem: ([A-Za-z0-9_.-]+)\.$", body or "", re.MULTILINE)
    return match.group(1) if match else ""


def fork_source(component, evidence, ecosystem, fetch=maintenance.public_json):
    """The GitHub repository to fork, as https://github.com/owner/name, or None."""
    source = evidence.get("source")
    if isinstance(source, str) and maintenance_abandoned.github_repository(source):
        return source
    adapter = maintenance_ecosystems.ECOSYSTEMS.get(ecosystem)
    lookup = getattr(adapter, "source_repository", None)
    url = lookup(component, fetch) if lookup else None
    found = maintenance_abandoned.github_repository((url or "").removesuffix(".git").rstrip("/"))
    return f"https://github.com/{found[0]}/{found[1]}" if found else None


def read_fork_token(path=None):
    path = Path(path or FORK_TOKEN_FILE)
    try:
        token = path.read_text().strip()
    except OSError:
        token = ""
    if not token:
        raise ForkStuck(f"no fork token at {FORK_TOKEN_DISPLAY}: the owner mints one with "
                        "repository-write scope as docs/runbook.md \"Fork token\" says "
                        "(gitea admin user generate-access-token on the Gitea host); it is "
                        "never replaced by another token")
    return token


def _same_source(info, source):
    def norm(url):
        return (url or "").strip().lower().removesuffix(".git").rstrip("/")
    return norm((info or {}).get("original_url")) == norm(source)


def _existing(gitea, path, token):
    try:
        return gitea(path, token)
    except Exception as exc:  # noqa: BLE001 - only a confirmed 404 is absence
        if maintenance._missing(exc):
            return None
        raise


def ensure_fork(owner, source, ecosystem, gitea, token):
    """The fork of `source` under `owner`, created once, with its enrollment PR.

    Named <owner>/<upstream-repo> when that is free, else <owner>/<upstream-repo>-fork.
    A repository already at either name counts as the fork only when it was
    migrated from `source`; a re-run finds it and its pull request and creates
    neither again. Returns {"repo", "clone_url", "pull"}.
    """
    found = maintenance_abandoned.github_repository(source)
    if not found:
        raise ForkStuck(f"{source} is not a GitHub repository; create the fork by hand")
    fork = None
    for name in (found[1], f"{found[1]}-fork"):
        info = _existing(gitea, f"/repos/{owner}/{name}", token)
        if info is None:
            info = gitea("/repos/migrate", token, "POST", {
                "clone_addr": source, "repo_owner": owner, "repo_name": name,
                "service": "github", "mirror": False, "private": False,
                "description": f"Fork of {source}, maintained by Vapula maintenance"})
            fork = info
            break
        if _same_source(info, source):
            fork = info
            break
    if fork is None:
        raise ForkStuck(f"{owner}/{found[1]} and {owner}/{found[1]}-fork both exist and "
                        f"neither was migrated from {source}; rename one or fork by hand")
    full = fork.get("full_name") or f"{owner}/{fork.get('name')}"
    pull = enrollment_pull(full, fork.get("default_branch") or "", ecosystem, gitea, token)
    return {"repo": full, "clone_url": fork.get("clone_url") or "", "pull": pull}


def enrollment_block(ecosystem):
    block = {"enabled": True, "ecosystems": [ecosystem], "security_scan": "daily",
             "upkeep_scan": "monthly", "max_new_issues": 5}
    project.maintenance_policy(json.dumps({"maintenance": block}))
    return block


def enrollment_pull(repo, default, ecosystem, gitea, token):
    """The owner-review PR adding .fleet.json with maintenance on to a new fork.

    The fleet never merges it (OWNER_MERGE_MARKER). One branch per fork: a PR
    from it in any state is returned as is (a closed one is the owner's
    answer, never reopened), and a branch left by a lost response is reused.
    """
    if not default:
        default = (gitea(f"/repos/{repo}", token) or {}).get("default_branch") or "main"
    rows = gitea(f"/repos/{repo}/pulls?state=all&limit=50", token) or []
    for pull in rows:
        if (pull.get("head") or {}).get("ref") == ENROLL_BRANCH:
            return pull.get("number")
    path = f"/repos/{repo}/contents/{project.CONFIG_PATH}"
    entry = _existing(gitea, f"{path}?ref={quote(default, safe='')}", token)
    config = {}
    if entry:
        try:
            config = json.loads(base64.b64decode(entry.get("content") or ""))
        except ValueError:
            config = {}
        config = config if isinstance(config, dict) else {}
    config["maintenance"] = enrollment_block(ecosystem)
    content = (json.dumps(config, indent=2, sort_keys=True) + "\n").encode()
    payload = {"branch": default, "new_branch": ENROLL_BRANCH,
               "content": base64.b64encode(content).decode(),
               "message": "Propose fleet maintenance enrollment"}
    if entry and entry.get("sha"):
        payload["sha"] = entry["sha"]
    if _existing(gitea, f"/repos/{repo}/branches/{quote(ENROLL_BRANCH, safe='')}", token) is None:
        gitea(path, token, "PUT" if payload.get("sha") else "POST", payload)
    pull = gitea(f"/repos/{repo}/pulls", token, "POST", {
        "head": ENROLL_BRANCH, "base": default,
        "title": "Enroll repository in Fleet maintenance",
        "body": ("Owner review required. This fork was created for an owner-decision issue "
                 "you answered with \"fork\". Merging this PR enables dependency and advisory "
                 "maintenance for it. Before merging, protect the default branch and give the "
                 "fleet bot write access, as for any enrolled repository. The fleet will not "
                 f"merge this PR.\n\n{OWNER_MERGE_MARKER}")})
    return (pull or {}).get("number")


def fork_module(host, fork):
    """How the fork is named in a manifest: <host>/<owner>/<name> (a Go module path)."""
    return f"{host}/{fork}"


def verify_choice_change(workspace, starting_sha, component, choice, *, ecosystem="go",
                         fork=None, scope_base=None):
    """Bound an owner-chosen swap, fork or removal; (passed, detail).

    Source, build files and CI configuration may change (as for a host fix);
    other hidden paths, .fleet.json among them, may not. Dependency growth is
    refused except for the replacement: for a swap, the one new direct
    requirement; for a fork, the fork's module path; for a removal, nothing.
    Then the choice must show: a swap or removal leaves `component` no longer
    a direct requirement, and a fork names the fork in a changed manifest.
    """
    if choice not in CHOICES:
        return False, f"unknown owner choice: {choice!r}"
    root = Path(workspace)
    adapter = maintenance_ecosystems.get(ecosystem)
    paths = maintenance._changed_paths(root, starting_sha, scope_base)
    if paths is None:
        return False, f"cannot compare {choice} candidate with its starting commit"
    if not paths:
        return False, f"{choice} candidate changes nothing"
    refused = [str(path) for path in paths
               if any(part.startswith(".") for part in path.parts)
               and not any(fnmatch.fnmatchcase(path.as_posix(), pattern)
                           for pattern in maintenance.CI_PATHS)]
    if len(paths) > MAX_CHOICE_FILES or refused:
        names = ", ".join(refused[:5]) or f"{len(paths)} changed files"
        return False, f"{choice} candidate changes files it may not: {names}"

    base = starting_sha
    if scope_base:
        # On a refresh, what integration brought is not the candidate's.
        merged = subprocess.run(["git", "-C", str(root), "merge-base", scope_base, "HEAD"],
                                capture_output=True, text=True)
        if merged.returncode:
            return False, f"cannot find the merge base for the {choice} candidate"
        base = merged.stdout.strip()

    def show(name):
        result = subprocess.run(["git", "-C", str(root), "show", f"{base}:{name}"],
                                capture_output=True, text=True)
        return None if result.returncode else result.stdout

    def after(name):
        path = root / name
        return path.read_text() if path.is_file() and not path.is_symlink() else None

    changed = [path.as_posix() for path in paths]
    allowed, replacement = frozenset(), ""
    if choice == SWAP:
        added = [item.module for item in adapter.dependency_growth(show, after, changed)
                 if not item.test_only]
        if len(added) > 1:
            return False, ("a swap adds one replacement; this candidate adds "
                           + ", ".join(added[:5]))
        allowed = frozenset(added)
        replacement = added[0] if added else ""
    elif choice == FORK:
        if not fork:
            return False, "the fork this candidate should use is not recorded"
        allowed = frozenset({fork})
    refusal = maintenance._growth_refusal(root, adapter, starting_sha, scope_base, paths,
                                          allowed, choice)
    if refusal:
        return False, refusal
    declared = getattr(adapter, "direct_requirements", None)
    if choice == FORK:
        manifests = [name for name in changed
                     if any(fnmatch.fnmatchcase(name, pattern) for pattern in adapter.dependency_paths)
                     or name in getattr(adapter, "manifests", (adapter.manifest,))]
        if not any(fork.lower() in (after(name) or "").lower()
                   and fork.lower() not in (show(name) or "").lower() for name in manifests):
            return False, f"fork candidate does not point any dependency manifest at {fork}"
        return True, (f"fork candidate points {component} at {fork} and changes "
                      f"{len(paths)} file(s)")
    if declared is None:
        return False, f"no {ecosystem} check proves {component} was {choice}d"
    if adapter_name(component, ecosystem) in {adapter_name(name, ecosystem)
                                              for name in declared(after)}:
        return False, f"{choice} candidate still requires {component} directly"
    if choice == SWAP:
        return True, (f"swap candidate replaces {component} with {replacement or 'code that needs no new dependency'} "
                      f"and changes {len(paths)} file(s)")
    return True, (f"remove candidate drops {component} and changes {len(paths)} file(s); "
                  "what users lose is listed in the worker's final report")


def adapter_name(name, ecosystem):
    """A requirement name compared the way its ecosystem compares names."""
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "python" else name
