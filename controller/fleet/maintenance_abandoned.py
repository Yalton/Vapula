"""Abandoned direct dependencies, read from their source repository.

A direct dependency is abandoned when its source repository is archived, or
when it has had no release and no commit on its default branch for the
repository's `abandoned_after_months` (default 18). Abandonment never changes
code: it files an owner_decision issue, and a no-code assessment then
recommends swap, fork or remove. Only direct dependencies are checked: the
owner cannot swap a dependency's dependency.

The adapter maps a component to its source repository URL
(`source_repository(name, fetch)`, raising when its feed does not answer, None
when there is none) and lists its direct dependencies
(`direct_dependencies(inventory)`). Only GitHub sources are read here. A
source that cannot be resolved, or lives on another host, is a note: it cannot
change at the same commit. A GitHub API that does not answer (rate limit,
network) is a gap, never "not abandoned".
"""

from __future__ import annotations

import calendar
from datetime import date, datetime
import re
import urllib.error
import urllib.parse
from typing import Callable, Optional

from . import maintenance, maintenance_ecosystems

SOURCE = "GitHub repository API"
DEFAULT_MONTHS = 18
_GITHUB_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/"
    r"([A-Za-z0-9._-]+?)(?:\.git)?/?")


class SourceMissing(LookupError):
    """The source repository does not exist (GitHub answered 404)."""


def months_before(day, months):
    """The same day `months` calendar months earlier, clamped to the month's end."""
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def github_repository(url):
    """(owner, name) for a https://github.com/owner/name URL, else None."""
    match = _GITHUB_URL.fullmatch(url or "")
    if not match or match.group(2) in (".", ".."):
        return None
    return match.group(1), match.group(2)


def _day(value):
    """The date of an ISO timestamp, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _status(exc):
    return exc.code if isinstance(exc, urllib.error.HTTPError) else None


def rate_limited(exc):
    """True for a GitHub answer that says the hourly request allowance is spent."""
    return (isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429)
            and str((exc.headers or {}).get("x-ratelimit-remaining", "")).strip() == "0")


def _usable(info, cutoff):
    """Whether cached facts still settle the question for this `cutoff`."""
    if not isinstance(info, dict) or not isinstance(info.get("archived"), bool):
        return False
    if info["archived"] or "last_release" in info:
        return True
    commit = _day(info.get("last_commit")) if "last_commit" in info else None
    return commit is not None and commit >= cutoff


def _prune(cache, period):
    """Drop entries from older periods of the same kind (weekly or monthly)."""
    weekly = "W" in period
    for key in [k for k, v in cache.items()
                if not isinstance(v, dict) or not isinstance(v.get("period"), str)
                or (("W" in v["period"]) == weekly and v["period"] != period)]:
        del cache[key]


def abandoned(component, source_info, today, months):
    """The abandonment evidence for `component`, or None when it is maintained.

    `source_info` has `source` (URL), `archived`, `last_commit` (ISO timestamp
    of the default branch's newest commit, None when it has none) and, when
    the commit is older than the threshold, `last_release` (ISO timestamp of
    the latest release, None when it has none). A date on the threshold day
    still counts as recent.
    """
    cutoff = months_before(today, months)
    evidence = {"source": source_info["source"], "archived": bool(source_info.get("archived")),
                "abandoned_after_months": months}
    # Dates are shown only when they were read: an archived repository needs neither.
    for key in ("last_commit", "last_release"):
        if key in source_info:
            day = _day(source_info[key])
            evidence[key] = day.isoformat() if day else None
    if evidence["archived"]:
        return {**evidence, "reason": "the source repository is archived"}
    if "last_commit" not in source_info:
        raise ValueError(f"{component}: no commit information for its source")
    commit = _day(source_info["last_commit"])
    if commit is not None and commit >= cutoff:
        return None
    if "last_release" not in source_info:
        raise ValueError(f"{component}: no release information for a quiet repository")
    release = _day(source_info["last_release"])
    if release is not None and release >= cutoff:
        return None
    return {**evidence, "reason": f"no release and no commit since {cutoff.isoformat()}"}


class GitHubSources:
    """Repository facts from the GitHub API, fetched through `fetch(url)` and cached.

    Each URL is asked once per process; a failure is remembered too, so one
    pass reports a repository that did not answer once.
    """

    def __init__(self, fetch: Optional[Callable] = None):
        self._fetch = fetch or maintenance.public_json
        self._cache: dict[str, object] = {}
        self._errors: dict[str, Exception] = {}

    def _get(self, path):
        url = maintenance.GITHUB + path
        if url in self._errors:
            raise self._errors[url]
        if url not in self._cache:
            try:
                self._cache[url] = self._fetch(url)
            except Exception as exc:
                self._errors[url] = exc
                raise
        return self._cache[url]

    def source_info(self, owner, name, cutoff):
        """Archived flag, newest default-branch commit and, when needed, latest release.

        The release is read only when the repository is not archived and its
        newest commit is older than `cutoff`: otherwise it cannot change the
        answer. Raises SourceMissing for a repository GitHub does not have.
        """
        base = f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}"
        try:
            repo = self._get(base)
        except urllib.error.HTTPError as exc:
            if _status(exc) == 404:
                raise SourceMissing(f"https://github.com/{owner}/{name} not found") from exc
            raise
        if not isinstance(repo, dict) or not isinstance(repo.get("archived"), bool):
            raise ValueError(f"unexpected GitHub repository response for {owner}/{name}")
        info = {"source": f"https://github.com/{owner}/{name}", "archived": repo["archived"]}
        if repo["archived"]:
            return info
        branch = repo.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise ValueError(f"GitHub names no default branch for {owner}/{name}")
        try:
            commits = self._get(f"{base}/commits?per_page=1&sha={urllib.parse.quote(branch)}")
        except urllib.error.HTTPError as exc:
            if _status(exc) != 409:  # 409: the repository is empty
                raise
            commits = []
        if not isinstance(commits, list):
            raise ValueError(f"unexpected GitHub commits response for {owner}/{name}")
        info["last_commit"] = None
        if commits:
            # Committer date: when the commit reached the branch, not when it was written.
            commit = (commits[0] or {}).get("commit") or {}
            info["last_commit"] = ((commit.get("committer") or {}).get("date")
                                   or (commit.get("author") or {}).get("date"))
            if _day(info["last_commit"]) is None:
                raise ValueError(f"GitHub commit for {owner}/{name} has no readable date")
        commit_day = _day(info["last_commit"])
        if commit_day is not None and commit_day >= cutoff:
            return info
        try:
            release = self._get(f"{base}/releases/latest")
        except urllib.error.HTTPError as exc:
            if _status(exc) != 404:  # 404: no published release
                raise
            release = None
        if release is not None and not isinstance(release, dict):
            raise ValueError(f"unexpected GitHub release response for {owner}/{name}")
        info["last_release"] = (release or {}).get("published_at") or None
        return info


_CLIENTS: dict[Callable, GitHubSources] = {}


def client(fetch: Optional[Callable] = None):
    """The process-wide GitHub client for `fetch` (public_json by default)."""
    fetch = fetch or maintenance.public_json
    if fetch not in _CLIENTS:
        _CLIENTS[fetch] = GitHubSources(fetch)
    return _CLIENTS[fetch]


def abandoned_dependencies(context):
    """Upkeep producer: owner_decision findings for abandoned direct dependencies.

    Unresolvable sources are notes; a source host that did not answer is a gap
    for that dependency only, so the others still publish.
    """
    from .maintenance_upkeep import OWNER_DECISION, UpkeepFinding, UpkeepGap
    adapter = maintenance_ecosystems.ECOSYSTEMS.get(context.policy.get("ecosystem"))
    direct = getattr(adapter, "direct_dependencies", None)
    resolve = getattr(adapter, "source_repository", None)
    if direct is None or resolve is None:
        return []
    months = context.policy.get("abandoned_after_months", DEFAULT_MONTHS)
    today = context.now.date() if context.now else date.today()
    cutoff = months_before(today, months)
    sources = client(context.fetch)
    cache = context.source_cache if context.period else None
    if cache is not None:
        _prune(cache, context.period)
    rows = []
    for name, version in direct(context.inventory):
        try:
            url = resolve(name, context.fetch)
        except Exception as exc:  # noqa: BLE001 - one dependency must not hide the others
            rows.append(UpkeepGap(f"source of {name} did not answer: {exc}"))
            continue
        if url is None:
            rows.append(UpkeepGap(f"no source repository known for {name}",
                                  blocks_period=False))
            continue
        repository = github_repository(url)
        if repository is None:
            rows.append(UpkeepGap(f"source of {name} is not on GitHub: {url}",
                                  blocks_period=False))
            continue
        try:
            key = "/".join(repository).lower()
            entry = cache.get(key) if cache is not None else None
            if entry and entry["period"] == context.period and _usable(entry["info"], cutoff):
                info = entry["info"]
            else:
                info = sources.source_info(*repository, cutoff)
                if cache is not None:  # successful lookups only, so failures retry
                    cache[key] = {"period": context.period, "info": info}
            evidence = abandoned(name, info, today, months)
        except SourceMissing as exc:
            rows.append(UpkeepGap(f"source of {name}: {exc}", blocks_period=False))
            continue
        except urllib.error.HTTPError as exc:
            if rate_limited(exc):
                # Every later lookup would fail the same way: one gap, not one each.
                rows.append(UpkeepGap(f"GitHub rate limit reached at {name}; "
                                      "remaining dependencies were not checked"))
                break
            rows.append(UpkeepGap(f"GitHub did not answer for {name}: {exc}"))
            continue
        except Exception as exc:  # noqa: BLE001 - network: retry next scan
            rows.append(UpkeepGap(f"GitHub did not answer for {name}: {exc}"))
            continue
        if evidence is not None:
            rows.append(UpkeepFinding(OWNER_DECISION, adapter.name, name, version,
                                      evidence, SOURCE))
    return rows
