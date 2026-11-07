"""Carry the fleet's and Vapula's state over when a Gitea repository is transferred or renamed.

    PYTHONPATH=~/agent-fleet/controller python3 -m fleet.repo_moved OLD/NAME NEW/NAME [--apply]

Run it on the controller host after the transfer, with Vapula stopped and no scan running.
Without --apply it only lists what it would change (the database part is tried and rolled
back, so a clash shows up here too). It holds the scanner's lock for the whole run, so no scan
starts meanwhile. It refuses while the fleet's queue or Vapula still has live work under the
old name, since queued work dispatches by the name it was queued under, and it refuses
when anything would clash with state already kept under the new name: then nothing is
changed. A dry run still lists every planned change before it refuses, so its exit status
(2 on a refusal) tells a script whether --apply would go through.

What it moves (vap-bhwi), each only when it is there:
- every `repo` column and every name in a `*_json` list or object key in Vapula's database;
- the fleet queue's finished beads (their external_ref and metadata repo), so the next scan
  matches them to the moved repository's issues instead of queueing those again;
- the repository's Beads memory workspace, BEADS_ROOT/<owner>-<name>;
- scanner state keyed by the name: the maintenance state file, archived e2e evidence, the
  review-mining schedule, the open-pull head cache and the maintained-repos view;
- fleet-settings.json entries naming the repository (repo_trusted_labelers, bot_grant_skip).

Names are matched exactly as Gitea spells them, because the scanner keys its state files by
that spelling. Per-run workspaces are re-cloned each run and are not moved. The shared Beads
database is named in the repository's own .fleet.json, so a transfer does not change it.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SCAN_LOCK = "scanner.lock"  # agent-fleet-scan.py SCAN_LOCK
LOWERCASED = {"fleet_pulls"}  # store.py keeps these names lower-cased
LIVE_THREAD_STATES = ("queued", "starting", "running", "leading", "final-review", "epic-final-pending",
                      "stopping")
REF_PREFIXES = ("gitea-", "bead-", "upkeep-assessment-")  # sync.py, bead_work.py, agent-fleet-scan.py


class Refused(Exception):
    pass


def default_paths():
    home = Path.home()
    from fleet import beads, maintenance_view, settings

    def queue_write(bead_id, external_ref, repo):
        if external_ref is not None:
            beads.run(["update", bead_id, "--external-ref", external_ref])
        if repo is not None:
            beads.set_metadata(bead_id, repo=repo)

    return {
        "state": Path(os.environ.get("FLEET_STATE_DIR") or home / ".local/state/agent-fleet"),
        "beads_root": Path(os.environ.get("BEADS_ROOT") or home / "agent-fleet/beads"),
        "settings": settings.default_path(),
        "maintenance_view": maintenance_view.path(),
        "vapula_db": Path(os.environ.get("VAPULA_DB") or home / ".local/state/vapula/vapula.db"),
        "queue": beads.list_all,
        "queue_write": queue_write,
        "gitea_name": _gitea_name,
    }


def _gitea_name(repo):
    """Gitea's spelling of *repo* (following a transfer), or None when Gitea is not configured."""
    url = os.environ.get("GITEA_URL", "")
    token_file = Path.home() / ".config/agent-fleet/gitea-token"
    if not url or not token_file.is_file():
        return None
    from vapula import gitea
    return gitea.Client(url, token_file.read_text().strip()).canonical_repo(repo)


def _same(a, b):
    return isinstance(a, str) and a.casefold() == b.casefold()


def _q(name):
    """An SQL identifier, quoted."""
    return '"' + name.replace('"', '""') + '"'


def _slug(repo):
    return repo.replace("/", "-")


def _rename(path_from, path_to, what, plan, conflicts):
    if not path_from.exists():
        return
    if path_to.exists():
        conflicts.append(f"{what}: both {path_from} and {path_to} exist; merge them by hand")
        return

    def move():
        path_to.parent.mkdir(parents=True, exist_ok=True)
        path_from.rename(path_to)
    plan.append((f"move {what}: {path_from} -> {path_to}", move))


def _rewrite_json(path, what, change, plan, conflicts):
    """Plan writing *path* back when change(data) returns True (it edits data in place); a
    string it returns instead is a conflict."""
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return
    changed = change(data)
    if isinstance(changed, str):
        conflicts.append(f"{what} in {path}: {changed}")
    elif changed:
        def write():
            temp = path.with_name(f".{path.name}.moving")
            temp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.replace(temp, path)
        plan.append((f"update {what} in {path}", write))


def _move_key(mapping, old, new):
    """Rename *old*'s key in *mapping* to *new*: True, False when absent, or a conflict text."""
    if not isinstance(mapping, dict):
        return False
    key = next((k for k in mapping if k == old), None)
    if key is None:
        return False
    if new in mapping:
        return f"both {old} and {new} are there"
    mapping[new] = mapping.pop(key)
    return True


def _moved_json(raw, old, new):
    """*raw* with *old* replaced by *new* as a list item or object key, or None when unchanged."""
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    if isinstance(value, list) and old in value:
        return json.dumps([new if item == old else item for item in value])
    if isinstance(value, dict) and old in value and new not in value:
        return json.dumps({(new if key == old else key): item for key, item in value.items()})
    return None


def _queue(rows, old, new):
    """(open work still under *old*, [(bead id, new external_ref or None, new repo or None)])."""
    live, rewrites = [], []
    for row in rows:
        metadata = row.get("metadata") or {}
        ref = row.get("external_ref") or ""
        prefix = next((p for p in REF_PREFIXES if ref.startswith(f"{p}{old}#")), None)
        if prefix is None and metadata.get("repo") != old:
            continue
        if row.get("status") != "closed":
            live.append(row.get("id") or "?")
            continue
        rewrites.append((row["id"], f"{prefix}{new}#{ref[len(prefix) + len(old) + 1:]}" if prefix else None,
                         new if metadata.get("repo") == old else None))
    return live, rewrites


def _vapula_db(db_path, old, new, apply):
    """Move *old* to *new* in Vapula's database in one transaction, committed only with *apply*.
    Returns ([(table, column, rows)], live thread ids); raises Refused on a clash."""
    if not db_path.exists():
        return [], []
    db = sqlite3.connect(db_path, timeout=30)
    try:
        db.execute("BEGIN IMMEDIATE")
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        live = []
        if "threads" in tables:
            marks = ", ".join("?" for _ in LIVE_THREAD_STATES)
            live = [row[0] for row in db.execute(
                f"SELECT id FROM threads WHERE lower(repo) = lower(?) AND state IN ({marks})", (old, *LIVE_THREAD_STATES))]
        changed = []
        for table in tables:
            columns = [row[1] for row in db.execute(f"PRAGMA table_info({_q(table)})")]
            if "repo" in columns:
                stored = old.lower() if table in LOWERCASED else old
                target = new.lower() if table in LOWERCASED else new
                n = db.execute(f"UPDATE {_q(table)} SET repo = ? WHERE repo = ?", (target, stored)).rowcount
                if n:
                    changed.append((table, "repo", n))
            for column in (c for c in columns if c.endswith("_json")):
                n = 0
                for rowid, raw in db.execute(f"SELECT rowid, {_q(column)} FROM {_q(table)} "
                                             f"WHERE instr({_q(column)}, ?) > 0", (json.dumps(old),)).fetchall():
                    moved = _moved_json(raw, old, new)
                    if moved is not None:
                        db.execute(f"UPDATE {_q(table)} SET {_q(column)} = ? WHERE rowid = ?", (moved, rowid))
                        n += 1
                if n:
                    changed.append((table, column, n))
        if apply and not live:
            db.commit()
        else:
            db.rollback()
        return changed, live
    except sqlite3.IntegrityError as exc:
        db.rollback()
        raise Refused(f"Vapula's database already has rows under {new} that clash with {old}'s ({exc}); "
                      "nothing was changed") from None
    finally:
        db.close()


def _spellings(paths, old):
    """Other spellings of *old* the fleet or Vapula stored (the scanner uses Gitea's)."""
    found = set()
    for row in paths["queue"]():
        name = (row.get("metadata") or {}).get("repo")
        if _same(name, old) and name != old:
            found.add(name)
    root = paths["beads_root"]
    if root.is_dir():
        found.update(entry.name for entry in root.iterdir()
                     if _same(entry.name, _slug(old)) and entry.name != _slug(old))
    return sorted(found)


def build_plan(old, new, paths):
    """([(description, action)], [conflict]) for the file state of *old* (not the database)."""
    plan, conflicts = [], []
    state = paths["state"]
    _rename(paths["beads_root"] / _slug(old), paths["beads_root"] / _slug(new), "Beads memory workspace",
            plan, conflicts)
    maintenance = state / "maintenance"
    _rename(maintenance / (hashlib.sha256(old.encode()).hexdigest() + ".json"),
            maintenance / (hashlib.sha256(new.encode()).hexdigest() + ".json"), "maintenance state", plan, conflicts)
    _rename(state / "e2e-evidence" / hashlib.sha256(old.encode()).hexdigest()[:16],
            state / "e2e-evidence" / hashlib.sha256(new.encode()).hexdigest()[:16], "e2e evidence", plan, conflicts)
    _rewrite_json(state / "review-mining.json", "the review-mining schedule",
                  lambda data: _move_key(data.get("repos") if isinstance(data, dict) else None, old, new),
                  plan, conflicts)

    def pull_heads(data):
        if not isinstance(data, dict):
            return False
        keys = [k for k in data if k.rsplit("#", 1)[0] == old]
        clashes = [f"{new}#{k.rsplit('#', 1)[1]}" for k in keys if f"{new}#{k.rsplit('#', 1)[1]}" in data]
        if clashes:
            return f"{', '.join(clashes)} already there"
        for key in keys:
            data[f"{new}#{key.rsplit('#', 1)[1]}"] = data.pop(key)
        return bool(keys)
    _rewrite_json(maintenance / "open-pull-heads.json", "the open-pull head cache", pull_heads, plan, conflicts)
    _rewrite_json(paths["maintenance_view"], "the maintained-repos view",
                  lambda data: _move_key(data, old, new), plan, conflicts)

    def fleet_settings(data):
        fleet = data.get("fleet") if isinstance(data, dict) else None
        if not isinstance(fleet, dict):
            return False
        changed = False
        labelers = fleet.get("repo_trusted_labelers")
        if isinstance(labelers, dict):
            key = next((k for k in labelers if _same(k, old)), None)
            if key is not None:
                if any(_same(k, new) for k in labelers):
                    return f"repo_trusted_labelers names both {key} and {new}"
                fleet["repo_trusted_labelers"] = {(new if k == key else k): v for k, v in labelers.items()}
                changed = True
        skip = fleet.get("bot_grant_skip")
        if isinstance(skip, list) and any(_same(item, old) for item in skip):
            fleet["bot_grant_skip"] = [new if _same(item, old) else item for item in skip]
            changed = True
        return changed
    _rewrite_json(paths["settings"], "fleet settings", fleet_settings, plan, conflicts)
    return plan, conflicts


def _conflict_refusal(conflicts):
    return (f"{len(conflicts)} conflict(s) with state already under the new name, listed above; "
            "remove the stale entries (usually the old name's) and run again; nothing was changed")


def run(old, new, apply=False, paths=None, out=print):
    """Move *old*'s state to *new*; returns the number of changes made (or planned).
    Raises Refused, having changed nothing, when it cannot be done whole."""
    for name in (old, new):
        if not REPO.fullmatch(name):
            raise Refused(f"{name!r} is not owner/name")
    if old == new:
        raise Refused("the old and new names are the same")
    paths = paths or default_paths()
    gitea_name = paths["gitea_name"](new)
    if gitea_name is None:
        out(f"note: Gitea is not configured here, so {new}'s spelling was not checked")
    elif gitea_name != new:
        raise Refused(f"Gitea names it {gitea_name}; run again with that spelling")
    paths["state"].mkdir(parents=True, exist_ok=True)
    with (paths["state"] / SCAN_LOCK).open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("a fleet scan is running; run this again once it has finished") from None
        others = _spellings(paths, old)
        if others:
            raise Refused(f"the fleet stored this repository as {', '.join(others)}; run again with that spelling")
        live, queue_rewrites = _queue(paths["queue"](), old, new)
        if live:
            raise Refused(f"the fleet still has open work queued under {old}: {', '.join(live)}; "
                          "let it finish or close it first")
        plan, conflicts = build_plan(old, new, paths)
        changed, live_threads = _vapula_db(paths["vapula_db"], old, new, apply=False)  # a clash raises here
        if live_threads:
            raise Refused(f"Vapula still has live work under {old}: {', '.join(live_threads)}; let it finish first")
        for conflict in conflicts:
            out(f"conflict: {conflict}")
        if conflicts and apply:
            raise Refused(_conflict_refusal(conflicts))
        steps = []
        if changed:
            steps.append(("update Vapula's database: " + ", ".join(f"{t}.{c} ({n})" for t, c, n in changed),
                          lambda: _vapula_db(paths["vapula_db"], old, new, apply=True)))
        if queue_rewrites:
            steps.append((f"point {len(queue_rewrites)} finished fleet queue beads at {new}",
                          lambda: [paths["queue_write"](*rewrite) for rewrite in queue_rewrites]))
        steps += plan
        if not steps and not conflicts:
            out(f"nothing stored under {old}")
            return 0
        for description, action in steps:  # the database first: if it clashes, nothing else moved
            out(("" if apply else "would ") + description)
            if apply:
                action()
        if conflicts:  # only a dry run gets here: it listed the plan, and now fails like --apply would
            raise Refused(_conflict_refusal(conflicts))
        out("done; start Vapula again" if apply else "dry run: nothing changed; run again with --apply")
        return len(steps)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Carry fleet and Vapula state over to a moved repository.")
    parser.add_argument("old", help="the repository's old owner/name, spelled as Gitea spelled it")
    parser.add_argument("new", help="its new owner/name, spelled as Gitea spells it")
    parser.add_argument("--apply", action="store_true", help="make the changes (default: only list them)")
    args = parser.parse_args(argv)
    try:
        run(args.old, args.new, apply=args.apply)
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
