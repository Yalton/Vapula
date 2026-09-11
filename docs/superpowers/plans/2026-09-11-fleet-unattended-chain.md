# Unattended Chain Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A project whose issues are filed and linked by hand runs to completion without supervision, so six chained issues become six merged commits on an `integration` branch and one pull request to review.

**Architecture:** Each enrolled project gets a long-lived `integration` branch. Workers branch from it and target it. The **scheduler** — not the agent — merges a bot pull request once its required check is green, then closes the bead, which unblocks the dependent. An issue that fails twice at its tier is relabelled to the next tier up so the chain does not stall on a weak model.

**Tech Stack:** Python 3 standard library, `bd` 1.2.2, Gitea 1.25.5 REST API, Canvas REST API, Gitea Actions.

**Spec:** `docs/superpowers/specs/2026-09-10-fleet-scheduling-design.md` (migration steps 3 and 4)

## Deviation from the spec, and why

The spec says "an agent may merge its **own** PR into `integration` once CI is green," serialized through `bd merge-slot`.

**This plan has the scheduler merge instead.** The scheduler is already a single process that runs every 15 minutes and already polls commit status for CI remediation. Having it merge means:

- agents need no merge rights on any branch, so the "agents can merge" concession is not needed at all;
- there is no merge race, because there is exactly one scheduler, so `bd merge-slot` is not needed either;
- the merge decision is deterministic Python rather than an instruction a language model may misread.

`merge-slot` stays unused until there is more than one scheduler, which is not now.

## Global Constraints

- Python 3 standard library only. No `pip install` in the automation sandbox.
- Deploy only with `./OpenHands/devhost/deploy.sh`. The automation executes `/home/openhands/.openhands/agent-fleet-scan.py`; `~/openhands/` (no dot) is not executed.
- **Never run `bd` as root on devhost.** It writes `.dolt/noms/manifest` and `.beads/last-touched` as the invoking user and locks out uid 10001. Use `docker exec openhands-agent-canvas ...` for every host-side `bd` call.
- Canvas reports `execution_status` in lowercase.
- `bd list` needs `--all` to include closed beads.
- No agent may push to or merge a repository's **default** branch. `integration` is not the default branch.
- A repository with no required check never auto-merges. Fail closed.
- Tests: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_fleet_sync.py`

## File Structure

| File | Responsibility |
|---|---|
| `OpenHands/devhost/fleet/project.py` | Per-project configuration: tier, ladder, integration branch name |
| `OpenHands/devhost/fleet/merge.py` | Required-check evaluation and the merge decision |
| `OpenHands/devhost/fleet/beads.py` | Queue client; gains label operations for escalation |
| `OpenHands/devhost/fleet/sync.py` | Projection; gains descope closing |
| `OpenHands/devhost/agent-fleet-scan.py` | Scan cycle; gains the merge phase and tier-aware spawning |
| `OpenHands/devhost/test_fleet_project.py` | Tests for `project.py` |
| `OpenHands/devhost/test_fleet_merge.py` | Tests for `merge.py` |

---

### Task 1: Close beads whose issue has left scope

**Files:**
- Modify: `OpenHands/devhost/fleet/sync.py`
- Test: `OpenHands/devhost/test_fleet_sync.py`

**Interfaces:**
- Produces: `sync_repo(repo, issues, blockers_for, existing)` additionally closes any open bead for *repo* whose issue is absent from *issues*.

Removing the `agent` label from an issue currently leaves its bead open and claimable forever. Found on 2026-09-11 when descoping the testbed repositories left seven orphan beads that `bd ready` still returned; the database had to be rebuilt by hand.

- [ ] **Step 1: Write the failing test**

Append to `OpenHands/devhost/test_fleet_sync.py` before the `__main__` block:

```python
class DescopeTests(unittest.TestCase):
    def setUp(self):
        self.closed = []
        self.patches = [
            patch("fleet.sync.beads.create", return_value="bead-new"),
            patch("fleet.sync.beads.close", side_effect=self.closed.append),
            patch("fleet.sync.beads.dep_add"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_a_bead_whose_issue_left_scope_is_closed(self):
        existing = {"gitea-o/r#9": {"id": "bead-9", "status": "open"}}

        sync.sync_repo("o/r", [], lambda n: [], existing=existing)

        self.assertEqual(self.closed, ["bead-9"])

    def test_an_already_closed_bead_is_not_closed_again(self):
        existing = {"gitea-o/r#9": {"id": "bead-9", "status": "closed"}}

        sync.sync_repo("o/r", [], lambda n: [], existing=existing)

        self.assertEqual(self.closed, [])

    def test_another_repositorys_beads_are_untouched(self):
        existing = {"gitea-other/repo#1": {"id": "bead-x", "status": "open"}}

        sync.sync_repo("o/r", [], lambda n: [], existing=existing)

        self.assertEqual(self.closed, [])
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_sync.py -v`
Expected: FAIL, `AssertionError: [] != ['bead-9']`

- [ ] **Step 3: Implement**

In `sync_repo`, after the creation loop and before the dependency loop:

```python
    # An issue that loses the agent label leaves scope. Its bead must close, or
    # it stays claimable forever: bd ready has no idea the issue was descoped.
    prefix = f"gitea-{repo}#"
    for ref, bead in existing.items():
        if not ref.startswith(prefix):
            continue  # another project's bead
        if ref in ids:
            continue  # still in scope
        if bead.get("status") == "closed":
            continue
        beads.close(bead["id"])
```

- [ ] **Step 4: Run to verify it passes**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_sync.py -v`
Expected: 8 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/sync.py OpenHands/devhost/test_fleet_sync.py
git commit -m "fix: close beads whose issue has left scope"
```

---

### Task 2: Per-project configuration

**Files:**
- Create: `OpenHands/devhost/fleet/project.py`
- Test: `OpenHands/devhost/test_fleet_project.py`

**Interfaces:**
- Produces:
  - `DEFAULTS: dict` — `{"integration_branch": "integration", "tier": "local", "ladder": ["local", "claude"]}`
  - `config(repo, fetch) -> dict` — configuration for *repo*, where `fetch(path) -> str | None` returns a file's contents from the repository

Configuration lives in an optional `.fleet.json` at the repository root rather than a central file on devhost, so it is versioned with the project and cannot drift from it. A project without one gets the defaults.

- [ ] **Step 1: Write the failing tests**

```python
"""Tests for per-project fleet configuration."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import project


class ConfigTests(unittest.TestCase):
    def test_a_project_without_a_config_file_gets_the_defaults(self):
        result = project.config("o/r", lambda path: None)

        self.assertEqual(result["integration_branch"], "integration")
        self.assertEqual(result["tier"], "local")
        self.assertEqual(result["ladder"], ["local", "claude"])

    def test_declared_values_override_the_defaults(self):
        raw = json.dumps({"tier": "claude", "integration_branch": "staging"})

        result = project.config("o/r", lambda path: raw)

        self.assertEqual(result["tier"], "claude")
        self.assertEqual(result["integration_branch"], "staging")
        self.assertEqual(result["ladder"], ["local", "claude"])

    def test_unparseable_config_falls_back_to_defaults_rather_than_failing(self):
        result = project.config("o/r", lambda path: "{not json")

        self.assertEqual(result, project.DEFAULTS)

    def test_the_config_is_read_from_the_repository_root(self):
        seen = []

        project.config("o/r", lambda path: seen.append(path) or None)

        self.assertEqual(seen, [".fleet.json"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_project.py -v`
Expected: FAIL, `ModuleNotFoundError: No module named 'fleet.project'`

- [ ] **Step 3: Implement**

```python
"""Per-project fleet configuration.

Kept in the repository as .fleet.json rather than in a central file on devhost,
so it is versioned alongside the project it describes and a project cannot be
configured for a state of the code it no longer has.
"""

from __future__ import annotations

import json

CONFIG_PATH = ".fleet.json"

DEFAULTS = {
    "integration_branch": "integration",
    "tier": "local",
    "ladder": ["local", "claude"],
}


def config(repo, fetch):
    """Configuration for *repo*, defaults where it declares nothing.

    A malformed file yields the defaults rather than an exception: a project
    should not be able to take the whole scan down with a stray comma.
    """
    raw = fetch(CONFIG_PATH)
    if not raw:
        return dict(DEFAULTS)
    try:
        declared = json.loads(raw)
    except ValueError:
        print(f"{repo}: {CONFIG_PATH} is not valid JSON; using defaults")
        return dict(DEFAULTS)
    if not isinstance(declared, dict):
        return dict(DEFAULTS)
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in declared.items() if k in DEFAULTS})
    return merged
```

- [ ] **Step 4: Run to verify it passes**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_project.py -v`
Expected: 4 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/project.py OpenHands/devhost/test_fleet_project.py
git commit -m "feat: add per-project fleet configuration"
```

---

### Task 3: Fetch repository files and ensure the integration branch

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Produces:
  - `fetch_file(repo, path, token) -> str | None` — decoded file contents, `None` when absent
  - `ensure_integration_branch(repo, branch, token) -> None` — creates *branch* from the default branch if missing

- [ ] **Step 1: Write the failing tests**

```python
class IntegrationBranchTests(unittest.TestCase):
    def test_fetch_file_decodes_base64_contents(self):
        import base64
        payload = {"content": base64.b64encode(b"hello").decode(), "encoding": "base64"}

        with patch.object(scan, "gitea", return_value=payload):
            self.assertEqual(scan.fetch_file("o/r", ".fleet.json", "t"), "hello")

    def test_a_missing_file_is_none_rather_than_an_error(self):
        with patch.object(scan, "gitea", side_effect=RuntimeError("404")):
            self.assertIsNone(scan.fetch_file("o/r", ".fleet.json", "t"))

    def test_an_existing_integration_branch_is_left_alone(self):
        with patch.object(scan, "gitea", return_value={"name": "integration"}) as gitea:
            scan.ensure_integration_branch("o/r", "integration", "t")

        self.assertEqual(gitea.call_count, 1)

    def test_a_missing_integration_branch_is_created_from_the_default(self):
        calls = []

        def fake_gitea(path, token, method="GET", payload=None):
            calls.append((path, method, payload))
            if method == "GET" and path.endswith("/branches/integration"):
                raise RuntimeError("404")
            if path == "/repos/o/r":
                return {"default_branch": "master"}
            return {}

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            scan.ensure_integration_branch("o/r", "integration", "t")

        created = [c for c in calls if c[1] == "POST"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][2],
                         {"new_branch_name": "integration", "old_branch_name": "master"})
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL, `AttributeError: module 'agent_fleet_scan' has no attribute 'fetch_file'`

- [ ] **Step 3: Implement**

```python
def fetch_file(repo, path, token):
    """A file's contents from the repository's default branch, or None."""
    try:
        found = gitea(f"/repos/{repo}/contents/{path}", token)
    except Exception:  # noqa: BLE001 - absent is the common case, not an error
        return None
    if not found or found.get("encoding") != "base64":
        return None
    return base64.b64decode(found["content"]).decode()


def ensure_integration_branch(repo, branch, token):
    """Create the integration branch from the default branch if it is missing.

    Agents merge nothing and push only their own branches; this is the one
    branch the scheduler creates, and it is never the default branch.
    """
    try:
        gitea(f"/repos/{repo}/branches/{branch}", token)
        return
    except Exception:  # noqa: BLE001 - absent branch is a 404
        pass
    default = gitea(f"/repos/{repo}", token)["default_branch"]
    gitea(f"/repos/{repo}/branches", token, "POST",
          {"new_branch_name": branch, "old_branch_name": default})
    print(f"  {repo}: created {branch} from {default}")
```

Add `import base64` to the standard library imports.

- [ ] **Step 4: Run to verify it passes**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: 40 tests, OK

- [ ] **Step 5: Verify the branch API against the real server**

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; curl -s -X POST -H "Authorization: token $T" -H "Content-Type: application/json" -d "{\"new_branch_name\":\"integration\",\"old_branch_name\":\"master\"}" https://gitea.example/api/v1/repos/yalt/agent-integration-lab/branches | head -c 200'
```

Expected: HTTP 201 with the new branch object. If the field names differ, correct the implementation to match what the server accepts before continuing.

- [ ] **Step 6: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: fetch repository files and ensure the integration branch"
```

---

### Task 4: The required-check gate

**Files:**
- Create: `OpenHands/devhost/fleet/merge.py`
- Test: `OpenHands/devhost/test_fleet_merge.py`

**Interfaces:**
- Produces: `check_state(statuses) -> str` returning `"green"`, `"red"`, `"pending"` or `"none"`

`"none"` means the repository published no status for the commit at all, which must never auto-merge. A repository without CI would otherwise get unattended merges with nothing verifying them.

- [ ] **Step 1: Write the failing tests**

```python
"""Tests for the merge gate."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import merge


class CheckStateTests(unittest.TestCase):
    def test_no_statuses_at_all_is_none_not_green(self):
        """A repository with no CI must never auto-merge. Treating an empty
        status list as success would hand unattended merge rights to a project
        where nothing is verified."""
        self.assertEqual(merge.check_state([]), "none")

    def test_all_successful_is_green(self):
        self.assertEqual(
            merge.check_state([{"status": "success"}, {"status": "success"}]),
            "green",
        )

    def test_any_failure_is_red(self):
        self.assertEqual(
            merge.check_state([{"status": "success"}, {"status": "failure"}]),
            "red",
        )

    def test_an_unfinished_check_is_pending(self):
        self.assertEqual(
            merge.check_state([{"status": "success"}, {"status": "pending"}]),
            "pending",
        )

    def test_an_error_counts_as_red(self):
        self.assertEqual(merge.check_state([{"status": "error"}]), "red")

    def test_state_is_read_case_insensitively(self):
        self.assertEqual(merge.check_state([{"status": "SUCCESS"}]), "green")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_merge.py -v`
Expected: FAIL, `ModuleNotFoundError: No module named 'fleet.merge'`

- [ ] **Step 3: Implement**

```python
"""Deciding whether a pull request may be merged without a human.

The gate fails closed. Every outcome other than an explicit, complete success
leaves the pull request alone, including the case where the repository publishes
no checks at all -- that is a project which has not earned unattended merges,
not a project that passes.
"""

from __future__ import annotations

RED = {"failure", "error"}
PENDING = {"pending", "running"}


def check_state(statuses):
    """Summarise commit statuses as green, red, pending or none."""
    if not statuses:
        return "none"
    states = [(s.get("status") or "").lower() for s in statuses]
    if any(s in RED for s in states):
        return "red"
    if any(s in PENDING for s in states):
        return "pending"
    if all(s == "success" for s in states):
        return "green"
    return "pending"
```

- [ ] **Step 4: Run to verify it passes**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_merge.py -v`
Expected: 6 tests, OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/merge.py OpenHands/devhost/test_fleet_merge.py
git commit -m "feat: add the required-check gate, failing closed without CI"
```

---

### Task 5: The scheduler merges green pull requests and closes the bead

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `fleet.merge.check_state`, `beads.close`, `beads.index_by_external_ref`
- Produces: `merge_ready_pulls(repo, branch, bot, token) -> int` returning how many were merged

This is the step that makes the chain unattended: merging closes the bead, and closing the bead unblocks the dependent on the very next scan.

- [ ] **Step 1: Write the failing tests**

```python
class MergeReadyPullsTests(unittest.TestCase):
    def _pull(self, number=1, ref="fix/issue-1", base="integration", author="openhands-bot"):
        return {
            "number": number,
            "user": {"login": author},
            "head": {"ref": ref, "sha": "abc123"},
            "base": {"ref": base},
            "body": "Closes #1",
        }

    def test_a_green_bot_pull_into_integration_is_merged_and_its_bead_closed(self):
        merged = []

        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [self._pull()]
            if path.endswith("/status"):
                return {"statuses": [{"status": "success"}]}
            if path.endswith("/merge"):
                merged.append((path, payload))
                return {}
            return {}

        index = {"gitea-o/r#1": {"id": "bead-1", "status": "in_progress"}}
        with patch.object(scan, "gitea", side_effect=fake_gitea), \
                patch.object(scan.beads, "index_by_external_ref", return_value=index), \
                patch.object(scan.beads, "close") as close:
            count = scan.merge_ready_pulls("o/r", "integration", "openhands-bot", "t")

        self.assertEqual(count, 1)
        self.assertEqual(len(merged), 1)
        close.assert_called_once_with("bead-1")

    def test_a_pull_with_no_checks_is_never_merged(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [self._pull()]
            if path.endswith("/status"):
                return {"statuses": []}
            self.fail(f"must not call {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea), \
                patch.object(scan.beads, "index_by_external_ref", return_value={}), \
                patch.object(scan.beads, "close") as close:
            count = scan.merge_ready_pulls("o/r", "integration", "openhands-bot", "t")

        self.assertEqual(count, 0)
        close.assert_not_called()

    def test_a_pull_targeting_the_default_branch_is_never_merged(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [self._pull(base="master")]
            self.fail(f"must not call {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea), \
                patch.object(scan.beads, "index_by_external_ref", return_value={}), \
                patch.object(scan.beads, "close") as close:
            count = scan.merge_ready_pulls("o/r", "integration", "openhands-bot", "t")

        self.assertEqual(count, 0)
        close.assert_not_called()

    def test_a_human_authored_pull_is_never_merged(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [self._pull(author="yalt")]
            self.fail(f"must not call {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea), \
                patch.object(scan.beads, "index_by_external_ref", return_value={}):
            count = scan.merge_ready_pulls("o/r", "integration", "openhands-bot", "t")

        self.assertEqual(count, 0)

    def test_a_red_pull_is_left_for_ci_remediation(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [self._pull()]
            if path.endswith("/status"):
                return {"statuses": [{"status": "failure"}]}
            self.fail(f"must not call {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea), \
                patch.object(scan.beads, "index_by_external_ref", return_value={}), \
                patch.object(scan.beads, "close") as close:
            count = scan.merge_ready_pulls("o/r", "integration", "openhands-bot", "t")

        self.assertEqual(count, 0)
        close.assert_not_called()
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL, `AttributeError: module 'agent_fleet_scan' has no attribute 'merge_ready_pulls'`

- [ ] **Step 3: Implement**

```python
ISSUE_REF = re.compile(r"#(\d+)(?!\d)")


def merge_ready_pulls(repo, branch, bot, token):
    """Merge the bot's green pull requests into *branch* and close their beads.

    The scheduler merges rather than the agent: it is a single process, so there
    is no merge race to serialise, and no agent needs merge rights anywhere.
    Merging is what closes the bead, and closing the bead is what unblocks the
    dependent issue, so this is the step that makes a chain run unattended.
    """
    merged = 0
    index = beads.index_by_external_ref()
    for pull in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if (pull.get("user") or {}).get("login") != bot:
            continue
        if (pull.get("base") or {}).get("ref") != branch:
            continue  # never the default branch
        sha = (pull.get("head") or {}).get("sha")
        status = gitea(f"/repos/{repo}/commits/{sha}/status", token) or {}
        state = merge.check_state(status.get("statuses") or [])
        if state != "green":
            print(f"  {repo}!{pull['number']}: checks {state}; not merging")
            continue
        gitea(f"/repos/{repo}/pulls/{pull['number']}/merge", token, "POST",
              {"Do": "merge"})
        merged += 1
        print(f"  {repo}!{pull['number']}: green, merged into {branch}")

        found = ISSUE_REF.search(pull.get("body") or "")
        if not found:
            continue
        bead = index.get(f"gitea-{repo}#{int(found.group(1))}")
        if bead and bead.get("status") != "closed":
            beads.close(bead["id"])
            print(f"    closed {bead['id']}; dependents unblock on the next scan")
    return merged
```

Add `from fleet import beads, merge, project, sync` to the imports.

- [ ] **Step 4: Run to verify it passes**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: 45 tests, OK

- [ ] **Step 5: Verify the merge API against the real server**

Gitea's merge endpoint takes a `Do` field. Confirm the accepted value before relying on it:

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; curl -s -o /dev/null -w "%{http_code}\n" -X POST -H "Authorization: token $T" -H "Content-Type: application/json" -d "{\"Do\":\"merge\"}" https://gitea.example/api/v1/repos/yalt/agent-integration-lab/pulls/99999/merge'
```

Expected: 404 (no such pull request) rather than 422 (bad request body). A 422 means the field name or value is wrong; correct it before continuing.

- [ ] **Step 6: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: merge green bot pull requests and close their beads"
```

---

### Task 6: Point workers at the integration branch and wire the merge phase

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `project.config`, `fetch_file`, `ensure_integration_branch`, `merge_ready_pulls`
- Produces: `project_settings(repo, token) -> dict`, and a `dispatch` that passes each bead's configured integration branch as the worker's base.

- [ ] **Step 1: Write the failing test**

```python
class WorkerBaseTests(unittest.TestCase):
    def test_a_worker_is_launched_against_the_integration_branch(self):
        bead = {"id": "fleet-1", "metadata": {"repo": "o/r", "issue": 1}}
        seen = {}

        def fake_spawn(repo, issue, bot, token, key, dry_run, base=None):
            seen["base"] = base
            return "conv-1"

        with patch.object(scan.beads, "ready_claim", side_effect=[bead, None]), \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan, "project_settings",
                             return_value={"integration_branch": "integration"}), \
                patch.object(scan, "gitea", return_value={"number": 1, "title": "t", "body": ""}), \
                patch.object(scan, "spawn", side_effect=fake_spawn):
            scan.dispatch("token", "key", "bot", max_spawn=1, dry_run=False)

        self.assertEqual(seen["base"], "integration")
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL, `AttributeError: module 'agent_fleet_scan' has no attribute 'project_settings'`

- [ ] **Step 3: Implement**

```python
def project_settings(repo, token):
    """Configuration for *repo*, read from its own .fleet.json."""
    return project.config(repo, lambda path: fetch_file(repo, path, token))
```

In `dispatch`, replace the spawn call so the base comes from configuration:

```python
        settings = project_settings(repo, token)
        try:
            conversation = spawn(repo, issue, bot, token, key, False,
                                 base=settings["integration_branch"])
```

In `main()`, after the sync and reconcile block and before dispatch:

```python
    if not args.dry_run:
        for repo in repos:
            settings = project_settings(repo, token)
            ensure_integration_branch(repo, settings["integration_branch"], token)
            merge_ready_pulls(repo, settings["integration_branch"], bot, token)
```

- [ ] **Step 4: Run to verify it passes**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_fleet_sync.py OpenHands/devhost/test_fleet_project.py OpenHands/devhost/test_fleet_merge.py`
Expected: all OK

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: work from and merge into the integration branch"
```

---

### Task 7: Continuous integration for the lab repository

**Files:**
- Create, in `yalt/agent-integration-lab`: `.gitea/workflows/ci.yml`

Without this the lab publishes no checks, the gate returns `"none"`, and nothing ever merges. The acceptance test is not honest until the gate has something real to read.

- [ ] **Step 1: Write the workflow**

```yaml
name: ci
on:
  push:
  pull_request:

jobs:
  unit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: Run the test suite
        run: |
          if [ -d tests ]; then
            python -m unittest discover -s tests -v
          else
            echo "no tests directory yet"
          fi
```

- [ ] **Step 2: Commit it to the lab's master branch**

Push directly to `master` in `yalt/agent-integration-lab` (a human may push there; the bot may not).

- [ ] **Step 3: Verify a check is published**

```bash
ssh yalt@192.168.1.154 'T="$(cat ~/.config/agent-fleet/gitea-token)"; B="https://gitea.example/api/v1/repos/yalt/agent-integration-lab"; SHA=$(curl -s -H "Authorization: token $T" "$B/branches/master" | python3 -c "import json,sys; print(json.load(sys.stdin)[\"commit\"][\"id\"])"); curl -s -H "Authorization: token $T" "$B/commits/$SHA/status" | python3 -m json.tool | head -20'
```

Expected: at least one entry in `statuses`. If `statuses` is empty, Gitea Actions is not enabled for the repository — enable it before continuing, because every later step depends on a real check existing.

---

### Task 8: Tier escalation

**Files:**
- Modify: `OpenHands/devhost/fleet/beads.py`, `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_fleet_beads.py`, `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Produces:
  - `beads.set_labels(bead_id, labels)` — replace a bead's labels
  - `next_tier(current, ladder) -> str | None`
  - `escalate(bead, settings, token) -> None` — move a bead up its ladder, or mark it stuck at the top

A chain stalls on one hard issue without this. The local model hit max-iterations on lab issues #3 and #4 on 2026-09-10, twice each.

- [ ] **Step 1: Write the failing tests**

In `test_fleet_beads.py`:

```python
class LabelTests(unittest.TestCase):
    def test_set_labels_replaces_rather_than_adds(self):
        calls = []
        with patch.object(beads, "run_json", side_effect=lambda a, actor=None: calls.append(a) or []):
            beads.set_labels("fleet-1", ["tier:claude"])

        self.assertIn("--set-labels", calls[0])
        self.assertEqual(calls[0][calls[0].index("--set-labels") + 1], "tier:claude")
```

In `test_agent_fleet_scan.py`:

```python
class EscalationTests(unittest.TestCase):
    LADDER = ["local", "claude"]

    def test_next_tier_moves_up_the_ladder(self):
        self.assertEqual(scan.next_tier("local", self.LADDER), "claude")

    def test_the_top_of_the_ladder_has_no_next_tier(self):
        self.assertIsNone(scan.next_tier("claude", self.LADDER))

    def test_an_unknown_tier_starts_at_the_bottom(self):
        self.assertEqual(scan.next_tier("nonsense", self.LADDER), "local")

    def test_two_failures_at_a_tier_escalates_to_the_next(self):
        bead = {"id": "fleet-1", "labels": ["tier:local"],
                "metadata": {"repo": "o/r", "issue": 1, "attempts_local": 2}}

        with patch.object(scan.beads, "set_labels") as set_labels, \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan, "gitea"):
            scan.escalate(bead, {"ladder": self.LADDER}, "token")

        set_labels.assert_called_once_with("fleet-1", ["tier:claude"])

    def test_failing_at_the_top_tier_marks_the_bead_stuck(self):
        bead = {"id": "fleet-1", "labels": ["tier:claude"],
                "metadata": {"repo": "o/r", "issue": 1, "attempts_claude": 2}}

        with patch.object(scan.beads, "set_labels") as set_labels, \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan, "gitea") as gitea:
            scan.escalate(bead, {"ladder": self.LADDER}, "token")

        set_labels.assert_called_once_with("fleet-1", ["agent-stuck"])
        self.assertTrue(any("comments" in c.args[0] for c in gitea.call_args_list))

    def test_one_failure_does_not_escalate(self):
        bead = {"id": "fleet-1", "labels": ["tier:local"],
                "metadata": {"repo": "o/r", "issue": 1, "attempts_local": 1}}

        with patch.object(scan.beads, "set_labels") as set_labels, \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan, "gitea"):
            scan.escalate(bead, {"ladder": self.LADDER}, "token")

        set_labels.assert_not_called()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL, no attribute `set_labels` / `next_tier`

- [ ] **Step 3: Implement**

In `fleet/beads.py`:

```python
def set_labels(bead_id, labels):
    """Replace a bead's labels. Used by escalation, which moves a tier rather
    than accumulating one."""
    run_json(["update", bead_id, "--set-labels", ",".join(labels)])
```

In `agent-fleet-scan.py`:

```python
MAX_ATTEMPTS_PER_TIER = 2
STUCK_LABEL = "agent-stuck"


def current_tier(bead):
    for label in bead.get("labels") or []:
        if label.startswith("tier:"):
            return label.split(":", 1)[1]
    return "local"


def next_tier(current, ladder):
    """The tier above *current*, or None at the top. An unrecognised tier starts
    at the bottom rather than escalating straight to the most expensive one."""
    if current not in ladder:
        return ladder[0]
    position = ladder.index(current)
    return ladder[position + 1] if position + 1 < len(ladder) else None


def escalate(bead, settings, token):
    """Move a repeatedly failing bead up its ladder, or stop and ask for a human.

    Attempts are counted per tier, so a model that cannot do the work is
    replaced rather than retried. Failure is the signal; nothing predicts
    difficulty from the issue text.
    """
    tier = current_tier(bead)
    metadata = bead.get("metadata") or {}
    attempts = int(metadata.get(f"attempts_{tier}") or 0)
    if attempts < MAX_ATTEMPTS_PER_TIER:
        return
    ladder = settings["ladder"]
    repo, number = metadata.get("repo"), metadata.get("issue")
    promoted = next_tier(tier, ladder)
    if promoted is None:
        beads.set_labels(bead["id"], [STUCK_LABEL])
        gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
              {"body": f"Failed {attempts} times at tier `{tier}`, the top of the "
                       f"ladder. Stopping and leaving this for a human."})
        return
    beads.set_labels(bead["id"], [f"tier:{promoted}"])
    gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST",
          {"body": f"Failed {attempts} times at tier `{tier}`; escalating to "
                   f"`{promoted}`."})
```

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m unittest OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: all OK

- [ ] **Step 5: Record the attempt and escalate from reconcile**

In `reconcile`, where a dead worker's bead is reopened, increment the tier's attempt counter and then escalate:

```python
            tier = current_tier(bead)
            attempts = int((bead.get("metadata") or {}).get(f"attempts_{tier}") or 0) + 1
            beads.set_metadata(bead["id"], **{f"attempts_{tier}": attempts})
            beads.reopen(bead["id"])
            escalate({**bead, "metadata": {**(bead.get("metadata") or {}),
                                           f"attempts_{tier}": attempts}},
                     project_settings(repo, token), token)
```

- [ ] **Step 6: Run the full suite and commit**

```bash
python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_fleet_sync.py OpenHands/devhost/test_fleet_project.py OpenHands/devhost/test_fleet_merge.py
git add -A
git commit -m "feat: escalate a repeatedly failing issue to the next tier"
```

---

### Task 9: Spawn the tier's agent

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Produces: `agent_settings(tier) -> dict` — the Canvas `agent_settings` block for a tier.

Verified from `~/.openhands/agent-profiles/claude-fleet.json` on 2026-09-11: an ACP agent is `{"agent_kind": "acp", "acp_server": "claude-code", "acp_model": "sonnet"}`. The local fleet keeps the existing `openhands` block.

- [ ] **Step 1: Write the failing tests**

```python
class AgentSettingsTests(unittest.TestCase):
    def test_the_local_tier_uses_the_openhands_agent(self):
        settings = scan.agent_settings("local")

        self.assertEqual(settings["agent_kind"], "openhands")
        self.assertEqual(settings["llm"]["model"], scan.MODEL)

    def test_the_claude_tier_uses_the_acp_agent(self):
        settings = scan.agent_settings("claude")

        self.assertEqual(settings["agent_kind"], "acp")
        self.assertEqual(settings["acp_server"], "claude-code")
        self.assertEqual(settings["acp_model"], "sonnet")

    def test_an_unknown_tier_falls_back_to_local_rather_than_spending(self):
        self.assertEqual(scan.agent_settings("nonsense")["agent_kind"], "openhands")
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL, no attribute `agent_settings`

- [ ] **Step 3: Implement**

```python
def agent_settings(tier):
    """The Canvas agent configuration for a tier.

    An unrecognised tier falls back to the local model rather than to a paid
    one: a typo in .fleet.json should cost nothing.
    """
    if tier == "claude":
        return {"agent_kind": "acp", "acp_server": "claude-code",
                "acp_model": "sonnet", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    if tier == "codex":
        return {"agent_kind": "acp", "acp_server": "codex",
                "acp_model": "gpt-5.2-codex", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    return {
        "agent_kind": "openhands",
        "agent": "CodeActAgent",
        "llm": {"model": MODEL, "base_url": LLM_BASE_URL, "api_key": "headroom-local"},
        "condenser": {"condenser_kind": "llm_summarizing", "enabled": True,
                      "max_tokens": 22000, "max_size": 80, "keep_first": 2},
    }
```

Change `spawn` to take a `tier` argument and use `agent_settings(tier)` in place of the inline block, and have `dispatch` pass `current_tier(bead)`.

- [ ] **Step 4: Run to verify it passes**

Run: the full suite
Expected: all OK

- [ ] **Step 5: Deploy and verify an ACP conversation is accepted**

Run: `./OpenHands/devhost/deploy.sh`

Then confirm Canvas accepts an ACP agent before relying on escalation, by creating one throwaway conversation with a trivial prompt and checking it reaches `running` rather than erroring immediately. Delete it afterwards.

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: spawn the agent matching a bead's tier"
```

---

### Task 10: Open the review pull request when a project's chain completes

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Produces: `open_review_pull(repo, branch, token) -> int | None` — the pull request number, or `None` when one is unnecessary.

- [ ] **Step 1: Write the failing tests**

```python
class ReviewPullTests(unittest.TestCase):
    def test_a_review_pull_is_opened_when_no_work_remains(self):
        created = {}

        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return []
            if path == "/repos/o/r":
                return {"default_branch": "master"}
            if path.endswith("/compare/master...integration"):
                return {"total_commits": 3}
            if method == "POST" and path.endswith("/pulls"):
                created.update(payload)
                return {"number": 42}
            return {}

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            number = scan.open_review_pull("o/r", "integration", "t")

        self.assertEqual(number, 42)
        self.assertEqual(created["head"], "integration")
        self.assertEqual(created["base"], "master")

    def test_no_pull_is_opened_when_integration_matches_the_default_branch(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return []
            if path == "/repos/o/r":
                return {"default_branch": "master"}
            if path.endswith("/compare/master...integration"):
                return {"total_commits": 0}
            self.fail(f"must not call {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            self.assertIsNone(scan.open_review_pull("o/r", "integration", "t"))

    def test_an_existing_review_pull_is_not_duplicated(self):
        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [{"number": 7, "head": {"ref": "integration"},
                         "base": {"ref": "master"}}]
            if path == "/repos/o/r":
                return {"default_branch": "master"}
            self.fail(f"must not call {path}")

        with patch.object(scan, "gitea", side_effect=fake_gitea):
            self.assertIsNone(scan.open_review_pull("o/r", "integration", "t"))
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py -v`
Expected: FAIL, no attribute `open_review_pull`

- [ ] **Step 3: Implement**

```python
def open_review_pull(repo, branch, token):
    """Open a single integration-to-default pull request for a human to review.

    Opened, never merged. This is the one place a person is required, and it is
    one review of the whole chain rather than one per issue.
    """
    default = gitea(f"/repos/{repo}", token)["default_branch"]
    for pull in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if ((pull.get("head") or {}).get("ref") == branch
                and (pull.get("base") or {}).get("ref") == default):
            return None  # already waiting on a human
    comparison = gitea(f"/repos/{repo}/compare/{default}...{branch}", token) or {}
    if not comparison.get("total_commits"):
        return None  # nothing to review
    created = gitea(f"/repos/{repo}/pulls", token, "POST", {
        "title": f"Integrate agent work into {default}",
        "body": f"Automated: every agent issue in this project is complete.\n\n"
                f"{comparison['total_commits']} commit(s) on `{branch}`. "
                f"Review and merge when satisfied. Nothing merges this automatically.",
        "head": branch,
        "base": default,
    })
    print(f"  {repo}: opened review pull request !{created['number']}")
    return created["number"]
```

Call it in `main()` for each repository after dispatch, only when that repository has no open or in-progress beads left.

- [ ] **Step 4: Run to verify it passes**

Run: the full suite
Expected: all OK

- [ ] **Step 5: Commit and deploy**

```bash
git add -A
git commit -m "feat: open one review pull request when a project's chain completes"
./OpenHands/devhost/deploy.sh
```

---

## Acceptance

On the reset `yalt/agent-integration-lab`, with CI in place and only the cron automation running:

1. `integration` is created from `master` on the first scan.
2. Issue #1 is claimed, worked, and its pull request targets `integration`.
3. CI runs on that pull request; when green the **scheduler** merges it and closes the bead.
4. Issue #2 becomes ready on the next scan and its worker clones an `integration` that already contains #1's work — no stacked pull requests anywhere.
5. The chain continues through #6 with no human action.
6. An issue that fails twice at `tier:local` is relabelled `tier:claude` and retried by an ACP agent.
7. When no beads remain, one `integration → master` pull request is opened and left for review.
8. Total elapsed time is measured and recorded; the target is under four hours.

Failure at step 3 with `checks none` means CI is not publishing statuses, not that the gate is wrong.
