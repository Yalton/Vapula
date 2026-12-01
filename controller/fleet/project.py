"""Per-project fleet configuration.

Kept in the repository as .fleet.json rather than in a central file on the controller host,
so it is versioned alongside the project it describes and a project cannot be
configured for a state of the code it no longer has.
"""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from urllib.parse import urlsplit

from . import maintenance_ecosystems, maintenance_host

CONFIG_PATH = ".fleet.json"


def valid_base_branch(branch):
    """Whether branch names a Git branch and can be used in a branch API path."""
    return (isinstance(branch, str) and bool(branch)
            and not branch.startswith("-") and branch not in ("HEAD", "@")
            and not branch.endswith(".") and ".." not in branch and "@{" not in branch
            and all(part and not part.startswith(".") and not part.endswith(".lock")
                    for part in branch.split("/"))
            and not re.search(r"[\x00-\x20\x7f\ud800-\udfff~^:?*\[\\]", branch))


def maintenance_policy(raw):
    """Parse an explicit protected-default-branch maintenance enrollment."""
    if raw is None:
        return None
    try:
        declared = json.loads(raw)
    except ValueError as exc:
        raise ValueError("invalid .fleet.json maintenance policy") from exc
    if not isinstance(declared, dict):
        raise ValueError(".fleet.json must be an object")
    policy = declared.get("maintenance")
    if policy is None:
        return None
    if not isinstance(policy, dict) or set(policy) - {
            "enabled", "upstream", "ecosystems", "security_scan", "upkeep_scan", "max_new_issues",
            "abandoned_after_months", "host", "scenario"}:
        raise ValueError("invalid maintenance policy fields")
    if policy.get("enabled") is False:
        return None
    if policy.get("enabled") is not True:
        raise ValueError("maintenance.enabled must be true or false")
    upstream = policy.get("upstream")
    if upstream is not None and not isinstance(upstream, str):
        raise ValueError("maintenance.upstream must be a GitHub repository URL")
    if upstream is not None:
        url = urlsplit(upstream)
        path = url.path.strip("/").split("/")
        if (url.scheme != "https" or url.netloc != "github.com" or url.query or
                url.fragment or len(path) != 2 or not all(path)):
            raise ValueError("maintenance.upstream must be a GitHub repository URL")
    ecosystems = policy.get("ecosystems")
    # One adapter per repository: the scan state and issue identity record a
    # single ecosystem.
    if (not isinstance(ecosystems, list) or len(ecosystems) != 1
            or not isinstance(ecosystems[0], str)
            or ecosystems[0] not in maintenance_ecosystems.ECOSYSTEMS):
        raise ValueError("maintenance.ecosystems must name one supported ecosystem: "
                         + ", ".join(sorted(maintenance_ecosystems.ECOSYSTEMS)))
    security = policy.get("security_scan", "daily")
    upkeep = policy.get("upkeep_scan", "monthly")
    cap = policy.get("max_new_issues", 5)
    abandoned = policy.get("abandoned_after_months", 18)
    if security not in ("daily", "weekly"):
        raise ValueError("maintenance.security_scan must be daily or weekly")
    if upkeep not in ("weekly", "monthly"):
        raise ValueError("maintenance.upkeep_scan must be weekly or monthly")
    if type(cap) is not int or not 1 <= cap <= 20:
        raise ValueError("maintenance.max_new_issues must be between 1 and 20")
    if type(abandoned) is not int or not 6 <= abandoned <= 60:
        raise ValueError("maintenance.abandoned_after_months must be between 6 and 60")
    host = _host_manifest(policy.get("host"))
    scenario = _scenario(policy.get("scenario"))
    if scenario is not None and not host:
        raise ValueError("maintenance.scenario requires maintenance.host")
    return {"upstream": f"{path[0]}/{path[1]}" if upstream else None,
            "ecosystem": ecosystems[0], "security_scan": security, "upkeep_scan": upkeep,
            "max_new_issues": cap, "abandoned_after_months": abandoned,
            "host": host, "scenario": scenario}


_CYCLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_NUMERIC_CYCLE = re.compile(r"\d+(\.\d+)*")


def _host_manifest(declared):
    """The host components and the range of each a repository supports.

    Absent means no live check; the range is "supported" (every cycle its
    publisher still supports) or explicit {"min", "max"} cycles, either omitted.
    """
    if declared is None:
        return []
    if not isinstance(declared, list) or not declared:
        raise ValueError("maintenance.host must be a non-empty list of components")
    host, seen = [], set()
    for entry in declared:
        if not isinstance(entry, dict) or set(entry) != {"component", "range"}:
            raise ValueError("maintenance.host entries must have exactly component and range")
        component = entry["component"]
        if not isinstance(component, str) or component not in maintenance_host.HOST_PRODUCTS:
            raise ValueError("maintenance.host component must be one of: "
                             + ", ".join(sorted(maintenance_host.HOST_PRODUCTS)))
        if component in seen:
            raise ValueError(f"maintenance.host names {component} more than once")
        seen.add(component)
        host.append({"component": component, "range": _host_range(entry["range"])})
    return host


def _host_range(declared):
    problem = ValueError('maintenance.host range must be "supported" or {"min", "max"} '
                         "with at least one cycle string, min not above max")
    if declared == "supported":
        return declared
    if not isinstance(declared, dict) or not declared or set(declared) - {"min", "max"}:
        raise problem
    bounds = {"min": declared.get("min"), "max": declared.get("max")}
    for cycle in declared.values():
        if not isinstance(cycle, str) or not _CYCLE.fullmatch(cycle):
            raise problem
    low, high = bounds["min"], bounds["max"]
    # Order is only checkable for numeric cycles; codenames are left to the runner.
    if (low and high and _NUMERIC_CYCLE.fullmatch(low) and _NUMERIC_CYCLE.fullmatch(high)
            and tuple(map(int, low.split("."))) > tuple(map(int, high.split(".")))):
        raise problem
    return bounds


def _relative_path(value):
    """Whether value is a plain repository-relative path with no . or .. parts."""
    return (isinstance(value, str) and "\\" not in value and not value.startswith("/")
            and all(part not in ("", ".", "..") for part in value.split("/")))


def _scenario(declared):
    """The live-check script and the documentation each of its steps cites.

    Only the shape is checked here; whether the script exists is the runner's
    concern. The script's environment contract is in the upkeep design spec.
    """
    if declared is None:
        return None
    if (not isinstance(declared, dict) or not {"path", "steps"} <= set(declared)
            or set(declared) - {"path", "steps", "images", "dockerfile"}):
        raise ValueError("maintenance.scenario must have path and steps, and optionally images and dockerfile")
    if not _relative_path(declared["path"]):
        raise ValueError("maintenance.scenario.path must be a repository-relative path")
    if "dockerfile" in declared and not _relative_path(declared["dockerfile"]):
        raise ValueError("maintenance.scenario.dockerfile must be a repository-relative path")
    steps = declared["steps"]
    if not isinstance(steps, list) or not steps:
        raise ValueError("maintenance.scenario.steps must be a non-empty list")
    for step in steps:
        if (not isinstance(step, dict) or set(step) - {"name", "source"}
                or not isinstance(step.get("name"), str) or not step["name"].strip()):
            raise ValueError("maintenance.scenario.steps entries must have a name and a source")
        if not _citation(step.get("source")):
            raise ValueError("maintenance.scenario step must cite a source: a "
                             "repository-relative document or an http(s) URL, "
                             "optionally with #anchor")
    scenario = {"path": declared["path"],
                "steps": [{"name": step["name"], "source": step["source"]} for step in steps]}
    if "dockerfile" in declared:
        scenario["dockerfile"] = declared["dockerfile"]
    if "images" in declared:
        images = declared["images"]
        if (not isinstance(images, list) or len(images) > MAX_SCENARIO_IMAGES
                or not all(scenario_image(image) for image in images)):
            raise ValueError(f"maintenance.scenario.images must be a list of at most "
                             f"{MAX_SCENARIO_IMAGES} image references")
        scenario["images"] = list(images)
    return scenario


# Images the live check pulls before the network is cut. Capped so the live
# check's worst-case time stays inside the reaper's limit (fleet/live_check.py).
MAX_SCENARIO_IMAGES = 4
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")


def scenario_image(value):
    """Whether value is an image reference: no leading '-', no spaces, at most 255 characters."""
    return isinstance(value, str) and bool(_IMAGE.fullmatch(value))


def _citation(source):
    if not isinstance(source, str) or source != source.strip() or not source:
        return False
    if "://" in source:
        url = urlsplit(source)
        return url.scheme in ("http", "https") and bool(url.netloc)
    document = source.split("#", 1)[0]
    return bool(document) and _relative_path(document)

# Declared data contracts (vap-ec0r.8): shared resources and the paths that read
# or write them, so the publication reviewer checks coupling that has no code
# reference. Only the base branch's copy is applied (vapula/publication_review.py).
CONTRACT_KINDS = ("table", "schema", "file", "queue", "endpoint", "other")
MAX_CONTRACTS = 20
MAX_CONTRACT_PATHS = 20
CONTRACT_TEXT_LIMIT = 100
CONTRACT_DESCRIPTION_LIMIT = 300
CONTRACT_PATTERN_LIMIT = 200
_CONTRACT_SEGMENTS = 32
_GLOB_CHARS = frozenset("*?[")


def contracts(raw):
    """(contracts, problem) from .fleet.json text; *raw* None means no file.

    All or nothing: one bad entry drops every contract and names why, so a
    typo is visible to the reviewer instead of silently shrinking the list.
    """
    if not raw:
        return [], ""
    try:
        declared = json.loads(raw)
    except ValueError:
        return [], f"{CONFIG_PATH} is not valid JSON"
    if not isinstance(declared, dict):
        return [], f"{CONFIG_PATH} must contain a JSON object"
    if "contracts" not in declared:
        return [], ""
    try:
        return _contracts(declared["contracts"]), ""
    except ValueError as exc:
        return [], str(exc)


def _contract_text(value, limit):
    return (isinstance(value, str) and 1 <= len(value) <= limit and value == value.strip()
            and value.isprintable())


def _contracts(entries):
    if not isinstance(entries, list) or len(entries) > MAX_CONTRACTS:
        raise ValueError(f"contracts must be a list of at most {MAX_CONTRACTS} entries")
    found, seen = [], set()
    for number, entry in enumerate(entries, 1):
        where = f"contracts entry {number}"
        if not isinstance(entry, dict) or not {"resource", "paths"} <= set(entry):
            raise ValueError(f"{where} must be an object with resource and paths")
        if set(entry) - {"resource", "kind", "description", "paths"}:
            raise ValueError(f"{where} may only hold resource, kind, description and paths")
        resource = entry["resource"]
        if not _contract_text(resource, CONTRACT_TEXT_LIMIT):
            raise ValueError(f"{where} resource must be 1-{CONTRACT_TEXT_LIMIT} printable "
                             "characters without surrounding spaces")
        if resource.casefold() in seen:
            raise ValueError(f"{where} repeats resource {resource!r}")
        seen.add(resource.casefold())
        kind = entry.get("kind", "other")
        if kind not in CONTRACT_KINDS:
            raise ValueError(f"{where} kind must be one of: " + ", ".join(CONTRACT_KINDS))
        description = entry.get("description", "")
        if description != "" and not _contract_text(description, CONTRACT_DESCRIPTION_LIMIT):
            raise ValueError(f"{where} description must be at most "
                             f"{CONTRACT_DESCRIPTION_LIMIT} printable characters")
        paths = entry["paths"]
        if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_CONTRACT_PATHS:
            raise ValueError(f"{where} paths must list 1-{MAX_CONTRACT_PATHS} patterns")
        for pattern in paths:
            if not _contract_pattern(pattern):
                raise ValueError(f"{where} path {str(pattern)[:60]!r} must be a repository-relative "
                                 f"pattern of at most {CONTRACT_PATTERN_LIMIT} characters; "
                                 "** only as a whole segment")
        found.append({"resource": resource, "kind": kind, "description": description,
                      "paths": list(dict.fromkeys(paths))})
    return found


def _contract_pattern(value):
    if not (isinstance(value, str) and len(value) <= CONTRACT_PATTERN_LIMIT
            and value.isprintable() and _relative_path(value)):
        return False
    parts = value.split("/")
    return len(parts) <= _CONTRACT_SEGMENTS and all(
        part == "**" or "**" not in part for part in parts)


def path_matches(pattern, path):
    """Whether repository path *path* falls under contract *pattern*.

    Case-sensitive. *, ? and [...] match within one segment (fnmatch rules,
    dot files included); ** as a whole segment matches zero or more segments.
    A pattern with no wildcard names a file or a directory: it matches that
    path and everything beneath it.
    """
    if not _GLOB_CHARS & set(pattern):
        return path == pattern or path.startswith(pattern + "/")
    want, have = pattern.split("/"), path.split("/")
    # reachable[j]: pattern prefix consumed so far can match have[:j].
    reachable = [True] + [False] * len(have)
    for part in want:
        if part == "**":
            for j in range(1, len(have) + 1):
                reachable[j] = reachable[j] or reachable[j - 1]
        else:
            reachable = [False] + [reachable[j - 1] and fnmatch.fnmatchcase(have[j - 1], part)
                                   for j in range(1, len(have) + 1)]
    return reachable[-1]


# Every ticket tier, cheapest first; unlabelled tickets start at "tier".
TIERS = ("local", "frontier")
# A retired legacy tier. A .fleet.json "tier" or "ladder" that still names
# it is read as local, with a note, rather than discarded for the defaults.
RETIRED_TIER = "local-small"
DEFAULT_VERIFY_COMMAND = "python -m unittest discover -s tests -v"

DEFAULTS = {
    "integration_branch": "integration",
    "tier": "local",
    "ladder": list(TIERS),
    # The controller, not a candidate-authored test, decides publication.  A
    # repository may override this with its documented CI-equivalent command.
    "verify_command": DEFAULT_VERIFY_COMMAND,
    # An optional product-level check after the normal suite passes.
    "e2e_command": None,
    # Walk each finished epic's user journeys before it closes (fleet/journey_walk.py, vap-c6o8).
    "journey_walk": True,
    # How a worker starts the program to try its change (fleet/try_it.py, vap-i59i).
    # "" leaves the worker to work it out from README.md or AGENTS.md.
    "try_command": "",
    # How long that command may run in the verifier. None keeps the fleet-wide
    # FLEET_VERIFY_TIMEOUT (fleet/isolation.py); a slower suite sets 60 to 3600.
    "verify_timeout_seconds": None,
    "e2e_timeout_seconds": None,
    "publication_review": True,
    # Team jobs may declare sibling job repositories required by this command.
    # The controller accepts only repositories already in that job's scope.
    "verify_repos": [],
    # A repository may opt in as a reusable module. The controller matches
    # these tags against a task before exposing a credential-free reference.
    "module_tags": [],
    "module_summary": "",
    # Per-attempt limits enforced by the credential broker for the Claude and
    # Codex tiers. broker_budget None (the default) puts no cap on a worker's
    # vendor-reported tokens; a repository may still set one in .fleet.json.
    # The wall-clock deadline always applies.
    "broker_budget": None,
    "broker_deadline_seconds": 7_200,
    # Bead intake from the shared beads server (vap-y6j.6): {"database": "<name>"}
    # opts the repo in; None leaves its beads to local run-beads sessions only.
    # "intake": "marked" (vap-nwzg.3) takes only beads labelled fleet or
    # agent:<id>, or under one so labelled; "all", the default, takes every ready bead.
    "beads": None,
}

VERIFY_TIMEOUT_RANGE = (60, 3600)
# A database on the shared beads server, as bin/beads-enroll names it (a letter,
# then letters, digits and _; vap-fz9t), or an older all-lowercase name that may
# hold -. At most 64 characters, Dolt's limit. The name becomes a path component
# (fleet.server_beads.stub_path) and a bd --database argument, never SQL text.
# Dolt may resolve database names without regard to case, but Vapula compares
# them exactly, so write the server's own spelling (docs/beads.md).
BEADS_DATABASE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9_]{0,63}|[a-z][a-z0-9_-]{0,63})$")
BEADS_INTAKE = ("all", "marked")
# Keys a .fleet.json may no longer set, each with where it lives now. Anyone who
# can push a repository can edit its .fleet.json, so who may start work there
# is decided on the controller host, in fleet-settings.json (vap-7nvb).
IGNORED_KEYS = {
    "trusted_labelers": "fleet.repo_trusted_labelers in the controller's fleet-settings.json",
}
# (repo, key) pairs already warned about in this process; a scan is one process.
_warned = set()


def _valid_verify_repos(repos):
    return (isinstance(repos, list) and len(repos) <= 10
            and all(isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
                    for repo in repos))


def _verify_timeout(repo, declared, key="verify_timeout_seconds"):
    if declared is None:
        return None
    low, high = VERIFY_TIMEOUT_RANGE
    if isinstance(declared, int) and not isinstance(declared, bool) and low <= declared <= high:
        return declared
    print(f"{repo}: {CONFIG_PATH} {key} must be an integer from "
          f"{low} to {high}; using the fleet default")
    return None


def _warn_ignored(repo, declared):
    """Say once per process that *repo* still sets a key the fleet ignores."""
    for key, home in IGNORED_KEYS.items():
        if key in declared and (repo.lower(), key) not in _warned:
            _warned.add((repo.lower(), key))
            print(f"{repo}: {CONFIG_PATH} {key} is ignored; set it as {home} instead")


def beads_database(settings):
    """The shared-server database this project's beads live in, or None."""
    return (settings.get("beads") or {}).get("database")


def beads_marked_only(settings):
    """Whether bead intake takes only handed-off (marked) beads."""
    return (settings.get("beads") or {}).get("intake") == "marked"


def _beads_enrollment(repo, declared):
    """The validated beads key, or None (intake off). Anything unexpected turns
    intake off rather than falling back to "all": a typo must never hand the
    fleet beads the owner meant to keep."""
    if declared is None:
        return None
    database = declared.get("database") if isinstance(declared, dict) else None
    if not (isinstance(database, str) and BEADS_DATABASE.fullmatch(database)):
        print(f"{repo}: {CONFIG_PATH} beads.database must match "
              f"{BEADS_DATABASE.pattern}; bead intake is off")
        return None
    unknown = sorted(str(key) for key in set(declared) - {"database", "intake"})
    if unknown:
        print(f"{repo}: {CONFIG_PATH} beads has unknown key {unknown[0]!r}; bead intake is off")
        return None
    intake = declared.get("intake", "all")
    if intake not in BEADS_INTAKE:
        print(f"{repo}: {CONFIG_PATH} beads.intake must be all or marked; bead intake is off")
        return None
    return {"database": database, "intake": intake}


def enrollment_problem(fetch) -> str | None:
    """Return a pre-dispatch configuration error, without running a worker."""
    raw = fetch(CONFIG_PATH)
    declared = {}
    if raw:
        try:
            declared = json.loads(raw)
        except ValueError:
            return ".fleet.json is not valid JSON; fix it before dispatch"
        if not isinstance(declared, dict):
            return ".fleet.json must contain a JSON object"
        command = declared.get("verify_command", DEFAULTS["verify_command"])
        if not isinstance(command, str) or not command.strip():
            return ".fleet.json verify_command must be a non-empty string"
        if "e2e_command" in declared:
            e2e = declared["e2e_command"]
            if not isinstance(e2e, str) or not e2e.strip():
                return ".fleet.json e2e_command must be a non-empty string"
        if not _valid_verify_repos(declared.get("verify_repos", [])):
            return ".fleet.json verify_repos must list at most 10 owner/name repositories"

    pyproject = fetch("pyproject.toml")
    if not pyproject:
        return None
    try:
        manifest = tomllib.loads(pyproject)
    except tomllib.TOMLDecodeError:
        return "pyproject.toml is invalid; fix it before dispatch"
    def table(value):
        return value if isinstance(value, dict) else {}

    setuptools = table(table(manifest.get("tool")).get("setuptools"))
    package_find = table(table(setuptools.get("packages")).get("find"))
    package_dir = table(setuptools.get("package-dir"))
    where = package_find.get("where", [])
    src_layout = ((isinstance(where, list) and "src" in where)
                  or package_dir.get("") == "src")
    if src_layout and declared.get("verify_command") in (None, DEFAULTS["verify_command"]):
        return ("src-layout project needs an explicit .fleet.json verify_command "
                "that exposes or installs the package in the isolated verifier")
    return None


def config(repo, fetch):
    """Configuration for *repo*, defaults where it declares nothing.

    A malformed file yields the defaults rather than an exception: a project
    should not be able to take the whole scan down with a stray comma.
    """
    raw = fetch(CONFIG_PATH)
    if not raw:
        return dict(DEFAULTS)
    try:
        declared = json.loads(raw)
    except ValueError:
        print(f"{repo}: {CONFIG_PATH} is not valid JSON; using defaults")
        return dict(DEFAULTS)
    if not isinstance(declared, dict):
        return dict(DEFAULTS)
    _warn_ignored(repo, declared)
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in declared.items() if k in DEFAULTS})
    repos = merged["verify_repos"]
    if not _valid_verify_repos(repos):
        merged["verify_repos"] = []
    else:
        merged["verify_repos"] = list(dict.fromkeys(repos))
    allowed_tiers = set(TIERS)
    if merged["tier"] == RETIRED_TIER:
        print(f"{repo}: {CONFIG_PATH} tier {RETIRED_TIER} is retired; using local")
        merged["tier"] = "local"
    if isinstance(merged["ladder"], list) and RETIRED_TIER in merged["ladder"]:
        print(f"{repo}: {CONFIG_PATH} ladder tier {RETIRED_TIER} is retired; using local")
        merged["ladder"] = list(dict.fromkeys("local" if tier == RETIRED_TIER else tier
                                              for tier in merged["ladder"]))
    if not isinstance(merged["tier"], str) or merged["tier"] not in allowed_tiers:
        merged["tier"] = DEFAULTS["tier"]
    if (not isinstance(merged["ladder"], list)
            or not merged["ladder"]
            or any(not isinstance(tier, str) or tier not in allowed_tiers for tier in merged["ladder"])
            or len(set(merged["ladder"])) != len(merged["ladder"])):
        merged["ladder"] = list(DEFAULTS["ladder"])
    # Catalog metadata is optional and must never make a worker launch fail.
    # Keep only meaningful tags: the scanner later compares these to task text.
    if not isinstance(merged["module_tags"], list):
        merged["module_tags"] = []
    else:
        merged["module_tags"] = [tag.strip() for tag in merged["module_tags"]
                                 if isinstance(tag, str) and tag.strip()]
    if not isinstance(merged["module_summary"], str):
        merged["module_summary"] = ""
    for key in ("broker_budget", "broker_deadline_seconds"):
        value = merged[key]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            merged[key] = DEFAULTS[key]
    merged["verify_timeout_seconds"] = _verify_timeout(repo, merged["verify_timeout_seconds"])
    if not isinstance(merged["e2e_command"], str) or not merged["e2e_command"].strip():
        if merged["e2e_command"] is not None:
            print(f"{repo}: {CONFIG_PATH} e2e_command must be a non-empty string; ignoring it")
        merged["e2e_command"] = None
    merged["e2e_timeout_seconds"] = _verify_timeout(repo, merged["e2e_timeout_seconds"],
                                                     "e2e_timeout_seconds")
    if not isinstance(merged["journey_walk"], bool):
        print(f"{repo}: {CONFIG_PATH} journey_walk must be true or false; using true")
        merged["journey_walk"] = True
    if not isinstance(merged["try_command"], str):
        print(f"{repo}: {CONFIG_PATH} try_command must be a string; ignoring it")
        merged["try_command"] = ""
    if not isinstance(merged["publication_review"], bool):
        print(f"{repo}: {CONFIG_PATH} publication_review must be true or false; using true")
        merged["publication_review"] = True
    merged["beads"] = _beads_enrollment(repo, merged["beads"])
    return merged


WORKFLOW_DIRS = (".gitea/workflows", ".github/workflows")
# A CI step that only installs tools says nothing about whether a change passes.
_INSTALL = re.compile(r"^\s*(?:sudo\s+)?(?:python3?\s+-m\s+)?(?:pip3?|npm|yarn|pnpm|apt-get|apt|brew|gem|uv\s+pip)"
                      r"\s+(?:install|ci|add|update)\b")
_RUN = re.compile(r"^(\s*)(?:-\s+)?run:\s*(.*)$")
MAX_CI_COMMANDS = 10


def ci_commands(root):
    """The shell commands a checkout's CI workflows run, install steps left out, in file order.

    A plain line scan of `run:` steps (inline, or a `|`/`>` block), not a YAML parser: the
    commands are shown to agents as what CI will run, never executed by the controller. A
    workflow that cannot be read is skipped.
    """
    from pathlib import Path
    commands = []
    for directory in WORKFLOW_DIRS:
        folder = Path(root) / directory
        if not folder.is_dir() or folder.is_symlink():
            continue
        for path in sorted(folder.iterdir()):
            if path.suffix not in (".yml", ".yaml") or path.is_symlink() or not path.is_file():
                continue
            try:
                lines = path.read_text(errors="replace").splitlines()
            except OSError:
                continue
            i = 0
            while i < len(lines):
                found = _RUN.match(lines[i])
                i += 1
                if not found:
                    continue
                indent, value = len(found.group(1)), found.group(2).strip()
                if value[:1] in ("|", ">"):
                    while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                        commands.append(lines[i].strip())
                        i += 1
                else:
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                        value = value[1:-1]
                    commands.append(value)
    kept = []
    for command in commands:
        if command and not command.startswith("#") and not _INSTALL.match(command) and command not in kept:
            kept.append(command[:200])
    return kept[:MAX_CI_COMMANDS]


def capped_budget(budget, cap):
    """A broker token budget lowered to *cap*: None (no cap) on either side yields the other."""
    if budget is None:
        return cap
    if cap is None:
        return budget
    return min(int(budget), int(cap))
