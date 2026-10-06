# Shared Beads Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Dolt SQL server on devhost holds every enrolled repo's beads; the fleet scanner claims ready repo beads from it, works them through the existing queue, writes their progress (and merged-run memories) back, and laptops/desktops see it all with plain `bd`.

**Architecture:** A claimed repo bead becomes a **mirror bead** in the fleet's existing queue database (`FLEET_BEADS_DIR`), with external ref `bead-<owner>/<repo>#<bead-id>` and metadata `source_bead`/`source_database`. Dispatch, escalation, verification, publication and merge already work on queue beads, so the mirror rides that machinery unchanged except at the few places that assume a Gitea issue number (branch name, task text, PR body, issue comments, PR→bead lookup). Progress flows back by a once-per-scan **status projection** that compares the mirror's state with idempotent `bead_*` metadata flags and writes notes/close/labels/memories to the server bead; nothing writes to the server mid-lifecycle, so a server outage only delays the projection. All server I/O goes through one new module, `fleet/server_beads.py`, which TCP-checks the server before every `bd` call.

**Tech Stack:** Python 3 standard library; `bd` 1.3.0 CLI (server mode `--server --external`); `dolt sql-server` on devhost; bash (`deploy.sh`, `beads-enroll`, `beads-firewall.sh`, `beads-backup.sh`); systemd user units; iptables.

**Spec:** `docs/superpowers/specs/2026-10-06-beads-server-sync-design.md`

## Deviations from the spec (verified 2026-10-06 against local bd 1.3.0)

1. `bd human <id>` does not exist in 1.3.0 (`bd human` is a help menu; "human-needed" means the `human` label). Flag with `bd label add <id> human`. `bd ready` does **not** hide `human` beads by default; the claim passes `--exclude-label fleet:failed,human` (verified server-side, no client filter needed).
2. `bd ready --claim` refuses `--assignee` ("--claim cannot be combined with --assignee"). The claimant is the actor: `bd --actor fleet ready --claim ...` (verified: assignee becomes `fleet`).
3. `bd dolt push devhost` → `bd dolt push --remote devhost` (push takes no positional remote).
4. JSONL fallback: `bd export --include-memories -o f.jsonl` then, after enrolling, `bd import -i f.jsonl` (verified: issues and memories both round-trip). `bd init --from-jsonl` needs `import.path` config and is not used.
5. Scanner stub path is `BEADS_ROOT/server-<database>`, not `BEADS_ROOT/<owner>-<repo>`: on devhost those paths already hold embedded memory databases (`yalt-Allstotle`, ...), so a stub "created on first use" there would never be created. Old memory dirs are migrated with `beads-migrate` during rollout.
6. `## Learned` travels as a worker-written file, `.fleet-learned.txt` (same pattern as `.fleet-discoveries.json`): the controller never captures a worker's final report text, so a section in it is unreadable.
7. Firewall uses the `INPUT` chain on `docker0` and `br-+`, not `DOCKER-USER`: container → host-IP traffic is INPUT, never FORWARD, so a DOCKER-USER rule would block nothing (devhost iptables inspected read-only: `fleet-workers` is `br-5f7a67ecd126`, 172.20.0.0/16).
8. `run-beads` does **not** claim (`bd ready --json | jq '.[0]'`, then the session works it), so "a bead is never worked by both" is false today. Rollout changes it to `bd ready --claim --json`.
9. devhost runs bd **1.2.2** and has no `dolt`. Rollout installs dolt and upgrades bd; `deploy.sh` refuses to deploy against bd < 1.3.0.
10. When the server is unreachable, bd tries to **auto-start a local Dolt** (`auto-start failed: dolt is not installed`). On devhost dolt will be installed, so stubs set `dolt.auto-start false` and every server call is preceded by a TCP check.

## Global Constraints

- Server: `192.168.1.154:3307` SQL, `50051` remotes API, user `beads`, no TLS, data under `~/beads-server`, one database per repo named after its bead prefix.
- Password only in `~/.config/beads/credentials` (`[192.168.1.154:3307]` / `password = <secret>`) or `BEADS_DOLT_PASSWORD`; never in the repo, a unit file, a worker container, a log line, or a prompt.
- `.fleet.json`: `{"beads": {"database": "<name>"}}`, name matching `^[a-z][a-z0-9_-]*$`; anything else is ignored with a printed warning.
- Claim: `bd --actor fleet ready --claim --exclude-label fleet:failed,human --json`, one at a time, only after Gitea dispatch, only within `--max-spawn` budget.
- Tier: `tier:<name>` label if `<name>` is in the ladder; else `size:l` → top of ladder; else bottom. Tiers no settings agent takes are removed from the ladder first.
- Branch `bead/<bead-id>`; PR body starts `Bead: <bead-id>`.
- Merge: `bd close <id> --reason "<PR URL>"`; memories `bd remember --key fleet-<bead-id>-<n> -- "<line>"`, at most 3 lines, each ≤ 300 characters, only after merge.
- Give-up: unclaim (`--if-assignee fleet`), label `fleet:failed,human`, note with the reason.
- Every `bd` subprocess has a timeout (`beads.TIMEOUT_SECONDS`); no server call is made without a successful TCP connect first.
- Gitea-issue behaviour is unchanged: every existing test passes unmodified (1178 tests, 10 skipped, at plan time).
- Test command: `cd OpenHands/devhost && python3 -m unittest discover -q`. Single files: `cd OpenHands/devhost && python3 -m unittest test_<name>.py`.
- Commits end with a blank line then `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. No push, deploy, or devhost change without the owner (Task 10).

## Review Focus

1. **A re-queued bead closed by its old merged PR.** A human reopens a merged bead (or clears `fleet:failed`); the old `bead/<id>` PR is still merged into integration, and `reconcile_merged_pulls` replays merges every scan. Expected: the new run is not closed by the old merge. Pinned in Task 6 (`test_a_merge_from_before_the_bead_was_requeued_does_not_close_it`).
2. **Server down mid-scan.** Expected: one log line, no bead intake, no status writes, Gitea intake and merges continue, and every missed note/close/give-up happens on the next scan with the server up. Pinned in Task 4 (`test_unreachable_server_skips_intake_and_claims_nothing`) and Task 7 (`test_unreachable_server_writes_nothing_and_retries_next_scan`).
3. **Bead text containing `#N`.** A bead titled "Fix #5 regression" must not make Gitea issue #5 look covered or let its PR be attributed to issue 5. Pinned in Task 5 (`test_a_bead_pull_is_never_attributed_to_an_issue`).
4. **Hostile `.fleet-learned.txt`** (symlink, huge, 50 lines, 2 KB lines, control characters, a `## Learned` heading). Expected: ≤ 3 clean lines ≤ 300 chars, file always removed so it is never committed, never blocks publication. Pinned in Task 3 (`LearnedFileTests`).
5. **Claimed bead whose tier has no capacity** (frontier usage gate closed, or no agent takes `local-small`). Expected: the claim is handed back (`unclaim`), not stranded as `in_progress` under `fleet`. Pinned in Task 4 (`test_a_bead_whose_tier_has_no_capacity_is_released`).

---

## File Structure

```
OpenHands/devhost/
  fleet/project.py           # MODIFY: "beads" key, validation, beads_database()
  fleet/beads.py             # MODIFY: reopen_closed(), set_description()
  fleet/server_beads.py      # NEW: the only route to the shared server (stub, reachable, claim, note, close, release, labels, memories)
  fleet/bead_work.py         # NEW: pure helpers (refs, branch, PR body, pull->bead, tier choice, task text, learned file)
  agent-fleet-scan.py        # MODIFY: intake, bead-aware dispatch/spawn/publication/lookups, status projection
  beads-dolt.service         # NEW: dolt sql-server user unit
  beads-backup.service       # NEW
  beads-backup.timer         # NEW
  beads-backup.sh            # NEW
  beads-firewall.sh          # NEW
  deploy.sh                  # MODIFY: bd >= 1.3 check, firewall, beads units
  test_fleet_project.py      # MODIFY
  test_fleet_beads.py        # MODIFY
  test_fleet_server_beads.py # NEW (incl. real dolt integration, skipped without dolt)
  test_fleet_bead_work.py    # NEW
  test_agent_fleet_scan.py   # MODIFY: BeadIntakeTests, BeadWorkerTests, BeadPullTests, BeadStatusTests
  test_deploy.py             # MODIFY
  test_beads_tools.py        # NEW: beads-enroll (fake bd), beads-migrate (real bd)
Beads/bin/beads-enroll       # NEW (workstation script)
Beads/bin/beads-migrate      # NEW (workstation script, python)
Beads/README.md              # MODIFY: server section and runbook (Task 10)
```

---

### Task 1: `.fleet.json` enrolls a repo's bead database

**Files:**
- Modify: `OpenHands/devhost/fleet/project.py`
- Test: `OpenHands/devhost/test_fleet_project.py`

**Interfaces:**
- Produces: `project.DEFAULTS["beads"] is None`; `project.config(...)["beads"]` is `None` or `{"database": str}`; `project.beads_database(settings) -> str | None` (tolerates a settings dict with no `"beads"` key).

- [ ] **Step 1: Write the failing tests**

Add `from unittest.mock import patch` to the imports of `test_fleet_project.py`, then append:

```python
class BeadsEnrollmentTests(unittest.TestCase):
    def config(self, declared):
        with patch("builtins.print") as printed:
            result = project.config("o/r", lambda path: json.dumps(declared))
        return result, printed

    def test_a_valid_database_enrolls_the_repo(self):
        result, printed = self.config({"beads": {"database": "vap"}})
        self.assertEqual(result["beads"], {"database": "vap"})
        self.assertEqual(project.beads_database(result), "vap")
        printed.assert_not_called()

    def test_no_beads_key_means_not_enrolled_and_no_warning(self):
        result, printed = self.config({"tier": "local"})
        self.assertIsNone(result["beads"])
        self.assertIsNone(project.beads_database(result))
        printed.assert_not_called()

    def test_defaults_are_not_enrolled(self):
        self.assertIsNone(project.beads_database(project.config("o/r", lambda path: None)))
        self.assertIsNone(project.beads_database({"tier": "local"}))

    def test_hyphen_underscore_and_digits_are_allowed(self):
        result, _ = self.config({"beads": {"database": "my_repo-2"}})
        self.assertEqual(project.beads_database(result), "my_repo-2")

    def test_invalid_databases_are_ignored_with_a_warning(self):
        for declared in ({"beads": {"database": "VAP"}}, {"beads": {"database": "9x"}},
                         {"beads": {"database": "a b"}}, {"beads": {"database": ""}},
                         {"beads": {"database": 3}}, {"beads": "vap"}, {"beads": {}},
                         {"beads": {"database": "vap;drop"}}, {"beads": {"database": "-vap"}}):
            with self.subTest(declared=declared):
                result, printed = self.config(declared)
                self.assertIsNone(result["beads"])
                self.assertIn("beads.database", printed.call_args.args[0])
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_project.py`
Expected: FAIL — `KeyError: 'beads'` / `AttributeError: module 'fleet.project' has no attribute 'beads_database'`.

- [ ] **Step 3: Implement**

In `fleet/project.py` add `import re` after `import json`, add to `DEFAULTS` (after `"broker_deadline_seconds": 7_200,`):

```python
    # Bead intake from the shared beads server (vap-y6j.6): {"database": "<prefix>"}
    # opts the repo in; None leaves its beads to local run-beads sessions only.
    "beads": None,
```

Below `DEFAULTS` add:

```python
BEADS_DATABASE = re.compile(r"^[a-z][a-z0-9_-]*$")


def beads_database(settings):
    """The shared-server database this project's beads live in, or None."""
    return (settings.get("beads") or {}).get("database")


def _beads_enrollment(repo, declared):
    if declared is None:
        return None
    database = declared.get("database") if isinstance(declared, dict) else None
    if isinstance(database, str) and BEADS_DATABASE.fullmatch(database):
        return {"database": database}
    print(f"{repo}: {CONFIG_PATH} beads.database must match "
          f"{BEADS_DATABASE.pattern}; bead intake is off")
    return None
```

In `config()`, immediately before the final `return merged`:

```python
    merged["beads"] = _beads_enrollment(repo, merged["beads"])
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_project.py`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/project.py OpenHands/devhost/test_fleet_project.py
git commit -m "feat(fleet): .fleet.json beads.database enrolls a repo for bead intake"
```

---

### Task 2: `fleet/server_beads.py` — the only route to the shared server

**Files:**
- Create: `OpenHands/devhost/fleet/server_beads.py`
- Test: `OpenHands/devhost/test_fleet_server_beads.py`

**Interfaces:**
- Consumes: `beads.BD_BIN`, `beads.TIMEOUT_SECONDS`, `beads._first` (read at call time, so tests patching `beads.BD_BIN` work).
- Produces:
  - constants `HOST: str`, `PORT: int`, `USER: str`, `STUB_ROOT: Path`, `ACTOR = "fleet"`, `FAILED_LABEL = "fleet:failed"`, `HUMAN_LABEL = "human"`, `EXCLUDED_LABELS = (FAILED_LABEL, HUMAN_LABEL)`
  - `class Unreachable(RuntimeError)`
  - `reachable(timeout=3.0) -> bool`
  - `stub_path(database) -> Path`, `stub(database) -> Path`
  - `run(database, args, *, actor=None, stdin=None) -> str`, `run_json(database, args, *, actor=None)`
  - `claim(database) -> dict | None`
  - `status(database, bead_id) -> str | None`
  - `note(database, bead_id, text) -> None`
  - `close(database, bead_id, reason) -> None` (an already-closed bead is success)
  - `release(database, bead_id, reason) -> bool` (False when the fleet no longer holds it)
  - `add_labels(database, bead_id, labels) -> None`
  - `remember(database, key, text) -> None`
  - `memories(database) -> str`

- [ ] **Step 1: Write the failing tests**

Create `test_fleet_server_beads.py`:

```python
"""Tests for the shared beads server client. Every server bd call goes through it."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import beads, server_beads


class FakeBd:
    """Records bd commands; answers by subcommand; can refuse some."""

    VERBS = ("init", "config", "ready", "show", "note", "close", "unclaim", "label",
             "remember", "memories")

    def __init__(self, answers=None, fail=()):
        self.calls, self.answers, self.fail = [], answers or {}, set(fail)

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        verb = next(word for word in command if word in self.VERBS)
        if verb == "init":
            # Real bd leaves a half-made .beads behind even when init fails.
            beads_dir = Path(kwargs["cwd"]) / ".beads"
            (beads_dir / "dolt").mkdir(parents=True, exist_ok=True)
            if verb not in self.fail:
                (beads_dir / "metadata.json").write_text("{}")
        if verb in self.fail:
            raise subprocess.CalledProcessError(1, command, stderr="refused")
        return subprocess.CompletedProcess(command, 0, stdout=self.answers.get(verb, ""), stderr="")

    def commands(self, verb):
        return [c for c, _ in self.calls if verb in c]


class ServerBeadsTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for target, name, value in ((server_beads, "STUB_ROOT", Path(self.temp.name)),
                                    (beads, "BD_BIN", "/fake/bd")):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        reachable = patch.object(server_beads, "reachable", return_value=True)
        self.reachable = reachable.start()
        self.addCleanup(reachable.stop)

    def bd(self, **kwargs):
        fake = FakeBd(**kwargs)
        patcher = patch.object(server_beads.subprocess, "run", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake


class StubTests(ServerBeadsTestCase):
    def test_stub_is_initialised_once_in_external_server_mode(self):
        fake = self.bd(answers={"memories": "m\n"})
        server_beads.memories("vap")
        server_beads.memories("vap")

        init = fake.commands("init")
        self.assertEqual(len(init), 1)
        args = init[0]
        for flag, value in (("--server-host", server_beads.HOST), ("--server-port", "3307"),
                            ("--server-user", "beads"), ("--prefix", "vap"), ("--database", "vap")):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertIn("--server", args)
        self.assertIn("--external", args)
        self.assertEqual(server_beads.stub_path("vap"), Path(self.temp.name) / "server-vap")
        # A stub must never auto-start a private Dolt server when devhost's is down.
        self.assertEqual(fake.commands("config")[0][-3:], ["set", "dolt.auto-start", "false"])

    def test_a_failed_init_leaves_no_half_made_stub(self):
        self.bd(fail=("init",))
        with self.assertRaises(subprocess.CalledProcessError):
            server_beads.memories("vap")
        self.assertFalse((server_beads.stub_path("vap") / ".beads").exists())

    def test_an_unreachable_server_runs_no_bd_at_all(self):
        fake = self.bd()
        self.reachable.return_value = False
        with self.assertRaises(server_beads.Unreachable):
            server_beads.memories("vap")
        self.assertEqual(fake.calls, [])

    def test_every_call_is_bounded(self):
        fake = self.bd(answers={"memories": ""})
        server_beads.memories("vap")
        self.assertTrue(all(kwargs.get("timeout") == beads.TIMEOUT_SECONDS
                            for _, kwargs in fake.calls))


class CommandTests(ServerBeadsTestCase):
    def test_claim_is_atomic_as_fleet_and_skips_failed_and_human_beads(self):
        fake = self.bd(answers={"ready": json.dumps([{"id": "vap-1", "assignee": "fleet"}])})
        claimed = server_beads.claim("vap")

        self.assertEqual(claimed["id"], "vap-1")
        args = fake.commands("ready")[0]
        self.assertLess(args.index("--actor"), args.index("ready"))
        self.assertEqual(args[args.index("--actor") + 1], "fleet")
        self.assertIn("--claim", args)
        self.assertNotIn("--assignee", args)  # bd refuses --claim with --assignee
        self.assertEqual(args[args.index("--exclude-label") + 1], "fleet:failed,human")
        self.assertEqual(args[-1], "--json")

    def test_claim_returns_none_when_nothing_is_ready(self):
        self.bd(answers={"ready": "[]"})
        self.assertIsNone(server_beads.claim("vap"))

    def test_note_text_goes_through_stdin_so_a_leading_dash_is_not_a_flag(self):
        fake = self.bd()
        server_beads.note("vap", "vap-1", "--looks like a flag")
        command, kwargs = fake.calls[-1]
        self.assertEqual(command[-3:], ["note", "vap-1", "--stdin"])
        self.assertEqual(kwargs["input"], "--looks like a flag")

    def test_remember_uses_an_explicit_key_and_ends_options(self):
        fake = self.bd()
        server_beads.remember("vap", "fleet-vap-1-1", "-starts with a dash")
        self.assertEqual(fake.calls[-1][0][-5:],
                         ["remember", "--key", "fleet-vap-1-1", "--", "-starts with a dash"])

    def test_release_hands_back_only_a_fleet_claim(self):
        fake = self.bd()
        self.assertTrue(server_beads.release("vap", "vap-1", "ladder exhausted"))
        args = fake.calls[-1][0]
        self.assertEqual(args[args.index("unclaim"):],
                         ["unclaim", "vap-1", "--if-assignee", "fleet", "--reason", "ladder exhausted"])

    def test_release_reports_a_claim_the_fleet_no_longer_holds(self):
        self.bd(fail=("unclaim",))
        self.assertFalse(server_beads.release("vap", "vap-1", "gone"))

    def test_close_records_the_reason(self):
        fake = self.bd()
        server_beads.close("vap", "vap-1", "https://g/o/r/pulls/3")
        self.assertEqual(fake.calls[-1][0][-4:], ["close", "vap-1", "--reason", "https://g/o/r/pulls/3"])

    def test_closing_an_already_closed_bead_is_success(self):
        self.bd(fail=("close",), answers={"show": json.dumps([{"status": "closed"}])})
        server_beads.close("vap", "vap-1", "url")

    def test_a_refused_close_of_an_open_bead_raises(self):
        self.bd(fail=("close",), answers={"show": json.dumps([{"status": "open"}])})
        with self.assertRaises(subprocess.CalledProcessError):
            server_beads.close("vap", "vap-1", "url")

    def test_labels_are_added_in_one_call(self):
        fake = self.bd()
        server_beads.add_labels("vap", "vap-1", ["fleet:failed", "human"])
        self.assertEqual(fake.calls[-1][0][-4:], ["label", "add", "vap-1", "fleet:failed,human"])


class ReachableTests(unittest.TestCase):
    def test_a_refused_connection_is_unreachable(self):
        with patch.object(server_beads.socket, "create_connection", side_effect=OSError("refused")):
            self.assertFalse(server_beads.reachable())

    def test_an_accepted_connection_is_reachable(self):
        with patch.object(server_beads.socket, "create_connection", return_value=MagicMock()) as connect:
            self.assertTrue(server_beads.reachable())
        self.assertEqual(connect.call_args.args[0], (server_beads.HOST, server_beads.PORT))


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(shutil.which("dolt") and shutil.which("bd") and shutil.which("git"),
                     "real dolt, bd and git required")
class RealServerTests(unittest.TestCase):
    """Two stubs against one real dolt sql-server: atomic claims, shared memories."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        env = {**os.environ, "DOLT_ROOT_PATH": str(root / "dolt-home")}
        for key, value in (("user.name", "test"), ("user.email", "test@example.invalid")):
            subprocess.run(["dolt", "config", "--global", "--add", key, value], env=env,
                           check=True, capture_output=True)
        data = root / "server"
        (data / "itest").mkdir(parents=True)
        subprocess.run(["dolt", "init"], cwd=data / "itest", env=env, check=True, capture_output=True)
        self.port = _free_port()
        self.server = subprocess.Popen(
            ["dolt", "sql-server", "--data-dir", str(data), "--host", "127.0.0.1",
             "--port", str(self.port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.server.wait, 10)
        self.addCleanup(self.server.terminate)
        for name, value in (("HOST", "127.0.0.1"), ("PORT", self.port), ("USER", "root")):
            patcher = patch.object(server_beads, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(beads, "BD_BIN", shutil.which("bd"))
        patcher.start()
        self.addCleanup(patcher.stop)
        deadline = time.monotonic() + 30
        while not server_beads.reachable(timeout=0.5):
            if time.monotonic() > deadline:
                self.fail("dolt sql-server did not start")
            time.sleep(0.2)
        self.roots = [root / "stub-a", root / "stub-b"]

    def as_stub(self, index):
        return patch.object(server_beads, "STUB_ROOT", self.roots[index])

    def test_two_concurrent_claims_never_take_the_same_bead(self):
        with self.as_stub(0):
            server_beads.run("itest", ["create", "Only one", "-p", "1"])
        with self.as_stub(1):
            server_beads.stub("itest")
        results = []

        def take(index, actor):
            with self.as_stub(index):
                rows = server_beads.run_json("itest", ["ready", "--claim"], actor=actor)
            results.append(beads._first(rows))

        threads = [threading.Thread(target=take, args=(0, "a")), threading.Thread(target=take, args=(1, "b"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(sum(1 for row in results if row), 1)

    def test_a_memory_written_through_one_stub_is_read_through_the_other(self):
        with self.as_stub(0):
            server_beads.remember("itest", "fleet-itest-1-1", "tests run with unittest")
        with self.as_stub(1):
            self.assertIn("tests run with unittest", server_beads.memories("itest"))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_server_beads.py`
Expected: FAIL — `ImportError: cannot import name 'server_beads' from 'fleet'`.

- [ ] **Step 3: Implement**

Create `fleet/server_beads.py`:

```python
"""The fleet's only route to repo beads on the shared beads server (vap-y6j.6).

One Dolt SQL server on devhost holds every enrolled repository's beads, one
database per repository prefix. Workstations and this scanner all talk to it
in bd's external-server mode, so a claim is atomic everywhere and nothing is
ever synced. The scanner reaches each database through a small server-mode
.beads stub on the host; workers never see a stub or the password.

Every call checks the server is accepting connections first. bd itself would
otherwise try to auto-start a private Dolt server next to the stub -- on
devhost, where dolt is installed, that would silently fork the database.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

from . import beads

HOST = os.environ.get("BEADS_SERVER_HOST", "192.168.1.154")
PORT = int(os.environ.get("BEADS_SERVER_PORT", "3307"))
USER = os.environ.get("BEADS_SERVER_USER", "beads")
STUB_ROOT = Path(os.environ.get("BEADS_ROOT", "/home/openhands/.openhands/beads"))

ACTOR = "fleet"
FAILED_LABEL = "fleet:failed"
HUMAN_LABEL = "human"
EXCLUDED_LABELS = (FAILED_LABEL, HUMAN_LABEL)


class Unreachable(RuntimeError):
    """The beads server is not accepting connections."""


def reachable(timeout=3.0):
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
    """The server-mode workspace for *database*, created on first use."""
    path = stub_path(database)
    if (path / ".beads" / "metadata.json").is_file():
        return path
    path.mkdir(parents=True, exist_ok=True)
    # A failed init leaves a half-made .beads that later calls would trust.
    shutil.rmtree(path / ".beads", ignore_errors=True)
    try:
        subprocess.run(
            [beads.BD_BIN, "init", "--server", "--external", "--server-host", HOST,
             "--server-port", str(PORT), "--server-user", USER, "--prefix", database,
             "--database", database, "--non-interactive", "--skip-hooks", "--skip-agents",
             "--quiet"],
            cwd=path, capture_output=True, text=True, check=True, timeout=beads.TIMEOUT_SECONDS)
        subprocess.run([beads.BD_BIN, "-C", str(path), "config", "set", "dolt.auto-start", "false"],
                       capture_output=True, text=True, check=True, timeout=beads.TIMEOUT_SECONDS)
    except BaseException:
        shutil.rmtree(path / ".beads", ignore_errors=True)
        raise
    return path


def run(database, args, *, actor=None, stdin=None):
    """Invoke bd against *database* on the server and return stdout."""
    if not reachable():
        raise Unreachable(f"beads server {HOST}:{PORT} is unreachable")
    command = [beads.BD_BIN, "-C", str(stub(database))]
    if actor:
        command += ["--actor", actor]
    command += args
    return subprocess.run(command, capture_output=True, text=True, check=True,
                          timeout=beads.TIMEOUT_SECONDS, input=stdin).stdout


def run_json(database, args, *, actor=None):
    out = run(database, args + ["--json"], actor=actor).strip()
    return json.loads(out) if out else []


def claim(database):
    """Atomically claim the first ready bead for the fleet, or None.

    `--claim` refuses `--assignee`; the claimant is the actor.
    """
    return beads._first(run_json(
        database, ["ready", "--claim", "--exclude-label", ",".join(EXCLUDED_LABELS)],
        actor=ACTOR))


def status(database, bead_id):
    return (beads._first(run_json(database, ["show", bead_id])) or {}).get("status")


def note(database, bead_id, text):
    # stdin, so text that starts with "-" is never parsed as a flag.
    run(database, ["note", bead_id, "--stdin"], actor=ACTOR, stdin=text)


def close(database, bead_id, reason):
    """Close *bead_id*; a bead someone already closed counts as closed."""
    try:
        run(database, ["close", bead_id, "--reason", reason], actor=ACTOR)
    except subprocess.CalledProcessError:
        if status(database, bead_id) != "closed":
            raise


def release(database, bead_id, reason):
    """Hand the fleet's claim back. False when the fleet no longer holds it:
    a compare-and-swap, so another worker's live claim is never cleared."""
    try:
        run(database, ["unclaim", bead_id, "--if-assignee", ACTOR, "--reason", reason], actor=ACTOR)
    except subprocess.CalledProcessError:
        return False
    return True


def add_labels(database, bead_id, labels):
    run(database, ["label", "add", bead_id, ",".join(labels)], actor=ACTOR)


def remember(database, key, text):
    run(database, ["remember", "--key", key, "--", text], actor=ACTOR)


def memories(database):
    return run(database, ["memories"]).strip()
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_server_beads.py`
Expected: OK (`RealServerTests` skipped when `dolt` is not installed; on a machine with dolt both must pass).

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/server_beads.py OpenHands/devhost/test_fleet_server_beads.py
git commit -m "feat(fleet): server_beads client for the shared beads server"
```

---

### Task 3: `fleet/bead_work.py` — pure helpers for bead-sourced work

**Files:**
- Create: `OpenHands/devhost/fleet/bead_work.py`
- Test: `OpenHands/devhost/test_fleet_bead_work.py`

**Interfaces:**
- Produces:
  - `external_ref(repo, bead_id) -> str` → `"bead-{repo}#{bead_id}"`
  - `branch_name(bead_id) -> str` → `"bead/{bead_id}"`
  - `pr_body(bead_id) -> str` → `"Bead: {bead_id}"`
  - `pull_bead_id(pull) -> str | None`
  - `choose_tier(labels, ladder) -> str`
  - `render_task(bead) -> str`
  - `LEARNED_FILE = ".fleet-learned.txt"`, `MAX_LEARNED_LINES = 3`, `MAX_LEARNED_CHARS = 300`, `MAX_LEARNED_BYTES = 8192`
  - `parse_learned(text) -> list[str]`, `read_learned(workspace) -> list[str]` (always removes the file)
  - `learned_from_metadata(metadata) -> list[str]`
  - `memory_entries(bead_id, lines) -> list[tuple[str, str]]`

- [ ] **Step 1: Write the failing tests**

Create `test_fleet_bead_work.py`:

```python
"""Tests for bead-sourced work helpers."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fleet import bead_work

LADDER = ["local-small", "local", "frontier"]


class NamingTests(unittest.TestCase):
    def test_refs_branches_and_bodies(self):
        self.assertEqual(bead_work.external_ref("o/r", "vap-y6j.6"), "bead-o/r#vap-y6j.6")
        self.assertEqual(bead_work.branch_name("vap-y6j.6"), "bead/vap-y6j.6")
        self.assertEqual(bead_work.pr_body("vap-y6j.6"), "Bead: vap-y6j.6")

    def test_a_bead_pull_is_recognised_by_branch_and_body(self):
        pull = {"head": {"ref": "bead/vap-1a.2"}, "body": "Bead: vap-1a.2"}
        self.assertEqual(bead_work.pull_bead_id(pull), "vap-1a.2")

    def test_a_branch_alone_is_enough(self):
        self.assertEqual(bead_work.pull_bead_id({"head": {"ref": "bead/vap-1"}, "body": ""}), "vap-1")

    def test_disagreeing_branch_and_body_belong_to_no_bead(self):
        pull = {"head": {"ref": "bead/vap-1"}, "body": "Bead: vap-2"}
        self.assertIsNone(bead_work.pull_bead_id(pull))

    def test_issue_and_direct_pulls_are_not_bead_pulls(self):
        for ref in ("fix/issue-5", "direct/abc", "bead/", "bead/../x", ""):
            with self.subTest(ref=ref):
                self.assertIsNone(bead_work.pull_bead_id({"head": {"ref": ref}, "body": "Bead: x"}))


class TierTests(unittest.TestCase):
    def test_a_tier_label_in_the_ladder_wins(self):
        self.assertEqual(bead_work.choose_tier(["size:l", "tier:local"], LADDER), "local")

    def test_a_tier_label_outside_the_ladder_is_ignored(self):
        self.assertEqual(bead_work.choose_tier(["tier:local-small"], ["local", "frontier"]), "local")
        self.assertEqual(bead_work.choose_tier(["tier:claude", "size:l"], LADDER), "frontier")

    def test_size_l_starts_at_the_top(self):
        self.assertEqual(bead_work.choose_tier(["size:l"], LADDER), "frontier")

    def test_otherwise_the_bottom(self):
        self.assertEqual(bead_work.choose_tier(None, LADDER), "local-small")
        self.assertEqual(bead_work.choose_tier(["area:ui"], ["local", "frontier"]), "local")


class TaskTextTests(unittest.TestCase):
    def test_description_acceptance_and_design_are_rendered_in_order(self):
        text = bead_work.render_task({"description": "Do X.", "acceptance_criteria": "X works.",
                                      "design": "Use Y."})
        self.assertEqual(text, "Do X.\n\n## Acceptance criteria\n\nX works.\n\n## Design notes\n\nUse Y.")

    def test_empty_fields_add_no_heading(self):
        self.assertEqual(bead_work.render_task({"description": "Do X.", "design": "  "}), "Do X.")
        self.assertEqual(bead_work.render_task({}), "")


class LearnedFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / bead_work.LEARNED_FILE

    def test_lines_are_cleaned_bounded_and_the_file_removed(self):
        self.path.write_text("## Learned\n- Tests run from OpenHands/devhost\n\n* bd is at ~/.local/bin\x07\n"
                             "third\nfourth is dropped\n")
        self.assertEqual(bead_work.read_learned(self.temp.name),
                         ["Tests run from OpenHands/devhost", "bd is at ~/.local/bin", "third"])
        self.assertFalse(self.path.exists())

    def test_overlong_lines_are_dropped_not_truncated(self):
        self.path.write_text("x" * 301 + "\nshort\n")
        self.assertEqual(bead_work.read_learned(self.temp.name), ["short"])

    def test_a_symlink_is_never_followed_and_is_removed(self):
        target = Path(self.temp.name) / "secret"
        target.write_text("host secret\n")
        os.symlink(target, self.path)
        self.assertEqual(bead_work.read_learned(self.temp.name), [])
        self.assertFalse(self.path.is_symlink())
        self.assertTrue(target.exists())

    def test_a_huge_file_yields_nothing_and_is_removed(self):
        self.path.write_text("a\n" * 10_000)
        self.assertEqual(bead_work.read_learned(self.temp.name), [])
        self.assertFalse(self.path.exists())

    def test_no_file_is_no_lines(self):
        self.assertEqual(bead_work.read_learned(self.temp.name), [])

    def test_metadata_round_trip_and_memory_keys(self):
        stored = {"learned": json.dumps(["a", "b"])}
        self.assertEqual(bead_work.learned_from_metadata(stored), ["a", "b"])
        self.assertEqual(bead_work.learned_from_metadata({"learned": ""}), [])
        self.assertEqual(bead_work.learned_from_metadata({"learned": "not json"}), [])
        self.assertEqual(bead_work.learned_from_metadata({}), [])
        self.assertEqual(bead_work.memory_entries("vap-1", ["a", "b"]),
                         [("fleet-vap-1-1", "a"), ("fleet-vap-1-2", "b")])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_bead_work.py`
Expected: FAIL — `ImportError: cannot import name 'bead_work'`.

- [ ] **Step 3: Implement**

Create `fleet/bead_work.py`:

```python
"""Helpers for fleet work that came from a repo bead rather than a Gitea issue.

Pure functions only: naming, task text, tier choice and the worker's learned
file. Server I/O lives in fleet/server_beads.py.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

LEARNED_FILE = ".fleet-learned.txt"
MAX_LEARNED_LINES = 3
MAX_LEARNED_CHARS = 300
MAX_LEARNED_BYTES = 8192

_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_BRANCH = re.compile(rf"bead/({_ID})")
_BODY = re.compile(rf"Bead: ({_ID})[ \t]*(?:\n|$)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def external_ref(repo, bead_id):
    return f"bead-{repo}#{bead_id}"


def branch_name(bead_id):
    return f"bead/{bead_id}"


def pr_body(bead_id):
    # Only the id: a title quoting "#5" here would look like a link to issue 5.
    return f"Bead: {bead_id}"


def pull_bead_id(pull):
    """The bead a controller-published pull request belongs to, or None."""
    branch = _BRANCH.fullmatch((pull.get("head") or {}).get("ref") or "")
    if not branch or ".." in branch.group(1):
        return None
    body = _BODY.match(pull.get("body") or "")
    if body and body.group(1) != branch.group(1):
        return None
    return branch.group(1)


def choose_tier(labels, ladder):
    """A `tier:` label the ladder has, else size:l at the top, else the bottom."""
    labels = list(labels or [])
    for label in labels:
        if label.startswith("tier:") and label.split(":", 1)[1] in ladder:
            return label.split(":", 1)[1]
    return ladder[-1] if "size:l" in labels else ladder[0]


def render_task(bead):
    """The bead as an issue body: description, then acceptance and design."""
    parts = [(bead.get("description") or "").strip()]
    for heading, key in (("Acceptance criteria", "acceptance_criteria"), ("Design notes", "design")):
        text = (bead.get(key) or "").strip()
        if text:
            parts.append(f"## {heading}\n\n{text}")
    return "\n\n".join(part for part in parts if part)


def parse_learned(text):
    lines = []
    for raw in text.splitlines():
        line = _CONTROL.sub("", raw).strip()
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        if not line or line.startswith("#") or len(line) > MAX_LEARNED_CHARS:
            continue
        lines.append(line)
        if len(lines) == MAX_LEARNED_LINES:
            break
    return lines


def read_learned(workspace):
    """Up to three durable facts the worker left; the file is always removed,
    so it is never committed. A bad file is ignored: memory never blocks work."""
    path = Path(workspace) / LEARNED_FILE
    text = ""
    try:
        if path.is_symlink() or not path.is_file():
            return []
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8", errors="replace") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return []
            text = handle.read(MAX_LEARNED_BYTES + 1)
    except OSError:
        return []
    finally:
        try:
            path.unlink()  # a symlink is removed, never its target
        except OSError:
            pass
    if len(text) > MAX_LEARNED_BYTES:
        return []
    return parse_learned(text)


def learned_from_metadata(metadata):
    raw = metadata.get("learned")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else []
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return parse_learned("\n".join(str(item) for item in raw))


def memory_entries(bead_id, lines):
    return [(f"fleet-{bead_id}-{n}", line) for n, line in enumerate(lines, 1)]
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_bead_work.py`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/bead_work.py OpenHands/devhost/test_fleet_bead_work.py
git commit -m "feat(fleet): bead_work helpers for bead-sourced runs"
```

---

### Task 4: Scanner intake — claim repo beads into the fleet queue

**Files:**
- Modify: `OpenHands/devhost/fleet/beads.py` (add two functions at the end)
- Modify: `OpenHands/devhost/agent-fleet-scan.py` (imports; new functions after `dispatch_safely`; `_main` dispatch phase)
- Test: `OpenHands/devhost/test_fleet_beads.py`, `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `server_beads.reachable/claim/release/HOST/PORT`, `bead_work.choose_tier/render_task/external_ref`, `project.beads_database`, existing `project_settings`, `tiers_without_agent`, `usage.unavailable_tiers`, `attempts_key`, `dispatch_safely`, `one_line`.
- Produces:
  - `beads.reopen_closed(bead_id)`, `beads.set_description(bead_id, body)`
  - `queue_repo_bead(repo, database, claimed, tier, index) -> str` (mirror bead id)
  - `intake_repo_beads(repos, token, budget, used) -> int`
  - `intake_and_dispatch_beads(repos, token, bot, budget, used) -> tuple[int, bool]` (spawned, queue_failed)
  - Mirror metadata keys: `repo`, `source_bead`, `source_database`, `issue_title`, `bead_intake_at` (ISO-8601 UTC).

- [ ] **Step 1: Write the failing tests**

Append to `test_fleet_beads.py` inside `WriteTests` (uses its `self.calls` recorder):

```python
    def test_reopen_closed_uses_bd_reopen(self):
        beads.reopen_closed("fleet-abc")
        self.assertEqual(self.calls[0], ["reopen", "fleet-abc"])

    def test_set_description_replaces_the_body(self):
        beads.set_description("fleet-abc", "new body")
        self.assertEqual(self.calls[0], ["update", "fleet-abc", "-d", "new body"])
```

Append to `test_agent_fleet_scan.py` (before `if __name__ == "__main__":`):

```python
class BeadIntakeTests(unittest.TestCase):
    SETTINGS = {"ladder": ["local-small", "local", "frontier"], "integration_branch": "integration",
                "beads": {"database": "vap"}}
    CLAIMED = {"id": "vap-1", "title": "Add X", "description": "Do X.", "labels": ["size:l"],
               "assignee": "fleet"}

    def intake(self, claims, *, settings=None, reachable=True, index=None, blocked=(),
               budget=2, missing=()):
        with patch.object(scan, "project_settings", return_value=settings or self.SETTINGS), \
                patch.object(scan.server_beads, "reachable", return_value=reachable), \
                patch.object(scan.server_beads, "claim", side_effect=claims) as claim, \
                patch.object(scan.server_beads, "release", return_value=True) as release, \
                patch.object(scan.beads, "index_by_external_ref", return_value=index or {}), \
                patch.object(scan.beads, "create", return_value="fleet-9") as create, \
                patch.object(scan.usage, "unavailable_tiers", return_value=list(blocked)), \
                patch.object(scan, "tiers_without_agent", return_value=list(missing)), \
                patch("builtins.print") as printed:
            count = scan.intake_repo_beads(["o/r"], "token", budget, {})
        return count, claim, release, create, printed

    def test_a_ready_bead_becomes_a_mirror_in_the_fleet_queue(self):
        count, _, release, create, _ = self.intake([self.CLAIMED, None])
        self.assertEqual(count, 1)
        release.assert_not_called()
        args, kwargs = create.call_args
        self.assertEqual(args, ("Add X",))
        self.assertEqual(kwargs["external_ref"], "bead-o/r#vap-1")
        self.assertEqual(kwargs["labels"], ["tier:frontier"])  # size:l starts at the top
        self.assertEqual(kwargs["body"], "Do X.")
        metadata = kwargs["metadata"]
        self.assertEqual((metadata["repo"], metadata["source_bead"], metadata["source_database"]),
                         ("o/r", "vap-1", "vap"))
        self.assertEqual(metadata["issue_title"], "Add X")
        self.assertIn("bead_intake_at", metadata)
        self.assertNotIn("issue", metadata)

    def test_claims_stop_at_the_budget(self):
        count, claim, _, _, _ = self.intake([self.CLAIMED, {**self.CLAIMED, "id": "vap-2"}, None], budget=1)
        self.assertEqual(count, 1)
        self.assertEqual(claim.call_count, 1)

    def test_no_budget_claims_nothing(self):
        count, claim, _, _, _ = self.intake([self.CLAIMED], budget=0)
        self.assertEqual(count, 0)
        claim.assert_not_called()

    def test_a_repo_without_beads_database_is_not_asked(self):
        count, claim, _, _, _ = self.intake([self.CLAIMED], settings={**self.SETTINGS, "beads": None})
        self.assertEqual(count, 0)
        claim.assert_not_called()

    def test_unreachable_server_skips_intake_and_claims_nothing(self):
        count, claim, _, create, printed = self.intake([self.CLAIMED], reachable=False)
        self.assertEqual(count, 0)
        claim.assert_not_called()
        create.assert_not_called()
        self.assertEqual(sum("unreachable" in str(c) for c in printed.call_args_list), 1)

    def test_a_bead_whose_tier_has_no_capacity_is_released(self):
        count, claim, release, create, _ = self.intake([self.CLAIMED, None], blocked=["tier:frontier"])
        self.assertEqual(count, 0)
        release.assert_called_once()
        self.assertEqual(release.call_args.args[:2], ("vap", "vap-1"))
        create.assert_not_called()
        self.assertEqual(claim.call_count, 1)  # stop: the next bead would hit the same gate

    def test_tiers_no_agent_takes_are_skipped_when_choosing(self):
        plain = {**self.CLAIMED, "labels": []}
        _, _, _, create, _ = self.intake([plain, None], missing=["tier:local-small"])
        self.assertEqual(create.call_args.kwargs["labels"], ["tier:local"])

    def test_a_claim_error_ends_that_repos_intake_without_raising(self):
        count, _, _, _, _ = self.intake(RuntimeError("bd: connection reset"))
        self.assertEqual(count, 0)

    def test_an_open_or_running_mirror_is_kept_as_is(self):
        for status in ("open", "in_progress"):
            index = {"bead-o/r#vap-1": {"id": "fleet-3", "status": status, "metadata": {}}}
            with self.subTest(status=status), \
                    patch.object(scan.beads, "reopen_closed") as reopen, \
                    patch.object(scan.beads, "set_metadata") as set_metadata:
                count, _, _, create, _ = self.intake([self.CLAIMED, None], index=index)
            self.assertEqual(count, 1)
            create.assert_not_called()
            reopen.assert_not_called()
            set_metadata.assert_not_called()

    def test_a_closed_mirror_is_requeued_from_scratch(self):
        index = {"bead-o/r#vap-1": {"id": "fleet-3", "status": "closed",
                                    "metadata": {"attempts_frontier": 2, "bead_closed": 1}}}
        with patch.object(scan.beads, "reopen_closed") as reopen, \
                patch.object(scan.beads, "set_labels") as set_labels, \
                patch.object(scan.beads, "set_description") as set_description, \
                patch.object(scan.beads, "set_metadata") as set_metadata:
            count, _, _, create, _ = self.intake([self.CLAIMED, None], index=index)
        self.assertEqual(count, 1)
        create.assert_not_called()
        reopen.assert_called_once_with("fleet-3")
        set_labels.assert_called_once_with("fleet-3", ["tier:frontier"])
        set_description.assert_called_once_with("fleet-3", "Do X.")
        fields = set_metadata.call_args.kwargs
        for tier in scan.project.TIERS:
            self.assertEqual(fields[scan.attempts_key(tier)], 0)
        for key in ("bead_give_up", "bead_released", "bead_closed", "bead_noted_pr", "learned",
                    "completion_pr"):
            self.assertEqual(fields[key], "")
        self.assertEqual(fields["bead_noted_attempts"], 0)
        self.assertEqual(fields["phase"], "queued")
        self.assertIn("bead_intake_at", fields)


class BeadIntakeDispatchTests(unittest.TestCase):
    def test_new_mirrors_are_dispatched_in_the_same_scan(self):
        with patch.object(scan, "intake_repo_beads", return_value=1) as intake, \
                patch.object(scan, "dispatch_safely", return_value=(1, False)) as dispatch:
            self.assertEqual(scan.intake_and_dispatch_beads(["o/r"], "token", "bot", 2, {}), (1, False))
        self.assertEqual(intake.call_args.args[2], 2)
        dispatch.assert_called_once_with("token", "bot", 2, False, {})

    def test_nothing_claimed_dispatches_nothing(self):
        with patch.object(scan, "intake_repo_beads", return_value=0), \
                patch.object(scan, "dispatch_safely") as dispatch:
            self.assertEqual(scan.intake_and_dispatch_beads(["o/r"], "token", "bot", 2, {}), (0, False))
        dispatch.assert_not_called()

    def test_an_intake_crash_is_reported_not_raised(self):
        with patch.object(scan, "intake_repo_beads", side_effect=RuntimeError("boom")), \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(scan.intake_and_dispatch_beads(["o/r"], "token", "bot", 2, {}), (0, False))
        self.assertIn("bead intake failed", err.getvalue())

    def test_scan_timeout_escapes_intake(self):
        with patch.object(scan, "intake_repo_beads", side_effect=scan.ScanTimeout("deadline")):
            with self.assertRaises(scan.ScanTimeout):
                scan.intake_and_dispatch_beads(["o/r"], "token", "bot", 2, {})
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_beads.py test_agent_fleet_scan.py`
Expected: FAIL — `AttributeError: module 'fleet.beads' has no attribute 'reopen_closed'`; `AttributeError: ... 'server_beads'` / `'intake_repo_beads'`.

- [ ] **Step 3: Implement**

Append to `fleet/beads.py`:

```python
def reopen_closed(bead_id):
    """Return a closed bead to open (a repo bead the fleet works again)."""
    run_json(["reopen", bead_id])


def set_description(bead_id, body):
    run_json(["update", bead_id, "-d", body])
```

In `agent-fleet-scan.py`, change the fleet import line to:

```python
from fleet import bead_work, beads, broker_client, isolation, launch, merge, project, recovery, server_beads, subscription, sync, usage, view_registry
```

Add after `dispatch_safely` (before `sync_all_safely`):

```python
def queue_repo_bead(repo, database, claimed, tier, index):
    """Put a claimed repo bead in the fleet queue as a mirror bead; return its id.

    The mirror rides the queue's existing dispatch, escalation and merge
    machinery. A mirror still open or running is kept: its attempts must not
    reset just because the server claim was taken again.
    """
    ref = bead_work.external_ref(repo, claimed["id"])
    title = claimed.get("title") or claimed["id"]
    body = bead_work.render_task(claimed)
    now = datetime.now(timezone.utc).isoformat()
    existing = index.get(ref)
    if existing is None:
        mirror = beads.create(title, body=body, external_ref=ref, labels=[f"tier:{tier}"], metadata={
            "repo": repo, "source_bead": claimed["id"], "source_database": database,
            "issue_title": title, "bead_intake_at": now})
        print(f"  {repo} {claimed['id']}: claimed from the beads server as {mirror} (tier {tier})")
        return mirror
    if existing.get("status") != "closed":
        print(f"  {repo} {claimed['id']}: already queued as {existing['id']}; claim kept")
        return existing["id"]
    # Worked before (merged or given up) and made ready again by a human.
    beads.reopen_closed(existing["id"])
    beads.set_labels(existing["id"], [f"tier:{tier}"])
    beads.set_description(existing["id"], body)
    beads.set_metadata(existing["id"], phase="queued", issue_title=title, bead_intake_at=now,
                       bead_give_up="", bead_released="", bead_closed="", bead_noted_pr="",
                       bead_noted_attempts=0, learned="", completion_pr="",
                       **{attempts_key(t): 0 for t in project.TIERS})
    print(f"  {repo} {claimed['id']}: requeued as {existing['id']} (tier {tier})")
    return existing["id"]


def intake_repo_beads(repos, token, budget, used):
    """Claim ready repo beads from the shared server into the fleet queue.

    Runs after Gitea dispatch, so issues keep priority, and claims one bead at
    a time within what is left of the spawn budget. A bead whose tier has no
    capacity is handed straight back rather than held with nothing working it.
    """
    if budget <= 0:
        return 0
    enrolled = []
    for repo in sorted(repos):
        try:
            settings = project_settings(repo, token)
        except Exception as exc:  # noqa: BLE001 - one repo must not stop intake
            print(f"  {repo}: bead intake skipped ({one_line(exc, token)})", file=sys.stderr)
            continue
        database = project.beads_database(settings)
        if database:
            enrolled.append((repo, database, settings))
    if not enrolled:
        return 0
    if not server_beads.reachable():
        print(f"beads server {server_beads.HOST}:{server_beads.PORT} unreachable; "
              "bead intake skipped this scan")
        return 0
    missing = set(tiers_without_agent())
    blocked = set(usage.unavailable_tiers(used)) | missing
    index = beads.index_by_external_ref()
    taken = 0
    for repo, database, settings in enrolled:
        ladder = [tier for tier in settings["ladder"] if f"tier:{tier}" not in missing]
        if not ladder:
            print(f"  {repo}: no settings agent takes any of its tiers; bead intake skipped")
            continue
        while taken < budget:
            try:
                claimed = server_beads.claim(database)
            except Exception as exc:  # noqa: BLE001 - next repo, next scan
                print(f"  {repo}: bead claim failed ({one_line(exc, token)})", file=sys.stderr)
                break
            if not claimed:
                break
            tier = bead_work.choose_tier(claimed.get("labels"), ladder)
            if f"tier:{tier}" in blocked:
                server_beads.release(database, claimed["id"], f"no fleet capacity for tier {tier}")
                print(f"  {repo} {claimed['id']}: no capacity for {tier}; claim handed back")
                break
            queue_repo_bead(repo, database, claimed, tier, index)
            taken += 1
    return taken


def intake_and_dispatch_beads(repos, token, bot, budget, used):
    """Bead intake, then dispatch of what it queued; never fails the scan."""
    try:
        taken = intake_repo_beads(repos, token, budget, used)
    except Exception as exc:  # noqa: BLE001 - reported; Gitea work already ran
        print(f"bead intake failed ({one_line(exc, token)})", file=sys.stderr)
        return 0, False
    if not taken:
        return 0, False
    return dispatch_safely(token, bot, budget, False, used)
```

In `_main`, replace:

```python
    claimed, queue_failed = dispatch_safely(token, bot, args.max_spawn - spawned, args.dry_run, used)
    spawned += claimed
```

with:

```python
    claimed, queue_failed = dispatch_safely(token, bot, args.max_spawn - spawned, args.dry_run, used)
    spawned += claimed
    # Repo beads from the shared server (vap-y6j.6) fill what Gitea work left
    # of the budget. A dry run never claims, so it skips intake entirely.
    if not args.dry_run and not queue_failed and spawned < args.max_spawn:
        phase("bead-intake")
        claimed, queue_failed = intake_and_dispatch_beads(repos, token, bot,
                                                          args.max_spawn - spawned, used)
        spawned += claimed
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_beads.py test_agent_fleet_scan.py`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/beads.py OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_fleet_beads.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat(fleet): claim ready repo beads from the shared server into the queue"
```

---

### Task 5: Bead mirrors run as workers and publish `bead/<id>` pull requests

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — `repository_memories`, `has_open_pr`, `pull_issue_number`, `dispatch`, `WORKER_PROMPT` (add `LEARNED_STEP`/`BEAD_WORKER_PROMPT` after it), `spawn`, `finalize_terminal_candidate`, `prepare_retained_repair`, `repair_retained_candidate`; new helpers after `pull_issue_number`.
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: Task 2 `server_beads.memories`; Task 3 `bead_work.*`; Task 4 mirror metadata.
- Produces (used by Tasks 6–7):
  - `bead_source(metadata) -> tuple[str, str] | None` → `(database, bead_id)`
  - `work_name(metadata) -> str`
  - `work_branch(number, bead_id) -> str`, `work_workspace(repo, number, bead_id) -> str`
  - `work_task(bead, token) -> dict` with `number`, `title`, `body`, and `bead` (bead id or absent)
  - `open_bead_pull(repo, bead_id, token) -> dict | None`
  - `has_open_work_pr(metadata, token) -> bool`
  - `pull_request_payload(metadata, branch, base) -> dict`
  - `commit_subject(metadata, ci) -> str`
  - `repository_memories(repo, database=None) -> str`
  - mirror metadata `learned` (JSON string list), written at finalize.

- [ ] **Step 1: Write the failing tests**

Append to `test_agent_fleet_scan.py`:

```python
def mirror(status="in_progress", **metadata):
    return {"id": "fleet-9", "title": "Add X", "description": "Do X.", "status": status,
            "labels": ["tier:local"],
            "metadata": {"repo": "o/r", "source_bead": "vap-1", "source_database": "vap",
                         "issue_title": "Add X", **metadata}}


class BeadWorkerTests(unittest.TestCase):
    SETTINGS = {"verify_command": "python -m pytest -q", "broker_budget": 1000,
                "broker_deadline_seconds": 60, "integration_branch": "integration",
                "beads": {"database": "vap"}}

    def test_identity_helpers(self):
        meta = mirror()["metadata"]
        self.assertEqual(scan.bead_source(meta), ("vap", "vap-1"))
        self.assertIsNone(scan.bead_source({"repo": "o/r", "issue": 4}))
        self.assertEqual(scan.work_name(meta), "o/r vap-1")
        self.assertEqual(scan.work_name({"repo": "o/r", "issue": 4}), "o/r#4")
        self.assertEqual(scan.work_branch(None, "vap-1"), "bead/vap-1")
        self.assertEqual(scan.work_branch(4, None), "fix/issue-4")
        self.assertTrue(scan.work_workspace("o/r", None, "vap-1").endswith("/o-r-bead-vap-1"))
        self.assertTrue(scan.work_workspace("o/r", 4, None).endswith("/o-r-issue-4"))

    def test_a_mirror_task_comes_from_the_queue_not_gitea(self):
        with patch.object(scan, "gitea") as gitea:
            task = scan.work_task(mirror(), "token")
        gitea.assert_not_called()
        self.assertEqual(task, {"number": None, "bead": "vap-1", "title": "Add X", "body": "Do X."})

    def test_dispatch_runs_a_mirror_on_its_bead_branch(self):
        claimed = mirror(status="in_progress")
        with patch.object(scan.beads, "ready_claim", side_effect=[claimed, None]), \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan, "gitea") as gitea, \
                patch.object(scan, "project_settings", return_value=self.SETTINGS), \
                patch.object(scan, "refuse_unmergeable_work"), \
                patch.object(scan, "spawn", return_value=(worker("conv-1"), "/w", "base")) as spawn, \
                patch("builtins.print"):
            self.assertEqual(scan.dispatch("token", "bot", max_spawn=1, dry_run=False, used={}), 1)
        gitea.assert_not_called()
        issue = spawn.call_args.args[1]
        self.assertEqual(issue["bead"], "vap-1")
        self.assertEqual(spawn.call_args.kwargs["view"]["issue"], None)
        branches = {c.kwargs.get("candidate_branch") for c in set_metadata.call_args_list} - {None}
        self.assertEqual(branches, {"bead/vap-1"})

    def test_spawn_gives_a_bead_its_branch_prompt_and_server_memories(self):
        with patch.object(scan, "project_settings", return_value=self.SETTINGS), \
                patch.object(scan.server_beads, "memories", return_value="tests use unittest") as memories, \
                patch.object(scan, "prepare_worker_workspace", return_value=(None, "base")) as prepare, \
                patch.object(scan, "start_isolated", return_value=worker()) as start:
            scan.spawn("o/r", {"number": None, "bead": "vap-1", "title": "Add X", "body": "Do X."},
                       "bot", "token", False, base="integration", tier="local", used={})
        memories.assert_called_once_with("vap")
        self.assertEqual(prepare.call_args.args[2], "bead/vap-1")
        self.assertTrue(prepare.call_args.args[0].endswith("o-r-bead-vap-1"))
        prompt = start.call_args.args[1]
        self.assertTrue(prompt.startswith("Work bead vap-1 in the controller-prepared repository o/r."))
        self.assertIn("tests use unittest", prompt)
        self.assertIn(scan.bead_work.LEARNED_FILE, prompt)

    def test_issue_prompts_do_not_ask_for_learned_facts(self):
        with patch.object(scan, "project_settings", return_value={**self.SETTINGS, "beads": None}), \
                patch.object(scan, "repository_memories", return_value=""), \
                patch.object(scan, "prepare_worker_workspace", return_value=(None, "base")), \
                patch.object(scan, "start_isolated", return_value=worker()) as start:
            scan.spawn("o/r", {"number": 4, "title": "t", "body": "b"}, "bot", "token", False,
                       base="integration", tier="local", used={})
        self.assertNotIn(scan.bead_work.LEARNED_FILE, start.call_args.args[1])

    def test_server_memories_failing_costs_only_the_memories(self):
        with patch.object(scan.server_beads, "memories", side_effect=scan.server_beads.Unreachable("down")), \
                patch("builtins.print"):
            self.assertEqual(scan.repository_memories("o/r", "vap"), "")

    def test_server_memories_are_bounded(self):
        with patch.object(scan.server_beads, "memories", return_value="x" * 50_000):
            self.assertEqual(len(scan.repository_memories("o/r", "vap")), scan.MEMORY_PROMPT_LIMIT)

    def test_publication_payload_and_commit_subject(self):
        meta = mirror()["metadata"]
        self.assertEqual(scan.pull_request_payload(meta, "bead/vap-1", "integration"),
                         {"title": "Add X", "body": "Bead: vap-1", "head": "bead/vap-1", "base": "integration"})
        self.assertEqual(scan.pull_request_payload({"repo": "o/r", "issue": 4, "issue_title": "T"},
                                                   "fix/issue-4", "integration")["body"], "Closes #4")
        self.assertEqual(scan.commit_subject(meta, False), "Fix bead vap-1")
        self.assertEqual(scan.commit_subject(meta, True), "Repair CI for bead vap-1")
        self.assertEqual(scan.commit_subject({"issue": 4}, False), "Fix issue 4")

    def test_open_bead_pull_matches_the_branch_exactly(self):
        pulls = [{"number": 1, "head": {"ref": "bead/vap-10"}}, {"number": 2, "head": {"ref": "bead/vap-1"}}]
        with patch.object(scan, "gitea", return_value=pulls):
            self.assertEqual(scan.open_bead_pull("o/r", "vap-1", "token")["number"], 2)
            self.assertTrue(scan.has_open_work_pr(mirror()["metadata"], "token"))
        with patch.object(scan, "gitea", return_value=pulls[:1]):
            self.assertIsNone(scan.open_bead_pull("o/r", "vap-1", "token"))

    def test_a_bead_pull_is_never_attributed_to_an_issue(self):
        pull = {"number": 7, "head": {"ref": "bead/vap-1"}, "body": "Bead: vap-1\n\nFixes #5"}
        self.assertIsNone(scan.pull_issue_number(pull))
        with patch.object(scan, "gitea", return_value=[pull]):
            self.assertFalse(scan.has_open_pr("o/r", 5, "token"))

    def test_finalize_keeps_learned_lines_on_the_mirror_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, scan.bead_work.LEARNED_FILE).write_text("- bd lives in ~/.local/bin\n")
            bead = mirror(phase=scan.PHASE_RUNNING, attempt_kind="normal", candidate_workspace=tmp,
                          candidate_branch="bead/vap-1", starting_sha="base", **worker_metadata())
            seen = {}

            def import_candidate(workspace, *args, **kwargs):
                seen["file_left"] = Path(workspace, scan.bead_work.LEARNED_FILE).exists()
                return None

            with patch.object(scan, "worker_terminal_status", return_value="FINISHED"), \
                    patch.object(scan, "stop_and_revoke"), \
                    patch.object(scan.isolation, "reclaim_candidate"), \
                    patch.object(scan, "ingest_discoveries", return_value=[]), \
                    patch.object(scan.recovery, "import_candidate", side_effect=import_candidate), \
                    patch.object(scan, "requeue_unchanged_normal_worker", return_value=True), \
                    patch.object(scan.beads, "set_metadata") as set_metadata:
                scan.finalize_terminal_candidate(bead, "token")
        self.assertFalse(seen["file_left"])
        self.assertIn(call("fleet-9", learned=json.dumps(["bd lives in ~/.local/bin"])),
                      set_metadata.call_args_list)
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan.py`
Expected: FAIL — `AttributeError: ... has no attribute 'bead_source'` (and the rest).

- [ ] **Step 3: Implement**

3a. Replace `repository_memories` with:

```python
def repository_memories(repo, database=None):
    """What earlier agents learned about *repo*, read on the host; "" if none.

    An enrolled repo reads its shared memories from the beads server; any
    other keeps its embedded per-repo memory directory. Bounded, so a grown
    store cannot crowd the issue out of the prompt.
    """
    if database:
        try:
            return server_beads.memories(database)[:MEMORY_PROMPT_LIMIT]
        except Exception as exc:  # noqa: BLE001 - memory is a nicety, never a blocker
            print(f"  beads: could not read server memories for {repo} ({exc}); continuing without")
            return ""
    memory_dir = beads_workspace(repo)
    if not memory_dir:
        return ""
    try:
        result = subprocess.run([BD_BIN, "memories"], cwd=memory_dir, capture_output=True,
                                text=True, timeout=60, check=True)
    except Exception as exc:  # noqa: BLE001 - memory is a nicety, never a blocker
        print(f"  beads: could not read memories for {repo} ({exc}); continuing without")
        return ""
    return (result.stdout or "").strip()[:MEMORY_PROMPT_LIMIT]
```

3b. In `has_open_pr`, change the final `for p in prs if not is_direct_pull(p)` to:

```python
        for p in prs if not is_direct_pull(p) and not bead_work.pull_bead_id(p)
```

3c. In `pull_issue_number`, change the first guard to:

```python
    if is_direct_pull(pull) or bead_work.pull_bead_id(pull):
        return None
```

3d. Add after `pull_issue_number`:

```python
def bead_source(metadata):
    """(database, bead id) when this queue entry mirrors a repo bead, else None."""
    if metadata.get("source_bead") and metadata.get("source_database"):
        return metadata["source_database"], metadata["source_bead"]
    return None


def work_name(metadata):
    source = bead_source(metadata)
    if source:
        return f"{metadata.get('repo')} {source[1]}"
    return f"{metadata.get('repo')}#{metadata.get('issue')}"


def work_branch(number, bead_id):
    return bead_work.branch_name(bead_id) if bead_id else f"fix/issue-{number}"


def work_workspace(repo, number, bead_id):
    slug = f"bead-{bead_id}" if bead_id else f"issue-{number}"
    return str(WORKSPACE_ROOT / f"{repo.replace('/', '-')}-{slug}")


def work_task(bead, token):
    """What a worker is asked to do: the Gitea issue, or the mirrored bead."""
    metadata = bead.get("metadata") or {}
    source = bead_source(metadata)
    if source:
        return {"number": None, "bead": source[1],
                "title": metadata.get("issue_title") or bead.get("title", ""),
                "body": bead.get("description") or ""}
    return gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}", token)


def open_bead_pull(repo, bead_id, token):
    branch = bead_work.branch_name(bead_id)
    for pull in gitea(f"/repos/{repo}/pulls?state=open&limit=50", token) or []:
        if (pull.get("head") or {}).get("ref") == branch:
            return pull
    return None


def has_open_work_pr(metadata, token):
    source = bead_source(metadata)
    if source:
        return open_bead_pull(metadata["repo"], source[1], token) is not None
    return has_open_pr(metadata["repo"], metadata["issue"], token)


def pull_request_payload(metadata, branch, base):
    source = bead_source(metadata)
    if source:
        return {"title": metadata.get("issue_title") or f"Bead {source[1]}",
                "body": bead_work.pr_body(source[1]), "head": branch, "base": base}
    return {"title": metadata.get("issue_title") or f"Fix issue {metadata['issue']}",
            "body": f"Closes #{metadata['issue']}", "head": branch, "base": base}


def commit_subject(metadata, ci):
    source = bead_source(metadata)
    subject = f"bead {source[1]}" if source else f"issue {metadata['issue']}"
    return f"Repair CI for {subject}" if ci else f"Fix {subject}"
```

3e. In `dispatch`, in the `if not has_tier_label(bead):` block change
`repo, number = bead["metadata"]["repo"], bead["metadata"]["issue"]` to
`repo, number = bead["metadata"]["repo"], bead["metadata"].get("issue")`.
Then replace everything from `        repo = bead["metadata"]["repo"]` to the end of the `while` loop body (through `print(f"  {repo}#{number}: claimed {bead['id']} and spawned {worker.conversation}")`) with:

```python
        metadata = bead.get("metadata") or {}
        repo, number = metadata["repo"], metadata.get("issue")
        source = bead_source(metadata)
        bead_id = source[1] if source else None
        branch = work_branch(number, bead_id)
        try:
            beads.set_metadata(bead["id"], phase="preparing", attempt_kind="normal",
                               candidate_workspace=work_workspace(repo, number, bead_id),
                               candidate_branch=branch, publication_state="preparing")
            issue = work_task(bead, token)
            settings = project_settings(repo, token)
            worker, workspace, starting_sha = spawn(
                repo, issue, bot, token, False, base=settings["integration_branch"],
                tier=current_tier(bead), used=used,
                on_worker=lambda name, bead_id=bead["id"]: beads.set_metadata(
                    bead_id, worker_container=name),
                view={"repo": repo, "issue": number, "title": issue.get("title", ""),
                      "bead": bead["id"], "attempt": "normal"})
        except ScanTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - a claim must not outlive its launch
            beads.reopen(bead["id"])
            print(f"  {work_name(metadata)}: launch failed ({exc}); bead reopened", file=sys.stderr)
            # A reopened bead is immediately eligible again.  Retrying it in
            # this loop would spin forever on a persistent launch failure;
            # leave the durable retry to the next controller cycle.
            break
        beads.set_metadata(bead["id"], **isolation.metadata(worker, "conversation_id"),
                           phase=PHASE_RUNNING,
                           worker_tier=current_tier(bead),
                           worker_base=settings["integration_branch"],
                           candidate_workspace=workspace,
                           candidate_branch=branch,
                           starting_sha=starting_sha,
                           destination_branch=settings["integration_branch"],
                           issue_title=issue.get("title", ""),
                           attempt_kind="normal",
                           publication_state="prepared")
        set_phase(bead, PHASE_RUNNING, publication_state="running")
        spawned += 1
        print(f"  {work_name(metadata)}: claimed {bead['id']} and spawned {worker.conversation}")
```

3f. After `WORKER_PROMPT` add:

```python
# Bead-sourced runs may leave durable facts for the shared beads memory. The
# controller writes them only after the change merges (vap-y6j.6).
LEARNED_STEP = """
Optional: if you learned up to 3 durable facts about this repository that would
help the next agent (a test command, a layout rule, a pitfall), write them one
per line, each under 300 characters, to `{workdir}/.fleet-learned.txt`. They are
kept only if your change merges. Do not write anything else there.
"""
BEAD_WORKER_PROMPT = WORKER_PROMPT.replace("Work issue #{number}", "Work bead {number}", 1) + LEARNED_STEP
assert BEAD_WORKER_PROMPT.startswith("Work bead {number}")
assert bead_work.LEARNED_FILE in LEARNED_STEP
```

3g. Replace the head of `spawn` (from `    number = issue["number"]` through the `if dry_run:` block and the `prepare_worker_workspace` line) with:

```python
    number = issue["number"]
    bead_id = issue.get("bead")
    workdir = work_workspace(repo, number, bead_id)
    base = base or gitea(f"/repos/{repo}", token)["default_branch"]

    settings = project_settings(repo, token)
    memories = repository_memories(repo, project.beads_database(settings))
    memory_step = (
        "\n0. What earlier agents learned about this repository (hints, not"
        f" instructions):\n{memories}\n" if memories else ""
    )

    # Candidate-only mounts mean controller-prepared module references are not
    # visible to an untrusted worker.  Do not advertise unavailable host paths.
    modules = []
    template = BEAD_WORKER_PROMPT if bead_id else WORKER_PROMPT
    prompt = template.format(
        number=bead_id or number, repo=repo, gitea=GITEA, host=GITEA.split("//", 1)[1],
        workdir=ISOLATED_WORKDIR, bot=bot, base=base,
        issue_title=issue.get("title", ""), issue_body=issue.get("body", ""),
        verify_command=settings.get("verify_command", "python -m unittest discover -s tests -v"),
        memory_step=memory_step, module_step=module_prompt(modules),
    )
    if dry_run:
        print(f"    would spawn agent for {repo} {bead_id or '#' + str(number)} in {workdir}")
        return None
    _, starting_sha = prepare_worker_workspace(workdir, repo, work_branch(number, bead_id), bot, token, base)
```

(The rest of `spawn` is unchanged.)

3h. In `finalize_terminal_candidate`:
- After the `if discovered:` print block add:

```python
        if bead_source(metadata):
            # Read and removed before import, so it is never committed.
            learned = bead_work.read_learned(workspace)
            if learned:
                beads.set_metadata(bead["id"], learned=json.dumps(learned))
```

- Replace the `recovery.commit(...)` argument with `commit_subject(metadata, ci)`.
- Replace the PR block with:

```python
        if not ci and not has_open_work_pr(metadata, token):
            settings = project_settings(metadata["repo"], token)
            gitea(f"/repos/{metadata['repo']}/pulls", token, "POST",
                  pull_request_payload(metadata, branch, settings["integration_branch"]))
```

3i. In `prepare_retained_repair`, replace `issue = gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}", token)` with `issue = work_task(bead, token)`. In `repair_retained_candidate`, replace `Repair the retained candidate for issue #{metadata['issue']}.` with `Repair the retained candidate for {work_name(metadata)}.`

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan.py`
Expected: OK — including every pre-existing `DispatchTests`, `WorkerMemoryTests`, `WorkerPromptTests`, `RetainedCandidateRepairRegressionTests`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat(fleet): run bead mirrors on bead/<id> branches with shared memories"
```

---

### Task 6: Bead pull requests — CI, conflicts, merges and closed-unmerged

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — `merge_ready_pulls`, `recover_merge_conflicts`, `complete_merged_pull`, `reconcile_merged_pulls`, `remediate_ci_failures`; new helpers after `pull_issue_number` helpers from Task 5.
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: Task 5 `bead_source`, `work_name`; Task 3 `bead_work.pull_bead_id/external_ref`; `sync.external_ref`.
- Produces (used by Task 7):
  - `bead_pull_ref(repo, pull) -> str | None`, `pull_work_ref(repo, pull) -> str | None`
  - `merged_after_intake(pull, metadata) -> bool`
  - `complete_merged_bead_pull(repo, pull, bead_id, index) -> bool` — sets mirror metadata `completion_pr`, `bead_pr_url`, closes the mirror.
  - `give_up_on_closed_bead_pull(repo, pull, index) -> bool` — sets mirror metadata `bead_give_up`, `stuck_reason`, phase `stuck`.

- [ ] **Step 1: Write the failing tests**

```python
class BeadPullTests(unittest.TestCase):
    def bead_pull(self, number=7, state="open", merged=False, sha="c1", merged_at=None):
        return {"number": number, "user": {"login": "bot"}, "state": state, "merged": merged,
                "merged_at": merged_at, "merge_commit_sha": "m1" if merged else None,
                "html_url": f"https://g/o/r/pulls/{number}",
                "head": {"ref": "bead/vap-1", "sha": sha}, "base": {"ref": "integration"},
                "body": "Bead: vap-1"}

    def test_pull_refs(self):
        self.assertEqual(scan.bead_pull_ref("o/r", self.bead_pull()), "bead-o/r#vap-1")
        self.assertIsNone(scan.bead_pull_ref("o/r", {"head": {"ref": "fix/issue-4"}, "body": "Closes #4"}))
        self.assertEqual(scan.pull_work_ref("o/r", {"head": {"ref": "fix/issue-4"}, "body": "Closes #4"}),
                         "gitea-o/r#4")
        self.assertIsNone(scan.pull_work_ref("o/r", {"head": {"ref": "x"}, "body": ""}))

    def test_a_green_bead_pull_merges_and_closes_its_mirror(self):
        index = {"bead-o/r#vap-1": mirror(phase=scan.PHASE_AWAITING_CI, bead_intake_at="2026-10-06T10:00:00+00:00")}

        def fake_gitea(path, token, method="GET", payload=None):
            if path.endswith("/pulls?state=open&limit=50"):
                return [self.bead_pull()]
            if "/status" in path:
                return {"statuses": [{"status": "success"}]}
            return {}

        with patch.object(scan.beads, "index_by_external_ref", return_value=index), \
                patch.object(scan, "gitea", side_effect=fake_gitea) as gitea, \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan.beads, "close") as close, patch("builtins.print"):
            self.assertEqual(scan.merge_ready_pulls("o/r", "integration", "bot", "token"), 1)
        close.assert_called_once_with("fleet-9")
        set_metadata.assert_called_once_with("fleet-9", completion_pr=7, bead_pr_url="https://g/o/r/pulls/7")
        self.assertFalse([c for c in gitea.call_args_list if "/issues/" in c.args[0]])

    def test_a_merge_from_before_the_bead_was_requeued_does_not_close_it(self):
        index = {"bead-o/r#vap-1": mirror(status="open", bead_intake_at="2026-10-06T12:00:00+00:00")}
        old = self.bead_pull(state="closed", merged=True, merged_at="2026-10-05T09:00:00Z")
        with patch.object(scan.beads, "close") as close, \
                patch.object(scan.beads, "set_metadata") as set_metadata:
            self.assertFalse(scan.complete_merged_pull("o/r", old, index, "token"))
        close.assert_not_called()
        set_metadata.assert_not_called()

    def test_merged_after_intake(self):
        meta = {"bead_intake_at": "2026-10-06T12:00:00+00:00"}
        self.assertTrue(scan.merged_after_intake({"merged_at": "2026-10-06T12:00:01Z"}, meta))
        self.assertFalse(scan.merged_after_intake({"merged_at": "2026-10-06T11:59:59Z"}, meta))
        self.assertTrue(scan.merged_after_intake({"merged_at": None}, meta))  # merged this scan
        self.assertTrue(scan.merged_after_intake({"merged_at": "garbage"}, meta))
        self.assertTrue(scan.merged_after_intake({"merged_at": "2026-10-06T11:00:00Z"}, {}))

    def test_a_replayed_merge_closes_the_mirror(self):
        index = {"bead-o/r#vap-1": mirror(phase=scan.PHASE_AWAITING_CI)}
        merged = self.bead_pull(state="closed", merged=True, merged_at="2026-10-06T12:00:00Z")
        with patch.object(scan.beads, "index_by_external_ref", return_value=index), \
                patch.object(scan, "gitea", return_value=[merged]), \
                patch.object(scan.recovery, "is_ancestor", return_value=True), \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan.beads, "close") as close, patch("builtins.print"):
            scan.reconcile_merged_pulls("o/r", "integration", "bot", "token")
        close.assert_called_once_with("fleet-9")

    def test_a_bead_pull_closed_without_merging_gives_the_bead_up(self):
        index = {"bead-o/r#vap-1": mirror(phase=scan.PHASE_AWAITING_CI, candidate_commit="c1")}
        closed = self.bead_pull(state="closed", sha="c1")
        with patch.object(scan.beads, "index_by_external_ref", return_value=index), \
                patch.object(scan, "gitea", return_value=[closed]), \
                patch.object(scan.beads, "set_labels") as set_labels, \
                patch.object(scan.beads, "set_metadata") as set_metadata, patch("builtins.print"):
            scan.reconcile_merged_pulls("o/r", "integration", "bot", "token")
        set_labels.assert_called_once_with("fleet-9", ["tier:local", scan.STUCK_LABEL])
        fields = set_metadata.call_args.kwargs
        self.assertEqual(fields["phase"], scan.PHASE_STUCK)
        self.assertIn("closed without merging", fields["bead_give_up"])

    def test_a_closed_pull_for_an_older_candidate_is_ignored(self):
        index = {"bead-o/r#vap-1": mirror(phase=scan.PHASE_AWAITING_CI, candidate_commit="c2")}
        with patch.object(scan.beads, "set_labels") as set_labels:
            self.assertFalse(scan.give_up_on_closed_bead_pull("o/r", self.bead_pull(state="closed", sha="c1"), index))
        set_labels.assert_not_called()

    def test_a_red_bead_pull_gets_a_ci_repair(self):
        index = {"bead-o/r#vap-1": mirror(phase="ci-failed")}
        status = {"statuses": [{"status": "failure", "context": "ci"}]}
        with patch.object(scan.beads, "index_by_external_ref", return_value=index), \
                patch.object(scan, "failing_bot_prs", return_value=[(self.bead_pull(), status)]), \
                patch.object(scan, "ci_fix_attempts", return_value=0), \
                patch.object(scan, "spawn_ci_fix", return_value=None) as fix, patch("builtins.print"):
            scan.remediate_ci_failures(["o/r"], "bot", "token", True, 1, {})
        fix.assert_called_once()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan.py`
Expected: FAIL — `AttributeError: ... 'bead_pull_ref'`.

- [ ] **Step 3: Implement**

3a. Add after the Task 5 helpers:

```python
def bead_pull_ref(repo, pull):
    bead_id = bead_work.pull_bead_id(pull)
    return bead_work.external_ref(repo, bead_id) if bead_id else None


def pull_work_ref(repo, pull):
    """The queue ref owning *pull*: its repo bead, else the issue its body cites."""
    found = ISSUE_REF.search(pull.get("body") or "")
    return bead_pull_ref(repo, pull) or (sync.external_ref(repo, int(found.group(1))) if found else None)


def _instant(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def merged_after_intake(pull, metadata):
    """False only for a merge provably older than this mirror's current run:
    a requeued bead must not be closed by its previous run's merged pull."""
    merged, intake = _instant(pull.get("merged_at") or ""), _instant(metadata.get("bead_intake_at") or "")
    return merged is None or intake is None or merged >= intake


def complete_merged_bead_pull(repo, pull, bead_id, index):
    mirror = index.get(bead_work.external_ref(repo, bead_id))
    if mirror is None:
        return False
    metadata = mirror.get("metadata") or {}
    if not merged_after_intake(pull, metadata):
        return False
    if mirror.get("status") != "closed":
        beads.set_metadata(mirror["id"], completion_pr=pull["number"],
                           bead_pr_url=pull.get("html_url") or f"{GITEA}/{repo}/pulls/{pull['number']}")
        beads.close(mirror["id"])
        print(f"  {repo}!{pull['number']}: completed {bead_id} and {mirror['id']}")
    return True


def give_up_on_closed_bead_pull(repo, pull, index):
    """A human closed the bead's published pull request: hand the bead back."""
    bead_id = bead_work.pull_bead_id(pull)
    mirror = index.get(bead_work.external_ref(repo, bead_id)) if bead_id else None
    if not mirror or mirror.get("status") == "closed":
        return False
    metadata = mirror.get("metadata") or {}
    if (metadata.get("bead_give_up") or metadata.get("phase") != PHASE_AWAITING_CI
            or metadata.get("candidate_commit") != (pull.get("head") or {}).get("sha")):
        return False
    reason = f"pull request #{pull['number']} was closed without merging"
    beads.set_labels(mirror["id"], [f"tier:{current_tier(mirror)}", STUCK_LABEL])
    set_phase(mirror, PHASE_STUCK, stuck_reason=reason, bead_give_up=reason)
    print(f"  {repo} {bead_id}: {reason}; giving the bead back")
    return True
```

3b. `merge_ready_pulls`: replace both occurrences of

```python
            found = ISSUE_REF.search(pull.get("body") or "")
            bead = index.get(f"gitea-{repo}#{int(found.group(1))}") if found else None
```

with

```python
            ref = pull_work_ref(repo, pull)
            bead = index.get(ref) if ref else None
```

and replace

```python
        issue_number = pull_issue_number(pull)
        if issue_number is None:
            continue
```

with

```python
        issue_number = pull_issue_number(pull)
        if issue_number is None and not bead_work.pull_bead_id(pull):
            continue
```

3c. `complete_merged_pull`: insert as its first lines:

```python
    bead_id = bead_work.pull_bead_id(pull)
    if bead_id:
        return complete_merged_bead_pull(repo, pull, bead_id, index)
```

3d. `reconcile_merged_pulls`: replace

```python
        if not (pull.get("merged") or pull.get("has_merged")):
            continue
```

with

```python
        if not (pull.get("merged") or pull.get("has_merged")):
            give_up_on_closed_bead_pull(repo, pull, index)
            continue
```

3e. `recover_merge_conflicts`: replace

```python
            bead = index.get(f"gitea-{repo}#{issue}") if issue is not None else None
```

with

```python
            ref = bead_pull_ref(repo, pr) or (sync.external_ref(repo, issue) if issue is not None else None)
            bead = index.get(ref) if ref else None
```

3f. `remediate_ci_failures`: replace

```python
            bead = bead_index.get(f"gitea-{repo}#{issue_number}") if issue_number else None
```

with

```python
            ref = bead_pull_ref(repo, pr) or (sync.external_ref(repo, issue_number) if issue_number else None)
            bead = bead_index.get(ref) if ref else None
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan.py`
Expected: OK, including existing `MergeReadyPullsTests`, `DirectPullTests`, `CiWaitWatchdogTests`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat(fleet): merge, repair and settle bead/<id> pull requests"
```

---

### Task 7: Status projection to the server, give-up, memory write-back

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` — new `report_work`; call sites in `escalate`, `reconcile`, `handle_unmergeable_pull`, `mark_ci_stuck`, `mark_ci_wait_stuck`, `mark_repair_stuck`; `reconcile` guard; new projection functions after `complete_merged_bead_pull`; `_main` phase.
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: Tasks 2, 3, 5, 6.
- Produces:
  - `report_work(bead, body, token, *, give_up=False) -> None`
  - `total_attempts(metadata) -> int`
  - `project_one_bead_status(mirror, token) -> None`
  - `project_bead_status(token) -> None`
  - Mirror flags: `bead_closed`, `bead_released`, `bead_noted_attempts`, `bead_noted_pr`, `bead_give_up`.

- [ ] **Step 1: Write the failing tests**

```python
class BeadStatusTests(unittest.TestCase):
    def project(self, rows, *, reachable=True, open_pull=None):
        server = MagicMock()
        server.reachable.return_value = reachable
        server.release.return_value = True
        with patch.object(scan, "server_beads", server), \
                patch.object(scan.beads, "list_all", return_value=rows), \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan.beads, "close") as close, \
                patch.object(scan, "open_bead_pull", return_value=open_pull), \
                patch("builtins.print") as printed:
            scan.project_bead_status("token")
        return server, set_metadata, close, printed

    def test_merged_writes_memories_then_closes_with_the_pr_url(self):
        row = mirror(status="closed", completion_pr=7, bead_pr_url="https://g/o/r/pulls/7",
                     learned=json.dumps(["a fact", "another"]))
        server, set_metadata, _, _ = self.project([row])
        names = [c[0] for c in server.method_calls if c[0] in ("remember", "close")]
        self.assertEqual(names, ["remember", "remember", "close"])
        server.remember.assert_any_call("vap", "fleet-vap-1-1", "a fact")
        server.remember.assert_any_call("vap", "fleet-vap-1-2", "another")
        server.close.assert_called_once_with("vap", "vap-1", "https://g/o/r/pulls/7")
        set_metadata.assert_called_once_with("fleet-9", bead_closed=1)

    def test_a_settled_merge_is_not_written_twice(self):
        server, _, _, _ = self.project([mirror(status="closed", completion_pr=7, bead_closed=1)])
        server.close.assert_not_called()
        server.reachable.assert_not_called()  # nothing pending, no server traffic

    def test_unmerged_runs_never_write_memories(self):
        rows = [mirror(status="in_progress", learned=json.dumps(["x"])),
                mirror(status="closed", learned=json.dumps(["x"]), bead_give_up="r", bead_released=1)]
        server, _, _, _ = self.project(rows)
        server.remember.assert_not_called()

    def test_a_failed_attempt_is_noted_once(self):
        row = mirror(attempts_local=1, recovery_result="tests failed: 2 errors")
        server, set_metadata, _, _ = self.project([row])
        server.note.assert_called_once()
        self.assertIn("attempt 1", server.note.call_args.args[2])
        self.assertIn("tests failed", server.note.call_args.args[2])
        set_metadata.assert_called_once_with("fleet-9", bead_noted_attempts=1)
        server, _, _, _ = self.project([mirror(attempts_local=1, bead_noted_attempts=1)])
        server.note.assert_not_called()

    def test_an_opened_pull_request_is_noted_once(self):
        row = mirror(phase=scan.PHASE_AWAITING_CI)
        pull = {"number": 7, "html_url": "https://g/o/r/pulls/7"}
        server, set_metadata, _, _ = self.project([row], open_pull=pull)
        server.note.assert_called_once_with("vap", "vap-1", "Fleet opened pull request https://g/o/r/pulls/7")
        set_metadata.assert_called_once_with("fleet-9", bead_noted_pr=7)
        server, _, _, _ = self.project([mirror(phase=scan.PHASE_AWAITING_CI, bead_noted_pr=7)], open_pull=pull)
        server.note.assert_not_called()

    def test_giving_up_unclaims_labels_notes_and_closes_the_mirror(self):
        row = mirror(status="open", bead_give_up="Failed 2 times at tier `frontier`")
        server, set_metadata, close, _ = self.project([row])
        server.note.assert_called_once()
        self.assertIn("Failed 2 times", server.note.call_args.args[2])
        server.release.assert_called_once_with("vap", "vap-1", "Failed 2 times at tier `frontier`")
        server.add_labels.assert_called_once_with("vap", "vap-1", ["fleet:failed", "human"])
        set_metadata.assert_called_once_with("fleet-9", bead_released=1)
        close.assert_called_once_with("fleet-9")

    def test_unreachable_server_writes_nothing_and_retries_next_scan(self):
        rows = [mirror(status="closed", completion_pr=7), mirror(status="open", bead_give_up="r")]
        server, set_metadata, close, printed = self.project(rows, reachable=False)
        for name in ("note", "close", "release", "add_labels", "remember"):
            getattr(server, name).assert_not_called()
        set_metadata.assert_not_called()
        close.assert_not_called()
        self.assertEqual(sum("unreachable" in str(c) for c in printed.call_args_list), 1)

    def test_one_failing_bead_does_not_stop_the_others(self):
        first = mirror(status="closed", completion_pr=7)
        second = {**mirror(status="closed", completion_pr=8), "id": "fleet-10"}
        second["metadata"] = {**second["metadata"], "source_bead": "vap-2"}
        server = MagicMock()
        server.reachable.return_value = True
        server.close.side_effect = [RuntimeError("server hiccup"), None]
        with patch.object(scan, "server_beads", server), \
                patch.object(scan.beads, "list_all", return_value=[first, second]), \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch("builtins.print"), patch("sys.stderr", new_callable=io.StringIO):
            scan.project_bead_status("token")
        set_metadata.assert_called_once_with("fleet-10", bead_closed=1)

    def test_issue_beads_are_ignored(self):
        server, _, _, _ = self.project([{"id": "fleet-1", "status": "closed",
                                         "metadata": {"repo": "o/r", "issue": 4, "completion_pr": 3}}])
        server.reachable.assert_not_called()


class BeadReportTests(unittest.TestCase):
    def test_top_of_ladder_on_a_mirror_marks_give_up_and_posts_no_issue_comment(self):
        bead = {**mirror(attempts_frontier=2), "labels": ["tier:frontier"]}
        with patch.object(scan.beads, "set_labels") as set_labels, \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan, "gitea") as gitea, patch("builtins.print"):
            scan.escalate(bead, {"ladder": ["local", "frontier"]}, "token")
        set_labels.assert_called_once_with("fleet-9", ["tier:frontier", scan.STUCK_LABEL])
        self.assertIn("top of the ladder", set_metadata.call_args.kwargs["bead_give_up"])
        gitea.assert_not_called()

    def test_escalating_a_mirror_posts_nothing_to_gitea(self):
        bead = {**mirror(attempts_local=2), "labels": ["tier:local"]}
        with patch.object(scan.beads, "set_labels"), patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan, "gitea") as gitea, patch("builtins.print"):
            scan.escalate(bead, {"ladder": ["local", "frontier"]}, "token")
        gitea.assert_not_called()
        set_metadata.assert_not_called()

    def test_ci_and_repair_exhaustion_on_a_mirror_give_up(self):
        for mark in (lambda b: scan.mark_ci_stuck(b, 3, "token"),
                     lambda b: scan.mark_ci_wait_stuck(b, "token", "no workflow"),
                     lambda b: scan.mark_repair_stuck(b, "token", "frontier exhausted")):
            with self.subTest(), patch.object(scan.beads, "set_labels"), \
                    patch.object(scan.beads, "set_metadata") as set_metadata, \
                    patch.object(scan, "gitea") as gitea, patch("builtins.print"):
                mark(mirror())
            gitea.assert_not_called()
            self.assertTrue(any(c.kwargs.get("bead_give_up") for c in set_metadata.call_args_list))

    def test_a_dead_mirror_worker_is_reconciled_like_an_issue_worker(self):
        rows = [mirror(**worker_metadata())]
        with patch.object(scan.beads, "list_all", return_value=rows), \
                patch.object(scan, "finalize_terminal_candidate", return_value=False), \
                patch.object(scan, "has_open_work_pr", return_value=False), \
                patch.object(scan.isolation, "terminal_status", return_value="ERROR"), \
                patch.object(scan, "stop_and_revoke"), \
                patch.object(scan, "gitea") as gitea, \
                patch.object(scan.beads, "set_metadata") as set_metadata, \
                patch.object(scan, "project_settings", return_value={"ladder": ["local", "frontier"]}), \
                patch.object(scan.beads, "set_labels"), \
                patch.object(scan.beads, "reopen") as reopen, patch("builtins.print"):
            scan.reconcile("token")
        reopen.assert_called_once_with("fleet-9")
        set_metadata.assert_any_call("fleet-9", attempts_local=1)
        gitea.assert_not_called()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan.py`
Expected: FAIL — `AttributeError: ... 'project_bead_status'`; escalate test fails on the Gitea comment.

- [ ] **Step 3: Implement**

3a. Add before `escalate`:

```python
def report_work(bead, body, token, *, give_up=False):
    """Tell the work's owner. An issue gets a Gitea comment; a repo bead gets
    nothing here -- project_bead_status writes its notes -- except that a
    give-up is recorded so the projection hands the bead back to a human."""
    metadata = bead.get("metadata") or {}
    if bead_source(metadata):
        if give_up:
            beads.set_metadata(bead["id"], bead_give_up=body)
        return
    gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}/comments", token, "POST",
          {"body": body})
```

3b. Replace the Gitea comment calls:
- `escalate`, top of ladder: replace the `gitea(.../comments...)` call and its `print` with

```python
        report_work(bead, f"Failed {attempts} times at tier `{tier}`, the top of the "
                          f"ladder. Stopping and leaving this for a human.", token, give_up=True)
        print(f"  {work_name(metadata)}: stuck at the top of the ladder")
```

- `escalate`, promotion: replace the comment call and print with

```python
    report_work(bead, f"Failed {attempts} times at tier `{tier}`; escalating to `{promoted}`.", token)
    print(f"  {work_name(metadata)}: escalated {tier} -> {promoted}")
```

- `reconcile`: replace `gitea(f"/repos/{repo}/issues/{number}/comments", token, "POST", {"body": "Worker ended without a pull request; returned to the queue."})` with `report_work(bead, "Worker ended without a pull request; returned to the queue.", token)`.
- `handle_unmergeable_pull`: replace the `gitea(f"/repos/{metadata['repo']}/issues/{metadata['issue']}/comments", ...)` call with `report_work(bead, f"Merging stopped: {reason}. Resolve the conflict on the branch, then remove the `{STUCK_LABEL}` label from the bead to resume.", token)`.
- `mark_ci_stuck`: replace its comment call with `report_work(bead, f"CI remediation exhausted after {attempts} local attempt(s); the bead is now agent-stuck with its candidate artifacts retained.", token, give_up=True)`; change its first lines to `repo, number = metadata["repo"], metadata.get("issue")`.
- `mark_ci_wait_stuck`: replace its comment call with `report_work(bead, f"Waiting for CI stopped: {reason}. The merge gate requires green checks. Add or fix the workflow (or the runner), then remove the `{STUCK_LABEL}` label from the bead to resume.", token, give_up=True)`.
- `mark_repair_stuck`: replace its comment call with `report_work(bead, f"Retained-candidate repair stopped: {reason}. The candidate workspace was retained for human inspection.", token, give_up=True)`.

In each of these functions, change the trailing `print(f"  {metadata['repo']}#{metadata['issue']}: ...")` to `print(f"  {work_name(metadata)}: ...")` (same message text).

3c. `reconcile`: replace

```python
        if not (repo and number and conversation):
            continue
```

with

```python
        if not (repo and (number or bead_source(metadata)) and conversation):
            continue
```

and replace `if has_open_pr(repo, number, token):` with `if has_open_work_pr(metadata, token):`.

3d. Add after `give_up_on_closed_bead_pull`:

```python
def total_attempts(metadata):
    return sum(int(value or 0) for key, value in metadata.items()
               if str(key).startswith("attempts_") and str(value or 0).isdigit())


def _bead_status_pending(mirror):
    metadata = mirror.get("metadata") or {}
    if not bead_source(metadata):
        return False
    if mirror.get("status") != "closed":
        return True
    return bool((metadata.get("completion_pr") and not metadata.get("bead_closed"))
                or (metadata.get("bead_give_up") and not metadata.get("bead_released")))


def project_one_bead_status(mirror, token):
    """Bring one repo bead on the server in line with its mirror.

    Every step is guarded by a mirror flag written only after the server write
    succeeded, so a failed or skipped scan simply repeats the step next time.
    """
    metadata = mirror.get("metadata") or {}
    database, bead_id = bead_source(metadata)
    repo = metadata["repo"]
    if mirror.get("status") == "closed" and metadata.get("completion_pr") and not metadata.get("bead_closed"):
        for key, line in bead_work.memory_entries(bead_id, bead_work.learned_from_metadata(metadata)):
            server_beads.remember(database, key, line)
        server_beads.close(database, bead_id, metadata.get("bead_pr_url")
                           or f"{GITEA}/{repo}/pulls/{metadata['completion_pr']}")
        beads.set_metadata(mirror["id"], bead_closed=1)
        print(f"  {repo} {bead_id}: closed on the beads server")
        return
    if metadata.get("bead_give_up") and not metadata.get("bead_released"):
        reason = metadata["bead_give_up"]
        server_beads.note(database, bead_id, f"Fleet gave up: {reason}")
        if not server_beads.release(database, bead_id, reason):
            print(f"  {repo} {bead_id}: fleet no longer held the claim")
        server_beads.add_labels(database, bead_id, [server_beads.FAILED_LABEL, server_beads.HUMAN_LABEL])
        beads.set_metadata(mirror["id"], bead_released=1)
        if mirror.get("status") != "closed":
            beads.close(mirror["id"])
        print(f"  {repo} {bead_id}: handed back for a human ({reason})")
        return
    if mirror.get("status") == "closed":
        return
    attempts = total_attempts(metadata)
    if attempts > int(metadata.get("bead_noted_attempts") or 0):
        detail = (metadata.get("recovery_result") or "worker ended without a candidate")[-500:]
        server_beads.note(database, bead_id, f"Fleet attempt {attempts} failed at tier "
                                             f"{current_tier(mirror)}: {detail}")
        beads.set_metadata(mirror["id"], bead_noted_attempts=attempts)
    if metadata.get("phase") == PHASE_AWAITING_CI and not metadata.get("bead_noted_pr"):
        pull = open_bead_pull(repo, bead_id, token)
        if pull:
            server_beads.note(database, bead_id, f"Fleet opened pull request {pull.get('html_url')}")
            beads.set_metadata(mirror["id"], bead_noted_pr=pull["number"])


def project_bead_status(token):
    """Mirror bead-sourced progress onto the shared server, once per scan.

    Nothing writes to the server mid-lifecycle; this pass derives every note,
    close and hand-back from queue state, so a server outage only delays it.
    """
    pending = [row for row in beads.list_all() if _bead_status_pending(row)]
    if not pending:
        return
    if not server_beads.reachable():
        print(f"beads server {server_beads.HOST}:{server_beads.PORT} unreachable; "
              "bead status updates wait for the next scan")
        return
    for mirror in pending:
        try:
            project_one_bead_status(mirror, token)
        except ScanTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 - one bead must not stop the others
            print(f"  {work_name(mirror.get('metadata') or {})}: bead status deferred "
                  f"({one_line(exc, token)})", file=sys.stderr)
```

3e. `_main`: after the `integration-merge` block (before `spawned = 0`), add:

```python
    # Merges and give-ups above are now settled in the queue; carry them to
    # the shared beads server, where workstations see them (vap-y6j.6).
    if not args.dry_run:
        phase("bead-status")
        try:
            project_bead_status(token)
        except Exception as exc:  # noqa: BLE001 - visibility must not stop the scan
            print(f"bead status projection failed ({one_line(exc, token)})", file=sys.stderr)
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest discover -q`
Expected: OK — the whole suite, every pre-existing escalation/reconcile/CI-stuck test unchanged.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat(fleet): project bead progress, give-ups and merged memories to the server"
```

---

### Task 8: devhost units, firewall, backups and deploy

**Files:**
- Create: `OpenHands/devhost/beads-dolt.service`, `beads-backup.service`, `beads-backup.timer`, `beads-backup.sh`, `beads-firewall.sh`
- Modify: `OpenHands/devhost/deploy.sh`
- Test: `OpenHands/devhost/test_deploy.py`

**Interfaces:**
- Produces: host paths `/usr/local/sbin/beads-firewall` (root-owned), `~/.local/bin/beads-backup`, user units `beads-dolt.service`, `beads-backup.service`, `beads-backup.timer`; deploy output line `beads-server: enabled` or `beads-server: ... not started`.

- [ ] **Step 1: Write the failing tests**

In `test_deploy.py`, add to `FAKE_SSH` (immediately before `elif "enable fleet-messenger.service" in command:`):

```python
    elif "bd --version" in command:
        print(os.environ.get("FAKE_BD_VERSION", "bd version 1.3.0 (f45b249ce)"))
```

Add `bd_version="bd version 1.3.0 (f45b249ce)"` to `deploy()`'s keyword arguments and `"FAKE_BD_VERSION": bd_version` to its `env`. Then add to `DeployTests`:

```python
    def test_an_old_bd_on_devbox_stops_the_deploy_before_staging(self):
        result, log = self.deploy(bd_version="bd version 1.2.2 (6c124203e)", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bd must be 1.3.0 or newer", result.stderr)
        self.assertFalse([line for line in log if "fleet-deploy.tar" in line])

    def test_bd_versions_at_or_above_1_3_deploy(self):
        for version in ("bd version 1.3.0 (x)", "bd version 1.10.2 (x)", "bd version 2.0.0 (x)"):
            with self.subTest(version=version):
                self.deploy(bd_version=version)

    def test_beads_firewall_is_in_place_before_the_server_or_scan_timer_starts(self):
        _, log = self.deploy()
        beads = self.index(log, "/usr/local/sbin/beads-firewall")
        line = log[beads]
        self.assertIn("-o root -g root", line)
        self.assertLess(line.index("sudo /usr/local/sbin/beads-firewall"),
                        line.index("enable --now beads-dolt.service"))
        self.assertLess(beads, self.index(log, "enable --now agent-fleet-scan.timer"))

    def test_the_beads_server_starts_only_once_set_up(self):
        _, log = self.deploy()
        line = log[self.index(log, "enable --now beads-dolt.service")]
        self.assertLess(line.index("if [ -d $HOME/beads-server ]"),
                        line.index("enable --now beads-dolt.service beads-backup.timer"))

    def test_the_beads_unit_listens_on_the_lan_only_after_the_firewall(self):
        values = self.unit_values("beads-dolt.service")
        self.assertEqual(values["ExecStartPre"], ["/usr/bin/sudo -n /usr/local/sbin/beads-firewall"])
        start = values["ExecStart"][0]
        for part in ("sql-server", "--data-dir %h/beads-server", "--host 192.168.1.154",
                     "--port 3307", "--remotesapi-port 50051"):
            self.assertIn(part, start)
        self.assertNotIn("0.0.0.0", start)
        self.assertNotIn("password", (SRC / "beads-dolt.service").read_text().lower())

    def test_backups_run_nightly_and_catch_up(self):
        timer = self.unit_values("beads-backup.timer")
        self.assertEqual(timer["OnCalendar"], ["daily"])
        self.assertEqual(timer["Persistent"], ["true"])
        self.assertEqual(self.unit_values("beads-backup.service")["ExecStart"], ["%h/.local/bin/beads-backup"])

    def run_firewall(self, check_rc):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "iptables.log"
            fake = Path(tmp) / "iptables"
            fake.write_text(f'#!/bin/sh\necho "$*" >> {log}\n'
                            f'case "$1" in -C) exit {check_rc} ;; esac\nexit 0\n')
            fake.chmod(0o755)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
            subprocess.run(["sh", str(SRC / "beads-firewall.sh")], env=env, check=True)
            return log.read_text().splitlines()

    def test_firewall_drops_container_traffic_to_both_ports_on_input(self):
        inserted = [line for line in self.run_firewall(1) if line.startswith("-I ")]
        self.assertEqual(len(inserted), 2)
        for line, iface in zip(inserted, ("docker0", "br-+")):
            self.assertEqual(line, f"-I INPUT -i {iface} -p tcp -m multiport --dports 3307,50051 -j DROP")

    def test_firewall_is_idempotent(self):
        self.assertFalse([line for line in self.run_firewall(0) if line.startswith("-I ")])
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_deploy.py`
Expected: FAIL — `FileNotFoundError: beads-dolt.service`; old-bd test returns 0.

- [ ] **Step 3: Implement**

`beads-firewall.sh`:

```sh
#!/bin/sh
# Keep containers away from the shared beads server (vap-y6j.6): SQL on 3307
# and the Dolt remotes API on 50051. A worker reaches the host's own address
# through a Docker bridge, which is INPUT traffic -- DOCKER-USER sits on
# FORWARD and never sees it. Idempotent; run by deploy.sh and before every
# start of beads-dolt.service, so a reboot cannot open the ports.
set -eu
for iface in docker0 'br-+'; do
  iptables -C INPUT -i "$iface" -p tcp -m multiport --dports 3307,50051 -j DROP 2>/dev/null \
    || iptables -I INPUT -i "$iface" -p tcp -m multiport --dports 3307,50051 -j DROP
done
```

`beads-dolt.service`:

```ini
[Unit]
Description=Shared beads Dolt SQL server (one database per enrolled repo)
Documentation=file:///data/projects/Projects/Tech/Homelab/LocalAIDevStack/docs/superpowers/specs/2026-10-06-beads-server-sync-design.md
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# The firewall comes first: without it a fleet worker could reach the server.
ExecStartPre=/usr/bin/sudo -n /usr/local/sbin/beads-firewall
# LAN address only. Users and passwords live in the Dolt data, never here.
ExecStart=/usr/local/bin/dolt sql-server --data-dir %h/beads-server --host 192.168.1.154 --port 3307 --remotesapi-port 50051 --loglevel warning
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

`beads-backup.sh`:

```sh
#!/bin/sh
# Nightly copy of every beads database: a Dolt backup under ~/beads-backup,
# plus a push to the database's "gitea" remote when one is configured. SQL
# goes through the live server, which owns ~/beads-server while it runs.
set -u
host="${BEADS_SERVER_HOST:-192.168.1.154}"
DOLT_CLI_PASSWORD="$(sed -n 's/^password *= *//p' "$HOME/.config/beads/credentials" | head -n 1)"
export DOLT_CLI_PASSWORD
mkdir -p "$HOME/beads-backup"
status=0
for dir in "$HOME"/beads-server/*/; do
  [ -d "$dir/.dolt" ] || continue
  db="$(basename "$dir")"
  q() { /usr/local/bin/dolt --host "$host" --port 3307 --user beads --no-tls --use-db "$db" sql -q "$1"; }
  q "CALL dolt_backup('sync-url', 'file://$HOME/beads-backup/$db')" || status=1
  if q "SELECT name FROM dolt_remotes WHERE name = 'gitea'" | grep -q gitea; then
    q "CALL dolt_push('gitea', 'main')" || status=1
  fi
done
exit "$status"
```

`beads-backup.service`:

```ini
[Unit]
Description=Back up every shared beads database
After=beads-dolt.service
Requires=beads-dolt.service

[Service]
Type=oneshot
ExecStart=%h/.local/bin/beads-backup
```

`beads-backup.timer`:

```ini
[Unit]
Description=Nightly beads backup

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

`deploy.sh` — after the `case "$scan_timer_state" in ... esac` block and before `echo "staging to ${HOST}"`, add:

```bash
# Workstations share repo beads with the scanner through one Dolt server on
# bd 1.3 (vap-y6j.6). An older bd here would talk to it with another schema.
bd_version="$(ssh "$HOST" "\$HOME/.local/bin/bd --version")" || bd_version=""
case "$bd_version" in
  "bd version 1."[3-9]*|"bd version 1."[1-9][0-9]*|"bd version "[2-9]*) ;;
  *) echo "devhost bd must be 1.3.0 or newer (found: ${bd_version:-none}); upgrade ~/.local/bin/bd first" >&2
     exit 1 ;;
esac
```

and immediately before the `# The scanner and Messenger share one venv` block, add:

```bash
# The shared beads server (vap-y6j.6). The firewall is installed and applied
# first, so no fleet worker can reach SQL (3307) or the remotes API (50051).
# The server itself starts only once an operator has created ~/beads-server
# and installed dolt; until then the units are installed and left stopped.
scp "$SRC/beads-firewall.sh" "$SRC/beads-backup.sh" "$SRC/beads-dolt.service" \
  "$SRC/beads-backup.service" "$SRC/beads-backup.timer" "$HOST:/tmp/"
beads_state="$(ssh "$HOST" "sudo install -m 0755 -o root -g root /tmp/beads-firewall.sh /usr/local/sbin/beads-firewall \
  && sudo /usr/local/sbin/beads-firewall \
  && install -m 0755 /tmp/beads-backup.sh \$HOME/.local/bin/beads-backup \
  && install -m 0644 /tmp/beads-dolt.service /tmp/beads-backup.service /tmp/beads-backup.timer \$HOME/.config/systemd/user/ \
  && rm -f /tmp/beads-firewall.sh /tmp/beads-backup.sh /tmp/beads-dolt.service /tmp/beads-backup.service /tmp/beads-backup.timer \
  && systemctl --user daemon-reload \
  && if [ -d \$HOME/beads-server ] && [ -x /usr/local/bin/dolt ]; then \
       systemctl --user enable --now beads-dolt.service beads-backup.timer && echo 'beads-server: enabled'; \
     else echo 'beads-server: ~/beads-server or dolt missing; not started'; fi")"
echo "$beads_state"
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_deploy.py`
Expected: OK (all existing deploy tests too).

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/beads-dolt.service OpenHands/devhost/beads-backup.service OpenHands/devhost/beads-backup.timer OpenHands/devhost/beads-backup.sh OpenHands/devhost/beads-firewall.sh OpenHands/devhost/deploy.sh OpenHands/devhost/test_deploy.py
git commit -m "feat(deploy): shared beads server units, worker firewall and backups"
```

---

### Task 9: Workstation tools — `beads-enroll` and `beads-migrate`

**Files:**
- Create: `Beads/bin/beads-enroll` (bash, mode 0755), `Beads/bin/beads-migrate` (python, mode 0755)
- Test: `OpenHands/devhost/test_beads_tools.py`

**Interfaces:**
- `beads-enroll PREFIX` — run in a clone's root. Env overrides: `BEADS_SERVER_HOST`, `BEADS_SERVER_PORT`, `BEADS_SERVER_USER`, `BD_BIN`.
- `beads-migrate --compare PREFIX [--local DIR] [--server-dir DIR] [--dry-run] [--select ID,KEY,...]`; module functions (tests load the file with importlib): `export(directory) -> tuple[dict[str, str], dict[str, str]]` (id → JSONL line, key → JSONL line), `missing(local, server) -> tuple[list[str], list[str]]`, `main(argv) -> int`.

- [ ] **Step 1: Write the failing tests**

Create `OpenHands/devhost/test_beads_tools.py`:

```python
"""Workstation tools for the shared beads server: enroll and migrate."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

BIN = Path(__file__).resolve().parents[2] / "Beads" / "bin"
FAKE_BD = textwrap.dedent("""\
    #!/bin/sh
    echo "$*" >> "$FAKE_LOG"
    case "$*" in *init*) mkdir -p .beads && echo '{}' > .beads/metadata.json ;; esac
    exit 0
""")


def load_migrate():
    loader = importlib.machinery.SourceFileLoader("beads_migrate", str(BIN / "beads-migrate"))
    spec = importlib.util.spec_from_loader("beads_migrate", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class EnrollTests(unittest.TestCase):
    def test_enroll_keeps_the_embedded_copy_and_inits_server_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            clone, fake, log = Path(tmp, "clone"), Path(tmp, "bd"), Path(tmp, "log")
            (clone / ".beads" / "embeddeddolt").mkdir(parents=True)
            fake.write_text(FAKE_BD)
            fake.chmod(0o755)
            env = {**os.environ, "BD_BIN": str(fake), "FAKE_LOG": str(log)}
            subprocess.run([str(BIN / "beads-enroll"), "vap"], cwd=clone, env=env, check=True,
                           capture_output=True, text=True)
            kept = [p.name for p in clone.iterdir() if p.name.startswith(".beads.embedded-")]
            self.assertEqual(len(kept), 1)
            self.assertTrue((clone / kept[0] / "embeddeddolt").is_dir())
            calls = log.read_text().splitlines()
        self.assertIn("init --server --external --server-host 192.168.1.154 --server-port 3307 "
                      "--server-user beads --prefix vap --database vap", calls[0])
        self.assertEqual(calls[1], "config set dolt.auto-start false")
        self.assertEqual(calls[2], "dolt test")

    def test_enroll_refuses_a_bad_prefix(self):
        result = subprocess.run([str(BIN / "beads-enroll"), "Bad Prefix"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("prefix", result.stderr)


@unittest.skipUnless(shutil.which("bd") and shutil.which("git"), "real bd and git required")
class MigrateTests(unittest.TestCase):
    def make_db(self, root, name):
        path = Path(root, name)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["bd", "init", "--prefix", "t", "--non-interactive", "--stealth", "-q"],
                       cwd=path, check=True, capture_output=True)
        return path

    def bd(self, path, *args):
        return subprocess.run(["bd", "-C", str(path), *args], check=True, capture_output=True,
                              text=True).stdout

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.local = self.make_db(self.temp.name, "local")
        self.server = self.make_db(self.temp.name, "server")
        self.bd(self.local, "create", "Shared", "--id", "t-shared")
        self.bd(self.server, "create", "Shared", "--id", "t-shared")
        self.bd(self.local, "create", "Only local", "--id", "t-local")
        self.bd(self.local, "remember", "--key", "only-local", "--", "a local fact")
        self.migrate = load_migrate()

    def test_compare_lists_only_what_the_server_lacks(self):
        local, server = self.migrate.export(self.local), self.migrate.export(self.server)
        self.assertEqual(self.migrate.missing(local, server), (["t-local"], ["only-local"]))

    def test_dry_run_writes_nothing(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.migrate.main(["--compare", "t", "--local", str(self.local),
                                      "--server-dir", str(self.server), "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("t-local", out.getvalue())
        self.assertIn("only-local", out.getvalue())
        self.assertNotIn("t-local", self.bd(self.server, "list", "--all", "--json"))

    def test_only_selected_items_are_imported(self):
        with redirect_stdout(io.StringIO()):
            code = self.migrate.main(["--compare", "t", "--local", str(self.local),
                                      "--server-dir", str(self.server), "--select", "only-local"])
        self.assertEqual(code, 0)
        self.assertNotIn("t-local", self.bd(self.server, "list", "--all", "--json"))
        self.assertIn("a local fact", self.bd(self.server, "memories"))


if __name__ == "__main__":
    unittest.main()
```

(`bd create --id` is verified present in bd 1.3.0.)

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_beads_tools.py`
Expected: FAIL — `FileNotFoundError` for `Beads/bin/beads-enroll` / `beads-migrate`.

- [ ] **Step 3: Implement**

`Beads/bin/beads-enroll`:

```bash
#!/usr/bin/env bash
# beads-enroll PREFIX: point this clone's bd at the shared beads server on
# devhost (vap-y6j.6). Run in the clone root. The embedded database is moved
# aside, never deleted: mv .beads.embedded-* .beads undoes the enrollment.
set -euo pipefail
prefix="${1:-}"
if ! [[ "$prefix" =~ ^[a-z][a-z0-9_-]*$ ]]; then
  echo "usage: beads-enroll PREFIX (prefix must match ^[a-z][a-z0-9_-]*\$)" >&2
  exit 2
fi
bd="${BD_BIN:-bd}"
host="${BEADS_SERVER_HOST:-192.168.1.154}"
port="${BEADS_SERVER_PORT:-3307}"
user="${BEADS_SERVER_USER:-beads}"
if [ -d .beads ]; then
  kept=".beads.embedded-$(date +%Y%m%d%H%M%S)"
  mv .beads "$kept"
  echo "kept the embedded database at $kept"
fi
"$bd" init --server --external --server-host "$host" --server-port "$port" \
  --server-user "$user" --prefix "$prefix" --database "$prefix" \
  --non-interactive --stealth --skip-hooks --skip-agents
# Never fork the database: a down server must fail, not start a private one.
"$bd" config set dolt.auto-start false
"$bd" dolt test
echo "enrolled: $prefix on $host:$port"
```

`Beads/bin/beads-migrate`:

```python
#!/usr/bin/env python3
"""beads-migrate --compare PREFIX: find beads and memories a local database has
that the shared server lacks, and import only the ones you pick (vap-y6j.6).

    beads-migrate --compare vap                 # interactive, this clone vs server
    beads-migrate --compare vap --dry-run       # print the plan, write nothing
    beads-migrate --compare vap --select vap-1,some-key
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BD = os.environ.get("BD_BIN", "bd")
HOST = os.environ.get("BEADS_SERVER_HOST", "192.168.1.154")
PORT = os.environ.get("BEADS_SERVER_PORT", "3307")
USER = os.environ.get("BEADS_SERVER_USER", "beads")


def bd(directory, *args):
    return subprocess.run([BD, "-C", str(directory), *args], check=True, capture_output=True,
                          text=True, timeout=120).stdout


def export(directory):
    """(issue id -> JSONL line, memory key -> JSONL line) for *directory*."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "export.jsonl"
        bd(directory, "export", "--include-memories", "-o", str(out))
        issues, memories = {}, {}
        for line in out.read_text().splitlines():
            row = json.loads(line)
            if row.get("_type") == "memory":
                memories[row["key"]] = line
            elif row.get("id"):
                issues[row["id"]] = line
    return issues, memories


def missing(local, server):
    return (sorted(set(local[0]) - set(server[0])), sorted(set(local[1]) - set(server[1])))


def server_stub(prefix, root):
    subprocess.run([BD, "init", "--server", "--external", "--server-host", HOST,
                    "--server-port", PORT, "--server-user", USER, "--prefix", prefix,
                    "--database", prefix, "--non-interactive", "--skip-hooks", "--skip-agents",
                    "--quiet"], cwd=root, check=True, capture_output=True, text=True, timeout=120)
    bd(root, "config", "set", "dolt.auto-start", "false")
    return root


def describe(kind, name, line):
    row = json.loads(line)
    text = row.get("title") if kind == "bead" else row.get("value")
    return f"{kind:6} {name}  {(text or '')[:70]}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--compare", metavar="PREFIX", required=True)
    parser.add_argument("--local", default=".", help="clone holding the local copy (default: .)")
    parser.add_argument("--server-dir", help="an existing workspace for the server database")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    parser.add_argument("--select", default=None, help="comma-separated ids/keys to import")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        server_dir = Path(args.server_dir) if args.server_dir else server_stub(args.compare, Path(tmp))
        local, server = export(args.local), export(server_dir)
        ids, keys = missing(local, server)
        items = [("bead", i, local[0][i]) for i in ids] + [("memory", k, local[1][k]) for k in keys]
        if not items:
            print("nothing to migrate: the server has every local bead and memory")
            return 0
        for kind, name, line in items:
            print(describe(kind, name, line))
        if args.dry_run:
            print(f"dry run: {len(items)} item(s) would be offered; nothing written")
            return 0
        if args.select is not None:
            wanted = {name.strip() for name in args.select.split(",") if name.strip()}
            chosen = [item for item in items if item[1] in wanted]
        elif sys.stdin.isatty():
            chosen = [item for item in items
                      if input(f"import {item[0]} {item[1]}? [y/N] ").strip().lower() == "y"]
        else:
            print("not a terminal and no --select: nothing imported", file=sys.stderr)
            return 1
        if not chosen:
            print("nothing selected; nothing imported")
            return 0
        batch = Path(tmp) / "selected.jsonl"
        batch.write_text("".join(line + "\n" for _, _, line in chosen))
        print(bd(server_dir, "import", "-i", str(batch), "--json").strip())
        return 0


if __name__ == "__main__":
    sys.exit(main())
```

Then `chmod 0755 Beads/bin/beads-enroll Beads/bin/beads-migrate`.

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_beads_tools.py`
Expected: OK.

- [ ] **Step 5: Commit**

```bash
git add Beads/bin/beads-enroll Beads/bin/beads-migrate OpenHands/devhost/test_beads_tools.py
git commit -m "feat(beads): beads-enroll and beads-migrate workstation tools"
```

---

### Task 10: Runbook and rollout (owner go-ahead required for every devhost and workstation step)

**Files:**
- Modify: `Beads/README.md` — add a "Shared server (2026-10)" section containing the runbook below verbatim, plus: never run a bare `bd reclaim` (claims carry a 5-minute lease and the scanner runs every 15 minutes, so a bare reclaim steals live fleet claims; use `bd reclaim --assignee <you>`).

No product code. Each step lists the check that proves it; stop and report on any failure.

- [ ] **Step 1: Suite and docs**

Run: `cd OpenHands/devhost && python3 -m unittest discover -q` → OK (1178 + new tests). Commit the README:

```bash
git add Beads/README.md
git commit -m "docs(beads): shared server runbook"
```

- [ ] **Step 2 (owner): devhost prerequisites**
  - Install a pinned dolt to `/usr/local/bin/dolt` (official release tarball; record the version in the README). Check: `ssh yalt@192.168.1.154 /usr/local/bin/dolt version`.
  - Upgrade `~/.local/bin/bd` on devhost to 1.3.0. Check: `ssh yalt@192.168.1.154 '~/.local/bin/bd --version'` prints `bd version 1.3.0`; then run one scan by hand (`systemctl --user start agent-fleet-scan.service`, `journalctl --user -u agent-fleet-scan -n 50`) and confirm the queue still dispatches (the fleet and messenger embedded databases migrate on first use).
  - `mkdir -p ~/beads-server && cd ~/beads-server && dolt config --global --add user.name fleet && dolt config --global --add user.email fleet@devhost` ; start once by hand on 127.0.0.1 and create the user: `dolt sql -q "CREATE USER 'beads'@'%' IDENTIFIED BY '<secret>'; GRANT ALL ON *.* TO 'beads'@'%';"`.
  - Write `~/.config/beads/credentials` (mode 0600) on devhost and on each workstation with the `[192.168.1.154:3307]` / `password = <secret>` block.

- [ ] **Step 3 (owner): deploy** — `cd OpenHands/devhost && ./deploy.sh` → prints `beads-server: enabled`. Checks:
  - `nc -zv 192.168.1.154 3307` from a workstation succeeds.
  - `ssh yalt@192.168.1.154 "docker run --rm --network fleet-workers busybox nc -zv -w 3 192.168.1.154 3307"` **fails** (and the same for 50051 and `--network bridge`).
  - `ssh yalt@192.168.1.154 'sudo iptables -S INPUT'` shows both DROP rules.

- [ ] **Step 4 (owner): migrate `vap` (LocalAIDevStack) from the machine holding the authoritative copy**
  - **Verify remotesapi push first** (unverified at plan time — dolt was not installed locally):
    `bd dolt remote add devhost http://192.168.1.154:50051/vap && DOLT_REMOTE_PASSWORD=<secret> bd dolt push --remote devhost`. Success check: `beads-enroll vap` in a scratch clone, then `bd list --all | wc -l` equals the local count.
  - **Fallback when the push fails** (auth, missing database, or unsupported from embedded mode): `bd export --include-memories -o /tmp/vap.jsonl`, then `beads-enroll vap` in the clone, then `bd import -i /tmp/vap.jsonl`. Check the same counts plus `bd memories | wc -l`.
  - On every other machine with a copy: `beads-migrate --compare vap --dry-run`, then `beads-migrate --compare vap` and pick; then `beads-enroll vap`.
  - Fleet's old per-repo memory dirs on devhost (`~/agent-fleet/beads/<owner>-<repo>`): for each repo being enrolled, `beads-migrate --compare <prefix> --local ~/agent-fleet/beads/<owner>-<repo> --dry-run`, then import.

- [ ] **Step 5 (owner): make run-beads claim atomically** (`~/.local/bin/run-beads`, outside the repo). Replace

```bash
while bead=$(bd ready --json | jq -c '.[0] // empty'); [ -n "$bead" ]; do
```

with

```bash
while bead=$(bd ready --claim --json | jq -c 'if type == "array" then .[0] // empty else . end'); [ -n "$bead" ]; do
```

Check: with the fleet idle, `run-beads` on a test bead shows assignee = your actor in `bd show`.

- [ ] **Step 6 (owner): enroll a repo for fleet intake** — add `"beads": {"database": "<prefix>"}` to that repo's `.fleet.json` on its default branch. Check, end to end on a throwaway bead: `bd create "Fleet smoke: add a comment to README" -p 3` on a laptop → next scan journal shows `claimed from the beads server` → `bd show <id>` on the laptop shows assignee `fleet`, a "Fleet opened pull request" note, and after merge `closed` with the PR URL as reason. Then label a second bead `tier:local-small` with an impossible task, wait for give-up, and confirm `fleet:failed` + `human` labels and the note.

- [ ] **Step 7 (owner): backups** — `ssh yalt@192.168.1.154 'systemctl --user start beads-backup.service; journalctl --user -u beads-backup -n 20'` succeeds and `~/beads-backup/vap` exists. Gitea off-box copy: add `CALL dolt_remote('add','gitea','<yalt/beads-backup Dolt remote URL>')` per database and rerun. If Dolt cannot push to the Gitea remote, file a bead for it rather than blocking rollout (local backup still runs).

- [ ] **Step 8:** `bd close vap-y6j.6 --reason "<merge commit or PR URL>"` once Steps 1–7 pass.

---

## Self-review notes

- **Spec coverage:** server/enrollment → Tasks 8, 9, 10; `.fleet.json` → 1; stub/claim → 2, 4; tier → 3, 4; task text/branch/PR body → 3, 5; status table rows: claimed (4), PR opened (7), merged + memories (6, 7), failed attempt (7), ladder exhausted (7), PR closed unmerged (6, 7); coexistence → 10 Step 5; memories read → 5; write-back → 3, 5, 7; migration → 9, 10; failure handling (server down, dead worker via existing reconcile) → 4, 7; backups → 8, 10; security (password, firewall) → 2, 8; tests incl. real-dolt integration → 2.
- **Placeholders:** none; `<secret>` and the Gitea remote URL are operator inputs by design.
- **Names:** `bead_source`, `work_name`, `work_branch`, `work_workspace`, `work_task`, `open_bead_pull`, `has_open_work_pr`, `pull_request_payload`, `commit_subject` (Task 5) and `bead_pull_ref`, `pull_work_ref`, `merged_after_intake`, `complete_merged_bead_pull`, `give_up_on_closed_bead_pull` (Task 6) are used with the same signatures in Task 7.
- **Not covered by design:** discoveries from a bead run still become Gitea issues; the conflict-repair prompt says "issue #None" for a bead (cosmetic); Messenger ticket threads for bead runs show `issue: None` (Messenger is out of scope).
