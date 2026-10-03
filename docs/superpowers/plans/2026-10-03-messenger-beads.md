# Messenger Beads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Local runs on OpenCode (ACP), and a Local direct task is first planned into 1–8 beads (by a frontier model through the broker, falling back to Local, then to a single bead), then each bead is done by a fresh Local worker, verified and committed in order, and the thread lands once.

**Architecture:** A per-series **thread repository** (a controller-owned clone at `<workspace_root>/<thread-id>-<series>-thread`, origin = Gitea) accumulates one verified commit per bead. Planner and bead workers get credential-free checkouts cloned from that local repository. Each bead goes through the existing gates (import, whitespace tidy, artifact check, isolated verifier) in a per-bead trusted clone of the thread repository; a pass is fetched back into the thread repository fast-forward only. Landing pushes the thread repository with the existing publishing stages. Beads are stored in the messenger store and mirrored to a messenger-owned `bd` workspace.

**Tech Stack:** Python 3 standard library; `bd` 1.2.2 CLI; existing `fleet.recovery`, `fleet.launch`, `fleet.isolation`; React UI.

**Spec:** `docs/superpowers/specs/2026-10-03-messenger-beads-design.md`

## Global Constraints

- Scope: direct threads whose contact has `tier == "local"`. Every other contact, and scanner tickets, behave exactly as today; all existing tests keep passing unchanged.
- Plan: 1 to 8 beads; title ≤ 80, description ≤ 2,000, acceptance ≤ 1,000 characters, all non-empty; more than 8 → first 8 kept with a note; control characters stripped.
- `.fleet-plan.json` and `.fleet-bead.json`: read at most 16,384 bytes, regular file only, never through a symlink (`O_NOFOLLOW | O_NONBLOCK` + `fstat`), removed after reading, never committed.
- Planner broker budget: `min(settings["broker_budget"], 200000)` tokens.
- Bead commit subject: `<bead title> (fleet <thread id>, bead <n>/<N>)`, title neutralized with `engine.neutralize`.
- Messenger beads workspace: `$FLEET_MESSENGER_BEADS_DIR`, default `~/agent-fleet/beads/messenger`, prefix `msg`; `bd` from `$BD_BIN`.
- Git runs only in controller-owned repositories (thread repository, per-bead trusted clones), never in a worker checkout.
- Gitea token never in a reason, log line, or response.
- Python suite: `cd OpenHands/devhost && python3 -m unittest discover -q` (620 OK at start). UI: `cd messenger-ui && npx tsc -b && npm run build && npx playwright test`.
- Commits end with `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>` after a blank line. No push or deploy without the owner (Task 8).

## Review Focus

1. **Messenger restart mid-plan or mid-bead.** Resume at the first bead not done; never redo or lose a verified bead commit. Pinned in Task 6 (`test_restart_resumes_at_first_unfinished_bead`).
2. **A bead worker rewrites earlier beads' files badly.** Gates run on the whole tree at that bead, so a bead that breaks earlier tests fails verification and is retried — never committed. Pinned in Task 5 (`test_bead_that_breaks_earlier_tests_is_not_committed`).
3. **Planner writes junk** (huge, symlink, nested garbage, 0 or 20 beads, missing fields). Single-bead fallback or truncation with a visible note. Pinned in Task 2 (`test_read_plan_rejects_*`, `test_more_than_eight_beads_are_truncated`).
4. **Frontier unavailable at planning time** (broker down, over gate). Local plans; the thread says so. Pinned in Task 4 (`test_planner_falls_back_to_local_when_frontier_unavailable`).
5. **Non-Local contacts unaffected.** Claude/Codex/Frontier direct tasks still run one session. Pinned in Task 4 (`test_non_local_contact_never_plans`).

---

## File Structure

```
OpenHands/devhost/
  messenger/store.py        # beads table; thread planner/bead_seq; attempt bead_seq; events bead_seq
  messenger/plan.py         # NEW: read_plan, read_bead_note, fallback_plan, untrusted reader
  messenger/prompts.py      # planning_prompt, bead_prompt
  messenger/bd_mirror.py    # NEW: BeadsMirror over the bd CLI
  messenger/engine.py       # planning state, bead loop, thread repository, landing
  messenger/server.py       # planner, bead_seq, beads in thread JSON; bead_seq on events
  messenger/__main__.py     # poll planning workers; build BeadsMirror
  fleet-messenger.service   # FLEET_MESSENGER_BEADS_DIR, BD_BIN
  messenger-ui/src/...      # checklist, dividers, n/N
  test_messenger_store.py, test_messenger_plan.py (NEW), test_messenger_bd_mirror.py (NEW),
  test_messenger_engine_beads.py (NEW), test_messenger_server.py, test_deploy.py,
  messenger-ui/tests/messenger.spec.ts
```

---

### Task 0: Local runs on OpenCode (ACP)

Owner decision 2026-10-03 after the harness spike: on a real multi-file Allstotle issue OpenCode via ACP passed 3/3, CodeAct 1/3. Local (messenger direct tasks, scanner tickets, and the beads planner/bead workers built below) moves to OpenCode. Claude and Codex are unchanged.

**Files:**
- Create: `OpenHands/devhost/worker-image/opencode.json`
- Modify: `OpenHands/devhost/worker-image/Dockerfile`
- Modify: `OpenHands/devhost/fleet/launch.py` (`agent_settings` local branch)
- Modify: `OpenHands/devhost/fleet/image_smoke.py` (assert `opencode` is installed)
- Test: `OpenHands/devhost/test_fleet_launch.py`, `OpenHands/devhost/test_agent_fleet_scan.py` (update the assertions that read `settings["llm"]` for the local tier)

**Interfaces (produces):**
- `launch.OPENCODE_MODEL = "fleet/nemotron-lightning:128k"`
- `launch.agent_settings("local")` (and every non-provider tier, including unknown and spent-frontier fallbacks) returns:
  `{"agent_kind": "acp", "acp_server": "opencode", "acp_command": ["opencode", "acp"], "acp_model": OPENCODE_MODEL, "acp_prompt_timeout": 1800.0, "acp_startup_timeout": 120.0}`
- `launch.MODEL` and `launch.LLM_BASE_URL` stay (the scanner imports them; `HEADROOM_OPENAI_BASE` derives from `LLM_BASE_URL`).

- [ ] **Step 1: Update tests to the new contract** (they fail until Step 3):

`test_fleet_launch.py`: replace `test_local_payload_uses_headroom_model` with

```python
    def test_local_payload_uses_opencode_on_the_local_model(self):
        payload = launch.worker_payload("do it", "local", None, 100)
        settings = payload["agent_settings"]
        self.assertEqual((settings["agent_kind"], settings["acp_server"]), ("acp", "opencode"))
        self.assertEqual(settings["acp_command"], ["opencode", "acp"])
        self.assertEqual(settings["acp_model"], launch.OPENCODE_MODEL)
        self.assertEqual(payload["initial_message"]["content"][0]["text"], "do it")
```

`test_agent_fleet_scan.py`:
- `test_the_local_tier_uses_the_openhands_agent` → rename `test_the_local_tier_uses_opencode`; assert `agent_kind == "acp"`, `acp_server == "opencode"`, `acp_model == scan.launch.OPENCODE_MODEL`.
- `test_an_unknown_tier_falls_back_to_local_rather_than_spending` → assert `scan.agent_settings("nonsense") == scan.agent_settings("local")`.
- `test_both_local_tiers_share_the_local_base_url` → rename `test_spent_frontier_falls_back_to_the_local_harness`; assert `scan.agent_settings("frontier") == scan.agent_settings("local")` (no usage given means no provider).
- line ~174 (CI fix body) and ~1183: replace `["llm"]["model"] == scan.MODEL` with `["acp_model"] == scan.launch.OPENCODE_MODEL`.
- Any other test reading `agent_settings(...)["llm"]` or `["condenser"]` for a local tier: same replacement (grep `\["llm"\]` and `condenser` in tests).

- [ ] **Step 2:** `cd OpenHands/devhost && python3 -m unittest test_fleet_launch test_agent_fleet_scan 2>&1 | tail -3` → failures.

- [ ] **Step 3: Implement.**

`worker-image/opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "autoupdate": false,
  "share": "disabled",
  "provider": {
    "fleet": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Fleet local model (Headroom -> Ollama on mlbox)",
      "options": { "baseURL": "http://172.17.0.1:8787/v1", "apiKey": "headroom-local" },
      "models": {
        "nemotron-lightning:128k": {
          "name": "Nemotron 3.5 Lightning 128k",
          "limit": { "context": 131072, "output": 16384 }
        }
      }
    }
  },
  "model": "fleet/nemotron-lightning:128k"
}
```

`worker-image/Dockerfile`: add `opencode-ai@1.18.23` to the existing `npm install -g` list (keep the other pins), then before `USER openhands`:

```dockerfile
# OpenCode drives the local model over ACP (`opencode acp`). Its provider points
# at Headroom on docker0, the same endpoint the CodeAct agent used. The npm
# package's postinstall fetches the platform binary, so scripts must run.
COPY opencode.json /etc/opencode/opencode.json
ENV OPENCODE_CONFIG=/etc/opencode/opencode.json
```

and update the header comment to "the agent server plus preinstalled ACP adapters (Claude, Codex, OpenCode)".

`fleet/launch.py`: add `OPENCODE_MODEL = "fleet/nemotron-lightning:128k"` under `LLM_BASE_URL` with a comment citing the 2026-10-03 spike (OpenCode 3/3, CodeAct 1/3 on Allstotle #4), and replace the final local `return {...}` in `agent_settings` with the OpenCode dict above. Update the docstring's first line to "The agent configuration for a tier." and its last sentence to say the fallback is the local harness.

`fleet/image_smoke.py`: after the "worker server exited" check, add:

```python
            version = isolation._run(["exec", name, "opencode", "--version"]).stdout.strip()
            if not version:
                raise RuntimeError("worker image has no opencode")
```

and include `opencode {version}` in the success line.

- [ ] **Step 4:** focused tests then the full suite pass; `docker build worker-image` is exercised by deploy (Task 8), not here.
- [ ] **Step 5:** commit `feat: run the local tier on OpenCode over ACP`.

---

### Task 1: Store — beads, planner, bead_seq

**Files:** Modify `messenger/store.py`; Test `test_messenger_store.py`.

**Interfaces (produces):**
- Schema additions (with in-place migration like `repo_created`):
  - threads: `planner TEXT NOT NULL DEFAULT ''`, `bead_seq INTEGER NOT NULL DEFAULT 0`
  - attempts: `bead_seq INTEGER NOT NULL DEFAULT 0` (0 = planning or a non-beaded attempt)
  - events: `bead_seq INTEGER NOT NULL DEFAULT 0`
  - new table `beads (thread_id TEXT NOT NULL, series INTEGER NOT NULL, seq INTEGER NOT NULL, bd_id TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, description TEXT NOT NULL, acceptance TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', commit_sha TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', PRIMARY KEY (thread_id, series, seq))`
- `THREAD_FIELDS` gains `planner`, `bead_seq`. `ATTEMPT_FIELDS` unchanged; `new_attempt(thread_id, branch, workspace, provider, bead_seq=0)`.
- `set_plan(thread_id, series, beads, planner) -> None`: replaces that series' rows with `beads` (list of dicts title/description/acceptance), seq 1..N, state `pending`; sets thread `planner`; bumps version.
- `plan(thread_id, series) -> list[dict]` ordered by seq (empty when none).
- `update_bead(thread_id, series, seq, **fields)`; fields ⊆ {`bd_id`, `state`, `commit_sha`, `note`}; bumps the thread version; `KeyError` when the bead does not exist.
- `add_events(thread_id, events, bead_seq=0)` stores `bead_seq` on new rows; `events(...)` items gain `"bead_seq"`.

- [ ] **Step 1: Failing tests** (add to `StoreTests`)

```python
    def test_plan_round_trip_and_bead_updates(self):
        tid = self.store.create_direct("local", "o/r", "make a calculator")
        beads = [{"title": "Core", "description": "add()", "acceptance": "tests pass"},
                 {"title": "CLI", "description": "argv", "acceptance": "cli test"}]
        mark = self.store.thread(tid)["version"]
        self.store.set_plan(tid, 0, beads, "claude")
        plan = self.store.plan(tid, 0)
        self.assertEqual([(b["seq"], b["title"], b["state"]) for b in plan], [(1, "Core", "pending"), (2, "CLI", "pending")])
        self.assertEqual(self.store.thread(tid)["planner"], "claude")
        self.assertGreater(self.store.thread(tid)["version"], mark)
        self.store.update_bead(tid, 0, 1, state="done", commit_sha="abc", bd_id="msg-1")
        self.assertEqual(self.store.plan(tid, 0)[0]["commit_sha"], "abc")
        self.store.set_plan(tid, 0, beads[:1], "local")  # replanning a series replaces it
        self.assertEqual(len(self.store.plan(tid, 0)), 1)
        self.assertEqual(self.store.plan(tid, 1), [])
        with self.assertRaises(KeyError):
            self.store.update_bead(tid, 0, 9, state="done")
        with self.assertRaises(ValueError):
            self.store.update_bead(tid, 0, 1, title="x")

    def test_bead_seq_on_threads_attempts_and_events(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.set_state(tid, "running", bead_seq=2)
        self.assertEqual(self.store.thread(tid)["bead_seq"], 2)
        aid = self.store.new_attempt(tid, "b", "/w", "local", bead_seq=2)
        self.assertEqual(self.store.attempt(aid)["bead_seq"], 2)
        self.store.add_events(tid, [{"id": "e1"}], bead_seq=2)
        self.assertEqual(self.store.events(tid)[0]["bead_seq"], 2)

    def test_existing_database_gains_bead_columns(self):
        import sqlite3
        path = Path(self.dir.name) / "old2.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_BEADS)
        db.execute("INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)"
                   " VALUES ('d-old', 'direct', 'o/r', 'merged', 't', 't', 1)")
        db.commit(); db.close()
        store = Store(path)
        self.assertEqual((store.thread("d-old")["bead_seq"], store.thread("d-old")["planner"]), (0, ""))
        self.assertEqual(store.plan("d-old", 0), [])
```

Module level: `SCHEMA_WITHOUT_BEADS` = the store's `SCHEMA` text before this task (copy the current `SCHEMA` string literally into the test module as a constant, so it does not change when `SCHEMA` does).

- [ ] **Step 2:** `python3 -m unittest test_messenger_store -v` → the three new tests fail.
- [ ] **Step 3: Implement** — add the columns to `SCHEMA`, the `beads` table, and a migration helper used in `__init__` for every added column:

```python
MIGRATIONS = {
    "threads": {"repo_created": "INTEGER NOT NULL DEFAULT 0", "planner": "TEXT NOT NULL DEFAULT ''",
                "bead_seq": "INTEGER NOT NULL DEFAULT 0"},
    "attempts": {"bead_seq": "INTEGER NOT NULL DEFAULT 0"},
    "events": {"bead_seq": "INTEGER NOT NULL DEFAULT 0"},
}
...
            for table, columns in MIGRATIONS.items():
                have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, decl in columns.items():
                    if name not in have:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
```

(replace the existing single `repo_created` migration with this loop). Then the four methods per the interface; `set_plan` deletes `WHERE thread_id=? AND series=?` and inserts inside one transaction with a version bump; `update_bead` validates fields against `{"bd_id","state","commit_sha","note"}`, raises `KeyError` on `rowcount == 0`.
- [ ] **Step 4:** store tests and full suite pass.
- [ ] **Step 5:** commit `feat: store bead plans for messenger threads`.

---

### Task 2: Plan reading and prompts

**Files:** Create `messenger/plan.py`, Test `test_messenger_plan.py`; Modify `messenger/prompts.py`.

**Interfaces (produces):**
- `plan.PLAN_FILE = ".fleet-plan.json"`, `plan.BEAD_FILE = ".fleet-bead.json"`, `plan.LIMIT = 16384`, `plan.MAX_BEADS = 8`.
- `plan.read_plan(workspace) -> tuple[list[dict] | None, str]` — beads (each `{"title","description","acceptance"}`) or `None` when unusable; note explains rejection or truncation ("" otherwise). Always removes the file.
- `plan.read_bead_note(workspace) -> tuple[bool, str]` — `(done_already, why)`; `(False, "")` when absent or invalid. Always removes the file.
- `plan.fallback_plan(instruction) -> list[dict]` — one bead: title = first line of the instruction (≤ 80), description = whole instruction (≤ 2,000), acceptance = `"The project's verification command passes and the task is done."`.
- `prompts.planning_prompt(*, repo, instruction, follow_ups, existing_work) -> str`
- `prompts.bead_prompt(*, repo, task_line, bead, n, total, done_titles, verify_command, new_repo, follow_ups, previous_failure) -> str`

- [ ] **Step 1: Failing tests** (`test_messenger_plan.py`)

```python
"""Plans and bead notes written by agents: untrusted, size-limited, removed after reading."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import plan, prompts


def bead(i=1, **extra):
    return {"title": f"Step {i}", "description": f"do {i}", "acceptance": f"test {i}", **extra}


class ReadPlanTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, data, name=plan.PLAN_FILE):
        (self.root / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_valid_plan(self):
        self.write({"beads": [bead(1), bead(2)]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual([b["title"] for b in beads], ["Step 1", "Step 2"])
        self.assertEqual(note, "")
        self.assertFalse((self.root / plan.PLAN_FILE).exists())

    def test_more_than_eight_beads_are_truncated(self):
        self.write({"beads": [bead(i) for i in range(1, 12)]})
        beads, note = plan.read_plan(self.root)
        self.assertEqual(len(beads), 8)
        self.assertIn("first 8", note)

    def test_read_plan_rejects_bad_input(self):
        cases = {"missing": None, "not json": "{", "not object": [1], "no beads": {"beads": []},
                 "missing field": {"beads": [{"title": "x", "description": "y"}]},
                 "empty field": {"beads": [bead(1, acceptance="  ")]},
                 "too long": {"beads": [bead(1, title="t" * 81)]},
                 "huge": "x" * 20000, "deep": "[" * 5000}
        for label, data in cases.items():
            with self.subTest(label):
                if data is not None:
                    self.write(data)
                beads, note = plan.read_plan(self.root)
                self.assertIsNone(beads)
                if data is not None:
                    self.assertTrue(note)
                self.assertFalse((self.root / plan.PLAN_FILE).exists())

    def test_read_plan_never_follows_symlinks(self):
        target = self.root / "real.json"
        target.write_text(json.dumps({"beads": [bead(1)]}))
        os.symlink(target, self.root / plan.PLAN_FILE)
        self.assertIsNone(plan.read_plan(self.root)[0])
        self.assertTrue(target.exists())

    def test_control_characters_are_stripped(self):
        self.write({"beads": [bead(1, title="Core\x00\x1b[31m")]})
        self.assertEqual(plan.read_plan(self.root)[0][0]["title"], "Core[31m")

    def test_bead_note(self):
        self.write({"done_already": True, "why": "bead 1 covered it"}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (True, "bead 1 covered it"))
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))
        self.write({"done_already": "yes"}, plan.BEAD_FILE)
        self.assertEqual(plan.read_bead_note(self.root), (False, ""))

    def test_fallback_plan(self):
        beads = plan.fallback_plan("Make a calculator\nwith tests")
        self.assertEqual(len(beads), 1)
        self.assertEqual(beads[0]["title"], "Make a calculator")
        self.assertIn("with tests", beads[0]["description"])


class PromptTests(unittest.TestCase):
    def test_planning_prompt(self):
        text = prompts.planning_prompt(repo="fleet/x", instruction="Make a calculator", follow_ups=[],
                                       existing_work=False)
        for needle in (plan.PLAN_FILE, "1 to 8", "Do not change", "acceptance", "Never ask"):
            self.assertIn(needle, text)

    def test_bead_prompt(self):
        text = prompts.bead_prompt(repo="fleet/x", task_line="Make a calculator", bead=bead(2), n=2, total=3,
                                   done_titles=["Step 1"], verify_command="python -m unittest discover -s tests -v",
                                   new_repo=True, follow_ups=["also sqrt"], previous_failure="")
        for needle in ("bead 2 of 3", "Step 2", "test 2", "Step 1", "also sqrt", plan.BEAD_FILE,
                       "python -m unittest discover -s tests -v", "tests/test_*.py", "Never ask"):
            self.assertIn(needle, text)
        self.assertNotIn("Build the project from scratch", text)
```

- [ ] **Step 2:** `python3 -m unittest test_messenger_plan -v` → ImportError.
- [ ] **Step 3: Implement** `messenger/plan.py`:

```python
"""Plans and bead notes that agents write: untrusted input, read once, then removed."""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

PLAN_FILE = ".fleet-plan.json"
BEAD_FILE = ".fleet-bead.json"
LIMIT = 16384
MAX_BEADS = 8
FIELDS = {"title": 80, "description": 2000, "acceptance": 1000}


def _take(path):
    """Bytes of a regular file (never through a link), then remove whatever was there."""
    path = Path(path)
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return None
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        path.unlink(missing_ok=True)
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while size <= LIMIT:
            chunk = os.read(fd, LIMIT + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def _json(raw):
    if raw is None:
        return None, ""
    if len(raw) > LIMIT:
        return None, f"larger than {LIMIT} bytes"
    try:
        return json.loads(raw.decode("utf-8")), ""
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "not valid JSON"


def _clean(text):
    return "".join(ch for ch in text if ch.isprintable()).strip()


def read_plan(workspace):
    data, problem = _json(_take(Path(workspace) / PLAN_FILE))
    if data is None:
        return None, (f"{PLAN_FILE} {problem}" if problem else "")
    beads = data.get("beads") if isinstance(data, dict) else None
    if not isinstance(beads, list) or not beads:
        return None, f"{PLAN_FILE} has no beads"
    note = ""
    if len(beads) > MAX_BEADS:
        beads, note = beads[:MAX_BEADS], f"the plan had {len(beads)} beads; kept the first {MAX_BEADS}"
    cleaned = []
    for i, item in enumerate(beads, 1):
        if not isinstance(item, dict):
            return None, f"bead {i} is not an object"
        entry = {}
        for field, limit in FIELDS.items():
            value = item.get(field)
            value = _clean(value) if isinstance(value, str) else ""
            if not value or len(value) > limit:
                return None, f"bead {i} needs a {field} of 1-{limit} characters"
            entry[field] = value
        cleaned.append(entry)
    return cleaned, note


def read_bead_note(workspace):
    data, _ = _json(_take(Path(workspace) / BEAD_FILE))
    if not isinstance(data, dict) or data.get("done_already") is not True:
        return False, ""
    why = data.get("why")
    return True, (_clean(why)[:500] if isinstance(why, str) else "")


def fallback_plan(instruction):
    lines = [line for line in (instruction or "").splitlines() if line.strip()] or ["The task"]
    return [{"title": _clean(lines[0])[:80] or "The task",
             "description": _clean(" ".join(lines))[:2000] or "The task",
             "acceptance": "The project's verification command passes and the task is done."}]
```

`messenger/prompts.py` — add:

```python
PLANNING_PROMPT = """You are planning work on the repository {repo}, checked out at /workspace.
{state}
Task from the owner:
{instruction}
{follow_ups}
Break the task into 1 to 8 small, ordered steps ("beads"). Each bead must be doable by a small
coding model in one short session, must leave the project working, and must be checkable.
Read the repository first. Do not change any project file. Never ask the owner a question.

Write the plan to `{plan_file}` at the repository root as JSON, then finish:
{{"beads": [{{"title": "short title", "description": "what to build and where",
  "acceptance": "what must be true or tested when it is done"}}]}}
"""

BEAD_PROMPT = """You are working unattended on the repository {repo}, checked out at /workspace.

Overall task: {task_line}
You are doing bead {n} of {total}: {title}
{description}
Done when: {acceptance}
{done}{follow_ups}
Rules:
1. Do only this bead. Never ask the owner a question and never wait for an answer. When something is
   ambiguous, choose the most reasonable option and add one line about it to `.fleet-assumptions.md`.
2. cd /workspace. Write only inside it. Do not commit, push, or use credentials.
3. Keep earlier work working. Put tests in a top-level `tests/` directory as `tests/test_*.py`, and as
   your last step run exactly: {verify_command}
   Do not leave trailing whitespace or whitespace-only lines.
4. If this bead is already fully done by earlier work, change nothing and write `{bead_file}`:
   {{"done_already": true, "why": "one sentence"}}
5. When done, report what you changed and the test result, then finish.
"""


def planning_prompt(*, repo, instruction, follow_ups, existing_work):
    from messenger import plan
    state = ("This repository already holds earlier work for this task; plan only what the newest "
             "messages ask for.\n" if existing_work else "")
    extra = ("\nLater messages from the owner (newest last):\n" + "\n".join(f"- {t}" for t in follow_ups) + "\n"
             if follow_ups else "")
    return PLANNING_PROMPT.format(repo=repo, state=state, instruction=instruction, follow_ups=extra,
                                  plan_file=plan.PLAN_FILE)


def bead_prompt(*, repo, task_line, bead, n, total, done_titles, verify_command, new_repo,
                follow_ups, previous_failure):
    from messenger import plan
    done = ("Already done: " + "; ".join(done_titles) + "\n") if done_titles else ""
    extra = ("Messages from the owner (newest last):\n" + "\n".join(f"- {t}" for t in follow_ups) + "\n"
             if follow_ups else "")
    text = BEAD_PROMPT.format(repo=repo, task_line=task_line, n=n, total=total, title=bead["title"],
                              description=bead["description"], acceptance=bead["acceptance"], done=done,
                              follow_ups=extra, verify_command=verify_command, bead_file=plan.BEAD_FILE)
    if new_repo and n == 1 and not done_titles:
        text += ("\nThe repository is new. If you want a better name than " + repo + ", write `"
                 + naming.REQUEST_FILE + "`: {\"name\": \"short-lowercase-name\", \"description\": \"one sentence\"}.\n")
    if previous_failure:
        text += PREVIOUS_FAILURE.format(reason=previous_failure[:500])
    return text
```

(`naming` is already imported in `prompts.py`; `PREVIOUS_FAILURE` already exists there.)
- [ ] **Step 4:** plan tests and full suite pass.
- [ ] **Step 5:** commit `feat: read agent plans and write bead prompts`.

---

### Task 3: Beads mirror (`messenger/bd_mirror.py`)

**Files:** Create `messenger/bd_mirror.py`, Test `test_messenger_bd_mirror.py`.

**Interfaces (produces):** `BeadsMirror(db_dir: Path, bd_bin: str = "bd", timeout: int = 60)` with:
- `ensure() -> None` — `bd -C <db_dir> init --prefix msg --non-interactive --init-if-missing` (creates `db_dir` first).
- `create_parent(title: str, thread_id: str) -> str` — epic-like parent; external ref `messenger-<thread_id>`.
- `create_child(title: str, description: str, parent_id: str, after_id: str | None) -> str` — child with `--parent <parent_id>`; when `after_id`, `bd dep add <new> <after_id>`.
- `close(bead_id: str, reason: str) -> None`.
All raise `RuntimeError("bd ...: <stderr tail>")` on failure; never include tokens (bd has none).

- [ ] **Step 1: Failing tests** — use a fake `bd` script that records argv and prints JSON:

```python
"""The messenger's bd workspace mirror, against a fake bd that records its calls."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger.bd_mirror import BeadsMirror

FAKE = """#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_BD_LOG"]
open(log, "a").write(json.dumps(sys.argv[1:]) + "\\n")
if "--fail" in open(os.environ["FAKE_BD_MODE"]).read():
    sys.stderr.write("boom"); sys.exit(1)
n = sum(1 for _ in open(log))
if "create" in sys.argv:
    print(json.dumps({"id": f"msg-{n}"}))
"""


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.bd = root / "bd"; self.bd.write_text(FAKE); self.bd.chmod(self.bd.stat().st_mode | stat.S_IEXEC)
        self.log = root / "log"; self.mode = root / "mode"; self.mode.write_text("")
        os.environ["FAKE_BD_LOG"], os.environ["FAKE_BD_MODE"] = str(self.log), str(self.mode)
        self.m = BeadsMirror(root / "ws", bd_bin=str(self.bd))

    def tearDown(self):
        self.dir.cleanup()

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_parent_children_dependencies_and_close(self):
        self.m.ensure()
        parent = self.m.create_parent("Make a calculator", "d-abc")
        first = self.m.create_child("Core", "add()", parent, None)
        second = self.m.create_child("CLI", "argv", parent, first)
        self.m.close(first, "verified c0ffee")
        calls = self.calls()
        self.assertIn("init", calls[0]); self.assertIn("--init-if-missing", calls[0])
        self.assertTrue(all(c[:2] == ["-C", str(Path(self.dir.name) / "ws")] for c in calls))
        self.assertIn("messenger-d-abc", calls[1])
        self.assertIn("--parent", calls[2])
        self.assertIn(["dep", "add", second, first], [c[2:6] for c in calls])
        self.assertEqual(calls[-1][2:4], ["close", first])

    def test_failure_raises(self):
        self.mode.write_text("--fail")
        with self.assertRaises(RuntimeError):
            self.m.create_parent("x", "d-1")
```

- [ ] **Step 2:** fails (ImportError).
- [ ] **Step 3: Implement**:

```python
"""Mirror messenger plans into a messenger-owned bd workspace, separate from the scanner's."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


class BeadsMirror:
    def __init__(self, db_dir, bd_bin="bd", timeout=60):
        self.db_dir, self.bd_bin, self.timeout = Path(db_dir), bd_bin, timeout

    def _run(self, *args):
        done = subprocess.run([self.bd_bin, "-C", str(self.db_dir), *args], capture_output=True,
                              text=True, timeout=self.timeout, check=False)
        if done.returncode:
            raise RuntimeError(f"bd {args[0]} failed: {(done.stderr or done.stdout)[-300:]}")
        return done.stdout

    def _created(self, out):
        data = json.loads(out.strip() or "{}")
        data = data[0] if isinstance(data, list) and data else data
        if not isinstance(data, dict) or not data.get("id"):
            raise RuntimeError("bd create returned no id")
        return data["id"]

    def ensure(self):
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self._run("init", "--prefix", "msg", "--non-interactive", "--init-if-missing")

    def create_parent(self, title, thread_id):
        return self._created(self._run("create", title[:120], "-t", "epic", "--external-ref",
                                       f"messenger-{thread_id}", "--json"))

    def create_child(self, title, description, parent_id, after_id):
        new = self._created(self._run("create", title[:120], "-d", description, "--parent", parent_id,
                                      "--json"))
        if after_id:
            self._run("dep", "add", new, after_id)
        return new

    def close(self, bead_id, reason):
        self._run("close", bead_id, "--reason", reason[:300])
```

Then verify the flags against the real CLI once (no network): `bd init --help`, `bd create --help` (check `-t epic`, `--parent`, `--external-ref`, `--json`), `bd close --help` (`--reason`). Adjust argv and the test expectations if a flag differs; record the change in the report.
- [ ] **Step 4:** tests and full suite pass.
- [ ] **Step 5:** commit `feat: mirror messenger plans into their own bd workspace`.

---

### Task 4: Engine — thread repository and planning

**Files:** Modify `messenger/engine.py`; Create test `test_messenger_engine_beads.py`.

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `Engine.__init__(..., mirror=None)`; `self.mirror` (a `BeadsMirror` or `None` → mirroring skipped).
  - `PLANNER_BUDGET = 200_000`.
  - `Engine.beaded(thread) -> bool`: contact exists and `contact.tier == "local"`.
  - `Engine.thread_repo(thread) -> Path`: `self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-thread"`.
  - `Engine._ensure_thread_repo(thread, base, branch) -> str` (HEAD sha): when the directory has no `.git`, `recovery.prepare(path, self.git.clone_url(repo), branch, token=self.token, source=base)`; returns `git rev-parse HEAD` of the thread repository.
  - State `planning` with `_on_planning`; `running_count()` counts `planning` too.

Behaviour:
1. `_on_queued` for a beaded thread with `bead_seq == 0` (no plan for the current series): after the existing repo/cleanup/limit checks, call `_start_planning(thread)` instead of `_launch`. Local capacity (`capacity.decide(contact)`) still gates it.
2. `_start_planning(thread)`:
   - settings/base/branch exactly as `_launch` computes them (reuse: extract `_target(thread) -> (settings, base, branch)` from `_launch` and use it in both).
   - `sha = self._ensure_thread_repo(thread, base, branch)`.
   - Planner: `provider, _ = self.capacity.decide(Contact("planner", "Planner", "frontier", None, ("direct",)))`; `planner = provider or "local"`.
   - Planner checkout: `workdir = self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-plan"`; `recovery.prepare(workdir, str(self.thread_repo(thread)), branch, token=self.token, source=sha)`.
   - `attempt_id = store.new_attempt(id, branch, str(workdir), planner, bead_seq=0)`; set state `planning`.
   - `launch.start(str(workdir), prompts.planning_prompt(...), planner, used=None, max_iterations=MAX_ITERATIONS, settings=dict(settings, broker_budget=min(settings["broker_budget"], PLANNER_BUDGET)), name=isolation.new_direct_name(), on_worker=...)`; record worker fields and `stage="launched"`, `starting_sha=sha`.
   - Launch failure: stop/revoke, attempt `launch-failed`, then **fallback plan** (not a requeue): `_store_plan(thread, plan.fallback_plan(...), "fallback", note=f"planner could not start: ...")`.
3. `_on_planning(thread)`: worker outcome via `_worker_outcome`; while running do nothing (messages stay pending for the beads). When terminal: `_cache_final_events`, `launch.stop_and_revoke`, `isolation.reclaim_candidate(workdir)`, mark the attempt finished with the status; `beads, note = plan.read_plan(workdir)` (only when status is FINISHED or GONE, else `None` with note "planner ended <status>"); `None` → fallback plan with note; then `_store_plan(thread, beads, planner_or_fallback, note)`.
4. `_store_plan(thread, beads, planner, note)`: `store.set_plan(id, series, beads, planner)` where `series = thread["followups"]`; mirror (when `self.mirror`): `ensure()`, parent (reuse the parent id stored on bead seq 1 of series 0 when present? — no: create one parent per series, title = instruction first line), children chained; store each `bd_id`. Then `set_state(id, "queued", note, bead_seq=1, retries_used=0)`.
5. A `starting`-style crash in planning (attempt without container/endpoint) → `_on_planning` treats it like `_resume_starting`: attempt `interrupted`, state `queued`, `bead_seq` stays 0 (plans again).
6. `__main__.poll` also polls threads in state `planning`; `__main__` builds `BeadsMirror(Path(os.environ.get("FLEET_MESSENGER_BEADS_DIR") or Path.home()/"agent-fleet/beads/messenger"), bd_bin=os.environ.get("BD_BIN", "bd"))` and passes `mirror=` to the engine; the poller tags events with the thread's current `bead_seq` (`store.add_events(..., bead_seq=thread["bead_seq"])` — change `worker_events.poll_once` to accept `(thread_id, worker, bead_seq)` triples, or pass a mapping; keep `_cache_final_events` consistent).

- [ ] **Step 1: Failing tests** (`test_messenger_engine_beads.py`, class `PlanningTests`). Fixture: real `Store`, `CFG` with contacts `local` (tier local) and `claude` (tier frontier, provider claude), `git` MagicMock (`settings` → `{"integration_branch": "integration", "verify_command": "python -m unittest discover -s tests -v", "broker_budget": 3_000_000, "broker_deadline_seconds": 7200}`), `cap` MagicMock, `mirror` MagicMock (`create_parent` → "msg-p", `create_child` side_effect ["msg-1", "msg-2"]). Patch `fleet.recovery.prepare` (returns `(path, "sha0")`), `fleet.isolation.new_direct_name`, `fleet.launch.start`, `fleet.isolation.running_containers` (empty), and `subprocess.run` for `git rev-parse` inside `_ensure_thread_repo` via `patch.object(engine, "_head", return_value="sha0")` (add a tiny `_head(path)` helper in the engine for this).

Tests:
```python
    def test_local_thread_plans_first_with_frontier_when_available(self):
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        self.step()  # queued -> planning
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["state"], "planning")
        args, kwargs = self.start.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual(kwargs["settings"]["broker_budget"], 200_000)
        self.assertIn(".fleet-plan.json", args[1])
        self.assertEqual(self.store.current_attempt(self.tid)["bead_seq"], 0)

    def test_planner_falls_back_to_local_when_frontier_unavailable(self):
        self.cap.decide.side_effect = lambda c: (None, "over gate") if c.tier == "frontier" else ("local", "")
        self.step()
        self.assertEqual(self.start.call_args.args[2], "local")

    def test_finished_planner_stores_plan_mirrors_beads_and_queues_bead_one(self):
        self.plan_until_finished({"beads": [B(1), B(2)]})
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["bead_seq"], thread["planner"]), ("queued", 1, "claude"))
        self.assertEqual([b["bd_id"] for b in self.store.plan(self.tid, 0)], ["msg-1", "msg-2"])
        self.assertEqual(self.mirror.create_child.call_args_list[1].args[3], "msg-1")  # chained

    def test_invalid_plan_falls_back_to_one_bead_with_a_note(self):
        self.plan_until_finished("not json")
        thread = self.store.thread(self.tid)
        self.assertEqual(thread["planner"], "fallback")
        self.assertEqual(len(self.store.plan(self.tid, 0)), 1)
        self.assertIn("not valid JSON", thread["reason"])

    def test_non_local_contact_never_plans(self):
        tid = self.store.create_direct("claude", "o/r", "x")
        self.cap.decide.return_value = ("claude", "")
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "running")
        self.assertNotIn(".fleet-plan.json", self.start.call_args.args[1])
```
(`plan_until_finished(data)` writes `.fleet-plan.json` into the planner workdir created under the temp workspace root, patches `engine.Engine._worker_outcome` to return `"FINISHED"`, patches `launch.stop_and_revoke`, `isolation.reclaim_candidate`, `worker_events.fetch_events` (returns []), then steps twice. `B(i)` builds a bead dict.)

- [ ] **Step 2:** fails.
- [ ] **Step 3:** implement per Behaviour.
- [ ] **Step 4:** `python3 -m unittest test_messenger_engine_beads test_messenger_engine_launch test_messenger_engine_publish test_messenger_engine_ci test_messenger_engine_newrepo -v` and the full suite pass.
- [ ] **Step 5:** commit `feat: plan local direct tasks into beads before building`.

---

### Task 5: Engine — one worker per bead, committed into the thread repository

**Files:** Modify `messenger/engine.py`; Test `test_messenger_engine_beads.py` (class `BeadTests`).

**Interfaces (produces):**
- `_launch` for a beaded thread with `bead_seq >= 1`: worker checkout `workdir = workspace_root / f"{id}-{series+1}-bead{n}-{attempt count}"`, prepared from `str(self.thread_repo(thread))` at `self._head(thread_repo)`; prompt from `prompts.bead_prompt` (task_line = instruction first line; done_titles = titles of beads with state `done` in this series; follow_ups and previous_failure exactly as today); attempt `bead_seq=n`; thread `bead_seq` unchanged.
- `_on_publishing` stage `launched` for a beaded thread:
  - `bead_trusted = Path(attempt["workspace"] + "-controller")`; `recovery.import_candidate(worker, bead_trusted, str(thread_repo), branch, token=..., starting_sha=attempt["starting_sha"])`; same tidy/reject/assumptions/naming-request steps as today.
  - `done_already, why = plan.read_bead_note(candidate.workspace)` before `_no_change`.
  - No change: `done_already` → bead `done` with note `why`, no commit, mirror close; otherwise `_fail_attempt`.
  - Verify as today. Pass: `sha = recovery.commit(candidate, f"{neutralize(title)} (fleet {id}, bead {n}/{N})")`; then in the thread repository: `git fetch <bead_trusted> HEAD` and `git merge --ff-only FETCH_HEAD` (both via a `_git(path, *args)` helper using `subprocess.run(..., check=True)`); bead `done`, `commit_sha=sha`; mirror close with `f"verified {sha[:12]}"`; append the bead's assumptions to `thread_repo.parent / f"{thread_repo.name}.assumptions.md"` and keep the latest accepted naming request in `repo_request_path(thread_repo)` (written with `_write_private`).
  - Advance: if `n < N`: `set_state(id, "queued", "", bead_seq=n + 1, retries_used=0)`. Else: `update_attempt(stage="committed", commit_sha=thread HEAD)`, write `pr_body_path(thread_repo)` with `pr_body(thread, <collected assumptions>)` plus a "Beads" list (title per line), set `bead_seq = N + 1`, state stays `publishing` and fall through to the landing stages (Task 6).
- `_fail_attempt` reasons are prefixed `"bead {n}/{N}: "` for beaded threads.

- [ ] **Step 1: Failing tests** — use a **real** thread repository (a local bare-ish git repo created in setUp: `git init`, an initial commit with `tests/__init__.py` and `.gitignore`), patch `fleet.recovery.import_candidate` to clone the thread repo into `bead_trusted` and copy in files the test provides (so the real fetch/merge runs), patch `recovery.verify` with a function that actually runs `python -m unittest discover -s tests` in the candidate (so Review Focus 2 is real).

```python
    def test_two_beads_land_two_commits_in_order(self): ...
        # bead 1 adds calc.py + tests/test_calc.py; bead 2 adds cli.py + tests/test_cli.py
        # after both: thread repo log has two commits "Core (fleet d-..., bead 1/2)" then "CLI (... 2/2)"
        # beads 1 and 2 state done, mirror.close called twice, thread bead_seq == 3, state publishing

    def test_bead_that_breaks_earlier_tests_is_not_committed(self): ...
        # bead 2 rewrites calc.py so bead 1's test fails -> verify fails -> state queued, retries_used 1,
        # thread repo HEAD still bead 1's commit, reason starts "retrying: bead 2/2:"

    def test_done_already_closes_the_bead_without_a_commit(self): ...

    def test_no_change_without_note_fails_the_bead(self): ...

    def test_bead_prompt_lists_done_beads_and_steering(self): ...
        # after bead 1 done, a pending owner message; launching bead 2 -> prompt has "Already done: Core" and the message
```
Write each test body in full in the implementation (the plan's Step 3 must make them pass; the implementer writes the bodies following these comments, using the fixtures above).

- [ ] **Step 2–4:** red, implement, green (beads + all engine modules + full suite).
- [ ] **Step 5:** commit `feat: build each bead in a fresh local worker and commit it in order`.

---

### Task 6: Engine — landing, retry, follow-up, restart

**Files:** Modify `messenger/engine.py`; Test `test_messenger_engine_beads.py` (class `LandingTests`).

Behaviour:
1. `_on_publishing` stages `committed`/`pushed`/`pr` for a beaded thread use `trusted = self.thread_repo(thread)` (the push goes from the thread repository, whose origin is Gitea). Created repository → push `main`, `merged`, `_apply_name(thread, thread_repo)`. Existing repository → push `direct/...`, open PR with the stored body, `awaiting-ci`. Everything else unchanged.
2. Retry on a thread stalled at a bead (`bead_seq` between 1 and N): `_requeue_stalled` keeps `bead_seq` and the thread repository; the same bead relaunches with `retries_used=0`.
3. Retry when every bead is done (stall at landing, e.g. "main changed"): start a new series — `followups + 1`, `bead_seq = 0`, so a fresh thread repository is prepared from the current base and the task is planned again.
4. Follow-up after `merged`: as today (`followups + 1`, `retries_used=0`) plus `bead_seq = 0` → plans again; the new plan's prompt sets `existing_work=True` and includes all owner messages.
5. `recover()`: a `planning` thread whose attempt has no container/endpoint → `interrupted`, back to `queued` with `bead_seq` unchanged. A beaded `starting` thread uses the existing `_resume_starting`. A thread in `queued` with `bead_seq = n` resumes bead `n` (beads `< n` are `done` and their commits are in the thread repository).
6. Non-beaded threads: unchanged.

- [ ] **Step 1: Failing tests:**
```python
    def test_created_repo_lands_once_on_main_after_last_bead(self): ...
        # thread repo with 2 bead commits; push called once with (thread_repo, "main"); state merged
    def test_existing_repo_opens_one_pr_after_last_bead(self): ...
        # push(thread_repo, "direct/<id>"), open_pull once, body lists both bead titles; awaiting-ci
    def test_restart_resumes_at_first_unfinished_bead(self): ...
        # bead 1 done (commit in thread repo), bead 2 attempt with container but no endpoint, state starting;
        # recover() -> queued, bead_seq 2; tick -> launches bead 2 from thread repo HEAD (bead 1 commit)
    def test_retry_resumes_the_stalled_bead_not_the_plan(self): ...
    def test_retry_after_landing_stall_starts_a_new_series(self): ...
    def test_follow_up_after_merge_plans_again_with_existing_work(self): ...
```
- [ ] **Step 2–4:** red, implement, green; full suite.
- [ ] **Step 5:** commit `feat: land beaded threads once and resume them at the right bead`.

---

### Task 7: Server, service, UI

**Files:** Modify `messenger/server.py`, `messenger/__main__.py` (if not done in Task 4), `fleet-messenger.service`, `messenger-ui/src/{api.ts,ThreadView.tsx,Threads.tsx}`, `messenger-ui/scripts/playwright-backend.py`; Tests `test_messenger_server.py`, `test_deploy.py`, `messenger-ui/tests/messenger.spec.ts`.

- Thread JSON: `planner`, `bead_seq`, and in `_thread_data` `beads: [{seq, title, state, note}]` for the current series (`followups`). Event items carry `bead_seq`.
- Unit: `Environment=FLEET_MESSENGER_BEADS_DIR=%h/agent-fleet/beads/messenger`, `Environment=BD_BIN=%h/.local/bin/bd`; `test_deploy` asserts both.
- UI: `api.ts` types (`planner`, `bead_seq`, `beads`, event `bead_seq`); `ThreadView` renders a checklist above the events (`✓` done, `▶` running = seq == bead_seq, `•` pending, `✗` failed) with "planned by Claude/Codex/Local/fallback", and a divider "Bead n/N: title" where an event's `bead_seq` differs from the previous one (0 = "Planning"); `Threads` shows `running · n/N` when beads exist.
- Playwright backend seeds a beaded thread (plan of 2, bead 1 done, bead_seq 2, events with bead_seq 0/1/2); test asserts the checklist, "planned by", both dividers, and `running · 2/2` in the list.

- [ ] Steps: failing server/deploy tests → implement → `python3 -m unittest test_messenger_server test_deploy` + full suite; `npx tsc -b && npm run build && npx playwright test` → commit `feat: show bead plans and progress in the messenger`.

---

### Task 8: Deploy and live check (owner go-ahead required)

- [ ] Ask the owner to approve push and deploy.
- [ ] `git push`; `bash OpenHands/devhost/deploy.sh`; confirm `fleet-messenger.service` active; `bd -C ~/agent-fleet/beads/messenger list` works after the first plan.
- [ ] Live: Local, empty repository, "Make a calculator in python" → plan shown, beads run one by one, `main` gets one commit per bead, all tests pass. Then a harder task chosen from the harness spike. Record results in bead `lads-u8s`.

---

## Self-review notes

- Spec coverage: planner choice and fallback (T4), plan validation (T2), beads mirror (T3), thread repository and per-bead workers (T4–T5), gates per bead and commit format (T5), `done_already` (T2, T5), one landing (T6), steering and follow-ups (T5, T6), restart (T6), UI and API (T7), live (T8).
- Tasks 5 and 6 specify test intent by comment and fixtures rather than full bodies because they need real git repositories built in setUp; implementers write full bodies to the stated assertions, and reviewers check each listed assertion exists.
