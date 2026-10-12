"""Per-project fleet configuration.

Kept in the repository as .fleet.json rather than in a central file on devhost,
so it is versioned alongside the project it describes and a project cannot be
configured for a state of the code it no longer has.
"""

from __future__ import annotations

import json
import re
import tomllib

CONFIG_PATH = ".fleet.json"

# Every ticket tier, cheapest first; unlabelled tickets start at "tier".
TIERS = ("local", "frontier")
# The retired Nemotron tier. A .fleet.json "tier" or "ladder" that still names
# it is read as local, with a note, rather than discarded for the defaults.
RETIRED_TIER = "local-small"

DEFAULTS = {
    "integration_branch": "integration",
    "tier": "local",
    "ladder": list(TIERS),
    # The controller, not a candidate-authored test, decides publication.  A
    # repository may override this with its documented CI-equivalent command.
    "verify_command": "python -m unittest discover -s tests -v",
    # How long that command may run in the verifier. None keeps the fleet-wide
    # FLEET_VERIFY_TIMEOUT (fleet/isolation.py); a slower suite sets 60 to 3600.
    "verify_timeout_seconds": None,
    # Team jobs may declare sibling job repositories required by this command.
    # The controller accepts only repositories already in that job's scope.
    "verify_repos": [],
    # A repository may opt in as a reusable module. The controller matches
    # these tags against a task before exposing a credential-free reference.
    "module_tags": [],
    "module_summary": "",
    # Per-attempt spend limits enforced by the credential broker for the
    # Claude and Codex tiers: vendor-reported tokens and wall-clock seconds.
    "broker_budget": 3_000_000,
    "broker_deadline_seconds": 7_200,
    # Bead intake from the shared beads server (vap-y6j.6): {"database": "<prefix>"}
    # opts the repo in; None leaves its beads to local run-beads sessions only.
    "beads": None,
    # Gitea logins, besides the owner, the bot and fleet.trusted_labelers,
    # whose agent label starts work on this repository. It can only add users.
    "trusted_labelers": [],
}

VERIFY_TIMEOUT_RANGE = (60, 3600)
BEADS_DATABASE = re.compile(r"^[a-z][a-z0-9_-]*$")
# A Gitea login: the same rule fleet/settings.py applies to fleet.trusted_labelers.
LOGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
MAX_TRUSTED_LABELERS = 50


def _valid_verify_repos(repos):
    return (isinstance(repos, list) and len(repos) <= 10
            and all(isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
                    for repo in repos))


def _verify_timeout(repo, declared):
    if declared is None:
        return None
    low, high = VERIFY_TIMEOUT_RANGE
    if isinstance(declared, int) and not isinstance(declared, bool) and low <= declared <= high:
        return declared
    print(f"{repo}: {CONFIG_PATH} verify_timeout_seconds must be an integer from "
          f"{low} to {high}; using the fleet default")
    return None


def _trusted_labelers(repo, declared):
    if (isinstance(declared, list) and len(declared) <= MAX_TRUSTED_LABELERS
            and all(isinstance(name, str) and LOGIN.fullmatch(name) for name in declared)):
        return list(dict.fromkeys(declared))
    print(f"{repo}: {CONFIG_PATH} trusted_labelers must list at most "
          f"{MAX_TRUSTED_LABELERS} Gitea logins; adding none")
    return []


def beads_database(settings):
    """The shared-server database this project's beads live in, or None."""
    return (settings.get("beads") or {}).get("database")


def _beads_enrollment(repo, declared):
    if declared is None:
        return None
    database = declared.get("database") if isinstance(declared, dict) else None
    if isinstance(database, str) and BEADS_DATABASE.fullmatch(database):
        return {"database": database}
    print(f"{repo}: {CONFIG_PATH} beads.database must match "
          f"{BEADS_DATABASE.pattern}; bead intake is off")
    return None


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
    merged["beads"] = _beads_enrollment(repo, merged["beads"])
    merged["trusted_labelers"] = _trusted_labelers(repo, merged["trusted_labelers"])
    return merged
