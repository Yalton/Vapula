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

from fleet import project, server_beads, sibling_order
from vapula import tickets

CACHE_SECONDS = 15  # the page polls; one bd list per database per this long
ASSUMED_LABEL = "assumed"  # agent-fleet-scan.ASSUMED_LABEL: went ahead on recorded assumptions
USAGE_WAIT_UNTIL = "fleet_usage_wait_until"  # source-bead metadata the scanner sets while paused
USAGE_WAIT_PROVIDER = "fleet_usage_wait_provider"
RELEASED_BRANCH = "fleet_released_branch"  # where the scanner pushed a held bead's work
PHASE = "fleet_phase"  # agent-fleet-scan.SOURCE_PHASE_KEY: the queue phase, review step after a colon
PHASE_AT = "fleet_phase_at"
WAIT = "fleet_wait"  # agent-fleet-scan.SOURCE_WAIT_KEY: why a due publication review has not started
# agent-fleet-scan.SOURCE_PR_KEYS: the bead's pull request, its state and merge time (vap-iriw).
PULL, PULL_URL, PULL_STATE, PULL_MERGED_AT = "fleet_pr", "fleet_pr_url", "fleet_pr_state", "fleet_pr_merged_at"
PULL_STATES = ("open", "merged", "closed")


def _pull(row, metadata):
    """The bead's pull request as the page shows it, or None. An open one whose bead waits on
    checks is "ci"; a recorded "open" on a bead no longer claimed is only a link, since the
    scanner may not have seen what became of it."""
    number, url = str(metadata.get(PULL) or ""), str(metadata.get(PULL_URL) or "")
    if not number.isdigit() or not url.startswith(("https://", "http://")):
        return None
    state = str(metadata.get(PULL_STATE) or "")
    state = state if state in PULL_STATES else None
    if state == "open":
        if row.get("status") != "in_progress":
            state = None
        elif str(metadata.get(PHASE) or "") == "awaiting-ci":
            state = "ci"
    merged_at = str(metadata.get(PULL_MERGED_AT) or "") or None
    return {"number": int(number), "url": url, "state": state,
            "merged_at": merged_at if state == "merged" else None}
# How an epic's run state ranks when the page sums several epics into one. needs-owner:
# nothing left the agent can do, but beads wait on the owner; never shown as finished.
# between-runs (vap-86bm): a bead is claimed (in_progress) but no worker of it is live now, such as
# after its builder and reviewer finished and before the scanner verifies and publishes it. "running"
# means a worker session is live.
RUN_STATES = ("running", "between-runs", "usage-wait", "queued", "not-started", "needs-owner", "held", "finished")
ENROLL_PREFIX = re.compile(r"^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$")  # bin/beads-enroll's PREFIX rule
TICKET_BEAD = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*-[A-Za-z0-9.]+) ")


NEEDS_OWNER_NOTE = "The agent found no safe assumption and needs the owner:"
OWNER_QUESTION_CHARS = 4000


def owner_question(notes):
    """The agent's latest needs-owner question in a bead's *notes*, or "" (vap-kwlc)."""
    notes = notes if isinstance(notes, str) else ""
    at = notes.rfind(NEEDS_OWNER_NOTE)
    if at < 0:
        return ""
    text = notes[at + len(NEEDS_OWNER_NOTE):].strip()
    # The scanner ends the note with how to answer; the thread shows its own way.
    hint = text.rfind("\n\nAnswer in the bead")
    text = (text[:hint] if hint >= 0 else text).strip()
    return text if len(text) <= OWNER_QUESTION_CHARS else text[:OWNER_QUESTION_CHARS].rstrip() + "\n[cut; read the bead for the rest]"


def waiting_ticket_bead(title, rows):
    """(bead id, question) when the ticket thread titled *title* is for a bead in *rows*
    that waits on the owner (needs-owner), else None."""
    match = TICKET_BEAD.match(title or "")
    if not match:
        return None
    row = next((item for item in rows if item.get("id") == match.group(1)), None)
    if row is None:
        return None
    labels = _labels(row)
    by_id = {item["id"]: item for item in rows}
    if _bead_state(row, labels, row.get("metadata") or {}, by_id) != "needs-owner":
        return None
    return row["id"], owner_question(row.get("notes"))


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
        """Reload *database* on its next read: a write just changed it."""
        with self._lock:
            self._entries.pop(database, None)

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
    """{bead id: {thread_id, contact, state, live}} for the newest scanner run of each repo bead
    that worked on it (a reviewer's run only when there is no other), and *live*: the newest
    run of it whose worker is live now, reviewer included, as {thread_id, contact}, or None.

    *threads* are one repository's ticket threads, newest first; a repo bead's run is
    titled "<bead id> <title>", a reviewer's "<bead id> Review: <title>" (vapula.tickets.sync).
    *contact* is the agent whose list shows the thread, or None when no agent lists that tier.
    """
    work, review, live = {}, {}, {}
    for row in threads:
        title = row.get("title") or ""
        found = TICKET_BEAD.match(title)
        if row.get("issue") is not None or not found:
            continue
        bead_id = found.group(1)
        link = {"thread_id": row["id"], "contact": tickets.ticket_contact(row, contacts), "state": row.get("state")}
        reviewer = title[found.end():].startswith(tickets.REVIEW_TITLE)
        (review if reviewer else work).setdefault(bead_id, link)
        if row.get("state") == "running":
            live.setdefault(bead_id, {"thread_id": link["thread_id"], "contact": link["contact"]})
    return {bead_id: {**(work.get(bead_id) or review[bead_id]), "live": live.get(bead_id)}
            for bead_id in {*work, *review}}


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


def _open_blockers(row, rows):
    """*row*'s blockers that are not closed; one outside this database's list counts as open."""
    return [other for other in server_beads.blockers_of(row) if (rows.get(other) or {}).get("status") != "closed"]


def _inherited_blockers(chain, rows):
    """(ancestor, its open blockers) for the nearest open ancestor in *chain* that is blocked, or None.

    bd ready keeps every bead under a blocked epic blocked (vap-aab2), so the page does too.
    """
    for other in chain:
        row = rows.get(other) or {}
        if row.get("status") != "closed" and (found := _open_blockers(row, rows)):
            return other, found
    return None


def _bead_state(row, labels, metadata, rows, chain=()):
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
    if _open_blockers(row, rows) or _inherited_blockers(chain, rows):
        return "blocked"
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
    if any(item["state"] == "between-runs" for item in open_work):
        return "between-runs", None
    if waits:
        return "usage-wait", waits[0]
    if any(item["agent"] or item["team"] for item in items):
        return "queued", None
    return "not-started", None


def _lane_order(tops, by_id):
    """Lane tops with each epic after every epic that blocks it, then by priority, created_at and id."""
    tops = set(tops)
    def key(bead_id):
        row = by_id[bead_id]
        priority = row.get("priority")
        return (not isinstance(priority, int), priority if isinstance(priority, int) else 0,
                str(row.get("created_at") or ""), bead_id)
    after = {top: {other for other in server_beads.blockers_of(by_id[top]) if other in tops and other != top}
             for top in tops}
    order = []
    while after:
        free = [top for top, blockers in after.items() if not blockers]
        # A blocking loop has no free top: take the first by the tie-break so every lane is shown.
        nxt = min(free or after, key=key)
        order.append(nxt)
        del after[nxt]
        for blockers in after.values():
            blockers.discard(nxt)
    return order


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
    highest closed epic (marked closed), so it is never hidden; a deferred one shows
    under finished. Beads under no epic belong
    to no project and are left out. Closed work under no open epic is drawn apart, in
    `finished`: a lane per highest closed epic, so a project that ended still shows what
    it did (vap-kik1). `totals` counts every bead under an epic by status, and
    `complete` says the repository has epics and none is open.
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
        elif (by_id[bead_id].get("status") not in ("closed", "deferred") and not is_epic(bead_id)
              and any(is_epic(other) for other in chain)):  # deferred work shows under finished
            lane_of[bead_id] = [other for other in chain if is_epic(other)][-1]
    for top in set(lane_of.values()):
        lane_of[top] = top  # a closed lane top is its own lane's header
    finished_of = {}
    for bead_id, chain in chains.items():
        line = [bead_id, *chain]
        if bead_id not in lane_of and any(is_epic(other) for other in line):
            finished_of[bead_id] = [other for other in line if is_epic(other)][-1]
    beads, epics = [], []
    for top in _lane_order(set(lane_of.values()), by_id):
        lane, epic = _lane(top, [bead_id for bead_id, lane in lane_of.items() if lane == top],
                           by_id, chains, tickets)
        epics.append(epic)
        beads += lane
    finished_beads, finished = [], []
    for top in _lane_order(set(finished_of.values()) - set(lane_of), by_id):
        lane, epic = _lane(top, [bead_id for bead_id, lane in finished_of.items() if lane == top],
                           by_id, chains, tickets)
        finished.append(epic)
        finished_beads += lane
    under_epic = {*lane_of, *finished_of}
    totals = {"closed": 0, "deferred": 0, "open": 0}
    for bead_id in under_epic:
        if by_id[bead_id].get("issue_type") == "epic":
            continue
        status = by_id[bead_id].get("status")
        totals["closed" if status == "closed" else "deferred" if status == "deferred" else "open"] += 1
    rank = lambda item: (not isinstance(item.get("priority"), int), item.get("priority") or 0, item["id"])
    waits = sorted(epic["usage_wait_until"] for epic in epics if epic["state"] == "usage-wait")
    states = {epic["state"] for epic in epics}
    complete = bool(epics or finished) and all(epic["closed"] for epic in epics)
    if complete and not epics:
        states = {"finished"}  # every epic finished: never "No open epics" (vap-kik1)
    return {
        "state": next((state for state in RUN_STATES if state in states), "empty"),
        "usage_wait_until": waits[0] if "running" not in states and waits else None,
        "epics": epics, "beads": beads,
        "finished": finished, "finished_beads": finished_beads, "totals": totals,
        "complete": complete,
        "agents": sorted({agent for epic in epics for agent in epic["agents"]}),
        "needs_owner": sorted((item for item in beads if item["state"] in ("needs-owner", "failed")), key=rank),
        "assumptions": sorted((item for item in beads if item["assumed"]), key=rank),
    }


def _lane(top, members, by_id, chains, tickets):
    """One lane: its beads, nearest the top first, and its epic's summary."""
    is_open = lambda bead_id: by_id[bead_id].get("status") != "closed"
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
        ticket = tickets.get(bead_id)
        state = _bead_state(row, labels, metadata, by_id, chains[bead_id])
        blocked_by, blocked_via = [], None
        if state == "blocked":
            blocked_by = _open_blockers(row, by_id)
            if not blocked_by and (inherited := _inherited_blockers(chains[bead_id], by_id)):
                blocked_via, blocked_by = inherited
        sibling_wait = None  # held at intake behind a sibling that changes the same file (vap-l64b)
        if (state == "blocked" and not blocked_by and server_beads.WAITING_LABEL in labels
                and metadata.get(server_beads.SIBLING_WAIT_KEY)):
            blocked_by = [str(metadata[server_beads.SIBLING_WAIT_KEY])]
            sibling_wait = sibling_order.reason(
                blocked_by[0], metadata.get(server_beads.SIBLING_WAIT_PATH_KEY) or "a file")
        live = bool(ticket and ticket.get("live"))
        if state == "in-progress" and not live:
            state = "between-runs"  # claimed, but no worker of it is live: never shown as running
        lane.append({
            "id": bead_id, "title": row.get("title") or "", "status": row.get("status"),
            "issue_type": row.get("issue_type"), "priority": row.get("priority"),
            "assignee": row.get("assignee"), "labels": labels,
            "parent": _parent(row) if bead_id != top else None, "epic": top,
            "depends_on": [], "agent": agent, "team": team,
            "state": state, "live": live,
            # What holds a blocked bead: its own open blockers, else those of the nearest blocked
            # epic above it, with that epic in blocked_via (vap-aab2).
            "blocked_by": blocked_by,
            "blocked_via": blocked_via,
            "assumed": ASSUMED_LABEL in labels,
            "usage_wait_until": str(wait) if wait else None,
            "usage_wait_provider": str(metadata.get(USAGE_WAIT_PROVIDER) or "") or None,
            "released_branch": str(metadata.get(RELEASED_BRANCH) or "") or None,
            # The scanner's last phase while claimed; stale once the bead is closed, held or back to open.
            "phase": str(metadata.get(PHASE) or "") or None if row.get("status") == "in_progress" else None,
            "phase_at": str(metadata.get(PHASE_AT) or "") or None if row.get("status") == "in_progress" else None,
            "wait": str(metadata.get(WAIT) or "") or None if row.get("status") == "in_progress" else sibling_wait,
            "pull": _pull(row, metadata),
            "ticket": ticket,
        })
    known = set(members)
    for item in lane:
        item["depends_on"] = [other for other in server_beads.blockers_of(by_id[item["id"]]) if other in known]
    state, wait = _epic_state(lane)
    work = [item for item in lane if item["issue_type"] != "epic"]
    head = by_id[top]
    head_meta = head.get("metadata") if isinstance(head.get("metadata"), dict) else {}
    return lane, {"id": top, "title": head.get("title") or "", "priority": head.get("priority"),
                  "closed": not is_open(top), "closed_at": head.get("closed_at") if not is_open(top) else None,
                  "close_reason": (head.get("close_reason") or None) if not is_open(top) else None,
                  "agent": lane[0]["agent"], "team": lane[0]["team"],
                  "state": state, "usage_wait_until": wait,
                  "agents": sorted({item["agent"] for item in lane if item["agent"]}),
                  # The journey walk before the epic closes (fleet/journey_walk.py, vap-c6o8).
                  "walk": ({"state": str(head_meta.get("fleet_walk_state") or "") or None,
                            "summary": str(head_meta.get("fleet_walk_summary") or "") or None}
                           if head_meta.get("fleet_walk_state") or head_meta.get("fleet_walk_summary") else None),
                  "counts": {"total": len(work),
                             "done": sum(item["state"] == "done" for item in work),
                             "in_progress": sum(item["state"] in ("in-progress", "between-runs", "usage-wait") for item in work),
                             "needs_owner": sum(item["state"] in ("needs-owner", "failed") for item in work)}}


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
            return  # finished: the fleet takes nothing under it, so it needs no labels (vap-kik1)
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


def hold_targets(view, epics, agent_id, previous=(), bead_pins=None):
    """Open work under *epics* that runs on the project's agent *agent_id* (its nearest
    pin), or inherits an epic pin of an agent the project was handed off from (*previous*:
    a hand-off whose write did not reach that epic), or carries a pin the owner gave it
    through the project (*bead_pins*: {bead id: agent}, while that pin is still on): what a
    release holds. Beads with their own pin elsewhere, epics and closed work are left; so
    is everything under an epic the project's pin never reached."""
    bead_pins = bead_pins or {}
    return [item["id"] for item in _open_work(view, epics) if not item["team"] and (
        item["agent"] == agent_id
        or (item["agent"] in previous and not server_beads.agent_label(item["labels"]))
        or (item["id"] in bead_pins and server_beads.agent_label(item["labels"]) == bead_pins[item["id"]]))]


def pin_bead(database, bead_id, agent_id):
    """Pin one open, unclaimed bead (not an epic) to *agent_id* as Vapula, or with *agent_id*
    None take its own agent: pin off so it follows its epic again. The bead is read fresh:
    StartRefused("bead") when it is gone, closed, running or claimed, an epic, handed to a
    team, or held. Its other agent: labels are replaced; the rest of its epic is untouched.
    A bead the fleet gave up on (fleet:failed) is tried again: its fleet:failed and human
    labels come off with the same write, and the fleet's next scan claims it afresh.
    A bead that only waits on the owner (human, no fleet:failed) given to an agent trades
    human for fleet:ask: its run first asks the owner what it needs (vap-kwlc).
    Returns (the agent id its own pin named before or None, whether it is retried)."""
    run, read = server_beads.attached(database)
    record = _first(read(["show", bead_id]))
    if record is None:
        raise StartRefused("bead", f"{bead_id} was not found.")
    labels = _labels(record)
    if record.get("issue_type") == "epic":
        raise StartRefused("bead", f"{bead_id} is an epic; assign the epic's whole project instead.")
    if record.get("status") == "closed":
        raise StartRefused("bead", f"{bead_id} is closed.")
    if record.get("status") == "in_progress" or record.get("assignee"):
        raise StartRefused("bead", f"{bead_id} is already being worked; it finishes on the agent it started on.")
    if server_beads.team_label(labels):
        raise StartRefused("bead", f"{bead_id} is handed to team {server_beads.team_label(labels)}.")
    if server_beads.HELD_LABEL in labels:
        raise StartRefused("bead", f"{bead_id} is handed back to you; remove {server_beads.HELD_LABEL} first.")
    pin = f"{server_beads.AGENT_LABEL}{agent_id}" if agent_id else None
    others = [label for label in labels if label.startswith(server_beads.AGENT_LABEL) and label != pin]
    add = [pin] if pin and pin not in labels else []
    retried = server_beads.FAILED_LABEL in labels
    if retried:
        others += [label for label in (server_beads.FAILED_LABEL, server_beads.HUMAN_LABEL) if label in labels]
    elif pin and server_beads.HUMAN_LABEL in labels:
        others.append(server_beads.HUMAN_LABEL)
        if server_beads.ASK_LABEL not in labels:
            add.append(server_beads.ASK_LABEL)
    _update(run, bead_id, add, others)
    # A failed bead could not be claimed before this write; any claim after it is the retry.
    if (add or others) and not retried:
        # The fleet may have claimed it between the read and the write: then it keeps the pin it ran on.
        after = _first(read(["show", bead_id]))
        if after is not None and (after.get("status") == "in_progress" or after.get("assignee")):
            _update(run, bead_id, others, add)
            raise StartRefused("bead", f"{bead_id} was claimed by the fleet just now; it finishes on the agent it started on.")
    return server_beads.agent_label(labels), retried


def own_agent(database, bead_id):
    """The agent the bead's own agent: label names now, or None; raises when bd fails."""
    _, read = server_beads.attached(database)
    record = _first(read(["show", bead_id]))
    return server_beads.agent_label(_labels(record)) if record else None


def unpin_beads(database, bead_pins):
    """Take each pin *bead_pins* ({bead id: agent}) records off its bead, as Vapula, only
    while that pin is still there: what a release does after holding the beads. A missing
    bead is skipped. Returns [{epic: bead id, error}] for the ones that failed."""
    def write(bead_id, run, read):
        record = _first(read(["show", bead_id]))
        pin = f"{server_beads.AGENT_LABEL}{bead_pins[bead_id]}"
        if record is not None and pin in _labels(record):
            _update(run, bead_id, [], [pin])

    return _each_epic(database, sorted(bead_pins), write) if bead_pins else []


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
    missing: project epics that are no lane now (closed with nothing open under them, or gone).
    A project whose every epic finished reads "finished", not "empty" (vap-kik1).
    complete: the project has epics, each is closed and none has open work left under it
    (vap-r1nq). The stored project still says "active" then, which only means it was not
    released; this is what says its work is done.
    """
    lanes = [epic for epic in view["epics"] if epic["id"] in epics]
    ids = {epic["id"] for epic in lanes}
    beads = [item for item in view["beads"] if item["epic"] in ids]
    states = {epic["state"] for epic in lanes}
    closed = {item["id"] for item in (*view["beads"], *view.get("finished_beads", ())) if item["status"] == "closed"}
    complete = bool(epics) and not lanes and all(epic in closed for epic in epics)
    if complete:
        states = {"finished"}
    waits = sorted(epic["usage_wait_until"] for epic in lanes if epic["state"] == "usage-wait")
    return {"state": next((state for state in RUN_STATES if state in states), "empty"),
            "usage_wait_until": waits[0] if "running" not in states and waits else None,
            "epics": lanes, "beads": beads, "complete": complete,
            "agents": sorted({agent for epic in lanes for agent in epic["agents"]}),
            "needs_owner": [item for item in view["needs_owner"] if item["epic"] in ids],
            "assumptions": [item for item in view["assumptions"] if item["epic"] in ids],
            "missing": [epic for epic in epics if epic not in ids]}


def serial_plan(rows, view, epics):
    """What a handoff plan says will run one after another (vap-ifxc): the open beads of the
    chosen *epics* that name one file and have no dependency between them, which bead intake
    holds one behind another (fleet/sibling_order.py, vap-l64b).

    *rows* are the bd rows *view* (repo_view) was built from; they carry the descriptions.
    Beads are grouped as the scanner groups siblings: by their nearest epic above, so a
    nested epic's beads are their own group. [{"epic", "path", "beads"}] by epic, then path.
    """
    by_id = {row["id"]: row for row in rows}
    chains = _ancestors(by_id)
    groups = {}
    for item in view["beads"]:
        if item["epic"] not in epics or item["issue_type"] == "epic" or item["status"] in ("closed", "deferred"):
            continue
        nearest = next((other for other in chains[item["id"]] if by_id[other].get("issue_type") == "epic"), None)
        if nearest:
            groups.setdefault(nearest, []).append(by_id[item["id"]])
    return [{"epic": epic, **entry} for epic in sorted(groups) for entry in sibling_order.unordered(groups[epic])]


# -- slice E2: a planned breakdown written as beads, by Vapula only. Every value comes from
# plan.validate_breakdown and reaches bd as --flag=value or stdin in an argument list: never a
# shell, and never a positional a leading dash could turn into a flag.
PLAN_REF_PREFIX = "vapula-project:"
DROPPED = "dropped in planning"
RELEASED_UNAPPROVED = "dropped: project released before its plan was approved"
WORKED_LABELS = (server_beads.FAILED_LABEL, server_beads.HUMAN_LABEL, server_beads.WAITING_LABEL,
                 server_beads.HELD_LABEL)


def plan_ref(project_id, key):
    return f"{PLAN_REF_PREFIX}{project_id}:{key}"


def _text_of(value):
    return (value or "").rstrip("\n") if isinstance(value, str) else ""


def _unclaimed(row):
    """Why *row* must not be closed by a revision, or "" when it never left the plan."""
    if row.get("status") != "open":
        return f"it is {row.get('status')}" + (" (claimed by the fleet)" if row.get("status") == "in_progress" else "")
    if row.get("assignee"):
        return f"it is claimed by {row['assignee']}"
    if row.get("started_at"):
        return "the fleet has started it before"
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    if metadata.get(RELEASED_BRANCH):
        return f"its work was pushed to {metadata[RELEASED_BRANCH]}"
    if metadata.get("ci_pull"):
        return f"it has pull request #{metadata['ci_pull']}"
    if metadata.get("candidate_branch"):
        return f"it has work on {metadata['candidate_branch']}"
    worked = [label for label in _labels(row) if label in WORKED_LABELS]
    if worked:
        return f"it is labelled {', '.join(worked)}"
    return ""


def _drop(run, rows, keyed, reason):
    """Close the beads of *keyed* ({key: id}) that never left the plan: children before
    epics, and an epic only once nothing under it stays open. ({closed ids}, [kept])."""
    closed, kept = [], []
    ids = set(keyed.values())
    order = sorted(keyed.items(), key=lambda item: rows.get(item[1], {}).get("issue_type") == "epic")
    for key, bead_id in order:
        row = rows.get(bead_id)
        if row is None or row.get("status") == "closed":
            continue
        why = _unclaimed(row)
        if not why and row.get("issue_type") == "epic":
            open_under = [other["id"] for other in rows.values()
                          if other.get("parent") == bead_id and other.get("status") != "closed"
                          and other["id"] not in closed]
            if open_under:
                why = "beads under it stay open: " + ", ".join(sorted(open_under)[:5])
        if why:
            kept.append({"key": key, "id": bead_id, "why": why, "epic": row.get("issue_type") == "epic"})
            continue
        run(["close", bead_id, "--reason", reason], actor=ACTOR)
        closed.append(bead_id)
        row["status"] = "closed"
    return closed, kept


def write_breakdown(database, project_id, breakdown, recorded, *, pending):
    """Write *breakdown* (validated) as beads for *project_id*, as Vapula.

    Idempotent: each bead is found by its recorded id or its external ref before anything
    is created, so a retry after a partial write never creates one twice. Changed fields
    are updated, blocking dependencies reconciled among the project's beads, and beads the
    project made that the breakdown dropped are closed "dropped in planning" when they never
    left the plan; any other is kept and reported. *pending*: every bead carries plan:pending.
    {"beads": {key: id}, "failed": [{epic: key, error}], "kept": [{key, id, why, epic}], "closed": [id],
     "epics": [epic ids: the breakdown's, then kept ones]}
    """
    try:
        run, read = server_beads.attached(database)
        listed = read(["list", "--all", "--limit", "0"])
    except Exception as exc:  # noqa: BLE001 - recorded on the project and shown
        return {"beads": dict(recorded), "failed": [{"epic": "*", "error": _failure(exc)}], "kept": [], "closed": [],
                "epics": []}
    rows = {row["id"]: row for row in listed if isinstance(row, dict) and row.get("id")}
    by_ref = {row["external_ref"]: row for row in rows.values()
              if isinstance(row.get("external_ref"), str) and row["external_ref"].startswith(PLAN_REF_PREFIX)}
    beads, failed = {}, []

    def found(key):
        return rows.get(recorded.get(key, "")) or by_ref.get(plan_ref(project_id, key))

    def ensure(item, *, epic, parent):
        key = item["key"]
        want = {"title": item["title"], "description": item["description"],
                "acceptance": item.get("acceptance", ""), "priority": item.get("priority", 2)}
        row = found(key)
        if row is None:
            args = ["create", f"--title={want['title']}", f"--type={'epic' if epic else 'task'}",
                    f"--priority={want['priority']}", "--external-ref", plan_ref(project_id, key),
                    "--no-inherit-labels", "--stdin", "--allow-empty-description", "--silent"]
            if parent:
                args.append(f"--parent={parent}")
            if want["acceptance"]:
                args.append(f"--acceptance={want['acceptance']}")
            if pending:
                args += ["--labels", server_beads.PLAN_PENDING_LABEL]
            bead_id = run(args, actor=ACTOR, stdin=want["description"]).strip()
            if not bead_id:
                raise RuntimeError("bd create returned no id")
            rows[bead_id] = {"id": bead_id, "status": "open", "issue_type": "epic" if epic else "task",
                             "parent": parent, "dependencies": [], "labels": []}
            return bead_id
        args, stdin = ["update", row["id"]], None
        if row.get("status") == "closed":
            args.append("--status=open")  # dropped in an earlier revision, planned again
        if _text_of(row.get("title")) != want["title"]:
            args.append(f"--title={want['title']}")
        if _text_of(row.get("description")) != want["description"]:
            args += ["--stdin", "--allow-empty-description"]
            stdin = want["description"]
        if not epic and _text_of(row.get("acceptance_criteria")) != want["acceptance"]:
            args.append(f"--acceptance={want['acceptance']}")
        if row.get("priority") != want["priority"]:
            args.append(f"--priority={want['priority']}")
        if (row.get("issue_type") == "epic") != epic:  # the key moved between an epic and a child
            args.append(f"--type={'epic' if epic else 'task'}")
        if (row.get("parent") or None) != parent:
            args.append(f"--parent={parent or ''}")  # empty: an epic has no parent
        if pending and server_beads.PLAN_PENDING_LABEL not in _labels(row):
            args += ["--add-label", server_beads.PLAN_PENDING_LABEL]
        if len(args) > 2:
            run(args, actor=ACTOR, stdin=stdin)
        row.update(issue_type="epic" if epic else "task", parent=parent)
        return row["id"]

    for epic in breakdown["epics"]:
        try:
            beads[epic["key"]] = ensure(epic, epic=True, parent=None)
        except Exception as exc:  # noqa: BLE001 - recorded; its children wait for it
            failed.append({"epic": epic["key"], "error": _failure(exc)})
            failed += [{"epic": child["key"], "error": f"its epic {epic['key']} was not written"}
                       for child in epic["children"]]
            continue
        for child in epic["children"]:
            try:
                beads[child["key"]] = ensure(child, epic=False, parent=beads[epic["key"]])
            except Exception as exc:  # noqa: BLE001 - recorded; the rest still written
                failed.append({"epic": child["key"], "error": _failure(exc)})
    ours = set(beads.values())
    for epic in breakdown["epics"]:
        for child in [{**epic, "depends_on": []}, *epic["children"]]:  # an epic blocks on nothing of the plan's
            bead_id = beads.get(child["key"])
            if bead_id is None:
                continue
            want = {beads[d] for d in child["depends_on"] if d in beads}
            have = {d for d in server_beads.blockers_of(rows.get(bead_id, {})) if d in ours}
            try:
                for dep in sorted(want - have):
                    run(["dep", "add", bead_id, dep], actor=ACTOR)
                for dep in sorted(have - want):
                    run(["dep", "remove", bead_id, dep], actor=ACTOR)
            except Exception as exc:  # noqa: BLE001 - recorded; a retry adds what is missing
                failed.append({"epic": child["key"], "error": f"dependencies: {_failure(exc)}"})
            if any(d not in beads for d in child["depends_on"]):
                failed.append({"epic": child["key"], "error": "a bead it depends on was not written"})
    desired = {item["key"] for epic in breakdown["epics"] for item in [epic, *epic["children"]]}
    gone = {key: bead_id for key, bead_id in recorded.items() if key not in desired}
    for ref, row in by_ref.items():  # made by a write whose record was lost
        key = ref[len(plan_ref(project_id, "")):] if ref.startswith(plan_ref(project_id, "")) else None
        if key and key not in desired and key not in gone:
            gone[key] = row["id"]
    closed, kept = [], []
    if not failed:  # never drop beads while the new plan is only half written
        try:
            closed, kept = _drop(run, rows, gone, DROPPED)
        except Exception as exc:  # noqa: BLE001 - recorded; a retry closes the rest
            failed.append({"epic": "*", "error": f"closing dropped beads: {_failure(exc)}"})
    else:
        kept = [{"key": key, "id": bead_id, "why": "not closed until the new plan is written",
                 "epic": rows.get(bead_id, {}).get("issue_type") == "epic"} for key, bead_id in gone.items()]
    beads.update({item["key"]: item["id"] for item in kept})
    epics = [beads[epic["key"]] for epic in breakdown["epics"] if epic["key"] in beads]
    epics += [item["id"] for item in kept if item["epic"] and item["id"] not in epics]
    return {"beads": beads, "failed": failed, "kept": kept, "closed": closed, "epics": epics}


def drop_plan_beads(database, project_id, beads, reason=RELEASED_UNAPPROVED):
    """Close a never-approved plan's beads that never left it: *beads* ({key: id}) and any
    bead carrying the project's external ref whose record a cut-off write lost. The rest are
    kept and reported. {"closed": [id], "kept": [{key, id, why}], "failed": [{epic, error}]}."""
    try:
        run, read = server_beads.attached(database)
        rows = {row["id"]: row for row in read(["list", "--all", "--limit", "0"])
                if isinstance(row, dict) and row.get("id")}
        keyed, prefix = dict(beads), plan_ref(project_id, "")
        for row in rows.values():
            ref = row.get("external_ref")
            if isinstance(ref, str) and ref.startswith(prefix) and row["id"] not in keyed.values():
                keyed[ref[len(prefix):]] = row["id"]
        closed, kept = _drop(run, rows, keyed, reason)
    except Exception as exc:  # noqa: BLE001 - recorded; a retry closes the rest
        return {"closed": [], "kept": [], "failed": [{"epic": "*", "error": _failure(exc)}]}
    return {"closed": closed, "kept": kept, "failed": []}


def clear_plan_pending(database, bead_ids):
    """Take plan:pending off each of *bead_ids*, as Vapula: the approved plan is the fleet's.
    [{epic: bead id, error}] for failures."""
    def write(bead_id, run, read):
        record = _first(read(["show", bead_id]))
        if record is not None and server_beads.PLAN_PENDING_LABEL in _labels(record):
            _update(run, bead_id, [], [server_beads.PLAN_PENDING_LABEL])

    return _each_epic(database, bead_ids, write) if bead_ids else []


# -- vap-acjf: plan:pending beads that no planning chat owns (review themes from
# fleet/review_mining.py). The owner approves one (plan:pending comes off and the fleet may
# take it) or dismisses it (closed). Owner routes only; each write is one argv bd call as Vapula.
DISMISSED = "dismissed by owner"


def _plan_owned(row, owned, live):
    """Whether a planning chat owns *row*: a project's recorded bead (*owned*) or one carrying the
    external ref of a project still running (*live* project ids). A released project owns none."""
    if row.get("id") in owned:
        return True
    ref = row.get("external_ref")
    if not isinstance(ref, str) or not ref.startswith(PLAN_REF_PREFIX):
        return False
    return ref[len(PLAN_REF_PREFIX):].split(":", 1)[0] in live


def standalone_pending(rows, owned=frozenset(), live=frozenset()):
    """Open beads of *rows* labelled plan:pending that no planning chat owns, by priority then id."""
    found = [row for row in rows
             if row.get("status") != "closed" and server_beads.PLAN_PENDING_LABEL in _labels(row)
             and not _plan_owned(row, owned, live)]
    found.sort(key=lambda row: (not isinstance(row.get("priority"), int), row.get("priority") or 0, row["id"]))
    return [{"id": row["id"], "title": row.get("title") or "", "priority": row.get("priority"),
             "status": row.get("status"), "issue_type": row.get("issue_type"), "labels": _labels(row)}
            for row in found]


def release_pending(database, bead_id, *, dismiss, owned=frozenset(), live=frozenset()):
    """Approve (*dismiss* false: take plan:pending off) or dismiss (close it "dismissed by owner")
    one standalone plan:pending bead, as Vapula. The bead is read fresh first.
    ("ok", ""), ("refused", why) when it is not one, or ("failed", the beads server's error)."""
    try:
        run, read = server_beads.attached(database)
        record = _first(read(["show", bead_id]))
        if record is None:
            return "refused", f"{bead_id} was not found."
        if record.get("status") == "closed":
            return "refused", f"{bead_id} is closed."
        if server_beads.PLAN_PENDING_LABEL not in _labels(record):
            return "refused", f"{bead_id} is not waiting for approval (it has no plan:pending label)."
        if _plan_owned(record, owned, live):
            return "refused", f"{bead_id} belongs to a project's planning chat; approve or release that project."
        if dismiss:
            run(["close", bead_id, "--reason", DISMISSED], actor=ACTOR)
        else:
            _update(run, bead_id, [], [server_beads.PLAN_PENDING_LABEL])
    except Exception as exc:  # noqa: BLE001 - shown to the owner, never a crash
        return "failed", _failure(exc)
    return "ok", ""
