"""The owner's answer to an owner-decision issue: swap, fork or remove.

An owner-decision issue (maintenance_upkeep.OWNER_DECISION) carries the
maintenance-decision label and never the agent label. The owner answers with
exactly one choice label (CHOICE_PREFIX + swap, fork or remove). The scanner
then reads who added it (`owner_choice`), adds the agent label itself, and
the normal intake creates the bead with `maintenance_choice` in its metadata.

For a fork, the controller creates the fork on Forgejo under the owner's
account through the migrate API and gives the fleet bot write access to it.
Those two calls are all the owner's fork token (FORK_TOKEN_FILE) is used for.
With its own token, the bot then opens an enrollment pull request on the fork
that only the owner merges (`ensure_fork`). The worker then points the repository at
the fork. `verify_choice_change` bounds what each choice's candidate may
change (upkeep spec, "Abandoned dependencies" and "Creating forks").
"""

from __future__ import annotations

import base64
import configparser
import fnmatch
import json
from pathlib import Path
import re
import os
import subprocess
import tomllib
import urllib.error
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


# The no-patch outcome file doubles as a removal's record: what users lose.
REMOVED_STATUS = "removed"
MAX_USERS_LOSE_CHARS = 4000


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


def _conflict(exc):
    """A 409 from Gitea, raised directly or wrapped by the request helper."""
    cause = exc if isinstance(exc, urllib.error.HTTPError) else exc.__cause__
    return isinstance(cause, urllib.error.HTTPError) and cause.code == 409


def ensure_fork(owner, source, ecosystem, gitea, fork_token, bot, bot_token):
    """The fork of `source` under `owner`, created once, with its enrollment PR.

    Named <owner>/<upstream-repo> when that is free, else <owner>/<upstream-repo>-fork.
    A repository already at either name counts as the fork only when it was
    migrated from `source`; a re-run finds it and its pull request and creates
    neither again. The owner's `fork_token` does exactly two things: the
    migrate, and giving `bot` write access (idempotent, so repeated on a found
    fork). Lookups, the enrollment branch and the PR use `bot_token`. A name
    the bot cannot see (a private repository) answers the migrate with 409 and
    counts as taken. An empty fork (a migration that failed or never finished)
    is stuck. Returns {"repo", "clone_url", "pull"}.
    """
    found = maintenance_abandoned.github_repository(source)
    if not found:
        raise ForkStuck(f"{source} is not a GitHub repository; create the fork by hand")
    fork = None
    for name in (found[1], f"{found[1]}-fork"):
        info = _existing(gitea, f"/repos/{owner}/{name}", bot_token)
        if info is None:
            try:
                fork = gitea("/repos/migrate", fork_token, "POST", {
                    "clone_addr": source, "repo_owner": owner, "repo_name": name,
                    "service": "github", "mirror": False, "private": False,
                    "description": f"Fork of {source}, maintained by Vapula maintenance"})
            except Exception as exc:  # noqa: BLE001 - only a name conflict moves on
                if _conflict(exc):
                    continue
                raise
            break
        if _same_source(info, source):
            fork = info
            break
    if fork is None:
        raise ForkStuck(f"{owner}/{found[1]} and {owner}/{found[1]}-fork both exist and "
                        f"neither was migrated from {source}; rename one or fork by hand")
    full = fork.get("full_name") or f"{owner}/{fork.get('name')}"
    if fork.get("empty"):
        raise ForkStuck(f"the fork {full} is empty: its migration failed or never finished; "
                        "delete it on Forgejo so the next scan migrates it again")
    gitea(f"/repos/{full}/collaborators/{quote(bot, safe='')}", fork_token, "PUT",
          {"permission": "write"})
    pull = enrollment_pull(full, fork.get("default_branch") or "", ecosystem, gitea, bot_token)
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
                 "you answered with \"fork\", and the fleet bot was given write access to it. "
                 "Merging this PR enables dependency and advisory maintenance for it. Before "
                 "merging, protect the default branch, as for any enrolled repository. The "
                 f"fleet will not merge this PR.\n\n{OWNER_MERGE_MARKER}")})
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
    a direct requirement, and a fork points at exactly the fork, parsed, not
    matched as text: for Go a replace of `component` whose target is the fork
    module, or a new require of it; for Python a direct reference whose URL is
    https://<fork>. Any other replace or direct reference it adds is refused.
    """
    if choice not in CHOICES:
        return False, f"unknown owner choice: {choice!r}"
    root = Path(workspace)
    adapter = maintenance_ecosystems.get(ecosystem)
    paths = _choice_paths(root, starting_sha, scope_base)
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
    if choice in (SWAP, FORK):
        problem = _resolution_problem(changed, show, after, component,
                                      fork if choice == FORK else None)
        if problem:
            return False, f"{choice} candidate {problem}"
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
    try:
        refusal = maintenance._growth_refusal(root, adapter, starting_sha, scope_base, paths,
                                              allowed, choice)
    except (OSError, UnicodeError, ValueError) as exc:
        return False, f"{choice} candidate has dependency declarations it cannot parse ({exc})"
    if refusal:
        return False, refusal
    declared = getattr(adapter, "direct_requirements", None)
    if choice == FORK:
        problem = _fork_problem(ecosystem, component, fork, changed, show, after)
        if problem:
            return False, problem
        return True, (f"fork candidate points {component} at {fork} and changes "
                      f"{len(paths)} file(s)")
    if declared is None:
        return False, f"no {ecosystem} check proves {component} was {choice}d"
    try:
        requirements = {adapter_name(name, ecosystem) for name in declared(after)}
    except (OSError, UnicodeError, ValueError) as exc:
        return False, f"{choice} candidate has dependency declarations it cannot parse ({exc})"
    if adapter_name(component, ecosystem) in requirements:
        return False, f"{choice} candidate still requires {component} directly"
    if choice == SWAP:
        return True, (f"swap candidate replaces {component} with {replacement or 'code that needs no new dependency'} "
                      f"and changes {len(paths)} file(s)")
    return True, (f"remove candidate drops {component} and changes {len(paths)} file(s); "
                  "what users lose is recorded from the worker's outcome file")


def _git_paths(root, *args):
    command, *rest = args
    result = subprocess.run(["git", "-C", str(root), command, "-z", *rest],
                            capture_output=True, text=True)
    return None if result.returncode else [name for name in result.stdout.split("\0") if name]


def _choice_paths(root, starting_sha, scope_base):
    """Every path the candidate changed, as [Path], or None when Git cannot tell.

    The paths maintenance._changed_paths reports, plus the working tree
    against the candidate's base with rename detection off (a renamed file
    shows as both names) and untracked files Git does not ignore, so a check
    never depends on finalize having staged them.
    """
    scoped = maintenance._changed_paths(root, starting_sha, scope_base)
    base = starting_sha
    if scope_base:
        merged = subprocess.run(["git", "-C", str(root), "merge-base", scope_base, "HEAD"],
                                capture_output=True, text=True)
        if merged.returncode:
            return None
        base = merged.stdout.strip()
    tree = _git_paths(root, "diff", "--name-only", "--no-renames", base, "--")
    untracked = _git_paths(root, "ls-files", "--others", "--exclude-standard")
    if scoped is None or tree is None or untracked is None:
        return None
    names = dict.fromkeys([path.as_posix() for path in scoped] + tree + untracked)
    return [Path(name) for name in names]


_GO_REPLACE = re.compile(r"^(\S+)(?:\s+\S+)?\s+=>\s+(\S+)(?:\s+\S+)?$")


def _go_replaces(go_mod):
    """{(old path, new path)} for every replace directive in go.mod text."""
    found, in_block = set(), False
    for line in (go_mod or "").splitlines():
        code = line.partition("//")[0].strip()
        if in_block:
            if code == ")":
                in_block = False
                continue
            text = code
        elif code in ("replace (", "replace("):
            in_block = True
            continue
        elif code.startswith("replace "):
            text = code[len("replace "):].strip()
        else:
            continue
        match = _GO_REPLACE.match(text)
        if match:
            found.add((match.group(1), match.group(2)))
    return found


# Declaration files a Python direct reference may be added to. Lockfiles are
# left out: they record whatever the declarations resolve to.
_PY_DECLARATIONS = re.compile(r"(?:.*/)?(?:pyproject\.toml|Pipfile|setup\.py|setup\.cfg|"
                              r"requirements[^/]*\.txt)")
_URL = re.compile(r"(?:git\+)?(?:https?|ssh|file)://[^\s\"',;\]\)]+")


# Files that change where a dependency resolves from without being the
# manifest this check reads: go.work overrides go.mod's replaces; uv.toml,
# pip.conf, pip-tools inputs and constraints files redirect pip or uv.
_RESOLUTION_FILES = re.compile(r"(?:.*/)?(?:go\.work|uv\.toml|pip\.conf|[^/]*\.in|"
                               r"constraints[^/]*\.txt)")
_REQUIREMENTS = re.compile(r"(?:.*/)?requirements[^/]*\.txt")

def _resolution_problem(changed, show, after, component, fork):
    """Why a swap or fork candidate may change where dependencies resolve from, or "".

    The fork check reads go.mod and the Python declaration files; anything
    that could redirect resolution around them is refused outright: the
    resolution files, any option line added to a requirements file (pip
    accepts -rfile, -ifoo and long-option prefixes and decodes a leading
    BOM, so every added line not starting with an ASCII letter, digit or
    "#" is refused), and any new or changed index or source entry in a
    declaration file. A fork may add one: a uv source for `component` whose
    git URL is exactly the fork. A file it cannot read or parse is refused.
    """
    touched = [name for name in changed if _RESOLUTION_FILES.fullmatch(name)]
    if touched:
        return f"changes dependency resolution files: {', '.join(touched[:5])}"
    for name in changed:
        if not _REQUIREMENTS.fullmatch(name):
            continue
        try:
            before = set((show(name) or "").splitlines())
            lines = (after(name) or "").splitlines()
        except Exception as exc:  # undecodable text: refuse, never crash
            return f"has a {name} the index check cannot read ({exc})"
        options = [line.strip() for line in lines
                   if line not in before and not _plain_requirement(line)]
        if options:
            return f"adds requirement options to {name}: {', '.join(options[:3])}"
    allowed = None
    if fork:
        allowed = ("tool.uv.sources", adapter_name(component, "python"),
                   _normal_url(f"https://{fork}"))
    for name in changed:
        kind = Path(name).name
        if kind not in _INDEX_READERS:
            continue
        # Any failure (undecodable text, odd TOML values, deep nesting) refuses.
        try:
            candidate = after(name)
            if candidate is None:
                continue
            new = _INDEX_READERS[kind](candidate)
        except Exception as exc:
            return f"has a {name} the index check cannot parse ({exc})"
        try:
            old = _INDEX_READERS[kind](show(name) or "")
        except Exception:
            old = set()
        added = sorted(entry for entry in new - old if not _allowed_source(entry, allowed))
        if added:
            shown = ", ".join(f"{section} {key}".strip() for section, key, _ in added[:3])
            return f"adds or changes index or source overrides in {name}: {shown}"
    return ""


def _plain_requirement(line):
    """Whether a requirements line is blank, a comment or starts like a requirement name.

    Anything else, an option, a path, or a line behind a BOM pip would
    decode, may redirect resolution.
    """
    text = line.strip()
    return not text or (text[0].isascii() and (text[0].isalnum() or text[0] == "#"))


def _canonical(value):
    """Canonical JSON for a TOML value; dates and times become strings."""
    return json.dumps(value, sort_keys=True, default=str)


def _entries(section, value):
    """{(section, key, canonical JSON)} for a TOML value: each list item or table key."""
    if isinstance(value, list):
        return {(section, "", _canonical(item)) for item in value}
    if isinstance(value, dict):
        return {(section, str(key), _canonical(item)) for key, item in value.items()}
    return {(section, "", _canonical(value))}


def _dig(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _pyproject_overrides(text):
    data = tomllib.loads(text)
    found = set()
    for keys in (("tool", "uv", "index"), ("tool", "uv", "index-url"),
                 ("tool", "uv", "extra-index-url"), ("tool", "uv", "find-links"),
                 ("tool", "uv", "no-index"), ("tool", "uv", "pip", "index-url"),
                 ("tool", "uv", "pip", "extra-index-url"), ("tool", "uv", "pip", "find-links"),
                 ("tool", "uv", "pip", "no-index"),
                 ("tool", "poetry", "source"), ("tool", "pdm", "source")):
        value = _dig(data, *keys)
        if value is not None:
            found |= _entries(".".join(keys), value)
    sources = _dig(data, "tool", "uv", "sources")
    if isinstance(sources, dict):
        found |= {("tool.uv.sources", adapter_name(str(key), "python"),
                   _canonical(value)) for key, value in sources.items()}
    elif sources is not None:
        found |= _entries("tool.uv.sources", sources)
    return found


def _pipfile_overrides(text):
    source = tomllib.loads(text).get("source")
    return _entries("source", source) if source is not None else set()


def _setup_cfg_overrides(text):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    if not parser.has_option("options", "dependency_links"):
        return set()
    return {("options.dependency_links", "", line.strip())
            for line in parser.get("options", "dependency_links").splitlines() if line.strip()}


_INDEX_READERS = {"pyproject.toml": _pyproject_overrides, "Pipfile": _pipfile_overrides,
                  "setup.cfg": _setup_cfg_overrides}


def _allowed_source(entry, allowed):
    """Whether `entry` is the fork's one permitted uv source: a git URL equal to the fork."""
    if not allowed:
        return False
    section, key, value = entry
    if (section, key) != allowed[:2]:
        return False
    source = json.loads(value)
    return (isinstance(source, dict) and isinstance(source.get("git"), str)
            and set(source) <= {"git", "rev", "tag", "branch"}
            and _normal_url(source["git"]) == allowed[2])


def _normal_url(url):
    """A direct-reference URL reduced to scheme, host and path: no git+, ref, fragment or .git."""
    url = url.removeprefix("git+").split("#", 1)[0].split("?", 1)[0]
    scheme, _, rest = url.partition("://")
    host, _, path = rest.partition("/")
    path = path.split("@", 1)[0].rstrip("/").removesuffix(".git")
    return f"{scheme}://{host.lower()}/{path}"


def _fork_problem(ecosystem, component, fork, changed, show, after):
    """Why the candidate does not point `component` at exactly `fork`, or ""."""
    if ecosystem == "go":
        if "go.mod" not in changed:
            return f"fork candidate does not point go.mod at {fork}"
        added = _go_replaces(after("go.mod")) - _go_replaces(show("go.mod"))
        other = sorted(new for _, new in added if new != fork)
        if other:
            return f"fork candidate adds a replacement other than {fork}: {', '.join(other[:5])}"
        if (component, fork) in added:
            return ""
        from .maintenance_go import _go_requires
        if _go_requires(after("go.mod")).get(fork) and fork not in _go_requires(show("go.mod")):
            return ""
        return f"fork candidate neither replaces {component} with {fork} nor requires {fork}"
    expected = _normal_url(f"https://{fork}")
    added = set()
    for name in changed:
        if not _PY_DECLARATIONS.fullmatch(name):
            continue
        before = set((show(name) or "").splitlines())
        for line in (after(name) or "").splitlines():
            if line not in before:
                added.update(_normal_url(url) for url in _URL.findall(line))
    other = sorted(url for url in added if url != expected)
    if other:
        return f"fork candidate adds a direct reference other than {expected}: {', '.join(other[:5])}"
    if expected not in added:
        return f"fork candidate adds no direct reference to {expected}"
    return ""


def read_removal(workspace):
    """What users lose, from a removal's outcome file; None when it records no removal.

    A file whose status is not "removed" is left for the ordinary outcome
    path. A removal whose `users_lose` is missing, empty or too long raises
    ValueError: the candidate is refused until the worker records it.
    """
    path = Path(workspace) / maintenance.OUTCOME_FILE
    if path.is_symlink():
        raise ValueError("maintenance outcome cannot be a symlink")
    if not path.exists():
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as handle:
        if os.fstat(handle.fileno()).st_size > 8192:
            raise ValueError("maintenance outcome is too large")
        outcome = json.load(handle)
    if not isinstance(outcome, dict) or outcome.get("status") != REMOVED_STATUS:
        return None
    lose = outcome.get("users_lose")
    if not isinstance(lose, str) or not lose.strip() or len(lose.strip()) > MAX_USERS_LOSE_CHARS:
        raise ValueError("a removal's outcome needs users_lose: a non-empty list of what "
                         "users lose, at most 4000 characters")
    return lose.strip()


def adapter_name(name, ecosystem):
    """A requirement name compared the way its ecosystem compares names."""
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "python" else name
