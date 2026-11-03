"""The scanner's half of the track record (vap-ec0r.6): report closed fleet pull requests to Vapula.

The merged-pull reconcile pass already lists each repository's newest closed
pull requests. This asks Vapula which of them it still waits to hear about
(those it opened) and which are settled, attributes the rest to the scanner's
own beads through *work_for*, and reports the facts only Gitea knows: merged
or not, whether anyone pushed after the fleet's last commit, whether anyone
but the fleet asked for changes, and who closed it. Each pull request costs
Gitea requests once, when it is first reported; Vapula never rewrites a
settled one. Outcomes are named in vapula/track_record.py.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from fleet import vapula_client
from vapula.gitea import RISK_LABEL_COLORS, WORKER_EVIDENCE_START

E2E_EVIDENCE = re.compile(r"^E2E (passed|failed);", re.MULTILINE)
SCANNER_FIELDS = ("source", "work_ref", "tier", "model", "agent", "fleet_sha")
TIMELINE_PAGES = 10


def risk(pull):
    """The risk:<level> label the fleet put on the pull request, else unrated."""
    names = {(label or {}).get("name") for label in pull.get("labels") or []}
    return next((level for level in RISK_LABEL_COLORS if f"risk:{level}" in names), "unrated")


def owner_commits(repo, pull, fleet_sha, gitea, token):
    """Whether someone else's commit followed the fleet's last push.

    A head equal to the fleet's commit settles it without a request. Otherwise
    the commits after the fleet's one count, except merge commits, which only
    bring the base branch in (Gitea's "update branch"). A head that no longer
    contains the fleet's commit was rewritten by someone else.
    """
    if (pull.get("head") or {}).get("sha") == fleet_sha:
        return False
    commits = gitea(f"/repos/{repo}/pulls/{pull['number']}/commits?limit=100&files=false&verification=false",
                    token) or []
    if not any(item.get("sha") == fleet_sha for item in commits):
        return True
    later, grew = {fleet_sha}, True
    while grew:
        grew = False
        for item in commits:
            parents = {(parent or {}).get("sha") for parent in item.get("parents") or []}
            if item.get("sha") not in later and parents & later:
                later.add(item.get("sha"))
                grew = True
    return any(len(item.get("parents") or []) < 2 for item in commits
               if item.get("sha") in later - {fleet_sha})


def changes_requested(repo, number, fleet, gitea, token):
    reviews = gitea(f"/repos/{repo}/pulls/{number}/reviews?limit=50", token) or []
    return any(item.get("state") == "REQUEST_CHANGES" and (item.get("user") or {}).get("login") not in fleet
               for item in reviews)


def closed_by_fleet(repo, number, fleet, gitea, token):
    """Whether the last close event in the timeline was the fleet's own."""
    closer = None
    for page in range(1, TIMELINE_PAGES + 1):
        events = gitea(f"/repos/{repo}/issues/{number}/timeline?limit=50&page={page}", token) or []
        for event in events:
            if event.get("type") == "close":
                closer = (event.get("user") or {}).get("login")
        if len(events) < 50:
            break
    return closer in fleet


def report(repo, pull, fleet_sha, bot, gitea, token):
    """The facts Vapula settles *pull* from. The fleet is the bot and whoever opened the pull request
    (Vapula may hold its own Gitea account)."""
    number = pull["number"]
    fleet = {bot, (pull.get("user") or {}).get("login")} - {None, ""}
    merged = bool(pull.get("merged") or pull.get("has_merged"))
    additions, deletions = pull.get("additions"), pull.get("deletions")
    body = pull.get("body") or ""
    return {"repo": repo, "number": number, "merged": merged,
            "owner_commits": merged and owner_commits(repo, pull, fleet_sha, gitea, token),
            "changes_requested": changes_requested(repo, number, fleet, gitea, token),
            "closed_by_fleet": not merged and closed_by_fleet(repo, number, fleet, gitea, token),
            "opened_at": pull.get("created_at") or "",
            "closed_at": (pull.get("merged_at") if merged else pull.get("closed_at")) or "",
            "lines_changed": (additions + deletions if isinstance(additions, int) and isinstance(deletions, int)
                              else -1),
            "evidence": WORKER_EVIDENCE_START in body or bool(E2E_EVIDENCE.search(body)),
            "risk": risk(pull)}


def collect(repo, pulls, bot, token, *, gitea, work_for, call=vapula_client.call):
    """Report *repo*'s newly closed fleet pull requests among *pulls*; how many were reported.

    *work_for(pull)* is the scanner's own record of a pull request it opened
    ({source, work_ref, tier, model, agent, fleet_sha}) or None. A Gitea
    failure skips that pull request until the next scan. vapula_client's
    Unavailable and Refused propagate: the caller decides how loudly.
    """
    known = call("GET", f"/api/v1/track-record/pulls?repo={quote(repo, safe='/')}")[1]
    settled = set(known.get("settled") or [])
    waiting = {int(number): sha for number, sha in (known.get("open") or {}).items()}
    reports = []
    for pull in pulls:
        number = pull.get("number")
        if pull.get("state") != "closed" or not isinstance(number, int) or number in settled:
            continue
        extra = {}
        if number in waiting:
            fleet_sha = waiting[number]
        else:
            if (pull.get("user") or {}).get("login") != bot:
                continue
            work = work_for(pull)
            if not work or not work.get("fleet_sha"):
                continue
            extra = {key: work.get(key) or "" for key in SCANNER_FIELDS}
            fleet_sha = work["fleet_sha"]
        if not fleet_sha:
            continue
        try:
            reports.append({**report(repo, pull, fleet_sha, bot, gitea, token), **extra})
        except Exception as exc:  # noqa: BLE001 - one pull request's facts are retried next scan
            print(f"  {repo}!{number}: track record deferred ({str(exc)[:200]})")
    if reports:
        call("POST", "/api/v1/track-record/pulls", {"reports": reports})
    return len(reports)


def waiting_repos(call=vapula_client.call):
    """Repositories where Vapula noted a pull request it has not heard closed."""
    return call("GET", "/api/v1/track-record/pulls")[1].get("repos") or []
