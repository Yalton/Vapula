"""The lead's input and output files for team jobs (spec: Lead actions)."""

from __future__ import annotations

import re

from messenger import plan
from messenger.pieces import ACTIVE

LEAD_FILE = ".fleet-lead.json"
STATE_FILE = ".fleet-lead-state.json"
ACTIONS = ("say", "read_repos", "ask_repo", "add_pieces", "reassign", "cancel_pieces", "final_review", "done")
PIECE_ID = re.compile(r"p[0-9]{1,3}")
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TEXT_LIMIT = 4000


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
    extra = set(raw) - {kind, "why"}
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
        return {kind: [_piece(p, i) for i, p in enumerate(value, 1)]}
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


def validate(actions, *, pieces, repos, builders, readable, piece_limit, approved):
    """Reasons to reject the whole batch (spec: Lead actions); [] when it may be applied."""
    problems = []
    states = {p["id"]: p["state"] for p in pieces}
    edges = {p["id"]: list(p["depends_on"]) for p in pieces}
    for action in actions:
        if "add_pieces" in action:
            for new in action["add_pieces"]:
                if new["id"] in states:
                    problems.append(f"piece id {new['id']} is already used")
                if new["repo"] not in repos:
                    problems.append(f"piece {new['id']}: {new['repo']} is not one of this job's repositories")
                if new["builder"] not in builders:
                    problems.append(f"piece {new['id']}: {new['builder']} is not a builder on this team")
                states[new["id"]] = "pending"
                edges[new["id"]] = new["depends_on"]
            for new in action["add_pieces"]:
                for dep in new["depends_on"]:
                    if dep not in states:
                        problems.append(f"piece {new['id']} depends on unknown piece {dep}")
                    elif states[dep] == "cancelled":
                        problems.append(f"piece {new['id']} depends on cancelled piece {dep}")
        elif "reassign" in action:
            for pid, agent in action["reassign"].items():
                if states.get(pid) not in ("pending", "stuck"):
                    problems.append(f"piece {pid} cannot be reassigned now")
                else:
                    states[pid] = "pending"  # a reassigned stuck piece is unfinished work again
                if agent not in builders:
                    problems.append(f"{agent} is not a builder on this team")
        elif "cancel_pieces" in action:
            for pid in action["cancel_pieces"]:
                if pid not in states or states[pid] in ("merged", "cancelled"):
                    problems.append(f"piece {pid} cannot be cancelled")
                else:
                    states[pid] = "cancelled"
        elif "read_repos" in action:
            problems += [f"{r} cannot be read" for r in action["read_repos"] if not readable(r)]
        elif "done" in action:
            if not approved:
                problems.append("done needs an approving final review since the last merge")
            waiting = sorted(pid for pid, state in states.items() if state == "pending" or state in ACTIVE)
            if waiting:
                problems.append(f"done needs every piece merged, stuck or cancelled: {', '.join(waiting)}")
    if len(unfinished(states.values())) > piece_limit:
        problems.append(f"a job may have at most {piece_limit} unfinished pieces at once")
    elif _cycle(edges):
        problems.append("piece dependencies form a cycle")
    return problems


def lead_state(*, request, messages, repos, builders, pieces, final_reviews, checkpoint, limits):
    keep = ("id", "repo", "title", "description", "acceptance", "builder", "depends_on", "state",
            "pr_url", "review_notes", "note")
    return {"request": request, "messages": list(messages), "repos": list(repos), "builders": list(builders),
            "pieces": [{k: p.get(k, "" if k != "review_notes" else []) for k in keep} for p in pieces],
            "final_reviews": list(final_reviews), "checkpoint": checkpoint, "limits": dict(limits)}
