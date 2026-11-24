"""The job API's view of a job thread, shared by the HTTP routes and callbacks.

A job is an ordinary direct or team thread that an API client created; this is the
only projection of it a client ever sees. Attempt details, messages and the
callback URL stay private.
"""

from __future__ import annotations

from urllib.parse import quote

from vapula import goals, orchestrator_handoff
from vapula.store import JOB_DONE, Store

CLIENT_REF_LIMIT = 200
CALLBACK_URL_LIMIT = 2048


def thread_link(public_url, row):
    """The Vapula UI address that opens *row*; relative when public_url is unset."""
    if row.get("kind") == "team":
        return f"{public_url}/?pane=team&thread={quote(row['id'], safe='')}"
    return (f"{public_url}/?contact={quote(row.get('contact') or '', safe='')}"
            f"&thread={quote(row['id'], safe='')}")


def prs(row):
    """The job's PR history. A callback snapshot from before the pulls table has
    no "prs"; it then shows just the PR it names."""
    pulls = row.get("prs")
    if pulls is None:
        pulls = [] if row.get("pr_number") is None else [{
            "series": row.get("followups") or 0, "pr_number": row["pr_number"], "pr_url": row.get("pr_url"),
            "state": "merged" if row.get("state") == "merged" else "open"}]
    return [{"series": p["series"], "pr_number": p["pr_number"], "pr_url": p.get("pr_url") or None,
             "state": p["state"]} for p in pulls]


def view(row, *, gitea_url="", public_url="", pieces=()):
    """The job body: GET /api/v1/jobs/{id} and the callback's "job".

    done: no further progress without help. A job is over once merged, failed,
    or handed off to the owner for merging. A stalled one (needs-you for a team job)
    waits for a message or a retry and becomes not-done again if it gets one.
    held: queued and waiting for room
    (usage gate, worker limit). repos and team: a team job's only.
    resume_at: a usage-wait job's expected restart (UTC ISO), null when unknown
    or not waiting. past_usage_gate: a direct job's usage gate override,
    inherit (its agent's setting), on or off.
    pr_number/pr_url: the current series' PR, null again once a follow-up
    starts; pr_state: that PR's open, merged or closed; prs: every PR the job
    has opened, from row["prs"] (Store.pulls). branch: where the current
    series pushes, from row["branch"] (Store.job_details); null for a team job
    and before the first launch. released_branch: where the owner's Release pushed the
    job's unpublished work (the job is then stopped), else null. summary: a team job's closing summary.
    """
    state, repo = row["state"], row.get("repo") or ""
    pulls = prs(row)
    current = next((p for p in reversed(pulls) if p["pr_number"] == row.get("pr_number")), None)
    body = {
        "id": row["id"],
        "state": state,
        "reason": row.get("reason") or "",
        "held": state == "queued" and bool(row.get("held")),
        "contact": row.get("contact"),
        "repo": repo or None,
        "repo_url": f"{gitea_url.rstrip('/')}/{repo}" if repo and gitea_url else None,
        "pr_number": row.get("pr_number"),
        "pr_url": row.get("pr_url"),
        "pr_state": current["state"] if current else None,
        "prs": pulls,
        # A goal already met at its baseline never ran or pushed anything.
        "branch": (row.get("branch") or None) if row.get("goal_outcome") != "already met" else None,
        "released_branch": row.get("released_branch") or None,
        "summary": row.get("completion_summary") or None,
        "client_ref": row.get("client_ref") or None,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "done": state in JOB_DONE,
        "outcome": state if state in JOB_DONE else None,
        "resume_at": (row.get("resume_at") or None) if state == "usage-wait" else None,
        "url": thread_link(public_url, row),
    }
    if row.get("kind") == "direct":
        body["past_usage_gate"] = row.get("past_gate") or "inherit"
        if row.get("base_branch"):
            body["base_branch"] = row["base_branch"]
    goal = goals.load(row)
    if goal is not None:
        # kind stays "direct" in the store; a client asked for, and sees, a goal job.
        body["kind"] = "goal"
        body["goal"] = goal
        body["goal_outcome"] = row.get("goal_outcome") or None
        body["iterations"] = [{"seq": it["seq"], "outcome": it["outcome"], "commit_sha": it["commit_sha"] or None,
                               "check": it["check_result"] or None, "metric": it["metric"]}
                              for it in row.get("goal_iterations") or ()]
    if row.get("kind") == "team":
        body.update(repos=Store.repos(row), team=Store.team(row),
                    branches=[{"name": piece["id"], "branch": piece.get("branch") or None,
                               "pr_url": piece.get("pr_url") or None, "state": piece["state"]}
                              for piece in pieces])
    try:
        handoff_order = orchestrator_handoff.extract_work_order(row.get("instruction"))
    except orchestrator_handoff.HandoffError:
        handoff_order = None
    if handoff_order is not None and row.get("client_ref") == handoff_order["work_id"]:
        body["handoff"] = orchestrator_handoff.project_status(body, work_id=handoff_order["work_id"])
    return body
