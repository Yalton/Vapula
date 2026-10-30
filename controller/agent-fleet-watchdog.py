#!/usr/bin/env python3
"""Independently report fleet scanner and ticket stalls to one Gitea ops issue.

It also keeps the fleet's claims on the shared beads server alive: bd 1.3.0
claims carry a fixed 5-minute lease that only `bd heartbeat` renews, and a
`bd reclaim` reverts any lease stale past its grace window (vap-ek2). The
scanner runs every 15 minutes; this runs every 5.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from fleet import project, server_beads, view_registry


MARKER = "<!-- agent-fleet-watchdog -->"
ACTIVE_PHASES = {
    "running", "ci-running", "verifying", "awaiting-ci", "conflict-running",
    "conflict-verifying", "conflict-preparing", "repair-preparing", "repair-prepared",
    "retry-pending", "preparing", "ci-preparing", "verification-failed",
    "awaiting-live-proof",
}
BLOCKED_PHASES = {
    "stuck", "quiescence-pending", "quiescence-blocked",
    "worker-failed", "ci-failed",
}


# A scan that runs a project's verifier holds the scanner for up to that
# project's .fleet.json verify_timeout_seconds, which validation caps at the
# top of project.VERIFY_TIMEOUT_RANGE. The scanner moves its deadline out for
# one such verify per scan. A project may also run an E2E command with the same
# maximum timeout, so its worst case is its normal deadline, both checks, and
# the margin it allows both around the verify (snapshot,
# container create and cleanup, publish) and for the rest of the scan after it:
#   600 + 2 * 3600 + 2 * 300 = 8400s.
# The watchdog does not read .fleet.json (that needs Gitea, whose outage it
# must still report), so it allows that worst-case scan plus two scan
# intervals: 8400 + 2 * 900 = 10200s. The deadline comes from the scanner's own
# FLEET_SCAN_DEADLINE; the margin copies agent-fleet-scan.py's, and
# test_agent_fleet_scan checks they agree.
#
# After its heartbeat the scan may run one live job (a Docker scenario at both
# ends of the engine range, hours at worst) under its own alarm. That is not
# in the bound above: the scanner writes LIVE_JOB_FILE with the job's
# deadline_at (epoch seconds) for as long as the job runs and touches the
# heartbeat again afterwards. A stale heartbeat is excused while that marker
# is present and its deadline plus two scan intervals has not passed, so a
# marker left behind by a killed scan expires on its own.
LIVE_JOB_FILE = "live-job.json"  # agent-fleet-scan.py, same name
SCAN_INTERVAL_SECONDS = 900  # agent-fleet-scan.timer OnUnitActiveSec
VERIFY_DEADLINE_MARGIN_SECONDS = 300  # agent-fleet-scan.py, same name
DEFAULT_SCAN_STALE_SECONDS = 2700
# A candidate in awaiting-live-proof whose live check failed on the scanner's
# side waits this long before its next try (fleet/maintenance_live.py, same
# name). Until then it is waiting, not stalled; its progress clock starts when
# the retry falls due.
BACKOFF_SECONDS = (3600, 4 * 3600, 24 * 3600)
LIVE_PROOF_PHASE = "awaiting-live-proof"


def live_proof_retry_at(meta: dict) -> float:
    """When a deferred live proof may run again (epoch seconds), or 0 when it is not deferred."""
    try:
        deferrals = int(meta.get("live_proof_deferrals") or 0)
        deferred_at = datetime.fromisoformat(
            str(meta.get("live_proof_deferred_at") or "").replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0
    if deferrals <= 0:
        return 0
    return deferred_at + BACKOFF_SECONDS[min(deferrals, len(BACKOFF_SECONDS)) - 1]


def scan_deadline_seconds() -> int:
    """The scanner's deadline, from the variable agent-fleet-scan.py reads."""
    return int(os.environ.get("FLEET_SCAN_DEADLINE", "600"))


def longest_scan_seconds() -> int:
    """The longest a scan may run when it spends its one deadline extension."""
    return (scan_deadline_seconds() + 2 * project.VERIFY_TIMEOUT_RANGE[1]
            + 2 * VERIFY_DEADLINE_MARGIN_SECONDS)


def live_job_excuses(state: Path, now: float) -> bool:
    """Whether a live job the scanner recorded still accounts for a stale heartbeat."""
    try:
        marker = json.loads((state / LIVE_JOB_FILE).read_text())
        deadline = float(marker["deadline_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return now <= deadline + 2 * SCAN_INTERVAL_SECONDS


def scan_stale_seconds() -> int:
    """Heartbeat age past which no scanner run counts as successful."""
    floor = int(os.environ.get("FLEET_SCAN_STALE_SECONDS", str(DEFAULT_SCAN_STALE_SECONDS)))
    return max(floor, longest_scan_seconds() + 2 * SCAN_INTERVAL_SECONDS)


def failure_reason(exc: BaseException) -> str:
    """Name a publish failure briefly; only network errors add their reason."""
    name = type(exc).__name__
    if isinstance(exc, urllib.error.HTTPError):
        return f"{name} {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"{name}: {exc.reason}"
    if isinstance(exc, TimeoutError):
        return f"{name}: timed out"
    return name


# Waits before each retry of a publish that could not reach Gitea, so a
# network blip or a just-booted network does not alert (vap-ww40). With the
# 20-second request timeout, three failed attempts finish well inside the
# timer's 5-minute interval.
PUBLISH_RETRY_DELAYS = (20, 40)


def unreachable(exc: BaseException) -> bool:
    """True for a failure to reach Gitea at all; an HTTP status is an answer."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    # URLError and TimeoutError are OSErrors, as is a connection reset mid-read;
    # a truncated or garbled response (IncompleteRead) is an HTTPException.
    return isinstance(exc, (OSError, http.client.HTTPException))


def publish_with_retry(repo: str, token: str, problems: list[str], sleep=None) -> str:
    sleep = sleep or time.sleep
    for delay in PUBLISH_RETRY_DELAYS:
        try:
            return publish(repo, token, problems)
        except Exception as exc:
            if not unreachable(exc):
                raise
            print(f"Gitea unreachable ({failure_reason(exc)}); retrying in {delay}s",
                  file=sys.stderr)
            sleep(delay)
    return publish(repo, token, problems)


def systemd_property(unit: str, name: str) -> str:
    result = subprocess.run(
        ["systemctl", "--user", "show", unit, "--property", name, "--value"],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return result.stdout.strip()


def bead_rows(command: str = "list") -> list[dict]:
    bd = os.environ.get("BD_BIN", str(Path.home() / ".local/bin/bd"))
    db = os.environ.get("FLEET_BEADS_DIR", str(Path.home() / "agent-fleet/beads/fleet"))
    result = subprocess.run(
        [bd, "-C", db, command, "--json", "--limit", "0",
         *(["--all"] if command == "list" else [])],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(result.stdout)


def detect(now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    problems = []
    try:
        timer = systemd_property("agent-fleet-scan.timer", "ActiveState")
        if timer != "active":
            problems.append(f"Scanner timer is {timer or 'unavailable'}")
        service = systemd_property("agent-fleet-scan.service", "Result")
        if service not in {"success", ""}:
            problems.append(f"Scanner service result is {service}")
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"Cannot inspect scanner service: {type(exc).__name__}")

    state = Path(os.environ.get("FLEET_STATE_DIR", str(Path.home() / ".local/state/agent-fleet")))
    heartbeat = state / "last-successful-scan"
    max_scan_age = scan_stale_seconds()
    try:
        age = max(0, int(now - heartbeat.stat().st_mtime))
        if age > max_scan_age and not live_job_excuses(state, now):
            problems.append(f"No successful scanner run for over {max_scan_age // 60} minutes")
    except FileNotFoundError:
        problems.append("No successful scanner heartbeat exists")

    max_ticket_age = int(os.environ.get("FLEET_TICKET_STALE_SECONDS", "7200"))
    try:
        rows = bead_rows()
        roots = {
            bead["id"] for bead in rows
            if bead.get("status") != "closed"
            and ((bead.get("metadata") or {}).get("phase") in BLOCKED_PHASES
                 or "agent-stuck" in (bead.get("labels") or []))
        }
        causes = {bead_id: {bead_id} for bead_id in roots}
        changed = True
        while changed:
            changed = False
            for bead in rows:
                if bead.get("status") == "closed":
                    continue
                parents = [dep.get("depends_on_id") for dep in bead.get("dependencies") or []
                           if dep.get("type") == "blocks"]
                inherited = set().union(*(causes.get(parent, set()) for parent in parents))
                updated = causes.get(bead["id"], set()) | inherited
                if updated != causes.get(bead["id"], set()):
                    causes[bead["id"]] = updated
                    changed = True
        for bead in rows:
            if bead.get("status") == "closed":
                continue
            meta = bead.get("metadata") or {}
            phase = meta.get("phase", "")
            ref = bead.get("external_ref") or bead.get("id", "unknown")
            blocked_by = sorted(causes.get(bead["id"], set()) - {bead["id"]})
            if blocked_by:
                problems.append(f"{ref}: blocked by stalled {', '.join(blocked_by)}")
            if bead["id"] in roots and phase not in BLOCKED_PHASES:
                problems.append(f"{ref}: agent-stuck label despite {phase or 'unknown'} phase")
            if phase not in ACTIVE_PHASES | BLOCKED_PHASES:
                continue
            if phase in BLOCKED_PHASES:
                problems.append(f"{ref}: {phase} (needs intervention)")
                continue
            stamp = meta.get("phase_started_at") or bead.get("created_at")
            if not stamp:
                problems.append(f"{ref}: {phase} has no progress timestamp")
                continue
            updated = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            if phase == LIVE_PROOF_PHASE:
                updated = max(updated, live_proof_retry_at(meta))
            age = max(0, int(now - updated))
            if age > max_ticket_age:
                problems.append(f"{ref}: {phase} unchanged for over {max_ticket_age // 60} minutes")
        for bead in bead_rows("ready"):
            stamp = bead.get("updated_at") or bead.get("created_at")
            if not stamp:
                continue
            updated = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            if now - updated > max_ticket_age:
                ref = bead.get("external_ref") or bead.get("id", "unknown")
                problems.append(f"{ref}: ready but unclaimed for over {max_ticket_age // 60} minutes")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        problems.append(f"Cannot inspect fleet queue: {type(exc).__name__}")
    return sorted(set(problems))


def keep_claims() -> list[str]:
    """Heartbeat the server bead behind every open fleet mirror; return problems.

    A failed heartbeat means the fleet no longer holds that claim (reclaimed,
    handed back or closed by someone else), which a human should see.
    """
    try:
        rows = bead_rows()
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return []  # detect() reports an unreadable queue
    held = []
    for bead in rows:
        meta = bead.get("metadata") or {}
        if (bead.get("status") != "closed" and meta.get("source_bead")
                and meta.get("source_database")):
            held.append((meta["source_database"], meta["source_bead"], meta.get("repo", "")))
    if not held:
        return []
    if not server_beads.reachable():
        why = server_beads.unavailable()
        return [f"{why[:1].upper()}{why[1:]}; "
                f"{len(held)} fleet bead claim(s) not heartbeated"]
    problems = []
    for database, bead_id, repo in held:
        try:
            if not server_beads.heartbeat(database, bead_id):
                problems.append(f"{repo} {bead_id}: fleet no longer holds its beads server claim")
        except Exception as exc:  # noqa: BLE001 - one bead must not stop the others
            problems.append(f"{repo} {bead_id}: beads server heartbeat failed ({type(exc).__name__})")
    return problems


def gitea(method: str, path: str, token: str, payload: dict | None = None):
    base = os.environ.get("GITEA_URL", "").rstrip("/")
    if not base:
        raise ValueError("GITEA_URL is not set; the install configuration "
                         "(~/.config/agent-fleet/install.env, written by deploy.sh) sets it")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{base}/api/v1{path}", data=data, method=method,
        headers={"Authorization": f"token {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        content = response.read()
    return json.loads(content) if content else None


def publish(repo: str, token: str, problems: list[str]) -> str:
    if not repo or "/" not in repo:
        raise ValueError("FLEET_OPS_REPO must identify an accessible owner/repository")
    repo_path = "/repos/" + urllib.parse.quote(repo, safe="/")
    issue = None
    pending_comment = None
    state_dir = Path(os.environ.get("FLEET_STATE_DIR", str(Path.home() / ".local/state/agent-fleet")))
    issue_file = Path(os.environ.get("FLEET_OPS_ISSUE_FILE", str(state_dir / "ops-issue.json")))
    try:
        saved = json.loads(issue_file.read_text())
        if saved.get("repo") == repo:
            try:
                candidate = gitea("GET", f"{repo_path}/issues/{int(saved['number'])}", token)
                if MARKER in (candidate.get("body") or ""):
                    issue = candidate
                    pending_comment = saved.get("pending_comment")
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        pass
    seen_pages = set()
    for page in range(1, 11):
        if issue is not None:
            break
        rows = gitea("GET", f"{repo_path}/issues?state=all&limit=50&page={page}", token) or []
        issue = next((row for row in rows if MARKER in (row.get("body") or "")), None)
        signature = tuple(row.get("number") for row in rows)
        if signature in seen_pages and rows:
            raise RuntimeError("Gitea issue pagination repeated; refusing duplicate alert")
        seen_pages.add(signature)
        if issue or len(rows) < 50:
            break
    else:
        raise RuntimeError("Gitea issue search incomplete; refusing duplicate alert")

    def remember(number: int, comment: str | None = None) -> None:
        issue_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = issue_file.with_suffix(issue_file.suffix + ".tmp")
        saved = {"repo": repo, "number": number}
        if comment:
            saved["pending_comment"] = comment
        temporary.write_text(json.dumps(saved))
        os.replace(temporary, issue_file)

    status = "ALERT" if problems else "HEALTHY"
    details = "\n".join(f"- {problem}" for problem in problems) if problems else "- Scanner and tracked ticket progress are within bounds."
    body = f"{MARKER}\nFleet controller: {status}\n\n{details}\n\nChecked by the independent watchdog."
    if issue is None:
        if not problems:
            return "healthy; no ops issue needed"
        issue = gitea("POST", f"{repo_path}/issues", token,
                      {"title": "Fleet controller health", "body": body})
        remember(issue["number"])
        return f"created ops issue #{issue['number']}: {status}"
    number = issue["number"]
    comment = f"Watchdog state changed to {status}.\n\n{details}"
    if issue.get("body") == body and issue.get("state", "open") == "open":
        # A run that landed the PATCH but not its comment left the comment
        # pending; without this the change would read as unchanged forever.
        if pending_comment != comment:
            remember(number)
            return f"ops issue #{number} unchanged: {status}"
    else:
        remember(number, comment)
        gitea("PATCH", f"{repo_path}/issues/{number}", token,
              {"body": body, "state": "open"})
    gitea("POST", f"{repo_path}/issues/{number}/comments", token, {"body": comment})
    remember(number)
    return f"updated ops issue #{number}: {status}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    # Heartbeats first: they must not wait on, or fail with, the Gitea publish.
    kept = [] if args.dry_run else keep_claims()
    problems = sorted(set(kept + detect()))
    if args.dry_run:
        print(json.dumps({"problems": problems}))
        return 0
    repo = os.environ.get("FLEET_OPS_REPO", "")
    token_file = Path(os.environ.get("FLEET_GITEA_TOKEN_FILE", str(Path.home() / ".config/agent-fleet/gitea-token")))
    try:
        token = token_file.read_text().strip()
        result = publish_with_retry(repo, token, problems)
    except Exception as exc:
        # Gitea is also the normal alert sink. Keep a bounded local alert
        # visible in the alert log when that sink or its credential is unavailable.
        view_registry.record_alert(
            f"Watchdog could not publish to Gitea ({failure_reason(exc)}); "
            f"{len(problems)} problem(s) detected"
        )
        raise
    print(result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"WATCHDOG FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
