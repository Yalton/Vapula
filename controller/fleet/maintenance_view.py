"""Small shared projection of maintenance activity for Vapula.

The scanner remains the writer of scan results. Vapula records an owner's
enrollment or unenrollment request; the protected default branch remains the
authority for whether maintenance is enabled.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path

from fleet import view_registry

MAX_EVENTS = 100


def path():
    return Path(os.environ.get("FLEET_MAINTENANCE_VIEW") or
                view_registry.path().with_name("maintenance.json"))


def _load():
    try:
        data = json.loads(path().read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("maintenance view is not an object")
    return data


def list_repos():
    return _load()


def suppressed_repos():
    return {repo for repo, row in _load().items() if row.get("suppressed") is True}


@contextmanager
def _edit():
    target = path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.with_name(f".{target.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = _load()
        yield rows
        temporary = target.with_name(f".{target.name}.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(rows, handle, sort_keys=True)
        os.replace(temporary, target)


def pending(repo, pr):
    with _edit() as rows:
        row = rows.setdefault(repo, {"events": []})
        if row.get("status") == "pending" and row.get("pr_number") == pr["number"]:
            return
        row.update(status="pending", pr_number=pr["number"], pr_url=pr.get("html_url", ""))
        row["events"].append({"at": datetime.now(timezone.utc).isoformat(),
                              "kind": "setup", "text": "Enrollment PR opened for owner review.",
                              "url": row["pr_url"]})
        row["events"] = row["events"][-MAX_EVENTS:]


def scan(repo, result, *, error=""):
    """Record one actual scan or failure; unchanged 15-minute polls add no event."""
    if result.get("status") not in {"scanned", "current"} and not error:
        return
    with _edit() as rows:
        row = rows.setdefault(repo, {"events": []})
        if error:
            if not row.get("suppressed"):
                row["status"] = "scan-failed"
            event = {"kind": "error", "text": f"Scan incomplete: {error}"}
        else:
            row["status"] = "maintained"
            if result.get("ecosystem"):
                row["ecosystem"] = result["ecosystem"]
            if result["status"] == "current":
                inventory = result.get("inventory") or {}
                row.update(modules=len(inventory.get("modules") or []),
                           deferred=result.get("deferred", 0),
                           last_scan=result.get("last_scan", ""),
                           next_scan=result.get("next_scan", ""))
                return
            inventory = result.get("inventory") or {}
            row.update(modules=len(inventory.get("modules") or []),
                       deferred=result.get("deferred", 0),
                       last_scan=result.get("last_scan") or datetime.now(timezone.utc).isoformat(),
                       next_scan=result.get("next_scan", ""))
            event = {"kind": "scan", "text": "Security inventory checked.",
                     "modules": row["modules"], "created": result.get("created", 0),
                     "deferred": row["deferred"], "upkeep_created": bool(result.get("upkeep_created")),
                     "new_issues": result.get("new_issues", [])}
            if result.get("upkeep_gaps"):
                # A source that did not answer is surfaced, never shown as clean;
                # notes alone (what the repository declares) do not make it incomplete.
                heading = ("Upkeep check incomplete" if result.get("upkeep_incomplete", True)
                           else "Upkeep notes")
                event["evidence"] = f"{heading}:\n" + "\n".join(
                    f"- {gap}" for gap in result["upkeep_gaps"])
        event["at"] = datetime.now(timezone.utc).isoformat()
        row["events"].append(event)
        row["events"] = row["events"][-MAX_EVENTS:]


def live_finding(repo, new_issues):
    """Record issues the live phase filed; the last scan's counts stay as they were."""
    if not new_issues:
        return
    with _edit() as rows:
        row = rows.setdefault(repo, {"events": []})
        row["events"].append({"at": datetime.now(timezone.utc).isoformat(),
                              "kind": "live", "text": "Live check found host breakage.",
                              "new_issues": list(new_issues)})
        row["events"] = row["events"][-MAX_EVENTS:]


def outcome(repo, issue, bead_id, status, evidence=""):
    """Append a worker result once; Gitea remains the human triage queue."""
    with _edit() as rows:
        row = rows.setdefault(repo, {"events": []})
        if any(event.get("bead") == bead_id for event in row["events"]):
            return
        if status == "merged":
            text = f"#{issue}: verified fix merged to integration; default-branch review remains."
        else:
            text = f"#{issue}: {status.replace('_', ' ').capitalize()} proposed; human review remains."
        row["events"].append({"at": datetime.now(timezone.utc).isoformat(),
                              "kind": "outcome", "bead": bead_id, "issue": issue,
                              "status": status, "text": text, "evidence": evidence[:2000]})
        row["events"] = row["events"][-MAX_EVENTS:]


def not_enrolled(repo, *, setup_closed=False):
    """Reflect a closed setup PR or an owner removing opt-in from main."""
    with _edit() as rows:
        row = rows.get(repo)
        if not row:
            return
        old = row.get("status")
        if old == "pending" and setup_closed:
            row["status"] = "setup-closed"
            text = "Enrollment PR closed without merging; maintenance did not start."
        elif old in {"maintained", "scan-failed", "unenroll-pending"}:
            row["status"] = "unenrolled"
            row["suppressed"] = True
            text = "Maintenance is disabled on the default branch."
        else:
            return
        row["events"].append({"at": datetime.now(timezone.utc).isoformat(),
                              "kind": "status", "text": text})
        row["events"] = row["events"][-MAX_EVENTS:]


def suppress(repo, pr=None):
    """The owner's unenroll request stops new work before main changes."""
    with _edit() as rows:
        row = rows.setdefault(repo, {"events": []})
        row["suppressed"] = True
        row["status"] = "unenroll-pending"
        if pr and row.get("unenroll_pr_number") != pr["number"]:
            row["unenroll_pr_number"] = pr["number"]
            row["unenroll_pr_url"] = pr.get("html_url", "")
            row["events"].append({"at": datetime.now(timezone.utc).isoformat(),
                                  "kind": "status", "text": "Unenrollment PR opened; new maintenance work stopped."})
            row["events"] = row["events"][-MAX_EVENTS:]


def resume_after_closed_unenroll(repo):
    with _edit() as rows:
        row = rows.get(repo)
        if not row or row.get("status") != "unenroll-pending":
            return
        row["status"] = "maintained"
        row["suppressed"] = False
        row["events"].append({"at": datetime.now(timezone.utc).isoformat(),
                              "kind": "status", "text": "Unenrollment PR closed; maintenance resumed."})
        row["events"] = row["events"][-MAX_EVENTS:]


def activated(repo):
    """A protected default branch has opted back in after a prior stop."""
    with _edit() as rows:
        row = rows.get(repo)
        if not row or row.get("status") not in {"pending", "unenrolled", "setup-closed"}:
            return
        row["suppressed"] = False
        row.pop("unenroll_pr_number", None)
        row.pop("unenroll_pr_url", None)


def remove(repo):
    """Remove *repo* from the maintained-repos list (vap-tg5h). Returns True if it existed."""
    with _edit() as rows:
        return rows.pop(repo, None) is not None
