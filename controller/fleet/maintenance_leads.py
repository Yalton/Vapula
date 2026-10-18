"""Leads for the live check: upstream reports that a host component broke.

Upkeep spec, "Noticing problems" (Leads, not proof). For an enrolled fork with
a GitHub upstream and a scenario, once per security-scan period (daily or
weekly) the scan reads upstream's open issues and the recent commits of its
most recently pushed forks. A text that names a host component the live check
knows and carries one of a few fixed error strings (the reference: "client
version 1.25 is too old" in upstream Watchtower) is a lead. A lead makes the
next live phase run the repository's detection (maintenance_live.detect) even
when this upkeep period's detection already ran. It never files an issue or a
bead: only the live check's own result can, and its issue may cite the lead.

Everything read here is untrusted data. It is matched with fixed patterns
only, and a lead keeps a short excerpt plus a URL built from validated parts.
The GitHub token goes only to api.github.com (maintenance.public_json). Any
failure is silent: no lead, a log line, and the period still counts as read.
"""

from __future__ import annotations

from datetime import timedelta
import re
import sys
import urllib.parse

from . import live_check, maintenance

# The most recently pushed forks read, and how much of each.
MAX_FORKS = 3
FORK_COMMIT_DAYS = 30
MAX_FORK_COMMITS = 30
# One page each of upstream's open issues and of its forks.
MAX_ISSUES = 100
MAX_FORK_CANDIDATES = 100
EXCERPT_CHARS = 200
# Lead URLs that already scheduled a check, so a report that stays open does
# not schedule one every period.
MAX_SEEN = 200

# Host components the live check knows, and the names a report uses for them.
COMPONENT_NAMES = {
    live_check.COMPONENT: ("docker-engine", "docker engine", "docker daemon", "dockerd",
                           "docker"),
}
# Error strings that mark a report as host breakage. Conservative on purpose.
ERROR_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"client version [\d.]+ is too (?:old|new)",
    r"minimum supported (?:docker |api )?version",
    r"api version [\d.]+ is not supported",
))

_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_NAME = r"[A-Za-z0-9._-]+"
_FULL_NAME = re.compile(f"({_OWNER})/({_NAME})")
_SHA = re.compile(r"[0-9a-f]{40}")


def period(policy, now):
    """The security-scan period leads are read in: a day, or an ISO week."""
    if policy.get("security_scan") == "weekly":
        return f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    return now.date().isoformat()


def components(policy):
    """Host components in the policy that the live check knows."""
    if not (policy or {}).get("scenario"):
        return []
    return [row["component"] for row in policy.get("host") or ()
            if isinstance(row, dict) and row.get("component") in COMPONENT_NAMES]


def applies(policy):
    return bool((policy or {}).get("upstream")) and bool(components(policy))


def _component_pattern(name):
    return re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", re.IGNORECASE)


def match(text, known):
    """(component, excerpt) when `text` names a known component and an error string."""
    if not isinstance(text, str) or not text:
        return None
    component = next((name for name in known
                      if any(_component_pattern(alias).search(text)
                             for alias in COMPONENT_NAMES.get(name, ()))), None)
    if component is None:
        return None
    error = next((found for pattern in ERROR_PATTERNS
                  for found in [pattern.search(text)] if found), None)
    if error is None:
        return None
    around = text[max(0, error.start() - 60):error.end() + 60]
    excerpt = " ".join("".join(ch if ch.isprintable() else " " for ch in around).split())
    return component, excerpt[:EXCERPT_CHARS]


def _quoted(owner, name):
    return f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"


def read(upstream, known, fetch, now):
    """Leads from `upstream`'s open issues and its active forks' recent commits.

    Raises when GitHub does not answer; the caller treats that as no lead.
    """
    parts = _FULL_NAME.fullmatch(upstream or "")
    if parts is None:
        return []  # not a GitHub owner/name: nothing here reads other hosts
    owner, name = parts.groups()
    base = f"{maintenance.GITHUB}/repos/{_quoted(owner, name)}"
    leads = []

    def add(text, url, source):
        found = match(text, known)
        if found and url not in {lead["url"] for lead in leads}:
            leads.append({"component": found[0], "excerpt": found[1], "url": url,
                          "source": source})

    issues = fetch(f"{base}/issues?state=open&sort=updated&direction=desc"
                   f"&per_page={MAX_ISSUES}")
    if not isinstance(issues, list):
        raise ValueError("GitHub returned an invalid issue page")
    for issue in issues[:MAX_ISSUES]:
        number = issue.get("number") if isinstance(issue, dict) else None
        if type(number) is not int or number <= 0:
            continue
        text = "\n".join(value for value in (issue.get("title"), issue.get("body"))
                         if isinstance(value, str))
        add(text, f"https://github.com/{owner}/{name}/issues/{number}", "upstream issue")

    forks = fetch(f"{base}/forks?sort=newest&per_page={MAX_FORK_CANDIDATES}")
    if not isinstance(forks, list):
        raise ValueError("GitHub returned an invalid fork page")
    pushed = []
    for row in forks[:MAX_FORK_CANDIDATES]:
        if not isinstance(row, dict) or not isinstance(row.get("pushed_at"), str):
            continue
        fork = _FULL_NAME.fullmatch(str(row.get("full_name") or ""))
        if fork:
            pushed.append((row["pushed_at"], fork.groups()))
    active = sorted(pushed, reverse=True)[:MAX_FORKS]
    since = (now - timedelta(days=FORK_COMMIT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for _, (fork_owner, fork_name) in active:
        commits = fetch(f"{maintenance.GITHUB}/repos/{_quoted(fork_owner, fork_name)}/commits"
                        f"?since={since}&per_page={MAX_FORK_COMMITS}")
        if not isinstance(commits, list):
            raise ValueError("GitHub returned an invalid commit page")
        for row in commits[:MAX_FORK_COMMITS]:
            sha = row.get("sha") if isinstance(row, dict) else None
            if not isinstance(sha, str) or not _SHA.fullmatch(sha):
                continue
            message = (row.get("commit") or {}).get("message")
            add(message, f"https://github.com/{fork_owner}/{fork_name}/commit/{sha}",
                "fork commit")
    return leads


def refresh(repo, policy, state, now, fetch):
    """Read leads once per period into the repository's scan `state`.

    A new lead becomes state["live_lead"], which keeps the live check due
    until the live phase records a finished run. Returns whether `state`
    changed and must be written.
    """
    if not applies(policy):
        return False
    current = period(policy, now)
    if state.get("leads_period") == current:
        return False
    state["leads_period"] = current
    try:
        leads = read(policy["upstream"], components(policy), fetch, now)
    except Exception as exc:  # noqa: BLE001 - a lead is optional; never fail the scan
        print(f"  {repo}: upstream leads not read ({str(exc)[:200]})", file=sys.stderr)
        return True
    seen = [url for url in state.get("leads_seen") or () if isinstance(url, str)]
    fresh = [lead for lead in leads if lead["url"] not in seen]
    if fresh:
        if not state.get("live_lead"):
            state["live_lead"] = {**fresh[0], "found_at": now.isoformat()}
            print(f"  {repo}: upstream lead for {fresh[0]['component']} "
                  f"({fresh[0]['url']}); live check scheduled")
        state["leads_seen"] = (seen + [lead["url"] for lead in fresh])[-MAX_SEEN:]
    return True
