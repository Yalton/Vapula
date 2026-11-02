"""The Projects page: a read-only view of one repository's epics and beads (vap-a2dx.6).

A project run is a repository's epics pinned to one agent (`agent:<id>`), worked by
the scanner bead by bead. This module turns one `bd list --all` of the repository's
database on the shared beads server into what the page draws: each open epic with
its descendants, the blocking edges between them, which beads wait on the owner,
and a derived run state. Nothing here writes to the beads server, and bead state is
never copied into Vapula's store: every view is read live (through a short cache).
"""

from __future__ import annotations

import re
import threading
import time

from fleet import project, server_beads
from vapula import tickets

CACHE_SECONDS = 15  # the page polls; one bd list per database per this long
ASSUMED_LABEL = "assumed"  # agent-fleet-scan.ASSUMED_LABEL: went ahead on recorded assumptions
USAGE_WAIT_UNTIL = "fleet_usage_wait_until"  # source-bead metadata the scanner sets while paused
USAGE_WAIT_PROVIDER = "fleet_usage_wait_provider"
# How an epic's run state ranks when the page sums several epics into one.
RUN_STATES = ("running", "usage-wait", "queued", "not-started", "finished")
ENROLL_PREFIX = re.compile(r"^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$")  # bin/beads-enroll's PREFIX rule
TICKET_BEAD = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9.]+) ")


class BeadsCache:
    """Rows per database, reloaded after *ttl* seconds; a failed load is never cached."""

    def __init__(self, load, *, ttl=CACHE_SECONDS, clock=time.monotonic):
        self.load, self.ttl, self.clock = load, ttl, clock
        self._rows, self._lock = {}, threading.Lock()

    def rows(self, database):
        now = self.clock()
        with self._lock:
            cached = self._rows.get(database)
            if cached and now - cached[0] < self.ttl:
                return cached[1]
        rows = self.load(database)
        with self._lock:
            self._rows[database] = (now, rows)
        return rows

    def clear(self):
        with self._lock:
            self._rows.clear()


def enroll_hint(repo, database=None):
    """How the owner enrolls *repo*: the bin/beads-enroll command to run in a clone and the
    .fleet.json `beads` key. The prefix is a guess from the repository name; None when
    beads-enroll would refuse that name."""
    name = repo.split("/", 1)[1]
    prefix = name if ENROLL_PREFIX.fullmatch(name) else None
    guessed = prefix.replace("-", "_") if prefix else None
    database = database or guessed
    command = None
    if prefix:
        command = f"beads-enroll {prefix}" + (f" --database {database}" if database != guessed else "")
    valid = database and project.BEADS_DATABASE.fullmatch(database)
    return {"prefix": prefix, "database": database if valid else None, "command": command,
            "fleet_json": {"beads": {"database": database}} if valid else None}


def ticket_links(threads, contacts):
    """{bead id: {thread_id, contact, state}} for the newest scanner run of each repo bead.

    *threads* are one repository's ticket threads, newest first; a repo bead's run is
    titled "<bead id> <title>" (vapula.tickets.sync). *contact* is the agent whose
    list shows the thread, or None when no agent lists that tier.
    """
    links = {}
    for row in threads:
        found = TICKET_BEAD.match(row.get("title") or "")
        if row.get("issue") is not None or not found or found.group(1) in links:
            continue
        listing = [c for c in contacts if row.get("tier") in tickets.ticket_tiers(c)]
        listing.sort(key=lambda c: bool(getattr(c, "archived", False)))
        links[found.group(1)] = {"thread_id": row["id"], "contact": listing[0].id if listing else None,
                                 "state": row.get("state")}
    return links


def _parent(row):
    if isinstance(row.get("parent"), str) and row["parent"]:
        return row["parent"]
    for dep in row.get("dependencies") or []:
        if isinstance(dep, dict) and (dep.get("type") or dep.get("dependency_type")) == "parent-child":
            other = dep.get("depends_on_id") or dep.get("id")
            if other and other != row.get("id"):
                return other
    return None


def _labels(row):
    return [label for label in row.get("labels") or [] if isinstance(label, str)]


def _bead_state(row, labels, metadata, rows):
    status = row.get("status")
    if row.get("issue_type") == "epic":
        return "epic"
    if status == "closed":
        return "done"
    if server_beads.FAILED_LABEL in labels:
        return "failed"
    if server_beads.HUMAN_LABEL in labels:
        return "needs-owner"
    if status == "in_progress":
        return "usage-wait" if metadata.get(USAGE_WAIT_UNTIL) else "in-progress"
    if status == "deferred":
        return "deferred"
    if status == "blocked" or server_beads.WAITING_LABEL in labels:
        return "blocked"
    if any((rows.get(other) or {}).get("status") != "closed" for other in server_beads.blockers_of(row)):
        return "blocked"  # a blocker outside this database's list counts as open
    return "ready"


def _epic_state(items):
    work = [item for item in items if item["state"] != "epic"]
    open_work = [item for item in work if item["state"] not in ("done", "needs-owner", "failed")]
    if not open_work:
        return "finished", None
    waits = sorted(item["usage_wait_until"] for item in open_work if item["state"] == "usage-wait")
    if any(item["state"] == "in-progress" for item in open_work):
        return "running", None
    if waits:
        return "usage-wait", waits[0]
    if any(item["agent"] or item["team"] for item in items):
        return "queued", None
    return "not-started", None


def repo_view(rows, tickets=None):
    """What the Projects page draws for one database's *rows* (`bd list --all --json`).

    Every open epic that has no epic above it is a project lane; its descendants (to
    server_beads.PIN_DEPTH levels) are its beads. Beads under no epic belong to no
    project and are left out. ValueError when *rows* is not a list of beads.
    """
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                         for row in rows):
        raise ValueError("bd list did not return beads")
    tickets = tickets or {}
    by_id = {row["id"]: row for row in rows}
    children = {}
    for row in rows:
        parent = _parent(row)
        if parent in by_id and parent != row["id"]:
            children.setdefault(parent, []).append(row["id"])

    def top_epic(row):
        return (row.get("issue_type") == "epic" and row.get("status") != "closed"
                and _parent(row) not in by_id)

    beads, epics = [], []
    for epic in sorted((row for row in rows if top_epic(row)), key=lambda row: row["id"]):
        lane, seen = [], set()
        stack = [(epic["id"], 0, None, None)]  # id, depth, inherited agent, inherited team
        while stack:
            bead_id, depth, agent, team = stack.pop(0)
            if bead_id in seen or depth > server_beads.PIN_DEPTH:
                continue
            seen.add(bead_id)
            row = by_id[bead_id]
            labels, metadata = _labels(row), row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            own_agent, own_team = server_beads.agent_label(labels), server_beads.team_label(labels)
            if own_agent or own_team:
                agent, team = own_agent, own_team
            lane.append({
                "id": bead_id, "title": row.get("title") or "", "status": row.get("status"),
                "issue_type": row.get("issue_type"), "priority": row.get("priority"),
                "assignee": row.get("assignee"), "labels": labels,
                "parent": _parent(row) if bead_id != epic["id"] else None, "epic": epic["id"],
                "depends_on": [other for other in server_beads.blockers_of(row) if other in by_id],
                "agent": agent, "team": team,
                "state": _bead_state(row, labels, metadata, by_id),
                "assumed": ASSUMED_LABEL in labels,
                "usage_wait_until": metadata.get(USAGE_WAIT_UNTIL) or None,
                "usage_wait_provider": metadata.get(USAGE_WAIT_PROVIDER) or None,
                "ticket": tickets.get(bead_id),
            })
            stack += [(child, depth + 1, agent, team) for child in sorted(children.get(bead_id, ()))]
        known = {item["id"] for item in lane}
        for item in lane:
            item["depends_on"] = [other for other in item["depends_on"] if other in known]
        state, wait = _epic_state(lane)
        work = [item for item in lane if item["state"] != "epic"]
        epics.append({"id": epic["id"], "title": epic.get("title") or "", "priority": epic.get("priority"),
                      "agent": lane[0]["agent"], "team": lane[0]["team"], "state": state,
                      "usage_wait_until": wait,
                      "agents": sorted({item["agent"] for item in lane if item["agent"]}),
                      "counts": {"total": len(work),
                                 "done": sum(item["state"] == "done" for item in work),
                                 "in_progress": sum(item["state"] in ("in-progress", "usage-wait") for item in work),
                                 "needs_owner": sum(item["state"] in ("needs-owner", "failed") for item in work)}})
        beads += lane
    rank = lambda item: (not isinstance(item.get("priority"), int), item.get("priority") or 0, item["id"])
    waits = sorted(epic["usage_wait_until"] for epic in epics if epic["state"] == "usage-wait")
    states = {epic["state"] for epic in epics}
    return {
        "state": next((state for state in RUN_STATES if state in states), "empty"),
        "usage_wait_until": waits[0] if "running" not in states and waits else None,
        "epics": epics, "beads": beads,
        "agents": sorted({agent for epic in epics for agent in epic["agents"]}),
        "needs_owner": sorted((item for item in beads if item["state"] in ("needs-owner", "failed")), key=rank),
        "assumptions": sorted((item for item in beads if item["assumed"]), key=rank),
    }
