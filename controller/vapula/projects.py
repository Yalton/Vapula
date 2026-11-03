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
RELEASED_BRANCH = "fleet_released_branch"  # where the scanner pushed a held bead's work
# How an epic's run state ranks when the page sums several epics into one. needs-owner:
# nothing left the agent can do, but beads wait on the owner; never shown as finished.
RUN_STATES = ("running", "usage-wait", "queued", "not-started", "needs-owner", "held", "finished")
ENROLL_PREFIX = re.compile(r"^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$")  # bin/beads-enroll's PREFIX rule
TICKET_BEAD = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9.]+) ")


class BeadsCache:
    """Checked rows per database, reloaded after *ttl* seconds.

    A failure (bd error, outage, rows that are not beads) is kept for the ttl too, and
    each database loads under its own lock, so a stalled beads server is asked once per
    ttl however many pages poll it, and one database's stall never holds up another.
    """

    def __init__(self, load, *, ttl=CACHE_SECONDS, clock=time.monotonic):
        self.load, self.ttl, self.clock = load, ttl, clock
        self._entries, self._locks, self._lock = {}, {}, threading.Lock()

    def rows(self, database):
        with self._lock:
            loading = self._locks.setdefault(database, threading.Lock())
        with loading:
            now = self.clock()
            cached = self._entries.get(database)
            if cached is None or now - cached[0] >= self.ttl:
                try:
                    cached = (now, check_rows(self.load(database)), None)
                except Exception as exc:  # noqa: BLE001 - re-raised to every caller until the ttl ends
                    cached = (now, None, exc)
                self._entries[database] = cached
        if cached[2] is not None:
            raise cached[2]
        return cached[1]

    def forget(self, database):
        """Drop *database*'s entry: the next read loads it again (after Vapula wrote to it)."""
        with self._lock:
            self._entries.pop(database, None)


def check_rows(rows):
    """*rows* when they are a list of beads, else ValueError."""
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                         for row in rows):
        raise ValueError("bd list did not return beads")
    return rows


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
        return "done" if status == "closed" else "epic"
    if status == "closed":
        return "done"
    if server_beads.HELD_LABEL in labels:
        return "held"  # taken back by the owner; the fleet hands it back with its work saved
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
    work = [item for item in items if item["issue_type"] != "epic"]
    open_work = [item for item in work if item["state"] not in ("done", "needs-owner", "failed", "held")]
    if not open_work:
        if any(item["state"] in ("needs-owner", "failed") for item in work):
            return "needs-owner", None
        return ("held" if any(item["state"] == "held" for item in work) else "finished"), None
    waits = sorted(item["usage_wait_until"] for item in open_work if item["state"] == "usage-wait")
    if any(item["state"] == "in-progress" for item in open_work):
        return "running", None
    if waits:
        return "usage-wait", waits[0]
    if any(item["agent"] or item["team"] for item in items):
        return "queued", None
    return "not-started", None


def _ancestors(by_id):
    """{bead id: its ancestors nearest first}. A parent chain that loops stops at the loop:
    a bead on the loop has no ancestors, one below it stops at the first loop bead."""
    parents = {bead_id: parent for bead_id, row in by_id.items()
               if (parent := _parent(row)) in by_id and parent != bead_id}
    looped = set()
    for bead_id in parents:
        seen, here = set(), bead_id
        while here in parents and here not in seen:
            seen.add(here)
            here = parents[here]
        if here == bead_id:
            looped.add(bead_id)
    chains = {}
    for bead_id in by_id:
        chain, here = [], bead_id
        while here not in looped and here in parents and parents[here] not in chain:
            here = parents[here]
            chain.append(here)
        chains[bead_id] = chain
    return chains


def repo_view(rows, tickets=None):
    """What the Projects page draws for one database's *rows* (`bd list --all --json`).

    Each bead belongs to the lane of its highest open epic, closed epics in between
    skipped, however deep it is nested; an open epic with none above it is a lane. An
    open bead with no open epic above it, but a closed one, belongs to the lane of its
    highest closed epic (marked closed), so it is never hidden. Beads under no epic belong
    to no project and are left out, as is closed work under no open epic.
    ValueError when *rows* is not a list of beads.
    """
    check_rows(rows)
    tickets = tickets or {}
    by_id = {row["id"]: row for row in rows}
    chains = _ancestors(by_id)
    is_epic = lambda bead_id: by_id[bead_id].get("issue_type") == "epic"
    is_open = lambda bead_id: by_id[bead_id].get("status") != "closed"
    lane_of = {}
    for bead_id, chain in chains.items():
        line = [bead_id, *chain]  # nearest first
        open_epics = [other for other in line if is_epic(other) and is_open(other)]
        if open_epics:
            lane_of[bead_id] = open_epics[-1]
        elif is_open(bead_id) and not is_epic(bead_id) and any(is_epic(other) for other in chain):
            lane_of[bead_id] = [other for other in chain if is_epic(other)][-1]
    for top in set(lane_of.values()):
        lane_of[top] = top  # a closed lane top is its own lane's header
    beads, epics = [], []
    for top in sorted(set(lane_of.values())):
        members = [bead_id for bead_id, lane in lane_of.items() if lane == top]
        depth = lambda bead_id: 0 if bead_id == top else (chains[bead_id].index(top) + 1
                                                         if top in chains[bead_id] else len(chains[bead_id]))
        members.sort(key=lambda bead_id: (depth(bead_id), bead_id))
        lane = []
        for bead_id in members:
            row = by_id[bead_id]
            labels = _labels(row)
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            agent = team = None
            for other in [bead_id, *chains[bead_id]]:  # the nearest mark, as server_beads.handoff_mark
                found = _labels(by_id[other])
                agent, team = server_beads.agent_label(found), server_beads.team_label(found)
                if agent or team:
                    break
            wait = metadata.get(USAGE_WAIT_UNTIL)
            lane.append({
                "id": bead_id, "title": row.get("title") or "", "status": row.get("status"),
                "issue_type": row.get("issue_type"), "priority": row.get("priority"),
                "assignee": row.get("assignee"), "labels": labels,
                "parent": _parent(row) if bead_id != top else None, "epic": top,
                "depends_on": [], "agent": agent, "team": team,
                "state": _bead_state(row, labels, metadata, by_id),
                "assumed": ASSUMED_LABEL in labels,
                "usage_wait_until": str(wait) if wait else None,
                "usage_wait_provider": str(metadata.get(USAGE_WAIT_PROVIDER) or "") or None,
                "released_branch": str(metadata.get(RELEASED_BRANCH) or "") or None,
                "ticket": tickets.get(bead_id),
            })
        known = set(members)
        for item in lane:
            item["depends_on"] = [other for other in server_beads.blockers_of(by_id[item["id"]]) if other in known]
        state, wait = _epic_state(lane)
        work = [item for item in lane if item["issue_type"] != "epic"]
        head = by_id[top]
        epics.append({"id": top, "title": head.get("title") or "", "priority": head.get("priority"),
                      "closed": not is_open(top), "agent": lane[0]["agent"], "team": lane[0]["team"],
                      "state": state, "usage_wait_until": wait,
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


# -- starting a project from existing epics (slice C) -------------------------------------
# Vapula writes the labels the scanner obeys; the bead history shows the web UI did it.
ACTOR = "vapula"
EPIC_LIMIT = 50
USAGE_LABELS = {"on": ([server_beads.PAST_GATE_LABEL], [server_beads.GATED_LABEL]),
                "off": ([server_beads.GATED_LABEL], [server_beads.PAST_GATE_LABEL]),
                "inherit": ([], [server_beads.PAST_GATE_LABEL, server_beads.GATED_LABEL])}


class StartRefused(ValueError):
    """A project start the owner must change: *field* names what to fix."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field, self.message = field, message


def check_agent(settings, agent_id):
    """The settings agent *agent_id* when it can work pinned beads: it exists and is not
    archived. The scanner runs a pin on any such agent's engine, tickets mode or not."""
    agent = settings.agent(agent_id) if isinstance(agent_id, str) and agent_id else None
    if agent is None:
        raise StartRefused("agent", f"No agent {agent_id!r} in the fleet settings.")
    if agent.archived:
        raise StartRefused("agent", f"Agent {agent_id} is archived; restore it or choose another.")
    return agent


def check_epics(view, epics):
    """*epics* when each is an open top-level epic (a lane) of *view* that no team holds."""
    if not isinstance(epics, list):
        raise StartRefused("epics", "epics must be a list of epic ids.")
    if not epics:
        raise StartRefused("epics", "Choose at least one epic.")
    if len(epics) > EPIC_LIMIT:
        raise StartRefused("epics", f"A project holds at most {EPIC_LIMIT} epics.")
    lanes = {epic["id"]: epic for epic in view["epics"] if not epic["closed"]}
    seen = set()
    for epic in epics:
        if not isinstance(epic, str) or not epic:
            raise StartRefused("epics", "Each epic must be an epic id.")
        if epic in seen:
            raise StartRefused("epics", f"{epic} is listed twice.")
        seen.add(epic)
        lane = lanes.get(epic)
        if lane is None:
            raise StartRefused("epics", f"{epic} is not an open epic at the top of this repository's beads.")
        if lane["team"]:
            raise StartRefused("epics", f"{epic} is handed to team {lane['team']}; remove its team: label first.")
    return epics


def other_pins(view, epics, agent_id):
    """Beads under *epics* that carry their own pin to another agent or a team: kept as the
    owner set them, and listed so the start screen can say so. A bead's own labels count,
    not the mark it inherits: one that names the epic's old agent keeps running there."""
    found = []
    for item in view["beads"]:
        if item["epic"] not in epics or item["id"] == item["epic"]:
            continue
        agent, team = server_beads.agent_label(item["labels"]), server_beads.team_label(item["labels"])
        if team or (agent and agent != agent_id):
            found.append({"id": item["id"], "epic": item["epic"], "agent": agent, "team": team})
    return found


def epic_pins(view, epics, agent_id):
    """[{epic, agent}] for each of *epics* pinned to an agent other than *agent_id*: a
    start takes these over only when the owner agrees."""
    return [{"epic": epic["id"], "agent": epic["agent"]} for epic in view["epics"]
            if epic["id"] in epics and epic["agent"] and epic["agent"] != agent_id]


def _first(rows):
    if isinstance(rows, list):
        return rows[0] if rows and isinstance(rows[0], dict) else None
    return rows if isinstance(rows, dict) else None


def _failure(exc):
    stderr = (getattr(exc, "stderr", None) or "").strip()
    text = f"bd failed: {stderr.splitlines()[-1]}" if stderr else (str(exc) or type(exc).__name__)
    return text[:300]


def _each_epic(database, epics, write):
    """Run *write(epic, run, read)* for every epic with one attachment to *database*.
    Every epic is tried; returns [{epic, error}] for the ones that failed."""
    try:
        run, read = server_beads.attached(database)
    except Exception as exc:  # noqa: BLE001 - recorded on the project and shown
        return [{"epic": epic, "error": _failure(exc)} for epic in epics]
    failed = []
    for epic in epics:
        try:
            write(epic, run, read)
        except StartRefused as exc:
            failed.append({"epic": epic, "error": exc.message})
        except Exception as exc:  # noqa: BLE001 - recorded on the project and shown; the rest still written
            failed.append({"epic": epic, "error": _failure(exc)})
    return failed


def _update(run, epic, add, drop):
    if add or drop:
        args = ["update", epic]
        for label in add:
            args += ["--add-label", label]
        for label in drop:
            args += ["--remove-label", label]
        run(args, actor=ACTOR)


NO_MARK = {"replace": None, "agent": False, "usage": None, "pin": None}


def apply_labels(database, epics, agent_id, past_gate, marks):
    """Put agent:<agent_id> and the usage override for *past_gate* on each epic, as Vapula.

    *marks* is the project's per-epic record ({epic: {replace, agent, usage}}): the one
    pin the owner agreed to take over at start, and which labels Vapula itself added.
    Idempotent: each epic is read fresh and only the difference is written, so a retry
    after a partial failure writes what is missing. An epic pinned to any other agent
    fails; beads under the epics keep their own pins.
    {"failed": [{epic, error}], "replaced": [{epic, agent}], "wrote": {epic: {agent, usage}}}
    with wrote the updated record for each epic written.
    """
    add_usage, drop_usage = USAGE_LABELS[past_gate]
    pin = f"{server_beads.AGENT_LABEL}{agent_id}"
    replaced, wrote = [], {}

    def write(epic, run, read):
        mark = marks.get(epic) or NO_MARK
        record = _first(read(["show", epic]))
        if record is None:
            raise StartRefused("epics", f"{epic} was not found")
        if record.get("status") == "closed":
            raise StartRefused("epics", f"{epic} is closed")
        labels = _labels(record)
        team = server_beads.team_label(labels)
        if team:
            raise StartRefused("epics", f"{epic} is handed to team {team}")
        others = [label for label in labels if label.startswith(server_beads.AGENT_LABEL) and label != pin]
        agreed = {f"{server_beads.AGENT_LABEL}{agent}" for agent in (mark["replace"] or "").split()}
        if others and (len(others) > 1 or others[0] not in agreed):
            names = ", ".join(label[len(server_beads.AGENT_LABEL):] for label in others)
            raise StartRefused("epics", f"{epic} is pinned to agent {names}")
        add = [label for label in [pin, *add_usage] if label not in labels]
        drop = others + [label for label in drop_usage if label in labels]
        _update(run, epic, add, drop)
        usage = None if mark["usage"] in drop else mark["usage"]
        usage = next((label for label in add_usage if label in add), usage)
        ours = bool(mark["agent"] or pin in add)
        wrote[epic] = {"agent": ours, "usage": usage, "pin": agent_id if ours else None}
        replaced.extend({"epic": epic, "agent": label[len(server_beads.AGENT_LABEL):]} for label in others)

    failed = _each_epic(database, epics, write)
    return {"failed": failed, "replaced": replaced, "wrote": wrote}


def remove_labels(database, epics, agent_id, marks):
    """Take a cancelled project's labels off its epics, as Vapula: only the ones *marks*
    says Vapula added (its pin: of the agent the record names, which after a hand-off that
    did not reach the epic is the old one), each only while still there; a missing epic is skipped.
    {"failed": [{epic, error}], "wrote": {epic: {agent, usage}}}."""
    pin = f"{server_beads.AGENT_LABEL}{agent_id}"
    wrote = {}

    def write(epic, run, read):
        mark = marks.get(epic) or NO_MARK
        record = _first(read(["show", epic]))
        if record is not None:
            labels = _labels(record)
            written = f"{server_beads.AGENT_LABEL}{mark['pin']}" if mark.get("pin") else pin
            ours = ([written] if mark["agent"] else []) + ([mark["usage"]] if mark["usage"] else [])
            _update(run, epic, [], [label for label in ours if label in labels])
        wrote[epic] = {"agent": False, "usage": None, "pin": None}

    return {"failed": _each_epic(database, epics, write), "wrote": wrote}


def _open_work(view, epics):
    return [item for item in view["beads"]
            if item["epic"] in epics and item["issue_type"] != "epic" and item["status"] != "closed"]


def hold_targets(view, epics, agent_id, previous=()):
    """Open work under *epics* that runs on the project's agent *agent_id* (its nearest
    pin), or inherits an epic pin of an agent the project was handed off from (*previous*:
    a hand-off whose write did not reach that epic): what a release holds. Beads with their
    own pin elsewhere, epics and closed work are left; so is everything under an epic the
    project's pin never reached."""
    return [item["id"] for item in _open_work(view, epics) if not item["team"] and (
        item["agent"] == agent_id
        or (item["agent"] in previous and not server_beads.agent_label(item["labels"])))]


def held_under(view, epics):
    """Open work under *epics* labelled fleet:held: what a start or hand-off gives back."""
    return [item["id"] for item in _open_work(view, epics) if server_beads.HELD_LABEL in item["labels"]]


def unhold_beads(database, bead_ids):
    """Take fleet:held off each of *bead_ids*, as Vapula; [{epic: bead id, error}] for failures."""
    def write(bead_id, run, read):
        record = _first(read(["show", bead_id]))
        if record is not None and server_beads.HELD_LABEL in _labels(record):
            _update(run, bead_id, [], [server_beads.HELD_LABEL])

    return _each_epic(database, bead_ids, write) if bead_ids else []


def hold_beads(database, bead_ids):
    """Label each of *bead_ids* fleet:held, as Vapula: the fleet stops it and hands it
    back with its work pushed to a branch, and claims it no more. Closed beads and beads
    already held are skipped. Returns [{epic: bead id, error}] for the ones that failed."""
    def write(bead_id, run, read):
        record = _first(read(["show", bead_id]))
        if record is None or record.get("status") == "closed":
            return
        if server_beads.HELD_LABEL not in _labels(record):
            _update(run, bead_id, [server_beads.HELD_LABEL], [])

    return _each_epic(database, bead_ids, write) if bead_ids else []


def project_view(view, epics):
    """*view* (repo_view) narrowed to a project's *epics*, its run state summed again.
    missing: project epics that are no lane now (closed with nothing open under them, or gone)."""
    lanes = [epic for epic in view["epics"] if epic["id"] in epics]
    ids = {epic["id"] for epic in lanes}
    beads = [item for item in view["beads"] if item["epic"] in ids]
    states = {epic["state"] for epic in lanes}
    waits = sorted(epic["usage_wait_until"] for epic in lanes if epic["state"] == "usage-wait")
    return {"state": next((state for state in RUN_STATES if state in states), "empty"),
            "usage_wait_until": waits[0] if "running" not in states and waits else None,
            "epics": lanes, "beads": beads,
            "agents": sorted({agent for epic in lanes for agent in epic["agents"]}),
            "needs_owner": [item for item in view["needs_owner"] if item["epic"] in ids],
            "assumptions": [item for item in view["assumptions"] if item["epic"] in ids],
            "missing": [epic for epic in epics if epic not in ids]}
