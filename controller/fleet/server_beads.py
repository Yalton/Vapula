"""The fleet's only route to repo beads on the shared beads server (vap-y6j.6).

One Dolt SQL server on the controller holds every enrolled repository's beads, one
database per repository prefix. Workstations and this scanner all talk to it
in bd's external-server mode, so a claim is atomic everywhere and nothing is
ever synced. The scanner reaches each database through a small server-mode
.beads stub on the host (fleet.server_stub, shared with beads-enroll); it only
attaches to databases bin/beads-enroll made and never creates one; workers
never see a stub or the password, which bd reads from the host's credentials
file (BEADS_CREDENTIALS_FILE overrides it).

Every call checks the server is accepting connections first. bd itself would
otherwise try to auto-start a private Dolt server next to the stub -- on
the controller host, where dolt is installed, that would silently fork the database.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
import os
import shutil
import socket
import subprocess
from pathlib import Path

import re

from . import bead_work, beads, project, server_stub
from . import settings as fleet_settings

# The install configuration sets the server's LAN address; loopback is only a
# safe fallback when the variable is unset. Set but empty means this install
# has no shared beads server: nothing here connects anywhere, and the scanner
# works from its local queue only.
HOST = os.environ.get("BEADS_SERVER_HOST", "127.0.0.1")
PORT = int(os.environ.get("BEADS_SERVER_PORT", "3307"))
USER = os.environ.get("BEADS_SERVER_USER", "beads")
STUB_ROOT = Path(os.environ.get("BEADS_ROOT", Path.home() / "agent-fleet/beads"))

ACTOR = "fleet"
FAILED_LABEL = "fleet:failed"
HUMAN_LABEL = "human"
# Parked until every fleet_blocked_by blocker in another database closes (vap-y6j.14).
WAITING_LABEL = "fleet:waiting"
# Projects page (vap-a2dx.6): beads filed by a planning chat that the owner has
# not yet started, and beads the owner held back from the fleet.
PLAN_PENDING_LABEL = "plan:pending"
HELD_LABEL = "fleet:held"
# A bead that waited on the owner (human) and that the owner gave to an agent from the
# Projects page: its run asks the owner what it needs before building (vap-kwlc).
ASK_LABEL = "fleet:ask"
EXCLUDED_LABELS = (FAILED_LABEL, HUMAN_LABEL, WAITING_LABEL, PLAN_PENDING_LABEL, HELD_LABEL)
BLOCKED_BY_KEY = "fleet_blocked_by"
# agent:<settings agent id> pins a bead, or every bead under an epic, to that agent (vap-nwzg.2).
AGENT_LABEL = "agent:"
# team:<name> hands a bead to a standing team (vap-nwzg.6). The roster is kept
# under the key team.<name> in the database's bd kv store; <name> follows
# Vapula's standing_team_id rule.
TEAM_LABEL = "team:"
TEAM_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
PIN_DEPTH = 8  # parents followed looking for a pin; bd nests far less deeply
# A project's override of its pinned agent's past_usage_gate setting, on a bead
# or an epic above it (vap-a2dx.6): usage:past-gate lets the agent run past the
# fleet threshold up to the vendor limit; usage:gated holds it at the threshold.
USAGE_LABEL = "usage:"
PAST_GATE = "past-gate"
GATED = "gated"
PAST_GATE_LABEL = USAGE_LABEL + PAST_GATE
GATED_LABEL = USAGE_LABEL + GATED
# With .fleet.json beads.intake "marked" (vap-nwzg.3), only beads carrying one of
# these marks, or under an open bead that does, are claimed.
FLEET_LABEL = "fleet"
MARK_REGEX = r"^(fleet|agent:.+|team:.+)$"
# The marks that name who works a bead: such a bead needs no default ticket agent.
PINNED_REGEX = r"^(agent:.+|team:.+)$"


class Unreachable(RuntimeError):
    """The beads server is not accepting connections."""


class NotEnrolled(RuntimeError):
    """A delegation target has no existing, trusted Beads database."""


class NotFound(NotEnrolled):
    """The server answered: no such enrolled Beads database. Unlike a bare
    NotEnrolled, never an outage; the owner must run bin/beads-enroll."""


class MarkConflict(ValueError):
    """One bead names both a team and an agent: no guess at which was meant."""


def configured():
    """Whether this install has a shared beads server at all."""
    return bool(HOST)


def unavailable():
    """Why the server cannot be used, for logs and alerts."""
    return f"beads server {HOST}:{PORT} unreachable" if configured() else \
        "no shared beads server (BEADS_SERVER_HOST is empty)"


def reachable(timeout=3.0):
    if not configured():
        return False
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def stub_path(database):
    # Not BEADS_ROOT/<owner>-<repo>: those paths hold the pre-server embedded
    # memory databases, which stay put until migrated by hand.
    return STUB_ROOT / f"server-{database}"


def stub(database):
    """The server-mode workspace for *database*, attached on first use.

    Attach only: the fleet never creates a database (vap-uusz). Every name it
    reaches comes from a repository's .fleet.json or a bead's
    fleet_blocked_by, so a typo would otherwise `bd init` a junk database and
    the fleet would work from it. A database that is missing, holds no beads
    schema, or lost its issue_prefix to a cut-off init raises NotEnrolled;
    bin/beads-enroll (fleet.server_stub.ensure) is the one path that creates
    or repairs one. A new stub copies the database's _project_id, so bd
    refuses to open another project's database through it.
    """
    path = stub_path(database)
    beads_dir = path / ".beads"
    if (beads_dir / "metadata.json").is_file():
        server_stub.move_port_to_port_file(beads_dir)
        return path
    # A failed earlier attempt can leave a half-made .beads that later calls would trust.
    shutil.rmtree(beads_dir, ignore_errors=True)
    existing_stub(database)
    try:
        if not server_stub.issue_prefix(beads.BD_BIN, path, timeout=beads.TIMEOUT_SECONDS):
            raise NotFound(f"Beads database {database!r} has no issue_prefix (an interrupted "
                           "enrollment); rerun bin/beads-enroll for its repository")
        found = server_stub.project_id(beads.BD_BIN, path, timeout=beads.TIMEOUT_SECONDS)
        if found is not None:
            server_stub.set_project_id(beads_dir, found)
    except BaseException:
        # Unchecked, the stub would be trusted by every later call.
        shutil.rmtree(beads_dir, ignore_errors=True)
        raise
    return path


def existing_stub(database):
    """Attach to an enrolled database without ever invoking `bd init`."""
    if not isinstance(database, str) or not project.BEADS_DATABASE.fullmatch(database):
        raise NotFound("invalid Beads database name")
    if not reachable():
        raise Unreachable(unavailable())
    path = stub_path(database)
    metadata = path / ".beads" / "metadata.json"
    created = False
    if not metadata.is_file():
        try:
            server_stub.write(path, host=HOST, port=PORT, user=USER, database=database)
            created = True
        except FileExistsError:
            pass  # another caller attached; validate its complete stub below
    verified = False
    try:
        observed = json.loads(metadata.read_text())
        if (observed.get("dolt_database") != database or observed.get("dolt_server_host") != HOST
                or observed.get("dolt_server_user") != USER
                or (path / ".beads" / "dolt-server.port").read_text().strip() != str(PORT)
                or "dolt.auto-start: false" not in (path / ".beads" / "config.yaml").read_text()):
            raise NotEnrolled("Beads stub does not match the enrolled server")
        if not server_stub.has_database(beads.BD_BIN, path, database, timeout=beads.TIMEOUT_SECONDS):
            raise NotFound(f"Beads database {database!r} is not enrolled on {HOST}:{PORT}; "
                           "enroll its repository with bin/beads-enroll")
        verified = True
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise NotEnrolled("repository Beads enrollment cannot be verified") from exc
    finally:
        if created and not verified:
            shutil.rmtree(path / ".beads", ignore_errors=True)
    return path


def _run_in(path, args, *, actor=None, stdin=None):
    command = [beads.BD_BIN, "-C", str(path)]
    if actor:
        command += ["--actor", actor]
    return subprocess.run(command + args, capture_output=True, text=True, check=True,
                          timeout=beads.TIMEOUT_SECONDS, input=stdin).stdout


def _json_out(out):
    out = out.strip()
    return json.loads(out) if out else []


def run_existing(database, args, *, actor=None, stdin=None):
    """Run against an existing enrolled database; missing databases stay missing."""
    return _run_in(existing_stub(database), args, actor=actor, stdin=stdin)


def run_existing_json(database, args, *, actor=None):
    return _json_out(run_existing(database, args + ["--json"], actor=actor))


def attached(database):
    """(run, run_json) for a batch of calls on the enrolled *database*: it is checked
    (server reachable, database enrolled) once here, not again on every call."""
    path = existing_stub(database)

    def run(args, *, actor=None, stdin=None):
        return _run_in(path, args, actor=actor, stdin=stdin)

    def run_json(args, *, actor=None):
        return _json_out(run(args + ["--json"], actor=actor))

    return run, run_json


def claim_receipt(database, request_token):
    """Read request-linked claim proof from the enrolled authoritative database.

    Tokens are generated by Vapula, not supplied by an API caller. Old pending
    reservations have no token and cannot be resolved from an ownership guess.
    """
    if not re.fullmatch(r"[0-9a-f]{32}", request_token):
        return None
    query = ("SELECT value FROM metadata "
             f"WHERE `key` = 'claim.receipt.{request_token}'")
    rows = run_existing_json(database, ["sql", query])
    if not isinstance(rows, list) or len(rows) > 1 or any(not isinstance(row, dict) for row in rows):
        raise ValueError("invalid Beads claim receipt")
    if not rows:
        return None
    try:
        receipt = json.loads(rows[0]["value"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid Beads claim receipt") from exc
    if not isinstance(receipt, dict):
        raise ValueError("invalid Beads claim receipt")
    return receipt


class TransferVerificationFailed(RuntimeError):
    """A guarded update returned, but its resulting owner could not be proved."""


def guarded_transfer_existing(database, bead_id, sender, receiver):
    """Compare and swap one live claim in an already enrolled origin database.

    False means Beads rejected a stale owner/status guard without writing. All
    other failures are uncertain to the caller: it must reread Beads before
    deciding whether to retry or release either worker.
    """
    if not bead_id or not sender or not receiver or sender == receiver:
        raise ValueError("transfer needs a bead and two distinct actors")
    try:
        run_existing_json(database, ["update", bead_id, "--if-assignee", sender,
                                     "--if-status", "in_progress", "--assignee", receiver], actor=sender)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 13:
            return False
        raise
    rows = run_existing_json(database, ["show", bead_id])
    row = rows[0] if isinstance(rows, list) and rows else None
    if not isinstance(row, dict) or row.get("id") != bead_id or row.get("status") != "in_progress" or row.get("assignee") != receiver:
        raise TransferVerificationFailed("guarded transfer returned without a verified recipient claim")
    return True


def run(database, args, *, actor=None, stdin=None):
    """Invoke bd against *database* on the server and return stdout."""
    if not reachable():
        raise Unreachable(unavailable())
    command = [beads.BD_BIN, "-C", str(stub(database))]
    if actor:
        command += ["--actor", actor]
    command += args
    return subprocess.run(command, capture_output=True, text=True, check=True,
                          timeout=beads.TIMEOUT_SECONDS, input=stdin).stdout


def run_json(database, args, *, actor=None):
    out = run(database, args + ["--json"], actor=actor).strip()
    return json.loads(out) if out else []


def claim(database, *, marked=False, pattern=None):
    """Atomically claim the first ready bead for the fleet, or None.

    `--claim` refuses `--assignee`; the claimant is the actor. Epics are
    containers, never a unit of work, so they are never claimed.

    *marked* claims only handed-off beads: one labelled `fleet` or
    `agent:<id>`, else a ready descendant of an open bead so labelled (an
    epic handed off before its children were filed). Each try is its own
    atomic `ready --claim`, so the filter never opens a race.

    *pattern* replaces MARK_REGEX and applies whatever *marked* says: only
    beads so labelled, or under an open bead so labelled.
    """
    ready = ["ready", "--claim", "--exclude-label", ",".join(EXCLUDED_LABELS), "--exclude-type", "epic"]
    if not marked and not pattern:
        return beads._first(run_json(database, ready, actor=ACTOR))
    regex = pattern or MARK_REGEX
    found = beads._first(run_json(database, ready + ["--label-regex", regex], actor=ACTOR))
    if found:
        return found
    for parent in run_json(database, ["list", "--label-regex", regex, "--status", "open,in_progress",
                                      "--limit", "0"]):
        found = beads._first(run_json(database, ready + ["--parent", parent["id"]], actor=ACTOR))
        if found:
            return found
    return None


def show(database, bead_id):
    """The live server record for *bead_id*, or None when bd cannot show it."""
    try:
        return beads._first(run_json(database, ["show", bead_id]))
    except subprocess.CalledProcessError:
        return None


def agent_label(labels):
    """The agent id an `agent:<id>` label among *labels* names, or None."""
    for label in labels or []:
        if isinstance(label, str) and label.startswith(AGENT_LABEL) and len(label) > len(AGENT_LABEL):
            return label[len(AGENT_LABEL):]
    return None


def team_label(labels):
    """The team a `team:<name>` label among *labels* names, or None. A name
    Vapula would refuse is returned as is, for the caller to refuse."""
    for label in labels or []:
        if isinstance(label, str) and label.startswith(TEAM_LABEL) and len(label) > len(TEAM_LABEL):
            return label[len(TEAM_LABEL):]
    return None


def _read(database, bead_id, rows):
    """show(), through *rows* ({(database, id): record}) when the caller shares one."""
    if rows is None:
        return show(database, bead_id)
    key = (database, bead_id)
    if key not in rows:
        rows[key] = show(database, bead_id)
    return rows[key]


def _override_of(database, bead_id, labels):
    found = override_label(labels)
    if found and PAST_GATE_LABEL in labels and GATED_LABEL in labels:
        print(f"  {database}/{bead_id} has both {PAST_GATE_LABEL} and {GATED_LABEL}; treating as gated")
    return found


def handoff(database, bead_id, rows=None):
    """(mark, override) from one walk up *bead_id*'s parents.

    mark is handoff_mark's: ("agent", id), ("team", name) or None, with its
    errors (a bead that cannot be read or a chain deeper than PIN_DEPTH while
    no mark is found; MarkConflict). override is usage_override's for an
    agent's pin or an unmarked bead; a team's beads never need one, so the
    walk stops at the team mark.
    """
    mark = override = None
    seen = set()
    while bead_id and bead_id not in seen:
        if len(seen) >= PIN_DEPTH:
            if mark is None:
                raise RuntimeError(f"more than {PIN_DEPTH} parents above the bead; pin unknown")
            break
        seen.add(bead_id)
        record = _read(database, bead_id, rows)
        if record is None:
            raise RuntimeError(f"cannot read {bead_id} to look for an agent pin")
        labels = record.get("labels") or []
        if mark is None:
            agent, team = agent_label(labels), team_label(labels)
            if agent and team:
                raise MarkConflict(f"{bead_id} is labelled both agent:{agent} and team:{team}")
            if team:
                return ("team", team), None
            if agent:
                mark = "agent", agent
        if override is None:
            override = _override_of(database, bead_id, labels)
        if mark is not None and override is not None:
            break
        bead_id = record.get("parent")
    return mark, override


def handoff_mark(database, bead_id):
    """("agent", id), ("team", name) or None: the mark on *bead_id*, else on
    its nearest marked ancestor (a child inherits its epic's mark).

    Raises when a bead on the way up cannot be read or the chain is deeper
    than PIN_DEPTH: guessing "no mark" would run the bead somewhere else.
    MarkConflict when the nearest marked bead carries both kinds.
    """
    seen = set()
    while bead_id and bead_id not in seen:
        if len(seen) >= PIN_DEPTH:
            raise RuntimeError(f"more than {PIN_DEPTH} parents above the bead; pin unknown")
        seen.add(bead_id)
        record = show(database, bead_id)
        if record is None:
            raise RuntimeError(f"cannot read {bead_id} to look for an agent pin")
        agent, team = agent_label(record.get("labels")), team_label(record.get("labels"))
        if agent and team:
            raise MarkConflict(f"{bead_id} is labelled both agent:{agent} and team:{team}")
        if agent:
            return "agent", agent
        if team:
            return "team", team
        bead_id = record.get("parent")
    return None


def override_label(labels):
    """"past-gate", "gated" or None: the usage override among *labels*. Both
    at once reads as "gated", the safe one."""
    found = {label for label in labels or [] if label in (PAST_GATE_LABEL, GATED_LABEL)}
    if GATED_LABEL in found:
        return GATED
    return PAST_GATE if found else None


def usage_override(database, bead_id, rows=None):
    """"past-gate", "gated" or None: the usage override on *bead_id*, else on
    its nearest ancestor that has one.

    Both labels on one bead count as gated and are reported, never raised: a
    labelling slip must not stall dispatch. A chain deeper than PIN_DEPTH or a
    cycle means no override (the agent's own setting). A bead on the way up
    that cannot be read raises, as for a pin. *rows* is a cache shared across
    walks, so beads under one epic read it once.
    """
    seen = set()
    while bead_id and bead_id not in seen and len(seen) < PIN_DEPTH:
        seen.add(bead_id)
        record = _read(database, bead_id, rows)
        if record is None:
            raise RuntimeError(f"cannot read {bead_id} to look for a usage override")
        found = _override_of(database, bead_id, record.get("labels") or [])
        if found:
            return found
        bead_id = record.get("parent")
    return None


def pinned_agent(database, bead_id):
    """The agent *bead_id* is pinned to through handoff_mark, or None (no
    mark, or a team's)."""
    mark = handoff_mark(database, bead_id)
    return mark[1] if mark and mark[0] == "agent" else None


def team_roster(database, name, agent_ids):
    """Team *name*'s roster from bd kv team.<name> as Vapula team JSON, or
    None when no roster is stored. ValueError when *name* or the stored value
    is not a valid team of *agent_ids*."""
    if not TEAM_NAME.fullmatch(name):
        raise ValueError(f"team name {name!r} must be a-z, 0-9 and -, starting with a letter, at most 32")
    stored = run_json(database, ["kv", "list"])
    raw = stored.get(f"team.{name}") if isinstance(stored, dict) else None
    if raw is None:
        return None
    try:
        return fleet_settings._team(json.loads(raw), set(agent_ids), f"team.{name}").to_json()
    except ValueError as exc:  # SettingsError and JSONDecodeError are both ValueErrors
        raise ValueError(f"bd kv team.{name} is not a valid team: {exc}") from exc


# Dependency types that never hold a bead back.
LINK_TYPES = ("parent-child", "related", "relates-to", "discovered-from", "duplicates", "supersedes")


def blockers_of(row):
    """The ids of the beads *row* depends on in a blocking way. `bd list` and
    `bd show` spell a dependency differently; both are read."""
    found = []
    for dep in row.get("dependencies") or []:
        if not isinstance(dep, dict):
            continue
        other = dep.get("depends_on_id") or dep.get("id")
        kind = dep.get("type") or dep.get("dependency_type")
        if other and other != row.get("id") and kind not in LINK_TYPES:
            found.append(other)
    return found


# Labels the fleet puts on a bead while it works; an epic it closes keeps none of them
# (vap-0kjv). The agent:/team: pins stay, as on any closed bead.
PHASE_PREFIXES = (USAGE_LABEL, "fleet:")
PHASE_LABELS = (PLAN_PENDING_LABEL,)
EPIC_REASON_LIMIT = 900


def finished_epics(database):
    """[(epic, children)] for each open fleet epic whose children are all closed (vap-0kjv).

    A fleet epic is one labelled `fleet`, `agent:<id>` or `team:<name>`. It needs
    at least one child; a deferred, blocked or open child or deeper descendant keeps it open, and so
    does a `human` or `fleet:held` label, which the owner set to stop the fleet.
    """
    found = []
    for epic in run_json(database, ["list", "--type", "epic", "--status", "open", "--label-regex", MARK_REGEX,
                                    "--limit", "0"]):
        if set(epic.get("labels") or []) & {HUMAN_LABEL, HELD_LABEL}:
            continue
        children = run_json(database, ["list", "--all", "--parent", epic["id"], "--limit", "0"])
        # A closed child can still have open children of its own: work a worker discovered
        # and filed under it (vap-j3gt). bd would close the epic anyway, so check them here.
        if (children and all(child.get("status") == "closed" for child in children)
                and not open_descendants(database, epic["id"])):
            found.append((epic, children))
    return found


def close_finished_epic(database, epic, children):
    """Strip the fleet's phase labels from *epic*, then close it naming its children."""
    phase = [label for label in epic.get("labels") or []
             if label.startswith(PHASE_PREFIXES) or label in PHASE_LABELS]
    if phase:
        remove_labels(database, epic["id"], phase)
    ids = sorted(child["id"] for child in children)
    reason = f"All {len(ids)} children closed: {', '.join(ids)}"
    if len(reason) > EPIC_REASON_LIMIT:
        reason = reason[:EPIC_REASON_LIMIT - 4].rsplit(", ", 1)[0] + ", ..."
    close(database, epic["id"], reason)


def claim_team_children(database, epic, team):
    """Claim *epic*'s open children handed to team *team*, blocked ones too,
    so one team job can plan the whole epic (vap-nwzg.6.4); return their
    records, each with `blocked_by` (its blockers among the epic's children).

    A child is taken only when every blocker is closed, another child taken
    here, or a child the fleet already holds for this team. One blocked by open
    work outside the epic, or by a child pinned to an agent or to another team,
    is left for the next scan's ready claim: the team's job does not do that
    work, so it cannot order its own after it. That is how a discovery, a child
    of the epic blocked by the agent-run bead whose worker filed it, waits for
    its source (vap-jwbi). Each claim is its own atomic `bd update --claim`, so
    a child someone else claims first is skipped.
    """
    rows = run_json(database, ["list", "--parent", epic, "--status", "open,in_progress", "--limit", "0"])

    def for_team(row):
        labels = row.get("labels") or []
        return not agent_label(labels) and team_label(labels) in (None, team)

    held = {row["id"] for row in rows
            if row.get("status") == "in_progress" and row.get("assignee") == ACTOR and for_team(row)}
    children = {row["id"] for row in rows}
    wanted = {}
    for row in rows:
        labels = row.get("labels") or []
        if (row.get("status") != "open" or row.get("assignee") or row.get("issue_type") == "epic"
                or set(labels) & set(EXCLUDED_LABELS) or not for_team(row)
                or (row.get("metadata") or {}).get(BLOCKED_BY_KEY)):
            continue
        wanted[row["id"]] = row
    closed = {}

    def done(bead_id):
        if bead_id not in closed:
            closed[bead_id] = status(database, bead_id) == "closed" if bead_id not in children else False
        return closed[bead_id]

    changed = True
    while changed:  # dropping one child can strand those that wait on it
        changed = False
        for bead_id, row in list(wanted.items()):
            if not all(other in wanted or other in held or done(other) for other in blockers_of(row)):
                del wanted[bead_id]
                changed = True
    taken = []
    for bead_id, row in wanted.items():
        try:
            run(database, ["update", bead_id, "--claim"], actor=ACTOR)
        except subprocess.CalledProcessError:
            continue  # claimed by someone else since the list
        record = show(database, bead_id) or row
        record["blocked_by"] = [other for other in blockers_of(row) if other in children]
        taken.append(record)
    return taken


def status(database, bead_id):
    return (beads._first(run_json(database, ["show", bead_id])) or {}).get("status")


def held(database, bead_id, *, merging=False):
    """Whether the live server record is still an open fleet claim. *merging*: and the
    owner has not taken it back (fleet:held), so the fleet may merge its work."""
    row = beads._first(run_json(database, ["show", bead_id])) or {}
    if merging and HELD_LABEL in (row.get("labels") or []):
        return False
    return row.get("status") == "in_progress" and row.get("assignee") == ACTOR


def note(database, bead_id, text):
    # stdin, so text that starts with "-" is never parsed as a flag.
    run(database, ["note", bead_id, "--stdin"], actor=ACTOR, stdin=text)


def open_descendants(database, bead_id):
    """Ids of *bead_id*'s descendants that are not closed, at any depth."""
    found, frontier, seen = [], [bead_id], {bead_id}
    while frontier:
        parent = frontier.pop()
        for child in run_json(database, ["list", "--all", "--parent", parent, "--limit", "0"]):
            if child["id"] in seen:
                continue
            seen.add(child["id"])
            frontier.append(child["id"])
            if child.get("status") != "closed":
                found.append(child["id"])
    return found


def epic_of(database, row):
    """The nearest epic above the bead *row* (its record), or None."""
    seen = {row.get("id")}
    for _ in range(PIN_DEPTH):
        parent = row.get("parent")
        if not parent or parent in seen:
            return None
        seen.add(parent)
        row = show(database, parent) or {}
        if row.get("issue_type") == "epic":
            return row
    return None


def dependent_epics(database, epic_id):
    """The open epics that wait for *epic_id*, with their text: work a later epic owns (vap-vi32)."""
    return [row for row in run_json(database, ["dep", "list", epic_id, "--direction", "up"])
            if row.get("issue_type") == "epic" and row.get("status") != "closed"
            and (row.get("dependency_type") or row.get("type")) not in LINK_TYPES]


def close(database, bead_id, reason):
    """Close *bead_id*; a bead someone already closed counts as closed.

    bd refuses to close a bead with open children. A finished bead's open children are
    work its worker discovered and filed under it (vap-j3gt): they are closed with
    --force, so they stay open and claimable under the epic, which open_descendants
    keeps open until they are done (finished_epics).
    """
    try:
        run(database, ["close", bead_id, "--reason", reason], actor=ACTOR)
        return
    except subprocess.CalledProcessError as exc:
        if status(database, bead_id) == "closed":
            return
        refusal = (exc.stderr or "").strip()
    children = [child["id"] for child in run_json(database, ["list", "--parent", bead_id, "--limit", "0"])
                if child.get("status") != "closed"]
    if not children:
        raise RuntimeError(f"bd close {bead_id} failed: {refusal or 'no reason given'}")
    try:
        run(database, ["close", bead_id, "--force", "--reason", reason], actor=ACTOR)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"bd close --force {bead_id} failed: {(exc.stderr or '').strip() or refusal}") from None
    print(f"  {bead_id}: closed with open discovered beads left queued: {', '.join(children)}")


def release(database, bead_id, reason):
    """Hand the fleet's claim back. False when the fleet no longer holds it:
    a compare-and-swap, so another worker's live claim is never cleared."""
    try:
        run(database, ["unclaim", bead_id, "--if-assignee", ACTOR, "--reason", reason], actor=ACTOR)
    except subprocess.CalledProcessError:
        return False
    return True


def heartbeat(database, bead_id):
    """Refresh the fleet's lease on *bead_id*. False when the fleet no longer
    holds it (handed back, reclaimed or closed) or bd refused.

    bd 1.3.0 leases last a fixed 5 minutes and nothing renews them but this.
    An expired lease alone changes nothing; it only lets `bd reclaim` revert
    the claim, and a heartbeat before that revives it (vap-ek2).
    """
    try:
        run(database, ["heartbeat", bead_id], actor=ACTOR)
    except subprocess.CalledProcessError:
        return False
    return True


def file_child(database, parent, title, body, *, labels, ref):
    """File a child of *parent* once per external *ref*; its id, or None when
    *ref* is already filed (a scan retried after a partial write)."""
    if run_json(database, ["list", "--all", "--external-ref", ref, "--limit", "1"]):
        return None
    # --title and stdin, so a title or body that starts with "-" is never a flag.
    return run(database, ["create", "--title", title, "--parent", parent, "--no-inherit-labels",
                          "--labels", ",".join(labels), "--external-ref", ref,
                          "--stdin", "--allow-empty-description", "--silent"],
               actor=ACTOR, stdin=body).strip()


DISCOVERED_FROM_KEY = "fleet_discovered_from"  # metadata: the bead whose worker filed this one


def file_discovered(database, source, parent, title, body, *, labels, ref, waits=()):
    """File work the worker of *source* discovered, once per external *ref*; its id, or
    None when *ref* is already filed.

    bd calls a child of an open bead ready and refuses a blocking dependency on the
    child's own parent, so a child of *source* was dispatched before *source* had merged
    (vap-ga1b). It is filed under *parent* (the parent of *source*) instead, blocked by
    *source* and by each bead in *waits* that is still open; bd releases it when they
    have all closed. A *source* with no parent (*parent* is None) has a top-level
    discovery, blocked the same way (vap-jwbi): nothing above it hands down a mark, so
    *labels* must carry the source's (carried_marks). An id in *waits* that is unknown,
    closed or refused by bd is left out.
    """
    if run_json(database, ["list", "--all", "--external-ref", ref, "--limit", "1"]):
        return None
    if parent == source:
        parent = None
    after = [source]
    for bead_id in waits:
        if bead_id in (parent, *after):
            continue
        if ((show(database, bead_id) or {}).get("status") or "closed") != "closed":
            after.append(bead_id)

    def create(deps):
        # --deps on the create itself: the bead is never ready before its blockers exist.
        # --title and stdin, so a title or body that starts with "-" is never a flag.
        return run(database, ["create", "--title", title,
                              *(["--parent", parent, "--no-inherit-labels"] if parent else []),
                              "--labels", ",".join(labels), "--external-ref", ref,
                              "--metadata", json.dumps({DISCOVERED_FROM_KEY: source}),
                              "--deps", ",".join(deps),
                              "--stdin", "--allow-empty-description", "--silent"],
                   actor=ACTOR, stdin=body).strip()

    try:
        return create(after)
    except subprocess.CalledProcessError as exc:
        if after == [source]:
            raise
        print(f"  {source}: bd refused the beads its discovery waits for "
              f"({(exc.stderr or '').strip()[:200]}); filed without them")
        return create([source])


def carried_marks(labels):
    """The labels among *labels* a top-level discovery takes from its source: who works
    it (fleet, agent:<id>, team:<name>) and the usage override. Under an epic these
    reach a bead through its parents; a bead with no parent has only its own."""
    return [label for label in labels or [] if isinstance(label, str)
            and (re.match(MARK_REGEX, label) or label in (PAST_GATE_LABEL, GATED_LABEL))]


def open_children(database, parent):
    """The open and in-progress children of *parent*, with their text."""
    return run_json(database, ["list", "--parent", parent, "--status", "open,in_progress", "--limit", "0"])


def open_discoveries(database, source):
    """The open and in-progress beads filed from *source*'s worker, with their text."""
    return run_json(database, ["list", "--metadata-field", f"{DISCOVERED_FROM_KEY}={source}",
                               "--status", "open,in_progress", "--limit", "0"])


def file_once(database, title, body, *, labels, ref, priority=3):
    """File a top-level bead once per external *ref*, whatever became of an earlier one;
    its id, or None when *ref* was filed before."""
    if run_json(database, ["list", "--all", "--external-ref", ref, "--limit", "1"]):
        return None
    return run(database, ["create", "--title", title, "--priority", str(priority),
                          "--labels", ",".join(labels), "--external-ref", ref,
                          "--stdin", "--allow-empty-description", "--silent"],
               actor=ACTOR, stdin=body).strip()


def file_dependent_child(database, parent, after, title, body, *, labels, ref):
    """File a child of *parent* that waits for *after* to close, once per *ref*; its id.

    A retry after a partial write finds the child by *ref* and adds the
    dependency if it is still missing, so neither half is lost or doubled.
    """
    found = run_json(database, ["list", "--all", "--external-ref", ref, "--limit", "1"])
    child = found[0]["id"] if found else file_child(database, parent, title, body, labels=labels, ref=ref)
    if after != parent and after not in blockers_of(show(database, child) or {}):
        run(database, ["dep", "add", child, after], actor=ACTOR)
    return child


def add_labels(database, bead_id, labels):
    run(database, ["label", "add", bead_id, ",".join(labels)], actor=ACTOR)


def set_metadata(database, bead_id, **fields):
    args = ["update", bead_id]
    for key, value in fields.items():
        args += ["--set-metadata", f"{key}={value}"]
    run(database, args, actor=ACTOR)


def unset_metadata(database, bead_id, keys):
    args = ["update", bead_id]
    for key in keys:
        args += ["--unset-metadata", key]
    run(database, args, actor=ACTOR)


def remove_labels(database, bead_id, labels):
    args = ["update", bead_id]
    for label in labels:
        args += ["--remove-label", label]
    run(database, args, actor=ACTOR)


# The owner's answers to a bead's needs-owner questions (vap-kwlc): a JSON list of
# {"at", "text"} in the bead's metadata, which bead_work.render_task shows the next run.
OWNER_ANSWERS_KEY = "fleet_owner_answers"
OWNER_ANSWER_LIMIT = 4000   # characters in one answer
OWNER_ANSWERS_KEPT = 10     # the newest answers kept


def owner_answers(metadata):
    """The owner's answers recorded in a bead's *metadata*, oldest first; [] when none or unreadable."""
    return bead_work.owner_answers((metadata or {}).get(OWNER_ANSWERS_KEY))


def add_owner_answer(database, bead_id, text, *, actor=ACTOR, now=None):
    """Record the owner's answer on *bead_id* and give the bead back to its agent.

    The answer is kept before human comes off, so a claim that follows the
    removal always sees it. The bead keeps its agent: pin and fleet:ask, so its
    agent's next run reads the answer and asks again only if something is
    still open. A note records the answer in the bead's history.
    """
    text = (text or "").strip()
    if not text or len(text) > OWNER_ANSWER_LIMIT:
        raise ValueError(f"an answer must be 1-{OWNER_ANSWER_LIMIT} characters")
    row = show(database, bead_id)
    if row is None:
        raise LookupError(f"{bead_id} was not found")
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    answers = (owner_answers(row.get("metadata")) + [{"at": stamp, "text": text}])[-OWNER_ANSWERS_KEPT:]
    run(database, ["update", bead_id, "--set-metadata", f"{OWNER_ANSWERS_KEY}={json.dumps(answers)}"], actor=actor)
    run(database, ["note", bead_id, "--stdin"], actor=actor, stdin=f"Owner answered:\n{text}")
    if HUMAN_LABEL in (row.get("labels") or []):
        run(database, ["update", bead_id, "--remove-label", HUMAN_LABEL], actor=actor)
    return answers


def remember(database, key, text):
    run(database, ["remember", "--key", key, "--", text], actor=ACTOR)


def memories(database):
    return run(database, ["memories"]).strip()


def parse_blockers(metadata):
    """(database, bead id) pairs from *metadata*'s fleet_blocked_by, a comma
    list of <database>/<bead-id>. A malformed entry raises ValueError."""
    value = (metadata or {}).get(BLOCKED_BY_KEY) or ""
    if not isinstance(value, str):
        raise ValueError(f"{BLOCKED_BY_KEY} must be a string, not {value!r}")
    if not value.strip():
        return []
    pairs = []
    for entry in value.split(","):
        parts = entry.strip().split("/")
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"{BLOCKED_BY_KEY} entry {entry.strip()!r} is not <database>/<bead-id>")
        pairs.append((parts[0], parts[1]))
    return pairs


def open_blockers(blockers, databases):
    """The *blockers* not closed. A database outside *databases* is never
    queried (it may not be enrolled at all) and a bead bd cannot show is missing:
    both count as open, so a parked bead fails closed."""
    return [(database, bead_id) for database, bead_id in blockers
            if database not in databases or (show(database, bead_id) or {}).get("status") != "closed"]


# How often the fleet deferred a bead whose worker said it only waits for other beads
# (vap-tkzf). Kept on the server bead: the count must outlast each requeue.
DEFERRALS_KEY = "fleet_handback_deferrals"


def wait_for(database, bead_id, others):
    """Make *bead_id* wait for each of *others* that is a bead here and not closed; the
    ids that now block it, in order.

    bd keeps a bead with an open blocker out of `bd ready` and releases it when they have
    all closed. An id that is unknown, closed, the bead itself or refused by bd (its own
    parent, a cycle) is left out: it would never release the bead, or already has.
    """
    have = blockers_of(show(database, bead_id) or {})
    blocking = []
    for other in others:
        if other == bead_id or other in blocking:
            continue
        if ((show(database, other) or {}).get("status") or "closed") == "closed":
            continue
        if other not in have:
            try:
                run(database, ["dep", "add", bead_id, other], actor=ACTOR)
            except subprocess.CalledProcessError as exc:
                print(f"  {bead_id}: bd refused to make it wait for {other} "
                      f"({(exc.stderr or '').strip()[:200]})")
                continue
        blocking.append(other)
    return blocking


def park(database, bead_id, text):
    """Note why, label the bead fleet:waiting, then hand the claim back;
    release()'s result."""
    note(database, bead_id, text)
    add_labels(database, bead_id, [WAITING_LABEL])
    return release(database, bead_id, "waiting on cross-database blockers")


def waiting(database):
    return [row for row in run_json(database, ["list", "--label", WAITING_LABEL, "--limit", "0"])
            if row.get("status") == "open"]  # a claim still held (release failed) waits for its lease to lapse


def wake(database, bead_id):
    remove_labels(database, bead_id, [WAITING_LABEL])


# A bead held at intake behind a sibling of its epic that is in flight and names one of
# its files (vap-l64b, fleet/sibling_order.py): the sibling's id and the shared path. It
# is parked fleet:waiting like a cross-database wait and woken once the sibling closes.
SIBLING_WAIT_KEY = "fleet_sibling_wait"
SIBLING_WAIT_PATH_KEY = "fleet_sibling_wait_path"


def parent_of(row):
    """The id of *row*'s parent, or None. `bd list` and `bd show` spell it differently."""
    if isinstance(row.get("parent"), str) and row["parent"]:
        return row["parent"]
    for dep in row.get("dependencies") or []:
        if isinstance(dep, dict) and (dep.get("type") or dep.get("dependency_type")) == "parent-child":
            other = dep.get("depends_on_id") or dep.get("id")
            if other and other != row.get("id"):
                return other
    return None


def epic_siblings(database, row):
    """The other beads under *row*'s nearest epic ancestor, at any depth and in any
    status, so work discovered and filed under a sibling counts. Epics themselves are
    left out. [] for a bead under no epic."""
    # A claim's own record may not carry its parent; the bead's full record does.
    parent, epic = parent_of(row) or parent_of(show(database, row["id"]) or {}), None
    for _ in range(PIN_DEPTH):
        if not parent:
            break
        above = show(database, parent) or {}
        if above.get("issue_type") == "epic":
            epic = parent
            break
        parent = parent_of(above)
    if not epic:
        return []
    found, frontier, seen = [], [epic], {epic}
    while frontier:
        for child in run_json(database, ["list", "--all", "--parent", frontier.pop(), "--limit", "0"]):
            if child["id"] in seen:
                continue
            seen.add(child["id"])
            frontier.append(child["id"])
            if child["id"] != row["id"] and child.get("issue_type") != "epic":
                found.append(child)
    return found


def park_behind_sibling(database, bead_id, sibling, path, text):
    """Record which sibling holds the bead and over which path, note why, label it
    fleet:waiting, then hand the claim back; release()'s result."""
    set_metadata(database, bead_id, **{SIBLING_WAIT_KEY: sibling, SIBLING_WAIT_PATH_KEY: path})
    note(database, bead_id, text)
    add_labels(database, bead_id, [WAITING_LABEL])
    return release(database, bead_id, "waiting on a sibling that changes the same file")


def waits_on_sibling(database, row):
    """Whether waiting *row* is still held behind its sibling. Once the sibling is
    closed, or gone, the record of the wait is removed and the answer is False."""
    sibling = (row.get("metadata") or {}).get(SIBLING_WAIT_KEY)
    if not sibling:
        return False
    found = show(database, str(sibling))
    if found and found.get("status") != "closed":
        return True
    unset_metadata(database, row["id"], [SIBLING_WAIT_KEY, SIBLING_WAIT_PATH_KEY])
    return False
