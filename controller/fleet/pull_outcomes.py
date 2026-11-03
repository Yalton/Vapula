"""The scanner's half of the track record (vap-ec0r.6): report closed fleet pull requests to Vapula.

The merged-pull reconcile pass already lists each repository's newest closed
pull requests. This asks Vapula which of them it still waits to hear about
(those it opened) and which are settled, attributes the rest to the scanner's
own beads through *work_for*, and reports the facts only Gitea knows: merged
or not, whether the pull request carries a commit the fleet did not push, whether anyone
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
COMMIT_PAGES = 10
SCAN_BUDGET = 20  # pull requests looked up in Gitea per scan; the rest wait for the next one
TEXT_LIMIT = 200  # vapula/track_record.py's limit on each text field
REPORT_TIMEOUT = 5  # seconds; reporting waits on Vapula less than a job submission would
TEAM_REVIEW = "vapula-team-review"  # a team job's integration -> default-branch pull request (vap-71eu)
# Sent with every report: Vapula settles a team review pull request only from a scanner that judges it
# by review_owner_commits (rules 2). An older scanner sends none, and its report is refused, not kept.
RULES = 2


def risk(pull):
    """The risk:<level> label the fleet put on the pull request, else unrated."""
    names = {(label or {}).get("name") for label in pull.get("labels") or []}
    return next((level for level in RISK_LABEL_COLORS if f"risk:{level}" in names), "unrated")


def pull_commits(repo, number, gitea, token):
    """Every commit Gitea lists for the pull request, page by page (Gitea caps a page at 50)."""
    commits = []
    for page in range(1, COMMIT_PAGES + 1):
        batch = gitea(f"/repos/{repo}/pulls/{number}/commits?limit=50&page={page}&files=false&verification=false",
                      token) or []
        commits += batch
        if len(batch) < 50:
            break
    return commits


def ancestors(sha, commits):
    """*sha* and every commit among *commits* it reaches through parents."""
    parents = {item.get("sha"): [(parent or {}).get("sha") for parent in item.get("parents") or []]
               for item in commits}
    found, todo = set(), [sha]
    while todo:
        current = todo.pop()
        if current in found or current not in parents:
            continue
        found.add(current)
        todo += parents[current]
    return found


def owner_commits(repo, pull, fleet_sha, gitea, token, fleet_shas=(), opened_with=None):
    """Whether the pull request carries a commit the fleet did not make.

    *fleet_shas* are every commit the fleet pushed to it. Known, any commit in
    the pull request outside them counts, except merge commits, which only
    bring the base branch in (Gitea's "update branch"); the fleet may have
    pushed on top of someone else's. Unknown (a record from before
    fleet_shas), only commits after *fleet_sha* count, and a head equal to it
    settles it without a request. A head that no longer contains the fleet's
    last commit was rewritten by someone else. *opened_with* is the commit the
    pull request was opened with: nobody else had pushed yet, so it and its
    ancestors in the pull request are the fleet's (Vapula commits once per bead
    of a thread and pushes the last). The scanner needs no such commit: each
    candidate is one controller commit over the worker's imported tree.
    """
    head = (pull.get("head") or {}).get("sha")
    if head == fleet_sha and not fleet_shas:
        return False
    commits = pull_commits(repo, pull["number"], gitea, token)
    if not any(item.get("sha") == fleet_sha for item in commits):
        return True
    if fleet_shas:
        own = set(fleet_shas) | {fleet_sha} | (ancestors(opened_with, commits) if opened_with else set())
        return any(len(item.get("parents") or []) < 2 and item.get("sha") not in own for item in commits)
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


def review_owner_commits(repo, pull, reviewed, fleet, gitea, token):
    """Whether a team review pull request (integration -> default) carries a commit the fleet did not make.

    Its head moves with every merge into the shared integration branch, so the rule above does not
    hold. The fleet changes integration only by merging pull requests into it (Gitea merge commits by
    the bot or Vapula's account, *fleet*); what such a merge brings in is another pull request, judged
    in its own row. So integration's first-parent chain must hold only such merges: from the head
    back to a *reviewed* commit (what a final review checked), and from each reviewed commit back to
    the default branch (commits Gitea does not list). Any other commit on it (a direct push, an
    owner's merge or update-branch) is someone's change, and so is a head whose chain never meets a
    reviewed commit (integration rewritten). A listing as long as the scanner reads may be cut
    short, so the end of the chain cannot be told from the cut: it counts as someone's change.
    """
    head = (pull.get("head") or {}).get("sha")
    commits = pull_commits(repo, pull["number"], gitea, token)
    if len(commits) >= COMMIT_PAGES * 50:
        return True
    by_sha = {item.get("sha"): item for item in commits}

    def first_parent(sha):
        """The first parent of a fleet merge; None for any other listed commit; "" off the list."""
        item = by_sha.get(sha)
        if item is None:
            return ""
        parents = [(parent or {}).get("sha") for parent in item.get("parents") or []]
        return parents[0] if len(parents) >= 2 and (item.get("author") or {}).get("login") in fleet else None

    current = head
    while current not in reviewed:
        current = first_parent(current)
        if not current:  # someone's commit, or off the list without meeting a reviewed commit
            return True
    for sha in reviewed:
        current = sha
        while current:
            current = first_parent(current)
            if current is None:
                return True
    return False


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


def report(repo, pull, fleet_sha, bot, gitea, token, fleet_shas=(), outside_head=False, opened_with=None,
           team_review=False):
    """The facts Vapula settles *pull* from. The fleet is the bot and whoever opened the pull request
    (Vapula may hold its own Gitea account). *outside_head*: the scanner once adopted a head it did not
    push, so someone else's commit is in the pull request whatever its head is now. *team_review*:
    *fleet_shas* are the commits final reviews checked, judged by review_owner_commits."""
    number = pull["number"]
    fleet = {bot, (pull.get("user") or {}).get("login")} - {None, ""}
    merged = bool(pull.get("merged") or pull.get("has_merged"))
    if team_review:
        owner = merged and review_owner_commits(repo, pull, set(fleet_shas) | {fleet_sha}, fleet, gitea, token)
    else:
        owner = merged and (outside_head
                            or owner_commits(repo, pull, fleet_sha, gitea, token, fleet_shas, opened_with))
    additions, deletions = pull.get("additions"), pull.get("deletions")
    body = pull.get("body") or ""
    return {"repo": repo, "number": number, "merged": merged,
            "owner_commits": owner,
            "changes_requested": changes_requested(repo, number, fleet, gitea, token),
            "closed_by_fleet": not merged and closed_by_fleet(repo, number, fleet, gitea, token),
            "opened_at": pull.get("created_at") or "",
            "closed_at": (pull.get("merged_at") if merged else pull.get("closed_at")) or "",
            "lines_changed": (additions + deletions if isinstance(additions, int) and isinstance(deletions, int)
                              else -1),
            "evidence": WORKER_EVIDENCE_START in body or bool(E2E_EVIDENCE.search(body)),
            "risk": risk(pull)}


def clean(value):
    """A text field as Vapula accepts it: printable, trimmed, at most TEXT_LIMIT characters."""
    return "".join(ch for ch in str(value or "") if ch.isprintable()).strip()[:TEXT_LIMIT]


def collect(repo, pulls, bot, token, *, gitea, work_for, call=vapula_client.call, budget=None, rejected=None):
    """Report *repo*'s newly closed fleet pull requests among *pulls*; how many were reported.

    *work_for(pull)* is the scanner's own record of a pull request it opened
    ({source, work_ref, tier, model, agent, fleet_sha, fleet_shas,
    owner_commits}) or None. A Gitea failure skips that pull request until
    the next scan. *budget* ({"left": n}, shared across repositories) caps the
    pull requests looked up in Gitea this scan. A report Vapula rejects is
    named in *rejected*; the others are kept. vapula_client's Unavailable and
    Refused propagate: the caller decides how loudly.
    """
    budget = budget if budget is not None else {"left": SCAN_BUDGET}
    known = call("GET", f"/api/v1/track-record/pulls?repo={quote(repo, safe='/')}", timeout=REPORT_TIMEOUT)[1]
    settled = set(known.get("settled") or [])
    waiting = {int(number): pushed for number, pushed in (known.get("open") or {}).items()}
    reports = []
    for pull in pulls:
        number = pull.get("number")
        if pull.get("state") != "closed" or not isinstance(number, int) or number in settled:
            continue
        extra, outside, opened_with, team_review = {}, False, None, False
        if number in waiting:
            pushed = waiting[number] if isinstance(waiting[number], dict) else {"fleet_sha": waiting[number]}
            fleet_sha, shas = pushed.get("fleet_sha"), pushed.get("fleet_shas") or []
            team_review = pushed.get("source") == TEAM_REVIEW
            # Vapula notes a pull request when it opens it: its first sha is what it opened it with.
            opened_with = shas[0] if shas else None
        else:
            if (pull.get("user") or {}).get("login") != bot:
                continue
            work = work_for(pull)
            if not work or not work.get("fleet_sha"):
                continue
            extra = {key: clean(work.get(key)) for key in SCANNER_FIELDS}
            fleet_sha, shas, outside = work["fleet_sha"], work.get("fleet_shas") or [], bool(work.get("owner_commits"))
        if not fleet_sha:
            continue
        if budget["left"] <= 0:
            break
        budget["left"] -= 1
        try:
            facts = report(repo, pull, fleet_sha, bot, gitea, token, shas, outside, opened_with, team_review)
            reports.append({**facts, "opened_at": clean(facts["opened_at"]),
                            "closed_at": clean(facts["closed_at"]), "rules": RULES, **extra})
        except Exception as exc:  # noqa: BLE001 - one pull request's facts are retried next scan
            print(f"  {repo}!{number}: track record deferred ({str(exc)[:200]})")
    if reports:
        results = call("POST", "/api/v1/track-record/pulls", {"reports": reports}, timeout=REPORT_TIMEOUT)[1]
        for item, result in zip(reports, (results or {}).get("results") or []):
            if str(result).startswith("rejected"):
                message = f"{repo}!{item['number']}: track record {result}"
                print(f"  {message}")
                if rejected is not None:
                    rejected.append(message)
    return len(reports)


def waiting_repos(call=vapula_client.call):
    """Repositories where Vapula noted a pull request it has not heard closed."""
    return call("GET", "/api/v1/track-record/pulls", timeout=REPORT_TIMEOUT)[1].get("repos") or []
