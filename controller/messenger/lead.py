"""The lead's input and output files for team jobs (spec: Lead actions)."""

from __future__ import annotations

import re

from messenger import plan
from messenger.pieces import ACTIVE

LEAD_FILE = ".fleet-lead.json"
STATE_FILE = ".fleet-lead-state.json"
ACTIONS = ("say", "read_repos", "ask_repo", "plan_epics", "add_pieces", "reassign", "cancel_pieces", "final_review", "done",
           "message")
PIECE_ID = re.compile(r"p(?:0|[1-9][0-9]{0,2})")  # no leading zeros, so p01 can never shadow p1
EPIC_ID = re.compile(r"e(?:0|[1-9][0-9]{0,2})")
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TEXT_LIMIT = 4000
EARLIER_MESSAGES = 10  # agent messages an earlier lead run already had, repeated in the state as earlier


def _text(value, limit, what):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    cleaned = plan._clean(value)
    if not 1 <= len(cleaned) <= limit:
        raise ValueError(f"{what} needs 1-{limit} characters")
    return cleaned


def _repo(value):
    """owner/name with neither part a path step (. or ..): repo names reach URLs and checkout paths."""
    return isinstance(value, str) and bool(REPO.fullmatch(value)) and not set(value.split("/")) & {".", ".."}


def _repos(value, what):
    if not isinstance(value, list) or not value or any(not _repo(r) for r in value):
        raise ValueError(f"{what} must be a list of owner/name")
    return list(value)


def _piece(raw, index):
    if not isinstance(raw, dict):
        raise ValueError(f"piece {index} must be an object")
    pid, repo, builder, deps = raw.get("id"), raw.get("repo"), raw.get("builder"), raw.get("depends_on", [])
    if not isinstance(pid, str) or not PIECE_ID.fullmatch(pid):
        raise ValueError(f"piece {index} needs an id like p1")
    if not _repo(repo):
        raise ValueError(f"piece {pid} needs a repo owner/name")
    if not isinstance(builder, str) or not AGENT_ID.fullmatch(builder):
        raise ValueError(f"piece {pid} needs a builder agent id")
    if not isinstance(deps, list) or any(not isinstance(d, str) or not PIECE_ID.fullmatch(d) for d in deps):
        raise ValueError(f"piece {pid} depends_on must list piece ids")
    clean = {name: _text(raw.get(name), limit, f"piece {pid} {name}") for name, limit in plan.FIELDS.items()}
    return {"id": pid, "repo": repo, "builder": builder, "depends_on": list(dict.fromkeys(deps)), **clean}


def _action(raw):
    if not isinstance(raw, dict) or not raw:
        raise ValueError("each action must be an object")
    kinds = [k for k in raw if k in ACTIONS]
    if len(kinds) != 1:
        raise ValueError(f"each action needs exactly one of: {', '.join(ACTIONS)}")
    kind = kinds[0]
    extra = set(raw) - {kind, *(("why",) if kind in ("ask_repo", "cancel_pieces") else ()),
                        *(("serial_reason",) if kind == "add_pieces" else ())}
    if extra:
        raise ValueError(f"unexpected keys in {kind}: {sorted(extra)}")
    value = raw[kind]
    if kind in ("say", "done"):
        return {kind: _text(value, TEXT_LIMIT, kind)}
    if kind == "read_repos":
        return {kind: _repos(value, kind)}
    if kind == "ask_repo":
        return {kind: _repos([value], kind)[0], "why": _text(raw.get("why", "needed"), 500, "why")}
    if kind == "add_pieces":
        if not isinstance(value, list) or not value:
            raise ValueError("add_pieces must be a non-empty list")
        result = {kind: [_piece(p, i) for i, p in enumerate(value, 1)]}
        if "serial_reason" in raw:
            result["serial_reason"] = _text(raw["serial_reason"], 500, "serial_reason")
        return result
    if kind == "plan_epics":
        if not isinstance(value, list) or not 1 <= len(value) <= 20:
            raise ValueError("plan_epics needs 1-20 ordered epics")
        result = []
        for epic in value:
            if not isinstance(epic, dict) or not EPIC_ID.fullmatch(str(epic.get("id", ""))):
                raise ValueError("each epic needs an id like e1")
            result.append({"id": epic["id"], **{key: _text(epic.get(key), limit, f"epic {key}")
                                                     for key, limit in plan.FIELDS.items()}})
        if len({e["id"] for e in result}) != len(result):
            raise ValueError("epic ids must be unique")
        return {kind: result}
    if kind == "reassign":
        if not isinstance(value, dict) or not value or any(
                not isinstance(k, str) or not PIECE_ID.fullmatch(k) or not isinstance(v, str)
                or not AGENT_ID.fullmatch(v) for k, v in value.items()):
            raise ValueError("reassign must map piece ids to agent ids")
        return {kind: dict(value)}
    if kind == "cancel_pieces":
        if not isinstance(value, list) or not value or any(
                not isinstance(p, str) or not PIECE_ID.fullmatch(p) for p in value):
            raise ValueError("cancel_pieces must list piece ids")
        return {kind: list(value), "why": _text(raw.get("why", "cancelled by the lead"), 500, "why")}
    if kind == "message":
        if not isinstance(value, dict) or set(value) - {"to", "text", "urgent"}:
            raise ValueError("message must be {\"to\": address, \"text\": ..., \"urgent\": false}")
        to, urgent = value.get("to"), value.get("urgent", False)
        if not isinstance(to, str) or not 1 <= len(to) <= 40:
            raise ValueError("message needs a to address like p1, reviewer:p1, final-reviewer or builders")
        if not isinstance(urgent, bool):
            raise ValueError("message urgent must be true or false")
        return {kind: {"to": to, "text": _text(value.get("text"), TEXT_LIMIT, "message text"), "urgent": urgent}}
    if value is not True:
        raise ValueError("final_review must be true")
    return {kind: True}


def read_actions(workspace):
    """(actions, []) from the lead's file, or (None, [problems]); the file is always removed."""
    raw = plan._take(plan.Path(workspace) / LEAD_FILE, plan.PLAN_LIMIT)
    if raw is None:
        return None, [f"the lead wrote no {LEAD_FILE}"]
    data, problem = plan._json(raw, plan.PLAN_LIMIT)
    if data is None:
        return None, [f"{LEAD_FILE} is {problem}"]
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list):
        return None, [f"{LEAD_FILE} must be {{\"actions\": [...]}}"]
    try:
        return [_action(a) for a in data["actions"]], []
    except ValueError as exc:
        return None, [str(exc)]


def _cycle(edges):
    """Kahn's algorithm, so a long dependency chain cannot exhaust the recursion limit."""
    waiting = {node: sum(1 for d in deps if d in edges) for node, deps in edges.items()}
    dependents = {}
    for node, deps in edges.items():
        for dep in deps:
            if dep in edges:
                dependents.setdefault(dep, []).append(node)
    queue = [node for node, count in waiting.items() if count == 0]
    resolved = 0
    while queue:
        node = queue.pop()
        resolved += 1
        for child in dependents.get(node, ()):
            waiting[child] -= 1
            if waiting[child] == 0:
                queue.append(child)
    return resolved < len(edges)


def unfinished(states):
    """The states still to finish: pending or in flight. Merged, stuck and cancelled pieces are done with."""
    return [state for state in states if state == "pending" or state in ACTIVE]


def _message_problem(to, states):
    """Why the lead's message to *to* cannot be sent, given the pieces' states so far in the batch, or
    None. Who may message whom is team_messages.refusal's to say when the message is sent."""
    from messenger import team_messages  # it imports PIECE_ID from here

    address = team_messages.parse_address(to)
    if address is None:
        return f"message to {to}: no such address"
    role, pid = address
    if role == "lead":
        return "message to lead: the lead does not message itself"
    if pid and states.get(pid) in (None, *team_messages.CLOSED):
        return f"message to {to}: piece {pid} is not an unfinished piece of this job"
    if role == team_messages.BUILDERS and not any(s not in team_messages.CLOSED for s in states.values()):
        return "message to builders: no piece is unfinished"
    return None


def validate(actions, *, pieces, repos, builders, readable, piece_limit, approved,
             epic_mode=False, epics=(), parallel_pieces=1, messages_left=None, lead_sent=()):
    """Reasons to reject the whole batch (spec: Lead actions); [] when it may be applied.
    *messages_left* is how many more agent messages the job may store; None does not count them.
    *lead_sent* holds the (address, text) pairs the lead sent within the repeat window: the store
    refuses those as repeats (a broadcast skips them), so they are not counted."""
    problems = []
    sending = 0  # messages the batch's message actions store, a broadcast one per unfinished piece
    sent = set(lead_sent)
    states = {p["id"]: p["state"] for p in pieces}
    piece_epics = {p["id"]: p.get("epic_id", "") for p in pieces}
    edges = {p["id"]: list(p["depends_on"]) for p in pieces}
    planned = [dict(e, id=e.get("id", e.get("epic_id"))) for e in epics]
    active_epic = next((e for e in planned if e["state"] != "merged"), None)
    initial_epic_id = active_epic["id"] if active_epic else None
    initial_epic_empty = not any(p.get("epic_id", "") == initial_epic_id for p in pieces)
    applicable_piece_actions = []
    prefix_snapshot = None
    approval_valid = approved
    review_seen = False
    for action in actions:
        if review_seen and any(kind in action for kind in ("plan_epics", "add_pieces", "reassign", "cancel_pieces")):
            problems.append("pieces cannot change after final review in the same batch")
        if "plan_epics" in action:
            if not epic_mode or active_epic is not None:
                problems.append("epics can only be planned before the first or after the last epic")
            if len(planned) + len(action["plan_epics"]) > 20:
                problems.append("a job may have at most 20 epics")
            for epic in action["plan_epics"]:
                if any(e["id"] == epic["id"] for e in planned):
                    problems.append(f"epic id {epic['id']} is already used")
                planned.append({**epic, "state": "pending"})
            active_epic = next((e for e in planned if e["state"] != "merged"), None)
            approval_valid = False
        elif "add_pieces" in action:
            if epic_mode and active_epic is None:
                problems.append("plan an epic before adding pieces")
            for new in action["add_pieces"]:
                if new["id"] in states:
                    problems.append(f"piece id {new['id']} is already used")
                if new["repo"] not in repos:
                    problems.append(f"piece {new['id']}: {new['repo']} is not one of this job's repositories")
                if new["builder"] not in builders:
                    problems.append(f"piece {new['id']}: {new['builder']} is not a builder on this team")
                states[new["id"]] = "pending"
                piece_epics[new["id"]] = active_epic["id"] if epic_mode and active_epic else ""
                edges[new["id"]] = new["depends_on"]
            if prefix_snapshot is None:
                applicable_piece_actions.append(action)
            if epic_mode:
                approval_valid = False
            for new in action["add_pieces"]:
                for dep in new["depends_on"]:
                    if dep not in states:
                        problems.append(f"piece {new['id']} depends on unknown piece {dep}")
                    elif states[dep] == "cancelled":
                        problems.append(f"piece {new['id']} depends on cancelled piece {dep}")
        elif "reassign" in action:
            if epic_mode:
                approval_valid = False
            for pid, agent in action["reassign"].items():
                if epic_mode and (active_epic is None or piece_epics.get(pid) != active_epic["id"]):
                    problems.append(f"piece {pid} is outside the active epic")
                if states.get(pid) not in ("pending", "stuck"):
                    problems.append(f"piece {pid} cannot be reassigned now")
                else:
                    states[pid] = "pending"  # a reassigned stuck piece is unfinished work again
                if agent not in builders:
                    problems.append(f"{agent} is not a builder on this team")
        elif "cancel_pieces" in action:
            if epic_mode:
                approval_valid = False
            for pid in action["cancel_pieces"]:
                # Cancellation is idempotent. A cancelled piece is already
                # resolved, including when it was cancelled earlier in this
                # same batch, so repeating the request must not reject it.
                if states.get(pid) == "cancelled":
                    continue
                if epic_mode and (active_epic is None or piece_epics.get(pid) != active_epic["id"]):
                    problems.append(f"piece {pid} is outside the active epic")
                if pid not in states or states[pid] in ("merged", "cancelled"):
                    problems.append(f"piece {pid} cannot be cancelled")
                else:
                    states[pid] = "cancelled"
        elif "message" in action:
            # Checked against the states so far, so a piece added earlier in the batch may be messaged.
            to, text = action["message"]["to"], action["message"]["text"]
            problem = _message_problem(to, states)
            if problem:
                problems.append(problem)
            else:
                targets = ([pid for pid, state in states.items() if state not in ("merged", "cancelled")]
                           if to == "builders" else [to])
                new = {(target, text) for target in targets} - sent
                sending += len(new)
                sent |= new
        elif "read_repos" in action:
            if prefix_snapshot is None:
                # _apply stops at read_repos; later actions cannot fill a parallel plan.
                prefix_snapshot = (active_epic, dict(states), dict(piece_epics), dict(edges))
            problems += [f"{r} cannot be read" for r in action["read_repos"] if not readable(r)]
        elif "final_review" in action:
            review_seen = True
            waiting = sorted(pid for pid, state in states.items() if state == "pending" or state in ACTIVE)
            if waiting:
                problems.append(f"final review needs every piece merged, stuck or cancelled: {', '.join(waiting)}")
        elif "done" in action:
            if not approval_valid:
                problems.append("done needs an approving review of the current scope")
            waiting = sorted(pid for pid, state in states.items() if state == "pending" or state in ACTIVE)
            if waiting:
                problems.append(f"done needs every piece merged, stuck or cancelled: {', '.join(waiting)}")
    if messages_left is not None and sending > messages_left:
        problems.append(f"the batch sends {sending} messages and the job may send {max(0, messages_left)} more")
    if len(unfinished(states.values())) > piece_limit:
        problems.append(f"a job may have at most {piece_limit} unfinished pieces at once")
    elif _cycle(edges):
        problems.append("piece dependencies form a cycle")
    if epic_mode and parallel_pieces > 1 and initial_epic_empty and applicable_piece_actions:
        if prefix_snapshot is not None:
            active_epic, states, piece_epics, edges = prefix_snapshot
        # The first batch may create the epic and its pieces together.
        initial_epic_id = active_epic["id"] if active_epic else None
        added = {new["id"] for action in applicable_piece_actions for new in action["add_pieces"]}
        ready = [pid for pid in added if piece_epics.get(pid) == initial_epic_id
                 and states[pid] == "pending" and all(states.get(dep) == "merged" for dep in edges[pid])]
        if len(ready) < min(2, parallel_pieces) and not any(
                action.get("serial_reason") for action in applicable_piece_actions):
            problems.append(
                f"initial epic plan has only {len(ready)} ready piece(s) for {parallel_pieces} parallel slots; "
                "add independent near-term pieces now, or give add_pieces a serial_reason naming the concrete "
                "merged-code prerequisite or why the whole request fits one piece")
    return problems


def _agent_message(message, earlier):
    # The id is what marks the message delivered once the run's batch is taken (TeamRunner._lead_finished).
    return {"id": message["id"], "from": message["from"], "piece": message["from_piece"], "text": message["text"],
            "urgent": message["urgent"], "at": message["at"], "earlier": earlier}


def lead_state(*, request, messages, repos, builders, pieces, final_reviews, checkpoint, limits,
               epics=(), context=(), epic_mode=False, agent_messages=None, message_refusals=()):
    """The lead's state file. *agent_messages* is Store.lead_inbox's result: the team's messages to
    the lead no run has had yet, and the newest an earlier run had, listed first and marked earlier.
    *message_refusals* are the previous run's message actions that the store refused when applied."""
    keep = ("id", "epic_id", "repo", "title", "description", "acceptance", "builder", "depends_on", "state",
            "pr_url", "review_notes", "note")
    # The controller still validates actions against every stored piece. The
    # lead only needs the recent completed work in detail; older completions
    # are counted per repository so multi-day jobs do not grow the state file
    # by one full record for every historical merge.
    merged = [p for p in pieces if p["state"] == "merged"]
    recent_ids = {p["id"] for p in merged[-20:]}
    older = {repo: 0 for repo in repos}
    visible = []
    for p in pieces:
        if p["state"] == "merged" and p["id"] not in recent_ids:
            older[p["repo"]] = older.get(p["repo"], 0) + 1
        else:
            visible.append({k: p.get(k, [] if k == "review_notes" else "") for k in keep})
    state = {"request": request, "messages": list(messages), "repos": list(repos), "builders": list(builders),
            "pieces": visible, "older_merged_by_repo": {repo: count for repo, count in older.items() if count},
            "final_reviews": list(final_reviews), "checkpoint": checkpoint, "limits": dict(limits)}
    inbox = agent_messages or {}
    state["agent_messages"] = ([_agent_message(m, True) for m in inbox.get("earlier", ())]
                               + [_agent_message(m, False) for m in inbox.get("messages", ())])
    if inbox.get("more"):
        state["agent_messages_more"] = True  # the rest wait for the next run
    state["message_refusals"] = [{"to": r["to"], "text": r["text"], "error": r["error"]} for r in message_refusals]
    if epic_mode:
        state["epics"] = list(epics)
    if epic_mode or context:
        state["team_context"] = list(context)
    return state
