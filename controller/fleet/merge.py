"""Deciding whether a pull request may be merged without a human.

The gate fails closed. Every outcome other than an explicit, complete success
leaves the pull request alone, including the case where the repository publishes
no checks at all -- that is a project which has not earned unattended merges,
not a project that passes.
"""

from __future__ import annotations

import json

from fleet import project

RED = {"failure", "error"}
PENDING = {"pending", "running"}


class MergeDenied(RuntimeError):
    """The pull request requires an owner merge."""


class AuthorityUnreadable(RuntimeError):
    """The merge decision must be retried after the policy can be read."""


def _reject_json_constant(value):
    raise ValueError(f"{value} is not a JSON value")


def require_authority(read_file, *, base=None):
    """Require explicit authority from the selected branch's current policy."""
    branch = f"base branch {base!r}" if base else "default branch"
    try:
        raw = read_file(project.CONFIG_PATH)
    except (FileNotFoundError, UnicodeDecodeError) as exc:
        reason = "is missing" if isinstance(exc, FileNotFoundError) else "is invalid JSON"
        raise MergeDenied(f"the {branch}'s .fleet.json {reason}") from exc
    except Exception as exc:
        if getattr(exc, "status", None) == 404 or getattr(exc, "code", None) == 404:
            raise MergeDenied(f"the {branch}'s .fleet.json is missing") from exc
        raise AuthorityUnreadable(f"the {branch}'s .fleet.json could not be read") from exc
    if raw is None:
        raise MergeDenied(f"the {branch}'s .fleet.json is missing")
    try:
        config = json.loads(raw, parse_constant=_reject_json_constant)
    except (TypeError, ValueError, RecursionError):
        raise MergeDenied(f"the {branch}'s .fleet.json is invalid JSON") from None
    if not isinstance(config, dict):
        raise MergeDenied(f"the {branch}'s .fleet.json must be a JSON object")
    if "git_authority" not in config:
        raise MergeDenied(f"git_authority is missing from the {branch}'s .fleet.json")
    authority = config["git_authority"]
    if not isinstance(authority, dict):
        raise MergeDenied(f"git_authority must be an object in the {branch}'s .fleet.json")
    if "merge" not in authority:
        raise MergeDenied(f"git_authority.merge is missing from the {branch}'s .fleet.json")
    mode = authority["merge"]
    if mode == "agent":
        return
    if mode in ("pr", "owner"):
        raise MergeDenied(f'git_authority.merge is "{mode}" on the {branch}')
    raise MergeDenied(f"git_authority.merge is invalid in the {branch}'s .fleet.json")


def owner_notice(url, reason):
    return f"Pull request {url} is open for you to merge because {reason}."


def check_state(statuses):
    """Summarise commit statuses as green, red, pending or none."""
    if not statuses:
        return "none"
    states = [(s.get("status") or "").lower() for s in statuses]
    if any(s in RED for s in states):
        return "red"
    if any(s in PENDING for s in states):
        return "pending"
    # Gitea reports jobs excluded by an intentional workflow condition as
    # skipped.  They are neutral, but a skipped-only run proves no code check.
    if "success" in states and all(s in {"success", "skipped"} for s in states):
        return "green"
    return "pending"
