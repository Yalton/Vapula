"""The scanner's side of Vapula's job API, for team handoff (vap-nwzg.6).

Beads labelled team:<name> run as one Vapula team job, so the scanner is a
job API client like any other: its own bearer token, scoped by its contacts
and repos in config.json (mint it with vapula.apitoken). Vapula runs
on the same host, so the default URL is loopback.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

URL = os.environ.get("VAPULA_URL", "http://127.0.0.1:8800")
TOKEN_FILE = Path(os.environ.get("VAPULA_TOKEN_FILE",
                                 str(Path.home() / "agent-fleet" / "vapula-token")))
TIMEOUT = 30


class Unavailable(RuntimeError):
    """No token, or Vapula did not answer: wait and try again next scan."""


class Refused(RuntimeError):
    """Vapula answered 4xx: the request itself is wrong and will stay wrong."""

    def __init__(self, status, message):
        super().__init__(f"Vapula refused ({status}): {message}")
        self.status, self.message = status, message


def _token():
    try:
        token = TOKEN_FILE.read_text().strip()
    except OSError as exc:
        raise Unavailable(f"no Vapula token at {TOKEN_FILE} ({exc.__class__.__name__})") from None
    if not token:
        raise Unavailable(f"Vapula token file {TOKEN_FILE} is empty")
    return token


def call(method, path, body=None, timeout=None):
    """(status, decoded JSON answer) to *method* *path*; Unavailable or Refused otherwise.
    *timeout* seconds replaces TIMEOUT for a caller that must not wait as long."""
    request = urllib.request.Request(
        URL.rstrip("/") + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout or TIMEOUT) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                message = json.loads(exc.read()).get("error") or exc.reason
            except (ValueError, AttributeError):
                message = exc.reason
        if 400 <= exc.code < 500 and exc.code not in (408, 429):
            raise Refused(exc.code, message) from None
        raise Unavailable(f"Vapula answered {exc.code}: {message}") from None
    except (OSError, ValueError) as exc:  # URLError is an OSError; ValueError: a body that is not JSON
        raise Unavailable(f"Vapula unreachable at {URL} ({exc.__class__.__name__}: {exc})") from None


def create_team_job(repo, instruction, team, standing_team_id, client_ref):
    """(job body, created): an epic-mode team job on *repo*. *client_ref* makes a
    retry after a lost answer return the job the first try made (created False)."""
    status, answer = call("POST", "/api/v1/jobs", {
        "kind": "team", "repos": [repo], "instruction": instruction, "team": team,
        "epic_mode": True, "standing_team_id": standing_team_id, "client_ref": client_ref})
    return answer, status == 201


def job(job_id):
    """The job body: id, state, done, outcome, reason, pr_url, prs and, for a team, branches."""
    return call("GET", f"/api/v1/jobs/{job_id}")[1]


def post_message(job_id, text):
    """Put *text* in the job's thread; the lead reads it. Refused (409) once the job is finished."""
    return call("POST", f"/api/v1/jobs/{job_id}/messages", {"text": text})[1]


def queue_owner_merge_pr(repo, number, url, reason, head=""):
    """Queue a PR left to the owner in Vapula's Inbox (vap-b526.4)."""
    return call("POST", "/api/v1/owner-merge", {
        "repo": repo, "number": int(number), "url": url, "reason": str(reason), "head": head or "",
    })[1]
