"""The fleet's track record (vap-ec0r.6): how the owner treated each pull request it opened.

Vapula notes its own pull requests when it opens them; the scanner's merged-pull
reconcile pass reports every closed one, with the facts only Gitea knows. A
report settles a row once and never again. See docs/design.md, "Track record".

Outcomes, first match wins:

* merged_owner_commits: merged, and the head at merge is not the last commit the
  fleet pushed, because someone else pushed after it;
* changes_requested: someone other than the bot asked for changes in a review,
  and the pull request merged anyway or the fleet withdrew it afterwards;
* merged_unchanged: merged exactly as the fleet left it;
* closed_unmerged: closed without merging by someone other than the bot;
* withdrawn: the fleet closed its own pull request (a rebuild, a stuck piece,
  a lost claim). Counted, but never judged: the owner did not decide it.
"""

from __future__ import annotations

import re
from datetime import datetime
from statistics import median

RISKS = ("low", "medium", "high", "unrated")
# vapula-team-review: a team job's integration -> default-branch pull request (vap-71eu).
SOURCES = ("fleet-bead", "fleet-issue", "vapula-direct", "vapula-team", "vapula-team-review")
OUTCOMES = ("merged_unchanged", "merged_owner_commits", "changes_requested", "closed_unmerged", "withdrawn")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TEXT_LIMIT = 200
REPORTS_LIMIT = 100  # per request; the scanner's closed-pull page holds 50
# The scanner rules a report must follow to settle a team review pull request (fleet/pull_outcomes.py
# RULES); an older scanner would judge it by the ordinary rule, wrongly and for good.
TEAM_REVIEW_RULES = 2


def fleet_tier(provider):
    """The public tier of a worker's provider, as the scanner's view records it: local or frontier."""
    return "local" if (provider or "local") == "local" else "frontier"


def _bool(report, key):
    value = report.get(key, False)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false")
    return value


def _text(report, key, limit=TEXT_LIMIT):
    value = report.get(key, "")
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        raise ValueError(f"{key} must be printable text of at most {limit} characters")
    return value


def _instant(text):
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def validate(report):
    """The cleaned report; ValueError names the first bad field."""
    if not isinstance(report, dict):
        raise ValueError("each report must be an object")
    repo, number = report.get("repo"), report.get("number")
    if not isinstance(repo, str) or not REPO.fullmatch(repo):
        raise ValueError("repo must be owner/name")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError("number must be a positive integer")
    risk = report.get("risk", "unrated")
    if risk not in RISKS:
        raise ValueError(f"risk must be one of {', '.join(RISKS)}")
    lines = report.get("lines_changed", -1)
    if not isinstance(lines, int) or isinstance(lines, bool) or lines < -1:
        raise ValueError("lines_changed must be a whole number, -1 when unknown")
    rules = report.get("rules", 0)
    if not isinstance(rules, int) or isinstance(rules, bool) or rules < 0:
        raise ValueError("rules must be a whole number")
    source = report.get("source", "")
    if source and source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}")
    cleaned = {"repo": repo.lower(), "number": number, "risk": risk, "lines_changed": lines,
               "source": source, "rules": rules,
               **{key: _bool(report, key) for key in ("merged", "owner_commits", "changes_requested",
                                                     "closed_by_fleet", "evidence")},
               **{key: _text(report, key) for key in ("opened_at", "closed_at", "work_ref", "tier",
                                                     "model", "agent", "fleet_sha")}}
    return cleaned


def outcome(report):
    """The settled outcome of a validated report (precedence in the module docstring)."""
    if report["merged"]:
        if report["owner_commits"]:
            return "merged_owner_commits"
        return "changes_requested" if report["changes_requested"] else "merged_unchanged"
    if not report["closed_by_fleet"]:
        return "closed_unmerged"
    return "changes_requested" if report["changes_requested"] else "withdrawn"


def merge_seconds(report):
    """Seconds from opening to merge, or None when unmerged or a time is unknown."""
    if not report["merged"]:
        return None
    opened, closed = _instant(report["opened_at"]), _instant(report["closed_at"])
    if opened is None or closed is None or closed < opened:
        return None
    return int((closed - opened).total_seconds())


def _group(key, rows):
    counts = {name: sum(1 for row in rows if row["outcome"] == name) for name in OUTCOMES}
    judged = len(rows) - counts["withdrawn"]
    seconds = [row["merge_seconds"] for row in rows if row["merge_seconds"] is not None]
    lines = [row["lines_changed"] for row in rows if row["lines_changed"] >= 0]
    return {"key": key, "total": len(rows), **counts,
            "unchanged_rate": round(counts["merged_unchanged"] / judged, 3) if judged else None,
            "evidence_rate": round(sum(row["evidence"] for row in rows) / len(rows), 3),
            "median_merge_seconds": int(median(seconds)) if seconds else None,
            "median_lines": int(median(lines)) if lines else None}


def summarize(settled, open_count):
    """Counts and rates per risk level, tier and model over *settled* rows."""
    def by(field, order=None):
        keys = {row[field] or "unknown" for row in settled}
        ordered = [k for k in order if k in keys] if order else sorted(keys)
        return [_group(k, [row for row in settled if (row[field] or "unknown") == k]) for k in ordered]
    return {"settled": len(settled), "open": open_count,
            "since": min((row["opened_at"] or row["recorded_at"] for row in settled), default=None),
            "by_risk": by("risk", RISKS), "by_tier": by("tier"), "by_model": by("model")}
