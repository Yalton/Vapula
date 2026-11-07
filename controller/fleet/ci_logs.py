"""The failing lines of a pull request's CI jobs, read by the controller for a CI repair.

A Forgejo Actions commit status links the job's web page,
/<owner>/<repo>/actions/runs/<run number>/jobs/<job index>. The worker cannot
open it (the repository is private and the worker holds no Forgejo login), so
before vap-wk1z a CI repair saw only the check names and often changed
nothing ("no candidate"). The API has the log, but by ids the status does not
carry: the run number is a run's index_in_repo, the run id comes from
/actions/runs, and the job id from /actions/runs/<id>/jobs. Passing the run
number as an id gets "resource does not exist".
"""

from __future__ import annotations

import re

JOB_URL = re.compile(r"/actions/runs/(\d+)/jobs/(\d+)/?$")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
SIGNAL = re.compile(r"FAIL|Error|ERROR|error:|panic|Traceback|assert|exceeded|timed out|exit code|"
                    r"not ok|failed", re.IGNORECASE)
RUN_PAGES = 3          # /actions/runs pages searched for the run number, newest first
RUN_PAGE_SIZE = 50
TAIL_LINES = 40        # the end of each job log, where the failure summary is
SIGNAL_LINES = 80      # failure-looking lines kept from the rest of the log
EXCERPT_LIMIT = 6000   # characters for all failed checks together


def job_ref(target_url):
    """(run number, job index) from an Actions status link, or None."""
    match = JOB_URL.search((target_url or "").split("?", 1)[0])
    return (int(match.group(1)), int(match.group(2))) if match else None


def excerpt(text, limit=EXCERPT_LIMIT):
    """The failure-looking lines of one job log and its last lines, without timestamps."""
    lines = [TIMESTAMP.sub("", line.rstrip()) for line in (text or "").splitlines()]
    lines = [line for line in lines if line.strip()]
    tail_start = max(0, len(lines) - TAIL_LINES)
    signal = [line for line in lines[:tail_start] if SIGNAL.search(line)][-SIGNAL_LINES:]
    kept = signal + (["..."] if signal else []) + lines[tail_start:]
    body = "\n".join(kept)
    return body if len(body) <= limit else "...\n" + body[-limit:]


def failing_logs(repo, statuses, get_json, get_text):
    """(excerpt, unavailable) for the failed *statuses* of one commit.

    *get_json*(path) and *get_text*(path) call the Forgejo API under
    /api/v1. *excerpt* holds each failed job's failing lines under its check
    name; *unavailable* says why none could be read ("" when one was).
    """
    sections, problems, runs = [], [], None
    for status in statuses:
        name = status.get("context") or "check"
        ref = job_ref(status.get("target_url"))
        if ref is None:
            problems.append(f"{name}: its status links no Actions job")
            continue
        number, index = ref
        try:
            if runs is None:
                runs = {}
                for page in range(1, RUN_PAGES + 1):
                    listing = get_json(f"/repos/{repo}/actions/runs?limit={RUN_PAGE_SIZE}&page={page}") or {}
                    rows = listing.get("workflow_runs") if isinstance(listing, dict) else listing
                    for row in rows or []:
                        if row.get("index_in_repo") is not None:
                            runs[int(row["index_in_repo"])] = row["id"]
                    if number in runs or len(rows or []) < RUN_PAGE_SIZE:
                        break
            run_id = runs.get(number)
            if run_id is None:
                problems.append(f"{name}: run {number} is not among the repository's recent runs")
                continue
            jobs = sorted(get_json(f"/repos/{repo}/actions/runs/{run_id}/jobs") or [], key=lambda job: job["id"])
            if index >= len(jobs):
                problems.append(f"{name}: run {number} has no job {index}")
                continue
            text = get_text(f"/repos/{repo}/actions/jobs/{jobs[index]['id']}/logs")
        except Exception as exc:  # noqa: BLE001 - the repair still runs, told the log is missing
            problems.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
            continue
        sections.append(f"== {name} ==\n{excerpt(text, EXCERPT_LIMIT // max(1, len(statuses)))}")
    if sections:
        return "\n\n".join(sections), ""
    return "", "; ".join(problems) or "no failed check was reported"
