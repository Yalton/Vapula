"""Reviewer verdict files for team jobs (spec: Pieces step 3, Final review)."""

from pathlib import Path

from messenger import plan

PIECE_FILE = ".fleet-review.json"
FINAL_FILE = ".fleet-final-review.json"
LIMIT = 65536
ITEMS, ITEM_LIMIT = 20, 1000
SHAPES = {"piece": (PIECE_FILE, ("approve", "changes"), "notes"),
          "final": (FINAL_FILE, ("approve", "gaps"), "gaps")}


def _validate(data, kind, source):
    name, verdicts, list_key = SHAPES[kind]
    if not isinstance(data, dict) or data.get("verdict") not in verdicts:
        return None, f"{source} needs a verdict of {' or '.join(verdicts)}"
    if set(data) - {"verdict", list_key}:
        return None, f"{source} may only hold verdict and {list_key}"
    items = data.get(list_key, [])
    if not isinstance(items, list) or len(items) > ITEMS:
        return None, f"{source}: {list_key} must be a list of at most {ITEMS} items"
    if data["verdict"] != "approve" and not items:
        return None, f"{source}: a {data['verdict']} verdict needs at least one of {list_key}"
    cleaned = [plan._clean(i) if isinstance(i, str) else "" for i in items]
    if any(not 1 <= len(i) <= ITEM_LIMIT for i in cleaned):
        return None, f"{source}: each of {list_key} needs 1-{ITEM_LIMIT} characters"
    return {"verdict": data["verdict"], list_key: cleaned}, ""


def read_verdict(workspace, kind, final_message=None):
    name, _, _ = SHAPES[kind]
    path = Path(workspace) / name
    existed = path.exists() or path.is_symlink()
    raw = plan._take(path, LIMIT)
    if raw is None:
        if existed:
            return None, f"{name} is present but unreadable"
        if final_message is None:
            return None, f"the reviewer wrote no {name}"
        if not isinstance(final_message, str):
            return None, "final assistant message is not text"
        try:
            raw = final_message.encode("utf-8")
        except UnicodeEncodeError:
            return None, "final assistant message is not valid UTF-8 text"
        data, problem = plan._json(raw, LIMIT)
        if problem:
            return None, f"final assistant message {problem}"
        return _validate(data, kind, "final assistant message")
    data, problem = plan._json(raw, LIMIT)
    if problem:
        return None, f"{name} {problem}"
    return _validate(data, kind, name)
