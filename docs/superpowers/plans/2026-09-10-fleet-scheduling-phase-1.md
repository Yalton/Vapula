# Fleet Scheduling Phase 1 — Beads-backed dispatch

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the fleet scanner's label-and-assignment scheduling with a Beads work queue projected one-way from Gitea, so issues are claimed atomically and worked in dependency order.

**Architecture:** Gitea stays the place humans file issues and the dependency graph lives. Each scan projects enrolled repositories' `agent`-labelled issues into a single central Beads database on devhost, keyed by `--external-ref`. Dispatch then asks Beads for ready work with `bd ready --claim`, which is one atomic transaction, and spawns a Canvas worker. Reconcile reads Canvas status to release dead workers.

**Tech Stack:** Python 3 standard library only (no third-party imports — the scanner runs inside the Canvas container with no install step), `bd` 1.2.2 CLI invoked via `subprocess` with `--json`, Gitea 1.25.5 REST API, Canvas REST API.

**Spec:** `docs/superpowers/specs/2026-09-10-fleet-scheduling-design.md`

## Scope

This plan covers spec migration steps 0, 1 and 2 only. Steps 3–6 (integration branch, tier routing and escalation, CI remediation onto beads, Codex fleet) are separate plans, written after this one has run clean. Phase 1 on its own produces working software: the fleet claims and works issues in dependency order through Beads, with no `staged` label and no assignment race.

**Deliberately NOT in this phase** — these stay exactly as they are today and get replaced in later phases:

- The `integration` branch. Workers still branch from the repository default branch and `dependency_branch()` still resolves a prerequisite's PR branch.
- Tier routing and escalation. Everything runs on the local fleet.
- CI remediation. Still driven by `<!-- agent-ci-fix -->` marker comments.

## Global Constraints

- Python 3 standard library only. No `pip install` is available in the automation sandbox.
- The scanner is executed by the Canvas automation at `/home/openhands/.openhands/agent-fleet-scan.py`, which is the host path `~/.openhands/agent-fleet-scan.py`. **Deploying to `~/openhands/` (no dot) does nothing.**
- `bd` lives at `/home/openhands/.openhands/agent-tools/bd` in the container, and the host copy requires `sudo` to read.
- Canvas reports `execution_status` in **lowercase** (`"error"`, `"finished"`, `"running"`). Normalise case before comparing.
- `bd list` hides closed issues unless `--all` is passed.
- Tests run with `python3 -m unittest OpenHands/devhost/test_<name>.py` from the repository root.
- Never trust Gitea's `?labels=` filter as a guarantee; `repo_has_label()` must gate every repository.
- No agent may push to or merge a repository's default branch.

## File Structure

| File | Responsibility |
|---|---|
| `OpenHands/devhost/fleet/__init__.py` | Package marker, empty |
| `OpenHands/devhost/fleet/beads.py` | Every `bd` invocation. Nothing else in the codebase shells out to `bd`. |
| `OpenHands/devhost/fleet/sync.py` | One-way projection of Gitea issues and dependencies into Beads |
| `OpenHands/devhost/agent-fleet-scan.py` | Scan cycle orchestration; existing Gitea/Canvas helpers stay here |
| `OpenHands/devhost/deploy.sh` | Copy scanner and package to devhost, verify checksums |
| `OpenHands/devhost/test_fleet_beads.py` | Tests for `beads.py` |
| `OpenHands/devhost/test_fleet_sync.py` | Tests for `sync.py` |
| `OpenHands/devhost/test_agent_fleet_scan.py` | Existing tests, extended |

The scanner is already over 800 lines and this phase adds a queue client and a sync adapter, so those go in a package beside it rather than into the same file. Python puts the script's own directory on `sys.path`, so `from fleet import beads` resolves once `fleet/` sits next to `agent-fleet-scan.py` in the deployed location too — which is why Task 2 exists before any of it.

---

### Task 1: Version control baseline

**Files:**
- Create: `.gitignore`
- Create: git repository at repository root

**Interfaces:**
- Produces: a git repository, so every later task can commit and any step can be reverted.

**Note:** `/data/projects/Projects/Tech/Homelab/LocalAIDevStack` and `/home/user/Documents/Projects/Tech/Homelab/LocalAIDevStack` are the same inode, so this creates one repository visible at both paths.

- [ ] **Step 1: Confirm there is no repository yet**

Run: `git status`
Expected: `fatal: not a git repository`

- [ ] **Step 2: Initialise and write .gitignore**

```bash
git init
```

```gitignore
__pycache__/
*.pyc
*.zip
```

- [ ] **Step 3: Commit the current state as the baseline**

```bash
git add -A
git commit -m "chore: baseline before Beads scheduling migration"
```

- [ ] **Step 4: Verify the baseline is recorded**

Run: `git log --oneline -1 && git status --short`
Expected: one commit listed, no unstaged changes.

---

### Task 2: Deployment script with checksum verification

**Files:**
- Create: `OpenHands/devhost/deploy.sh`

**Interfaces:**
- Produces: `deploy.sh`, used by every later task to put code on devhost. It copies `agent-fleet-scan.py` and the `fleet/` package to `~/.openhands/` and fails loudly if any deployed file's checksum differs from the local one.

**Why this is first:** the single most expensive bug of 2026-09-10 was code deployed to a path nothing executed, which made a working feature look broken for hours. No later task may deploy by hand.

- [ ] **Step 1: Write the script**

```bash
#!/usr/bin/env bash
# Deploy the fleet scanner to the path the Canvas automation actually executes.
# That path is ~/.openhands (dotted) and NOT ~/openhands; deploying to the latter
# silently does nothing, which cost a full evening on 2026-09-10.
set -euo pipefail

HOST="${FLEET_HOST:-yalt@192.168.1.154}"
DEST="\$HOME/.openhands"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

files=("agent-fleet-scan.py" "fleet/__init__.py" "fleet/beads.py" "fleet/sync.py")

echo "staging to ${HOST}"
tar -C "$SRC" -cf - "${files[@]}" | ssh "$HOST" "cat > /tmp/fleet-deploy.tar"

ssh "$HOST" "sudo mkdir -p ${DEST}/fleet \
  && sudo tar -C ${DEST} -xf /tmp/fleet-deploy.tar \
  && rm -f /tmp/fleet-deploy.tar \
  && sudo chown -R 10001:yalt ${DEST}/agent-fleet-scan.py ${DEST}/fleet \
  && sudo chmod 755 ${DEST}/agent-fleet-scan.py"

echo "verifying checksums"
failed=0
for f in "${files[@]}"; do
  local_sum="$(sha256sum "${SRC}/${f}" | cut -d' ' -f1)"
  remote_sum="$(ssh "$HOST" "sudo sha256sum ${DEST}/${f}" | cut -d' ' -f1)"
  if [ "$local_sum" != "$remote_sum" ]; then
    echo "MISMATCH ${f}: local ${local_sum} remote ${remote_sum}" >&2
    failed=1
  else
    echo "  ok ${f}"
  fi
done
[ "$failed" -eq 0 ] || { echo "deploy FAILED" >&2; exit 1; }

ssh "$HOST" "sudo python3 -m py_compile ${DEST}/agent-fleet-scan.py ${DEST}/fleet/*.py"
echo "deploy OK"
```

- [ ] **Step 2: Make it executable and check syntax**

Run: `chmod +x OpenHands/devhost/deploy.sh && bash -n OpenHands/devhost/deploy.sh`
Expected: no output, exit 0.

- [ ] **Step 3: Commit**

```bash
git add OpenHands/devhost/deploy.sh
git commit -m "feat: add checksum-verifying deploy script for the fleet scanner"
```

---

### Task 3: Beads client — read operations

**Files:**
- Create: `OpenHands/devhost/fleet/__init__.py` (empty)
- Create: `OpenHands/devhost/fleet/beads.py`
- Test: `OpenHands/devhost/test_fleet_beads.py`

**Interfaces:**
- Produces:
  - `BD_BIN: str` — path to the `bd` binary
  - `DB_DIR: pathlib.Path` — directory holding the central database
  - `run(args: list[str], *, actor: str | None = None) -> str` — raw stdout
  - `run_json(args: list[str], *, actor: str | None = None) -> Any` — parsed JSON, `[]` for empty output
  - `list_all() -> list[dict]` — every bead including closed ones
  - `index_by_external_ref() -> dict[str, dict]` — `external_ref` to bead

- [ ] **Step 1: Write failing tests**

```python
"""Tests for the Beads client. Every bd invocation in the fleet goes through it."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import beads


class RunJsonTests(unittest.TestCase):
    def test_empty_output_is_an_empty_list_not_a_crash(self):
        with patch.object(beads, "run", return_value=""):
            self.assertEqual(beads.run_json(["list"]), [])

    def test_actor_is_passed_before_the_subcommand(self):
        seen = {}

        def fake_run(args, capture_output, text, check):
            seen["args"] = args
            return type("R", (), {"stdout": "[]"})()

        with patch.object(beads.subprocess, "run", side_effect=fake_run):
            beads.run(["ready", "--claim"], actor="claude-fleet")

        self.assertIn("--actor", seen["args"])
        self.assertLess(seen["args"].index("--actor"), seen["args"].index("ready"))
        self.assertEqual(seen["args"][seen["args"].index("--actor") + 1], "claude-fleet")


class ListAllTests(unittest.TestCase):
    def test_list_all_passes_the_all_flag_so_closed_beads_are_included(self):
        captured = {}

        def fake_run_json(args, actor=None):
            captured["args"] = args
            return []

        with patch.object(beads, "run_json", side_effect=fake_run_json):
            beads.list_all()

        self.assertIn("--all", captured["args"])

    def test_index_by_external_ref_skips_beads_without_one(self):
        rows = [
            {"id": "a", "external_ref": "gitea-o/r#1"},
            {"id": "b", "external_ref": ""},
            {"id": "c"},
        ]
        with patch.object(beads, "list_all", return_value=rows):
            index = beads.index_by_external_ref()

        self.assertEqual(list(index), ["gitea-o/r#1"])
        self.assertEqual(index["gitea-o/r#1"]["id"], "a")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_beads.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'fleet'`

- [ ] **Step 3: Write the implementation**

Create `OpenHands/devhost/fleet/__init__.py` as an empty file, then `OpenHands/devhost/fleet/beads.py`:

```python
"""The fleet's only route to the bd CLI.

Beads owns every runtime scheduling fact: what is ready, who claimed it, how many
attempts it has had, and which Canvas conversation is working it. Keeping all bd
invocations here means the queue has one client rather than shelling out from
wherever it is convenient.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

BD_BIN = os.environ.get(
    "BD_BIN",
    next(
        (
            p
            for p in (
                "/home/openhands/.openhands/agent-tools/bd",
                str(Path.home() / ".local/bin/bd"),
            )
            if Path(p).exists()
        ),
        "bd",
    ),
)

# One central database for every project, rather than a .beads/ directory
# committed into each repository: the queue is projected from Gitea, so it is
# rebuildable rather than precious, and agents never commit queue state into the
# repository they are working in.
DB_DIR = Path(os.environ.get("FLEET_BEADS_DIR") or "/home/openhands/.openhands/beads/fleet")


def run(args, *, actor=None):
    """Invoke bd and return stdout. Global flags precede the subcommand."""
    command = [BD_BIN, "-C", str(DB_DIR)]
    if actor:
        command += ["--actor", actor]
    command += args
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return result.stdout


def run_json(args, *, actor=None):
    """bd prints nothing at all for some empty results, which json.loads rejects."""
    out = run(args + ["--json"], actor=actor).strip()
    if not out:
        return []
    return json.loads(out)


def list_all():
    """Every bead, including closed ones.

    `bd list` hides closed issues by default. The sync needs them: a bead closed
    because its work merged must not be recreated from the still-open Gitea issue
    on the next scan.
    """
    return run_json(["list", "--all"])


def index_by_external_ref():
    return {
        bead["external_ref"]: bead
        for bead in list_all()
        if bead.get("external_ref")
    }
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_beads.py -v`
Expected: 4 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/__init__.py OpenHands/devhost/fleet/beads.py OpenHands/devhost/test_fleet_beads.py
git commit -m "feat: add Beads client for the fleet queue"
```

---

### Task 4: Beads client — write operations

**Files:**
- Modify: `OpenHands/devhost/fleet/beads.py`
- Test: `OpenHands/devhost/test_fleet_beads.py`

**Interfaces:**
- Produces:
  - `create(title, *, body, external_ref, metadata, labels=None) -> str` returning the new bead id
  - `set_metadata(bead_id, **fields) -> None`
  - `close(bead_id) -> None`
  - `reopen(bead_id) -> None`
  - `dep_add(blocked_id, blocker_id) -> None`
  - `ready_claim(*, actor, labels=None, exclude_labels=None) -> dict | None`

- [ ] **Step 1: Write failing tests**

Append to `OpenHands/devhost/test_fleet_beads.py`, before the `__main__` block:

```python
class WriteTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def record(args, actor=None):
            self.calls.append(args)
            return [{"id": "fleet-abc"}]

        self.patcher = patch.object(beads, "run_json", side_effect=record)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_create_sends_external_ref_and_metadata_as_json(self):
        bead_id = beads.create(
            "Add the task model",
            body="Depends on nothing",
            external_ref="gitea-o/r#2",
            metadata={"repo": "o/r", "base": "master"},
        )

        args = self.calls[0]
        self.assertEqual(bead_id, "fleet-abc")
        self.assertEqual(args[args.index("--external-ref") + 1], "gitea-o/r#2")
        self.assertEqual(
            json.loads(args[args.index("--metadata") + 1]),
            {"repo": "o/r", "base": "master"},
        )

    def test_set_metadata_sends_one_key_value_pair_per_field(self):
        beads.set_metadata("fleet-abc", conversation_id="conv-1", attempts_local=2)

        args = self.calls[0]
        pairs = [args[i + 1] for i, a in enumerate(args) if a == "--set-metadata"]
        self.assertCountEqual(pairs, ["conversation_id=conv-1", "attempts_local=2"])

    def test_dep_add_orders_blocked_before_blocker(self):
        beads.dep_add("fleet-dependent", "fleet-prerequisite")

        self.assertEqual(
            self.calls[0][:4], ["dep", "add", "fleet-dependent", "fleet-prerequisite"]
        )

    def test_ready_claim_returns_none_when_nothing_is_ready(self):
        self.patcher.stop()
        with patch.object(beads, "run_json", return_value=[]):
            self.assertIsNone(beads.ready_claim(actor="local-fleet"))
        self.patcher.start()

    def test_ready_claim_returns_the_single_claimed_bead(self):
        self.patcher.stop()
        with patch.object(beads, "run_json", return_value=[{"id": "fleet-xyz"}]):
            claimed = beads.ready_claim(actor="local-fleet", labels=["tier:local"])
        self.patcher.start()

        self.assertEqual(claimed["id"], "fleet-xyz")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_beads.py -v`
Expected: FAIL with `AttributeError: module 'fleet.beads' has no attribute 'create'`

- [ ] **Step 3: Write the implementation**

Append to `OpenHands/devhost/fleet/beads.py`:

```python
def _first(rows):
    """bd returns a list for some commands and a bare object for others."""
    if isinstance(rows, dict):
        return rows
    return rows[0] if rows else None


def create(title, *, body, external_ref, metadata, labels=None):
    args = [
        "create", title,
        "-d", body,
        "--external-ref", external_ref,
        "--metadata", json.dumps(metadata, sort_keys=True),
    ]
    if labels:
        args += ["-l", ",".join(labels)]
    return _first(run_json(args))["id"]


def set_metadata(bead_id, **fields):
    args = ["update", bead_id]
    for key, value in sorted(fields.items()):
        args += ["--set-metadata", f"{key}={value}"]
    run_json(args)


def close(bead_id):
    run_json(["close", bead_id])


def reopen(bead_id):
    run_json(["update", bead_id, "--status", "open"])


def dep_add(blocked_id, blocker_id):
    """Record that *blocked_id* depends on *blocker_id*, matching bd's argument
    order: `bd dep add <blocked> <blocker>`."""
    run_json(["dep", "add", blocked_id, blocker_id])


def ready_claim(*, actor, labels=None, exclude_labels=None):
    """Atomically claim the first ready bead, or None if there is none.

    This is the whole claiming mechanism. bd applies blocker-aware semantics and
    the claim in one transaction, so two scanners cannot take the same bead and
    there is no assignment race to lose.
    """
    args = ["ready", "--claim"]
    for label in labels or []:
        args += ["--label", label]
    for label in exclude_labels or []:
        args += ["--exclude-label", label]
    return _first(run_json(args, actor=actor))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_beads.py -v`
Expected: 9 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/beads.py OpenHands/devhost/test_fleet_beads.py
git commit -m "feat: add Beads write and claim operations"
```

---

### Task 5: Gitea-to-Beads sync adapter

**Files:**
- Create: `OpenHands/devhost/fleet/sync.py`
- Test: `OpenHands/devhost/test_fleet_sync.py`

**Interfaces:**
- Consumes: `fleet.beads.index_by_external_ref`, `create`, `close`, `dep_add`
- Produces:
  - `external_ref(repo: str, number: int) -> str` returning `gitea-<repo>#<number>`
  - `sync_repo(repo, issues, blockers_for, existing) -> dict[str, str]` mapping external ref to bead id

`issues` is the list of Gitea issue dicts, `blockers_for(number) -> list[int]` returns the issue numbers blocking a given issue, and `existing` is the index from `beads.index_by_external_ref()`. Passing these in rather than fetching them keeps the adapter pure and testable without a Gitea server.

- [ ] **Step 1: Write failing tests**

```python
"""Tests for the one-way projection of Gitea issues into Beads."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import sync


def issue(number, title="t", body="b", state="open"):
    return {"number": number, "title": title, "body": body, "state": state}


class SyncRepoTests(unittest.TestCase):
    def setUp(self):
        self.created = []
        self.closed = []
        self.deps = []

        self.patches = [
            patch("fleet.sync.beads.create", side_effect=self._create),
            patch("fleet.sync.beads.close", side_effect=self.closed.append),
            patch("fleet.sync.beads.dep_add", side_effect=lambda a, b: self.deps.append((a, b))),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _create(self, title, *, body, external_ref, metadata, labels=None):
        self.created.append(external_ref)
        return f"bead-for-{external_ref}"

    def test_new_issue_becomes_a_bead_keyed_by_external_ref(self):
        sync.sync_repo("o/r", [issue(1)], lambda n: [], existing={})

        self.assertEqual(self.created, ["gitea-o/r#1"])

    def test_existing_issue_is_not_created_twice(self):
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "open"}}

        sync.sync_repo("o/r", [issue(1)], lambda n: [], existing=existing)

        self.assertEqual(self.created, [])

    def test_closed_bead_is_never_recreated_from_a_still_open_gitea_issue(self):
        # A bead closes when its PR merges into integration, which does not close
        # the Gitea issue. Recreating it here would resurrect finished work.
        existing = {"gitea-o/r#1": {"id": "bead-1", "status": "closed"}}

        sync.sync_repo("o/r", [issue(1)], lambda n: [], existing=existing)

        self.assertEqual(self.created, [])

    def test_dependencies_are_mirrored_as_beads_links(self):
        issues = [issue(1), issue(2)]

        sync.sync_repo("o/r", issues, lambda n: [1] if n == 2 else [], existing={})

        self.assertIn(("bead-for-gitea-o/r#2", "bead-for-gitea-o/r#1"), self.deps)

    def test_a_blocker_outside_the_synced_set_is_skipped_rather_than_crashing(self):
        sync.sync_repo("o/r", [issue(2)], lambda n: [99], existing={})

        self.assertEqual(self.deps, [])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_sync.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'fleet.sync'`

- [ ] **Step 3: Write the implementation**

```python
"""Project Gitea issues into Beads. One way, always.

Gitea owns issue text, state, labels and the dependency graph. Beads owns every
runtime fact. Nothing in this module writes to Gitea, and nothing reads runtime
state back out of it, so a single fact never has two writers -- which is the
failure that produced the double-promotion bug this design replaces.
"""

from __future__ import annotations

from . import beads


def external_ref(repo, number):
    return f"gitea-{repo}#{number}"


def sync_repo(repo, issues, blockers_for, existing):
    """Upsert *issues* as beads and mirror their dependencies.

    Returns a mapping of external reference to bead id for everything in the
    synced set, so the caller can resolve beads without a second lookup.
    """
    ids = {}

    for issue in issues:
        ref = external_ref(repo, issue["number"])
        known = existing.get(ref)
        if known:
            # Closed beads are left closed. A bead closes when its work merges,
            # which does not close the Gitea issue, so an open Gitea issue is not
            # evidence that the work is outstanding.
            ids[ref] = known["id"]
            continue
        ids[ref] = beads.create(
            issue["title"],
            body=issue.get("body") or "",
            external_ref=ref,
            metadata={"repo": repo, "issue": issue["number"]},
        )

    for issue in issues:
        ref = external_ref(repo, issue["number"])
        for blocker in blockers_for(issue["number"]):
            blocker_ref = external_ref(repo, blocker)
            if blocker_ref not in ids:
                # The blocker is not agent-labelled, or lives elsewhere. Recording
                # a link to a bead that does not exist would corrupt the graph.
                continue
            beads.dep_add(ids[ref], ids[blocker_ref])

    return ids
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_sync.py -v`
Expected: 5 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/sync.py OpenHands/devhost/test_fleet_sync.py
git commit -m "feat: add one-way Gitea to Beads sync adapter"
```

---

### Task 6: Read Gitea's native dependency graph

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Produces: `blockers(repo, number, token) -> list[int]` — the issue numbers blocking a given issue, read from Gitea's native dependency API.

Gitea 1.25.5 exposes `GET /repos/{owner}/{repo}/issues/{index}/dependencies`, verified returning `200 []` on `yalt/agent-integration-lab` with `enable_issue_dependencies: true`. This replaces the `Depends on #N` regex, which takes only the first match and so silently loses a second prerequisite.

- [ ] **Step 1: Write failing test**

Append to `OpenHands/devhost/test_agent_fleet_scan.py`, before the `__main__` block:

```python
class BlockersTests(unittest.TestCase):
    def test_blockers_reads_giteas_native_dependency_endpoint(self):
        seen = {}

        def fake_gitea(path, token, method="GET", payload=None):
            seen["path"] = path
            return [{"number": 1}, {"number": 2}]

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            result = scan.blockers("o/r", 3, "token")

        self.assertEqual(seen["path"], "/repos/o/r/issues/3/dependencies")
        self.assertEqual(result, [1, 2])

    def test_no_dependencies_is_an_empty_list(self):
        with patch.object(scan, "gitea", return_value=None):
            self.assertEqual(scan.blockers("o/r", 3, "token"), [])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL with `AttributeError: module 'agent_fleet_scan' has no attribute 'blockers'`

- [ ] **Step 3: Write the implementation**

Add to `OpenHands/devhost/agent-fleet-scan.py`, next to `dependency_branch()`:

```python
def blockers(repo, number, token):
    """Issue numbers blocking *number*, from Gitea's native dependency graph.

    Replaces parsing "Depends on #N" out of the issue body: re.search takes only
    the first match, so an issue with two prerequisites silently lost one, and
    nothing checked for cycles.
    """
    found = gitea(f"/repos/{repo}/issues/{number}/dependencies", token) or []
    return [dep["number"] for dep in found]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: 16 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: read blockers from Gitea's native dependency graph"
```

---

### Task 7: Wire the sync into the scan, observing only

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`

**Interfaces:**
- Consumes: `fleet.sync.sync_repo`, `fleet.beads.index_by_external_ref`, `blockers`, `open_issues`
- Produces: `sync_all(repos, token) -> dict[str, str]` — the combined external-ref-to-bead-id map for every enrolled repository.

Dispatch is untouched in this task. The scanner keeps claiming and spawning exactly as it does today; the sync runs alongside so its output can be compared against Gitea before anything depends on it.

- [ ] **Step 1: Write failing test**

Append to `OpenHands/devhost/test_agent_fleet_scan.py`:

```python
class SyncAllTests(unittest.TestCase):
    def test_each_enrolled_repo_is_synced_with_its_own_issues(self):
        synced = []

        def fake_sync_repo(repo, issues, blockers_for, existing):
            synced.append((repo, [i["number"] for i in issues]))
            return {}

        with patch.object(scan, "open_issues", side_effect=lambda r, t: [{"number": 1}]), \
                patch.object(scan.beads, "index_by_external_ref", return_value={}), \
                patch.object(scan.sync, "sync_repo", side_effect=fake_sync_repo):
            scan.sync_all(["o/a", "o/b"], "token")

        self.assertEqual(synced, [("o/a", [1]), ("o/b", [1])])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL with `AttributeError: module 'agent_fleet_scan' has no attribute 'sync_all'`

- [ ] **Step 3: Put the package on the path for the existing test module**

`test_agent_fleet_scan.py` loads the scanner by file path with `importlib`, which
does not put the scanner's directory on `sys.path`. The moment the scanner imports
`fleet`, that test module fails to load. Add this above the `importlib` block in
`OpenHands/devhost/test_agent_fleet_scan.py`:

```python
import sys

sys.path.insert(0, str(Path(__file__).parent))
```

- [ ] **Step 4: Write the implementation**

Add the import near the top of `agent-fleet-scan.py`, after the standard library imports:

```python
from fleet import beads, sync
```

and the function beside the other scan phases:

```python
def sync_all(repos, token):
    """Project every enrolled repository's agent issues into Beads.

    The index is read once per scan rather than once per repository: it is a
    single bd invocation covering every project, and reading it repeatedly would
    let one repository's sync see a stale view of another's.
    """
    existing = beads.index_by_external_ref()
    ids = {}
    for repo in repos:
        ids.update(sync.sync_repo(
            repo,
            open_issues(repo, token),
            lambda number, r=repo: blockers(r, number, token),
            existing,
        ))
    return ids
```

Call it in `main()` immediately after `repos` is resolved, guarded so a dry run changes nothing:

```python
    if not args.dry_run:
        sync_all(repos, token)
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: 17 tests, OK

- [ ] **Step 6: Create the database directory on devhost**

```bash
ssh yalt@192.168.1.154 'sudo -u "#10001" mkdir -p ~/.openhands/beads/fleet && cd ~/.openhands/beads/fleet && sudo -u "#10001" ~/.openhands/agent-tools/bd init --quiet'
```

- [ ] **Step 7: Deploy and verify against real data**

Run: `./OpenHands/devhost/deploy.sh`
Expected: `deploy OK`

Then let one cron cycle pass and compare the projection against Gitea:

```bash
ssh yalt@192.168.1.154 'sudo ~/.openhands/agent-tools/bd -C ~/.openhands/beads/fleet list --all --json' | python3 -m json.tool
```

Expected: one bead per open `agent`-labelled issue across enrolled repositories, each with the right `external_ref`. Confirm the dependency links match Gitea with `bd ... dep tree` or `bd ... blocked --json`.

- [ ] **Step 8: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: project Gitea issues into Beads on every scan"
```

---

### Task 8: Reset the lab repository

**Files:** none — this operates on `yalt/agent-integration-lab` through the Gitea API.

**Interfaces:**
- Produces: a clean six-issue chain to act as the acceptance test for Tasks 9 and 10.

This is spec migration step 0, approved on 2026-09-10. It destroys PRs #13, #14 and #15 and the `fix/issue-*` branches. It runs only after Task 7 is verified, so the sync has been exercised against real data first.

- [ ] **Step 1: Disable the automation so the reset is not raced**

```bash
ssh yalt@192.168.1.154 'K=$(sudo cat ~/.openhands/agent-canvas/api-key.txt); curl -s -X PATCH -H "X-Session-API-Key: $K" -H "Content-Type: application/json" -d "{\"enabled\": false}" http://127.0.0.1:8000/api/automation/v1/427816ee-7f48-40cd-a5c7-a283780d7661'
```

Verify: re-read the automation and confirm `"enabled": false`.

- [ ] **Step 2: Record what is about to be destroyed**

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; B="https://gitea.example/api/v1/repos/yalt/agent-integration-lab"; curl -s -H "Authorization: token $T" "$B/pulls?state=all&limit=50" > /tmp/lab-prs-before.json; wc -l /tmp/lab-prs-before.json'
```

- [ ] **Step 3: Close the bot PRs and delete their branches**

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; B="https://gitea.example/api/v1/repos/yalt/agent-integration-lab"
for pr in 13 14 15; do
  curl -s -X PATCH -H "Authorization: token $T" -H "Content-Type: application/json" -d "{\"state\":\"closed\"}" "$B/pulls/$pr" > /dev/null
done
for br in fix/issue-1 fix/issue-2 fix/issue-3; do
  curl -s -X DELETE -H "Authorization: token $T" "$B/branches/$br" > /dev/null
done
curl -s -H "Authorization: token $T" "$B/branches" | python3 -c "import json,sys; [print(b[\"name\"]) for b in json.load(sys.stdin)]"'
```

Expected: only `master` remains.

- [ ] **Step 4: Restore the issues to their starting state**

Unassign the bot from every issue and put **all six** on the `agent` label, removing
`staged` entirely.

This is the point of the redesign and it is easy to get wrong: readiness is now
computed from the dependency graph, not stored in a label. `open_issues()` filters
on `agent`, so an issue left as `staged` never enters the sync, never becomes a
bead, and can never be reported as blocked. Every issue in the chain carries
`agent` from the start, and `bd ready` is what decides that only #1 is workable.

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; B="https://gitea.example/api/v1/repos/yalt/agent-integration-lab"
AGENT_ID=$(curl -s -H "Authorization: token $T" "$B/labels?limit=100" | python3 -c "
import json,sys
print([l[\"id\"] for l in json.load(sys.stdin) if l[\"name\"]==\"agent\"][0])
")
for n in 1 2 3 4 5 6; do
  curl -s -X PATCH -H "Authorization: token $T" -H "Content-Type: application/json" -d "{\"assignees\":[]}" "$B/issues/$n" > /dev/null
  curl -s -X PUT -H "Authorization: token $T" -H "Content-Type: application/json" -d "{\"labels\":[$AGENT_ID]}" "$B/issues/$n/labels" > /dev/null
done
curl -s -H "Authorization: token $T" "$B/issues?state=open&type=issues&limit=50" | python3 -c "
import json,sys
for i in json.load(sys.stdin):
    print(i[\"number\"], [l[\"name\"] for l in i[\"labels\"]], [a[\"login\"] for a in (i[\"assignees\"] or [])])
"'
```

Expected: all six issues show exactly `['agent']` and no assignees.

- [ ] **Step 5: Declare the dependencies natively**

Replace the `Depends on #N` prose with real Gitea dependencies: #2 blocked by #1, #3 by #2, #4 by #3, #5 by #4, #6 by #5.

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; B="https://gitea.example/api/v1/repos/yalt/agent-integration-lab"
for n in 2 3 4 5 6; do
  curl -s -X POST -H "Authorization: token $T" -H "Content-Type: application/json" -d "{\"owner\":\"yalt\",\"repo\":\"agent-integration-lab\",\"index\": $((n-1))}" "$B/issues/$n/dependencies" > /dev/null
done
for n in 2 3 4 5 6; do
  echo -n "issue $n blocked by: "
  curl -s -H "Authorization: token $T" "$B/issues/$n/dependencies" | python3 -c "import json,sys; print([d[\"number\"] for d in json.load(sys.stdin)])"
done'
```

Expected: each issue reports exactly its predecessor, and each POST returns
HTTP 201. The body must carry `owner` and `repo` as well as `index`: with `index`
alone Gitea returns 404 `IsErrRepoNotExist`, verified 2026-09-11.

- [ ] **Step 6: Clear the Beads database so it reprojects cleanly**

```bash
ssh yalt@192.168.1.154 'sudo rm -rf ~/.openhands/beads/fleet && sudo -u "#10001" mkdir -p ~/.openhands/beads/fleet && cd ~/.openhands/beads/fleet && sudo -u "#10001" ~/.openhands/agent-tools/bd init --quiet'
```

---

### Task 9: Dispatch through `bd ready --claim`

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `beads.ready_claim`, `beads.set_metadata`, `spawn`
- Produces: `dispatch(token, key, bot, max_spawn, dry_run) -> int` returning the number of workers spawned.

`ready_claim` returns beads whose blockers are all closed, so dependency ordering needs no logic here. The bead's `metadata.repo` and `metadata.issue` identify the Gitea issue to work.

- [ ] **Step 1: Write failing tests**

```python
class DispatchTests(unittest.TestCase):
    def _bead(self, number):
        return {
            "id": f"fleet-{number}",
            "metadata": {"repo": "o/r", "issue": number},
        }

    def test_claims_and_spawns_until_the_cap_is_reached(self):
        claims = [self._bead(1), self._bead(2), self._bead(3)]
        spawned = []

        with patch.object(scan.beads, "ready_claim", side_effect=claims), \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan, "gitea", return_value={"number": 1, "title": "t", "body": ""}), \
                patch.object(scan, "spawn", side_effect=lambda *a, **k: spawned.append(a) or "conv-1"):
            count = scan.dispatch("token", "key", "bot", max_spawn=2, dry_run=False)

        self.assertEqual(count, 2)
        self.assertEqual(set_metadata.call_count, 2)

    def test_stops_when_nothing_is_ready(self):
        with patch.object(scan.beads, "ready_claim", return_value=None), \
                patch.object(scan, "spawn") as spawn:
            count = scan.dispatch("token", "key", "bot", max_spawn=2, dry_run=False)

        self.assertEqual(count, 0)
        spawn.assert_not_called()

    def test_a_failed_launch_reopens_the_bead_rather_than_stranding_it(self):
        with patch.object(scan.beads, "ready_claim", side_effect=[self._bead(1), None]), \
                patch.object(scan.beads, "reopen") as reopen, \
                patch.object(scan, "gitea", return_value={"number": 1, "title": "t", "body": ""}), \
                patch.object(scan, "spawn", side_effect=RuntimeError("canvas down")):
            count = scan.dispatch("token", "key", "bot", max_spawn=1, dry_run=False)

        self.assertEqual(count, 0)
        reopen.assert_called_once_with("fleet-1")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL with `AttributeError: module 'agent_fleet_scan' has no attribute 'dispatch'`

- [ ] **Step 3: Write the implementation**

```python
FLEET_ACTOR = os.environ.get("FLEET_ACTOR", "local-fleet")


def dispatch(token, key, bot, max_spawn, dry_run):
    """Claim ready beads and start a worker for each.

    bd applies blocker-aware semantics inside the claim, so an issue whose
    prerequisite is still open is never returned and dependency ordering needs no
    code here. A claim that cannot be turned into a running worker is handed back
    immediately rather than left in_progress with nothing working it.
    """
    spawned = 0
    while spawned < max_spawn:
        bead = beads.ready_claim(actor=FLEET_ACTOR)
        if not bead:
            break
        repo = bead["metadata"]["repo"]
        number = bead["metadata"]["issue"]
        issue = gitea(f"/repos/{repo}/issues/{number}", token)
        if dry_run:
            print(f"  {repo}#{number}: would spawn")
            spawned += 1
            continue
        try:
            conversation = spawn(repo, issue, bot, token, key, False)
        except Exception as exc:  # noqa: BLE001 - a claim must not outlive its launch
            beads.reopen(bead["id"])
            print(f"  {repo}#{number}: launch failed ({exc}); bead reopened", file=sys.stderr)
            continue
        beads.set_metadata(bead["id"], conversation_id=conversation)
        spawned += 1
        print(f"  {repo}#{number}: claimed {bead['id']} and spawned {conversation}")
    return spawned
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: 20 tests, OK

- [ ] **Step 5: Replace the old issue loop in `main()`**

Delete the `for repo in repos: for issue in open_issues(...)` block that claims and spawns, and call `dispatch()` in its place. Leave the CI remediation loop untouched.

- [ ] **Step 6: Run the full suite and deploy**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_fleet_sync.py`
Expected: all OK

Run: `./OpenHands/devhost/deploy.sh`
Expected: `deploy OK`

- [ ] **Step 7: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: dispatch work by atomically claiming ready beads"
```

---

### Task 10: Reconcile workers through Beads, and delete the old machinery

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Modify: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `beads.list_all`, `beads.reopen`, `beads.set_metadata`, `has_open_pr`, `canvas`
- Produces: `reconcile(token, key) -> None`

- [ ] **Step 1: Write failing tests**

```python
class BeadReconcileTests(unittest.TestCase):
    def _in_progress(self, conversation="conv-1"):
        return [{
            "id": "fleet-1",
            "status": "in_progress",
            "metadata": {"repo": "o/r", "issue": 1, "conversation_id": conversation},
        }]

    def test_dead_worker_without_a_pr_reopens_the_bead(self):
        with patch.object(scan.beads, "list_all", return_value=self._in_progress()), \
                patch.object(scan, "has_open_pr", return_value=False), \
                patch.object(scan, "canvas", return_value={"execution_status": "error"}), \
                patch.object(scan, "gitea") as gitea, \
                patch.object(scan.beads, "reopen") as reopen:
            scan.reconcile("token", "key")

        reopen.assert_called_once_with("fleet-1")
        self.assertTrue(any("comments" in c.args[0] for c in gitea.call_args_list))

    def test_running_worker_is_left_alone(self):
        with patch.object(scan.beads, "list_all", return_value=self._in_progress()), \
                patch.object(scan, "has_open_pr", return_value=False), \
                patch.object(scan, "canvas", return_value={"execution_status": "running"}), \
                patch.object(scan.beads, "reopen") as reopen:
            scan.reconcile("token", "key")

        reopen.assert_not_called()

    def test_unreachable_canvas_retains_the_claim(self):
        with patch.object(scan.beads, "list_all", return_value=self._in_progress()), \
                patch.object(scan, "has_open_pr", return_value=False), \
                patch.object(scan, "canvas", side_effect=RuntimeError("canvas down")), \
                patch.object(scan.beads, "reopen") as reopen:
            scan.reconcile("token", "key")

        reopen.assert_not_called()

    def test_a_bead_with_an_open_pr_is_left_alone_even_when_the_worker_is_dead(self):
        with patch.object(scan.beads, "list_all", return_value=self._in_progress()), \
                patch.object(scan, "has_open_pr", return_value=True), \
                patch.object(scan, "canvas", return_value={"execution_status": "finished"}), \
                patch.object(scan.beads, "reopen") as reopen:
            scan.reconcile("token", "key")

        reopen.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL with `AttributeError: module 'agent_fleet_scan' has no attribute 'reconcile'`

- [ ] **Step 3: Write the implementation**

```python
TERMINAL_STATUSES = {"FINISHED", "STOPPED", "ERROR", "FAILED"}


def reconcile(token, key):
    """Hand back beads whose worker died without producing a pull request.

    Canvas reports execution_status in lowercase, so it is upper-cased before
    comparison. Comparing it raw is why the previous reconciler never released
    anything while its tests passed.
    """
    for bead in beads.list_all():
        if bead.get("status") != "in_progress":
            continue
        metadata = bead.get("metadata") or {}
        repo, number = metadata.get("repo"), metadata.get("issue")
        conversation = metadata.get("conversation_id")
        if not (repo and number and conversation):
            continue
        try:
            if has_open_pr(repo, number, token):
                continue
            status = canvas(f"/api/conversations/{conversation}", key).get("execution_status")
            if (status or "").upper() not in TERMINAL_STATUSES:
                continue  # running, or ambiguous: never duplicate work
            beads.reopen(bead["id"])
            gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
                  {"body": "Worker ended without a pull request; returned to the queue."})
            print(f"  {repo}#{number}: worker {status}; bead reopened")
        except Exception as exc:  # noqa: BLE001 - one bad bead must not abort the scan
            print(f"could not reconcile {bead['id']} ({exc}); claim retained", file=sys.stderr)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: 24 tests, OK

- [ ] **Step 5: Delete the replaced machinery**

Remove from `agent-fleet-scan.py`: `claim()`, `release()`, `is_stale()`, `STALE_CLAIM_MINUTES`, `attempt_count()`, `_worker_launches()`, `_save_worker_launches()`, `record_worker_launch()`, `reconcile_worker_launches()`, `WORKER_LAUNCHES`, and `promote_ready_staged_issues()` with `STAGED_LABEL`. Remove step 8b from `WORKER_PROMPT`. Call `reconcile()` where `reconcile_worker_launches()` was called.

Delete the now-dead tests: `WorkerLifecycleTests` in its entirety.

- [ ] **Step 6: Run the full suite**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_fleet_sync.py`
Expected: all OK, no reference to the deleted names

Run: `grep -nE "promote_ready_staged_issues|STAGED_LABEL|record_worker_launch|is_stale" OpenHands/devhost/agent-fleet-scan.py`
Expected: no output

- [ ] **Step 7: Deploy and re-enable the automation**

Run: `./OpenHands/devhost/deploy.sh`
Expected: `deploy OK`

```bash
ssh yalt@192.168.1.154 'K=$(sudo cat ~/.openhands/agent-canvas/api-key.txt); curl -s -X PATCH -H "X-Session-API-Key: $K" -H "Content-Type: application/json" -d "{\"enabled\": true}" http://127.0.0.1:8000/api/automation/v1/427816ee-7f48-40cd-a5c7-a283780d7661'
```

- [ ] **Step 8: Commit**

```bash
git add -A
git commit -m "refactor: replace label-based claiming with the Beads queue"
```

---

## Acceptance

Phase 1 is done when, on the reset lab repository with only the cron automation running and no manual scanner invocation:

1. Every open `agent`-labelled issue appears as a bead with the correct `external_ref`, and the bead dependency graph matches Gitea's.
2. Only issue #1 is claimable at the start; #2 through #6 are reported by `bd blocked`.
3. A cron-launched worker implements #1 and opens a PR.
4. No issue is ever assigned to two workers, and `bd ready --claim` returns nothing while a bead is `in_progress`.
5. A worker that dies without a PR has its bead reopened on the next scan, with a comment on the Gitea issue — no 45-minute wait.
6. `grep -c staged OpenHands/devhost/agent-fleet-scan.py` returns 0.

Phase 2 (the `integration` branch) then removes the PR stacking that this phase deliberately leaves in place.
