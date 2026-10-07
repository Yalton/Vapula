"""Reviewer verdict files for team jobs (spec: Pieces step 3, Final review)."""

from pathlib import Path

from messenger import plan

PIECE_FILE = ".fleet-review.json"
FINAL_FILE = ".fleet-final-review.json"
LIMIT = 65536
ITEMS, ITEM_LIMIT = 20, 1000
SHAPES = {"piece": (PIECE_FILE, ("approve", "changes"), "notes"),
          "final": (FINAL_FILE, ("approve", "gaps"), "gaps")}


def read_verdict(workspace, kind):
    name, verdicts, list_key = SHAPES[kind]
    raw = plan._take(Path(workspace) / name, LIMIT)
    if raw is None:
        return None, f"the reviewer wrote no {name}"
    data, problem = plan._json(raw, LIMIT)
    if not isinstance(data, dict) or data.get("verdict") not in verdicts:
        return None, problem or f"{name} needs a verdict of {' or '.join(verdicts)}"
    if set(data) - {"verdict", list_key}:
        return None, f"{name} may only hold verdict and {list_key}"
    items = data.get(list_key, [])
    if not isinstance(items, list) or len(items) > ITEMS:
        return None, f"{list_key} must be a list of at most {ITEMS} items"
    cleaned = [plan._clean(i) if isinstance(i, str) else "" for i in items]
    if any(not 1 <= len(i) <= ITEM_LIMIT for i in cleaned):
        return None, f"each of {list_key} needs 1-{ITEM_LIMIT} characters"
    return {"verdict": data["verdict"], list_key: cleaned}, ""
