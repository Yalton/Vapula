# Fleet View in Canvas Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user watch every fleet worker's steps, live and read-only, on a "Fleet" page inside the OpenHands Canvas UI.

**Architecture:** The scanner records each launched worker (key, endpoint, broker token, issue facts) in a controller-only registry. A new host service, `fleet-view`, polls each live worker's agent-server API, turns events into redacted, size-capped steps, and writes JSON under `~/openhands/projects/.fleet-view`, which Canvas already mounts as `/projects`. A Canvas extension page reads those files through Canvas's own file API and renders them as text.

**Tech Stack:** Python 3 stdlib (unittest, urllib, fcntl), bash deploy script, systemd user units, a plain ES-module Canvas extension (no build step), Playwright for the live check.

**Spec:** `docs/superpowers/specs/2026-09-26-fleet-canvas-view-design.md` (bead `lads-mcj`)

## Global Constraints

- Watch only: nothing in the extension or `fleet-view` may pause, message, or otherwise drive a worker.
- Canvas never receives a worker key, endpoint, or broker token. View files contain none of them.
- Redact before clipping. Redact the worker key, the broker token, and values of `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `OH_SESSION_API_KEYS_*`, `SESSION_API_KEY`.
- Caps: at most 500 steps per worker file; each `detail` at most 4 KB (command output keeps its last 4 KB, everything else its first 4 KB).
- Registry: `~/agent-fleet/view/registry.json`, mode 0600, directory 0700. View dir: `~/openhands/projects/.fleet-view`, mode 0755, files 0644.
- Poll interval about 3 seconds; stale banner after 15 seconds; finished attempts retained 24 hours.
- A registry failure never fails or blocks a scan.
- Worker-derived text is rendered with `textContent` only; `innerHTML` never appears in the extension.
- Target versions: Canvas `ghcr.io/openhands/agent-canvas:1.17.0`, agent server 1.46.0.
- Stdlib only on the Python side; no new dependencies.
- Git: the user's policy is no commits or pushes without explicit approval. Each task ends with a checkpoint that stages files; commit only if the user has authorized commits for this branch.
- All commands run from `OpenHands/devhost` unless stated. Test runner: `python3 -m unittest`.

## Review Focus

1. **An agent prints its environment or a config file with a credential.** The expected behavior is that the page shows `[redacted]`, including when the secret straddles the 4 KB clip boundary. Pinned in Task 2 (`test_secret_cut_by_the_clip_never_leaks`).
2. **`fleet-view` restarts after a worker has stopped.** The expected behavior is that the stopped worker's existing stream file is kept, not blanked. Pinned in Task 3 (`test_restart_never_blanks_a_stopped_workers_file`).
3. **Fresh deploy with no workers yet.** The expected behavior is that the page says there are no workers, not that the view is unavailable. Pinned in Task 3 (`test_empty_registry_still_writes_an_index`).
4. **Worker events carry naive timestamps** (`2026-09-25T15:51:54`, UTC inside the container). The expected behavior is that the browser shows them in local time, not shifted by the UTC offset. Pinned in Task 2 (`test_naive_timestamps_are_marked_utc`).
5. **A worker vanishes without `stop_and_revoke`** (container killed, host reboot). The expected behavior is that the row turns "stopped" and is cleaned up after 24 hours rather than showing "running" forever. Pinned in Task 3 (`test_unreachable_worker_that_docker_no_longer_runs_is_stopped`).

---

### Task 0: Branch and baseline

**Files:** none

- [ ] **Step 1: Create the feature branch**

Run (repo root): `git switch -c feat/fleet-canvas-view`
Expected: `Switched to a new branch 'feat/fleet-canvas-view'`. The spec and this plan are untracked files and come along.

- [ ] **Step 2: Record the baseline suite**

Run: `cd OpenHands/devhost && python3 -m unittest discover -p 'test_*.py' 2>&1 | tail -3`
Expected: `OK`. Note the test count; later tasks only add tests.

---

### Task 1: Controller-only view registry

**Files:**
- Create: `OpenHands/devhost/fleet/view_registry.py`
- Test: `OpenHands/devhost/test_fleet_view_registry.py`

**Interfaces:**
- Consumes: `isolation.Worker(container, endpoint, key, conversation)` (existing dataclass).
- Produces:
  - `view_registry.path() -> Path` (reads `FLEET_VIEW_REGISTRY` on every call)
  - `view_registry.load(strict: bool = False) -> dict[str, dict]`
  - `view_registry.record(worker, *, tier: str, broker_token: str, repo: str, issue, title: str, bead: str, attempt: str) -> None`
  - `view_registry.stopped(container: str, usage: dict | None = None) -> None`
  - `view_registry.prune(before: datetime) -> list[str]`
  - Entry keys: `container, endpoint, key, conversation, tier, broker_token, repo, issue, title, bead, attempt, started_at, stopped_at, broker_usage` (timestamps are ISO 8601 UTC with offset).

- [ ] **Step 1: Write the failing tests**

```python
"""The controller-only registry fleet-view reads to find workers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import isolation, view_registry

WORKER = isolation.Worker("fleet-worker-0123456789abcdef", "http://127.0.0.1:5000", "worker-key", "conv-1")


class RegistryTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.file = Path(tempdir.name) / "view" / "registry.json"
        patcher = patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(self.file)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, worker=WORKER):
        view_registry.record(worker, tier="claude", broker_token="grant-token", repo="o/r",
                             issue=7, title="LLM adapter", bead="fleet-7", attempt="normal")

    def test_record_is_private_and_complete(self):
        self.record()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.parent.stat().st_mode & 0o777, 0o700)
        entry = view_registry.load()[WORKER.container]
        self.assertEqual(entry["key"], "worker-key")
        self.assertEqual(entry["broker_token"], "grant-token")
        self.assertEqual((entry["repo"], entry["issue"], entry["attempt"]), ("o/r", 7, "normal"))
        self.assertIsNone(entry["stopped_at"])

    def test_stopped_keeps_the_first_stop_time_and_adds_usage(self):
        self.record()
        view_registry.stopped(WORKER.container)
        first = view_registry.load()[WORKER.container]["stopped_at"]
        view_registry.stopped(WORKER.container, {"input_tokens": 5, "output_tokens": 6})
        entry = view_registry.load()[WORKER.container]
        self.assertEqual(entry["stopped_at"], first)
        self.assertEqual(entry["broker_usage"], {"input_tokens": 5, "output_tokens": 6})

    def test_stopping_an_unknown_container_is_a_no_op(self):
        view_registry.stopped("fleet-worker-unknown")
        self.assertEqual(view_registry.load(), {})

    def test_prune_drops_only_long_stopped_attempts(self):
        other = isolation.Worker("fleet-worker-fedcba9876543210", "http://127.0.0.1:5001", "k2", "conv-2")
        self.record()
        self.record(other)
        view_registry.stopped(WORKER.container)
        now = datetime.now(timezone.utc)
        self.assertEqual(view_registry.prune(now - timedelta(hours=1)), [])
        self.assertEqual(view_registry.prune(now + timedelta(hours=1)), [WORKER.container])
        self.assertEqual(list(view_registry.load()), [other.container])

    def test_corrupt_registry(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text("{not json")
        self.assertEqual(view_registry.load(), {})
        with self.assertRaises(ValueError):
            view_registry.load(strict=True)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest test_fleet_view_registry -v`
Expected: FAIL with `ImportError: cannot import name 'view_registry'`.

- [ ] **Step 3: Write the implementation**

```python
"""Controller-only registry of worker attempts, for the Canvas fleet view.

The scanner records each worker it launches and marks it stopped; fleet-view
reads this file to find workers and to know which secrets to redact.  It holds
worker keys and broker tokens, so it lives 0600 under the controller's home and
is never written anywhere Canvas can read.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path


def path() -> Path:
    # Read per call, so a test process can point it at a temporary file.
    return Path(os.environ.get("FLEET_VIEW_REGISTRY")
                or Path.home() / "agent-fleet" / "view" / "registry.json")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(strict: bool = False) -> dict[str, dict]:
    """Every entry by container name; ``strict`` raises on a corrupt file."""
    try:
        data = json.loads(path().read_text())
        if not isinstance(data, dict):
            raise ValueError("registry is not a JSON object")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _write(entries: dict[str, dict]) -> None:
    target = path()
    temporary = target.with_name(f".{target.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(entries, handle, indent=1, sort_keys=True)
    os.replace(temporary, target)


@contextmanager
def _update():
    """Read-modify-write under a lock shared by the scanner and fleet-view."""
    target = path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(target.with_name(f".{target.name}.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = load()
        yield entries
        _write(entries)


def record(worker, *, tier: str, broker_token: str, repo: str, issue, title: str,
           bead: str, attempt: str) -> None:
    with _update() as entries:
        entries[worker.container] = {
            "container": worker.container, "endpoint": worker.endpoint, "key": worker.key,
            "conversation": worker.conversation, "tier": tier, "broker_token": broker_token,
            "repo": repo, "issue": issue, "title": title, "bead": bead, "attempt": attempt,
            "started_at": now(), "stopped_at": None, "broker_usage": None,
        }


def stopped(container: str, usage: dict | None = None) -> None:
    with _update() as entries:
        entry = entries.get(container)
        if entry is None:
            return
        entry["stopped_at"] = entry.get("stopped_at") or now()
        if usage:
            entry["broker_usage"] = usage


def _expired(entry: dict, before: datetime) -> bool:
    return bool(entry.get("stopped_at")) and datetime.fromisoformat(entry["stopped_at"]) < before


def prune(before: datetime) -> list[str]:
    """Drop attempts that stopped before *before*; return their container names."""
    # fleet-view calls this every cycle: take the lock and rewrite only when
    # there is something to drop.
    if not any(_expired(entry, before) for entry in load().values()):
        return []
    with _update() as entries:
        gone = [name for name, entry in entries.items() if _expired(entry, before)]
        for name in gone:
            del entries[name]
    return gone
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest test_fleet_view_registry -v`
Expected: 5 tests, `OK`.

- [ ] **Step 5: Checkpoint**

```bash
git add OpenHands/devhost/fleet/view_registry.py OpenHands/devhost/test_fleet_view_registry.py
# Commit only if the user has authorized commits:
git commit -m "feat: add a controller-only registry of fleet workers for the Canvas view"
```

---

### Task 2: Event-to-step conversion and redaction

**Files:**
- Create: `OpenHands/devhost/fleet/view_events.py`
- Test: `OpenHands/devhost/test_fleet_view_events.py`

**Interfaces:**
- Consumes: raw agent-server event dicts (shapes below come from real `yalt/Allstotle#1` and `#7` events).
- Produces:
  - `view_events.steps_from_events(events: list[dict]) -> list[dict]`. Each step has `time, type, summary, detail, clip` (`clip` is `"head"` or `"tail"`, internal only). `type` is one of `task, command, file, message, plan, error, finish`.
  - `view_events.publish(steps: list[dict], secrets) -> tuple[list[dict], int]`. Returns `(steps with time/type/summary/detail only, hidden_count)`.
  - `view_events.redact(text: str, secrets) -> str`
  - `view_events.utc(timestamp: str) -> str`
  - Constants `DETAIL_LIMIT = 4096`, `SUMMARY_LIMIT = 300`, `STEP_LIMIT = 500`, `REDACTED = "[redacted]"`.

- [ ] **Step 1: Write the failing tests**

```python
"""What a person watching a worker sees, and what they must never see."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parent))

from fleet import view_events

KEY = "worker-session-key-0123456789"
TOKEN = "broker-grant-token-abcdefghij"
TS = "2026-09-25T18:35:25.206521"


def text(value):
    return [{"cache_prompt": False, "type": "text", "text": value}]


def action(kind, call, thought="", reasoning="", **fields):
    return {"kind": "ActionEvent", "source": "agent", "timestamp": TS, "tool_call_id": call,
            "thought": text(thought), "reasoning_content": reasoning,
            "action": {"kind": kind, **fields}}


def observation(call, output, **fields):
    return {"kind": "ObservationEvent", "source": "environment", "timestamp": TS,
            "tool_call_id": call, "observation": {"content": text(output), **fields}}


def acp(call, status, tool_kind, title, **fields):
    return {"kind": "ACPToolCallEvent", "source": "agent", "timestamp": TS, "tool_call_id": call,
            "status": status, "tool_kind": tool_kind, "title": title, "raw_input": {}, **fields}


class StepTests(unittest.TestCase):
    def test_task_prompt_and_dropped_housekeeping(self):
        steps = view_events.steps_from_events([
            {"kind": "SystemPromptEvent", "source": "agent", "timestamp": TS},
            {"kind": "MessageEvent", "source": "user", "timestamp": TS,
             "llm_message": {"role": "user", "content": text("Work issue #1 in yalt/Allstotle.\nMore.")}},
            {"kind": "ConversationStateUpdateEvent", "source": "environment", "timestamp": TS},
        ])
        self.assertEqual([(s["type"], s["summary"]) for s in steps],
                         [("task", "Task: Work issue #1 in yalt/Allstotle.")])

    def test_terminal_action_pairs_with_its_output_and_reasoning(self):
        steps = view_events.steps_from_events([
            action("TerminalAction", "c1", reasoning="Let me look around.", command="find /workspace | head"),
            observation("c1", "/workspace/README.md"),
        ])
        self.assertEqual([s["type"] for s in steps], ["message", "command"])
        self.assertEqual(steps[1]["summary"], "$ find /workspace | head")
        self.assertIn("/workspace/README.md", steps[1]["detail"])
        self.assertEqual(steps[1]["clip"], "tail")

    def test_file_edits_local_and_acp(self):
        steps = view_events.steps_from_events([
            action("FileEditorAction", "c2", command="create", path="/workspace/a.py", file_text="print(1)"),
            observation("c2", "File created"),
            action("FileEditorAction", "c3", command="str_replace", path="/workspace/a.py",
                   old_str="print(1)", new_str="print(2)"),
            observation("c3", "edited"),
            acp("t1", "pending", "edit", "Preparing file…"),
            acp("t1", "completed", "edit", "Write src/llm.py",
                raw_input={"file_path": "/workspace/src/llm.py", "content": "import json"}),
        ])
        self.assertEqual([(s["type"], s["summary"]) for s in steps], [
            ("file", "create /workspace/a.py"), ("file", "str_replace /workspace/a.py"),
            ("file", "Write src/llm.py")])
        self.assertEqual(steps[0]["detail"], "print(1)")
        self.assertIn("print(2)", steps[1]["detail"])
        self.assertEqual(steps[2]["detail"], "import json")

    def test_acp_pending_is_replaced_by_its_completed_report(self):
        steps = view_events.steps_from_events([
            acp("t2", "pending", "execute", "Terminal"),
            acp("t2", "completed", "execute", "cd /workspace; git status",
                raw_input={"command": "cd /workspace; git status"}, raw_output="nothing to commit"),
        ])
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["summary"], "$ cd /workspace; git status")
        self.assertIn("nothing to commit", steps[0]["detail"])

    def test_plan_error_and_finish(self):
        tasks = [{"title": "Write storage", "status": "done"}, {"title": "Write tests", "status": "in_progress"},
                 {"title": "Verify", "status": "todo"}]
        steps = view_events.steps_from_events([
            action("TaskTrackerAction", "c4", command="plan", task_list=tasks),
            observation("c4", "Task list has been updated with 3 item(s)."),
            {"kind": "ConversationErrorEvent", "source": "environment", "timestamp": TS,
             "code": "LLMTimeoutError", "detail": "litellm.Timeout: Request timed out."},
            action("FinishAction", "c5", message="Issue #7 is done.\nDetails follow."),
        ])
        self.assertEqual([(s["type"], s["summary"]) for s in steps], [
            ("plan", "plan: 1/3, Write tests"),
            ("error", "LLMTimeoutError: litellm.Timeout: Request timed out."),
            ("finish", "Issue #7 is done.")])
        self.assertIn("[in_progress] Write tests", steps[0]["detail"])

    def test_unreadable_event_becomes_one_error_step(self):
        steps = view_events.steps_from_events([
            {"kind": "MessageEvent", "source": "user", "timestamp": TS, "llm_message": None},
            action("FinishAction", "c6", message="done"),
        ])
        self.assertEqual([(s["type"], s["summary"]) for s in steps],
                         [("error", "unreadable event"), ("finish", "done")])

    def test_naive_timestamps_are_marked_utc(self):
        self.assertEqual(view_events.utc("2026-09-25T15:51:54.579576"), "2026-09-25T15:51:54.579576Z")
        self.assertEqual(view_events.utc("2026-09-25T15:51:54+00:00"), "2026-09-25T15:51:54+00:00")
        steps = view_events.steps_from_events([action("FinishAction", "c7", message="done")])
        self.assertTrue(steps[0]["time"].endswith("Z"))


class PublishTests(unittest.TestCase):
    def publish(self, output, clip="tail"):
        step = {"time": TS, "type": "command", "summary": f"$ echo {TOKEN}", "detail": output, "clip": clip}
        return view_events.publish([step], (KEY, TOKEN))[0][0]

    def test_worker_key_and_broker_token_are_redacted(self):
        step = self.publish(f"key={KEY} token {TOKEN}")
        self.assertNotIn(KEY, str(step))
        self.assertNotIn(TOKEN, str(step))
        self.assertEqual(set(step), {"time", "type", "summary", "detail"})

    def test_credential_assignments_are_redacted(self):
        output = ("ANTHROPIC_AUTH_TOKEN=abc123\nexport OPENAI_API_KEY='sk-live'\n"
                  '"CODEX_API_KEY": "cx-9"\nOH_SESSION_API_KEYS_0=s3cret\nSESSION_API_KEY: plain\n'
                  "ANTHROPIC_BASE_URL=http://172.17.0.1:8790")
        detail = self.publish(output)["detail"]
        for secret in ("abc123", "sk-live", "cx-9", "s3cret", "plain"):
            self.assertNotIn(secret, detail)
        self.assertIn("ANTHROPIC_BASE_URL=http://172.17.0.1:8790", detail)

    def test_secret_cut_by_the_clip_never_leaks(self):
        # The token straddles the 4 KB tail boundary: clipping first would keep its end.
        output = "A" * 100 + TOKEN + "B" * (view_events.DETAIL_LIMIT - 10)
        detail = self.publish(output)["detail"]
        self.assertNotIn(TOKEN[-10:], detail)

    def test_clips_keep_the_right_end(self):
        tail = self.publish("x" * 5000 + "END")["detail"]
        head = self.publish("START" + "y" * 5000, clip="head")["detail"]
        self.assertTrue(tail.endswith("END"))
        self.assertTrue(head.startswith("START"))
        self.assertLess(len(tail), view_events.DETAIL_LIMIT + 100)

    def test_step_cap_counts_hidden_steps(self):
        steps = [{"time": TS, "type": "message", "summary": str(i), "detail": "", "clip": "head"}
                 for i in range(view_events.STEP_LIMIT + 7)]
        published, hidden = view_events.publish(steps, ())
        self.assertEqual(hidden, 7)
        self.assertEqual(len(published), view_events.STEP_LIMIT)
        self.assertEqual(published[0]["summary"], "7")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest test_fleet_view_events -v`
Expected: FAIL with `ImportError: cannot import name 'view_events'`.

- [ ] **Step 3: Write the implementation**

```python
"""Turn a worker's agent-server events into the steps the Canvas Fleet page shows.

Pure functions: fleet-view fetches events and writes files.  This module
decides what someone watching a worker sees, and what they must never see.
Canvas is reachable LAN-wide without a login, so text is redacted before it
is clipped; clipping first could leave a fragment of a secret behind.
"""

from __future__ import annotations

import json
import re

DETAIL_LIMIT = 4096
SUMMARY_LIMIT = 300
STEP_LIMIT = 500
REDACTED = "[redacted]"
# Credential variables a worker's environment can hold, in shell (NAME=value,
# NAME='value') and JSON ("NAME": "value") spellings.
_ASSIGNMENT = re.compile(
    r"((?<![A-Za-z0-9_])(?:ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|OPENAI_API_KEY|CODEX_API_KEY"
    r"|OH_SESSION_API_KEYS_\w+|SESSION_API_KEY)[\"']?\s*[=:]\s*[\"']?)([^\s\"',]+)")
_DROPPED = {"SystemPromptEvent", "ConversationStateUpdateEvent", "ObservationEvent"}


def utc(timestamp: str) -> str:
    """Mark a naive agent-server timestamp (UTC in the container) as UTC."""
    if timestamp and not timestamp.endswith("Z") and "+" not in timestamp[10:] and "-" not in timestamp[10:]:
        return timestamp + "Z"
    return timestamp


def redact(text: str, secrets) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    return _ASSIGNMENT.sub(lambda match: match.group(1) + REDACTED, text)


def _text(parts) -> str:
    if isinstance(parts, str):
        return parts
    return "".join(part.get("text", "") for part in parts or [] if isinstance(part, dict))


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _dump(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=1, ensure_ascii=False)


def _step(event, kind, summary, detail="", clip="head"):
    return {"time": utc(event.get("timestamp") or ""), "type": kind, "summary": summary,
            "detail": detail, "clip": clip}


def _action(event, results):
    steps = []
    thought = _text(event.get("thought")).strip() or (event.get("reasoning_content") or "").strip()
    if thought:
        steps.append(_step(event, "message", _first_line(thought), thought))
    action = event.get("action") or {}
    kind = action.get("kind")
    observation = (results.get(event.get("tool_call_id")) or {}).get("observation") or {}
    output = _text(observation.get("content"))
    if kind == "TerminalAction":
        command = action.get("command", "")
        steps.append(_step(event, "command", "$ " + _first_line(command), f"$ {command}\n{output}", "tail"))
    elif kind == "FileEditorAction":
        if action.get("file_text") is not None:
            detail = action["file_text"]
        elif action.get("old_str") is not None:
            detail = f"--- old\n{action['old_str']}\n+++ new\n{action.get('new_str') or ''}"
        else:
            detail = output
        steps.append(_step(event, "file", f"{action.get('command', 'edit')} {action.get('path', '')}", detail))
    elif kind == "TaskTrackerAction":
        tasks = action.get("task_list") or observation.get("task_list") or []
        done = sum(1 for task in tasks if task.get("status") == "done")
        current = next((task.get("title", "") for task in tasks if task.get("status") == "in_progress"), "")
        summary = f"plan: {done}/{len(tasks)}" + (f", {current}" if current else "")
        detail = "\n".join(f"[{task.get('status', '?')}] {task.get('title', '')}" for task in tasks)
        steps.append(_step(event, "plan", summary, detail))
    elif kind == "FinishAction":
        message = action.get("message", "")
        steps.append(_step(event, "finish", _first_line(message) or "finished", message))
    else:
        steps.append(_step(event, "message", event.get("tool_name") or kind or "action",
                           _dump(action) + (f"\n{output}" if output else "")))
    return steps


def _acp(event):
    raw_input = event.get("raw_input") if isinstance(event.get("raw_input"), dict) else {}
    title = event.get("title") or event.get("tool_kind") or "tool"
    kind = event.get("tool_kind")
    if kind == "execute":
        command = raw_input.get("command") or title
        return [_step(event, "command", "$ " + _first_line(command),
                      f"$ {command}\n{_dump(event.get('raw_output') or '')}", "tail")]
    if kind in ("edit", "read"):
        return [_step(event, "file", title,
                      _dump(raw_input.get("content") or event.get("raw_output") or raw_input))]
    return [_step(event, "message", title, _dump(event.get("raw_output") or raw_input))]


def _steps(event, results, acp):
    kind = event.get("kind")
    if kind in _DROPPED:
        return []
    if kind == "MessageEvent":
        content = _text(event["llm_message"]["content"])
        if event.get("source") == "user":
            return [_step(event, "task", "Task: " + _first_line(content), content)]
        return [_step(event, "message", _first_line(content), content)]
    if kind == "ActionEvent":
        return _action(event, results)
    if kind == "ACPToolCallEvent":
        return _acp(event) if acp.get(event.get("tool_call_id")) is event else []
    if kind and kind.endswith("ErrorEvent"):
        detail = str(event.get("detail", ""))
        return [_step(event, "error", f"{event.get('code', kind)}: {_first_line(detail)}", detail)]
    return []


def steps_from_events(events: list[dict]) -> list[dict]:
    events = [event for event in events if isinstance(event, dict)]
    results = {event.get("tool_call_id"): event for event in events
               if event.get("kind") == "ObservationEvent" and event.get("tool_call_id")}
    # An ACP call reports pending, then completed or failed; show only its latest report.
    acp = {event.get("tool_call_id"): event for event in events
           if event.get("kind") == "ACPToolCallEvent" and event.get("status") != "pending"}
    steps = []
    for event in events:
        try:
            steps.extend(_steps(event, results, acp))
        except Exception:  # noqa: BLE001 - one odd event must not blank the stream
            steps.append(_step(event, "error", "unreadable event"))
    return steps


def publish(steps: list[dict], secrets) -> tuple[list[dict], int]:
    """Redact, then clip and cap, steps bound for a file Canvas serves."""
    hidden = max(0, len(steps) - STEP_LIMIT)
    published = []
    for step in steps[hidden:]:
        detail = redact(step["detail"], secrets)
        if len(detail) > DETAIL_LIMIT:
            cut = len(detail) - DETAIL_LIMIT
            detail = (f"[{cut} earlier characters cut]\n" + detail[-DETAIL_LIMIT:] if step["clip"] == "tail"
                      else detail[:DETAIL_LIMIT] + f"\n[{cut} more characters cut]")
        published.append({"time": step["time"], "type": step["type"],
                          "summary": redact(step["summary"], secrets)[:SUMMARY_LIMIT], "detail": detail})
    return published, hidden
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest test_fleet_view_events -v`
Expected: 12 tests, `OK`.

- [ ] **Step 5: Checkpoint**

```bash
git add OpenHands/devhost/fleet/view_events.py OpenHands/devhost/test_fleet_view_events.py
# Commit only if the user has authorized commits:
git commit -m "feat: turn worker events into redacted steps for the Canvas view"
```

---

### Task 3: The fleet-view service loop

**Files:**
- Create: `OpenHands/devhost/fleet/view.py`
- Test: `OpenHands/devhost/test_fleet_view.py`

**Interfaces:**
- Consumes:
  - `view_registry.load(strict=True)`, `view_registry.stopped(name)`, `view_registry.prune(before)` (Task 1)
  - `view_events.steps_from_events`, `view_events.publish`, `view_events.utc` (Task 2)
  - Existing `isolation.Worker`, `isolation._request(endpoint, key, path)`, `isolation.worker_status(worker) -> str`, `isolation.running_workers() -> set[str]`
- Produces:
  - `view.Viewer(view_dir: Path)` with `.cycle(now: datetime | None = None) -> None`
  - `view.main()`, run as `python3 -m fleet.view`
  - Files: `<view_dir>/index.json` = `{"generated_at", "workers": [{container, repo, issue, title, tier, attempt, status, started_at, last_activity, tokens}]}`; `<view_dir>/workers/<container>.json` = `{"container", "hidden_steps", "steps": [...]}`.

- [ ] **Step 1: Write the failing tests**

```python
"""fleet-view: the loop that publishes worker activity for the Canvas Fleet page."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from fleet import isolation, view, view_registry

NAME = "fleet-worker-0123456789abcdef"
WORKER = isolation.Worker(NAME, "http://127.0.0.1:5000", "worker-session-key-0123456789", "conv-1")
TOKEN = "broker-grant-token-abcdefghij"


def events(*commands):
    out = []
    for i, command in enumerate(commands):
        out.append({"id": f"a{i}", "kind": "ActionEvent", "source": "agent",
                    "timestamp": f"2026-09-26T10:00:0{i}", "tool_call_id": f"c{i}", "thought": [],
                    "action": {"kind": "TerminalAction", "command": command}})
        out.append({"id": f"o{i}", "kind": "ObservationEvent", "source": "environment",
                    "timestamp": f"2026-09-26T10:00:0{i}", "tool_call_id": f"c{i}",
                    "observation": {"content": [{"type": "text", "text": f"out {TOKEN}"}]}})
    return out


class ViewerTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        patcher = patch.dict(os.environ, {"FLEET_VIEW_REGISTRY": str(self.root / "registry.json")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.view_dir = self.root / ".fleet-view"
        self.served = events("ls")
        self.status = "RUNNING"

    def record(self):
        view_registry.record(WORKER, tier="claude", broker_token=TOKEN, repo="o/r", issue=7,
                             title="LLM adapter", bead="fleet-7", attempt="normal")

    def fake_request(self, endpoint, key, path, method="GET", payload=None):
        if "/events/search" not in path:
            raise AssertionError(path)
        return {"items": self.served, "next_page_id": None}

    def cycle(self, viewer=None, now=None, request=None, running=()):
        viewer = viewer or view.Viewer(self.view_dir)
        with patch.object(view.isolation, "_request", side_effect=request or self.fake_request), \
                patch.object(view.isolation, "worker_status", side_effect=lambda w: self.status), \
                patch.object(view.isolation, "running_workers", return_value=set(running)):
            viewer.cycle(now)
        return viewer

    def index(self):
        return json.loads((self.view_dir / "index.json").read_text())

    def stream(self):
        return json.loads((self.view_dir / "workers" / f"{NAME}.json").read_text())

    def test_publishes_index_and_stream_without_secrets(self):
        self.record()
        self.cycle()
        row = self.index()["workers"][0]
        self.assertEqual((row["container"], row["status"], row["tokens"]), (NAME, "running", None))
        self.assertEqual(self.stream()["steps"][0]["summary"], "$ ls")
        for file in self.view_dir.rglob("*.json"):
            text = file.read_text()
            for secret in (WORKER.key, TOKEN, WORKER.endpoint):
                self.assertNotIn(secret, text, file)
            self.assertEqual(file.stat().st_mode & 0o777, 0o644)

    def test_new_events_append_without_duplicates(self):
        self.record()
        viewer = self.cycle()
        self.served = events("ls", "pwd")
        self.cycle(viewer)
        self.assertEqual([s["summary"] for s in self.stream()["steps"]], ["$ ls", "$ pwd"])

    def test_finished_worker_and_broker_usage(self):
        self.record()
        self.status = "FINISHED"
        viewer = self.cycle()
        view_registry.stopped(NAME, {"input_tokens": 40, "output_tokens": 2})
        self.cycle(viewer)
        row = self.index()["workers"][0]
        self.assertEqual((row["status"], row["tokens"]), ("finished", 42))

    def test_unreachable_worker_that_docker_no_longer_runs_is_stopped(self):
        self.record()
        viewer = self.cycle()

        def down(*args, **kwargs):
            raise OSError("connection refused")

        self.cycle(viewer, request=down, running=())
        self.assertEqual(self.index()["workers"][0]["status"], "stopped")
        self.assertTrue(view_registry.load()[NAME]["stopped_at"])
        self.assertEqual(self.stream()["steps"][0]["summary"], "$ ls")

    def test_unreachable_worker_docker_still_runs_stays_running(self):
        self.record()
        viewer = self.cycle()

        def down(*args, **kwargs):
            raise OSError("timeout")

        self.cycle(viewer, request=down, running={NAME})
        self.assertEqual(self.index()["workers"][0]["status"], "running")
        self.assertIsNone(view_registry.load()[NAME]["stopped_at"])

    def test_restart_never_blanks_a_stopped_workers_file(self):
        self.record()
        self.cycle()
        view_registry.stopped(NAME)
        before = (self.view_dir / "workers" / f"{NAME}.json").read_text()
        self.cycle(view.Viewer(self.view_dir))  # a fresh process after a restart
        self.assertEqual((self.view_dir / "workers" / f"{NAME}.json").read_text(), before)
        self.assertEqual(self.index()["workers"][0]["status"], "stopped")

    def test_empty_registry_still_writes_an_index(self):
        self.cycle()
        self.assertEqual(self.index()["workers"], [])

    def test_corrupt_registry_keeps_the_last_view(self):
        self.record()
        self.cycle()
        before = (self.view_dir / "index.json").read_text()
        Path(os.environ["FLEET_VIEW_REGISTRY"]).write_text("{broken")
        self.cycle(now=datetime.now(timezone.utc) + timedelta(minutes=1))
        self.assertEqual((self.view_dir / "index.json").read_text(), before)

    def test_finished_attempts_disappear_after_a_day(self):
        self.record()
        viewer = self.cycle()
        view_registry.stopped(NAME)
        self.cycle(viewer, now=datetime.now(timezone.utc) + timedelta(hours=25))
        self.assertEqual(self.index()["workers"], [])
        self.assertFalse((self.view_dir / "workers" / f"{NAME}.json").exists())
        self.assertEqual(view_registry.load(), {})


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest test_fleet_view -v`
Expected: FAIL with `ImportError: cannot import name 'view'`.

- [ ] **Step 3: Write the implementation**

```python
"""fleet-view: publish a read-only picture of fleet workers for the Canvas Fleet page.

Runs on the host beside the scanner.  It reads the controller-only registry,
asks each live worker's agent server for new events with that worker's key,
and writes redacted, size-capped JSON into a directory Canvas already mounts.
Canvas never receives a worker key, endpoint, or broker token, and nothing
here can pause, message, or otherwise drive a worker.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlencode

from fleet import isolation, view_events, view_registry

VIEW_DIR = Path(os.environ.get("FLEET_VIEW_DIR")
                or Path.home() / "openhands" / "projects" / ".fleet-view")
INTERVAL_SECONDS = float(os.environ.get("FLEET_VIEW_INTERVAL", "3"))
EVENT_LIMIT = 1500
PAGE_LIMIT = 50
RETAIN = timedelta(hours=24)
# Agent-server execution statuses the page shows as something other than running.
STATUSES = {"FINISHED": "finished", "ERROR": "error", "FAILED": "error", "STUCK": "error",
            "STOPPED": "stopped", "PAUSED": "stopped"}
TERMINAL = {"finished", "error"}


def write_json(target: Path, data) -> None:
    """Replace *target* atomically, so Canvas never serves half a file."""
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False))
    temporary.chmod(0o644)
    os.replace(temporary, target)


def fetch_events(worker: isolation.Worker, since: str | None) -> list[dict]:
    """Events at or after *since*, oldest first, from the worker's own API."""
    items, page = [], None
    for _ in range(PAGE_LIMIT):
        query = {"limit": 100, "sort_order": "TIMESTAMP"}
        if since:
            query["timestamp__gte"] = since
        if page:
            query["page_id"] = page
        result = isolation._request(worker.endpoint, worker.key,
                                    f"/api/conversations/{worker.conversation}/events/search?{urlencode(query)}")
        items.extend(item for item in result.get("items") or [] if isinstance(item, dict))
        page = result.get("next_page_id")
        if not page:
            break
    return items


class Viewer:
    def __init__(self, view_dir: Path = VIEW_DIR):
        self.view_dir = view_dir
        self.events: dict[str, list[dict]] = {}
        self.seen: dict[str, set[str]] = {}
        self.conversation: dict[str, str] = {}
        self.status: dict[str, str] = {}

    def cycle(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        try:
            entries = view_registry.load(strict=True)
        except (OSError, ValueError) as exc:
            print(f"registry unreadable ({exc}); keeping the last view", file=sys.stderr)
            return
        (self.view_dir / "workers").mkdir(parents=True, exist_ok=True)
        for name in self._prune(now):
            entries.pop(name, None)
        running = None
        for name, entry in entries.items():
            if entry.get("stopped_at") or self.status.get(name) == "stopped":
                self._settle(name)
                continue
            worker = isolation.Worker(name, entry["endpoint"], entry["key"], entry["conversation"])
            try:
                self._poll(name, worker)
            except (OSError, RuntimeError, ValueError):
                if running is None:
                    try:
                        running = isolation.running_workers()
                    except (OSError, RuntimeError):
                        running = set(entries)  # Docker unknown: assume nothing stopped
                if name not in running:
                    self._settle(name)
                    try:
                        view_registry.stopped(name)
                    except OSError as exc:
                        print(f"could not mark {name} stopped ({exc})", file=sys.stderr)
                continue
            steps, hidden = view_events.publish(view_events.steps_from_events(self.events[name]),
                                                (entry.get("key"), entry.get("broker_token")))
            write_json(self.view_dir / "workers" / f"{name}.json",
                       {"container": name, "hidden_steps": hidden, "steps": steps})
        write_json(self.view_dir / "index.json",
                   {"generated_at": now.isoformat(timespec="seconds"), "workers": self._rows(entries)})

    def _settle(self, name: str) -> None:
        if self.status.get(name) not in TERMINAL:
            self.status[name] = "stopped"

    def _poll(self, name: str, worker: isolation.Worker) -> None:
        if self.conversation.get(name) != worker.conversation:
            self.conversation[name], self.events[name], self.seen[name] = worker.conversation, [], set()
        events, seen = self.events[name], self.seen[name]
        since = events[-1].get("timestamp") if events else None
        for event in fetch_events(worker, since):
            key = event.get("id") or json.dumps(event, sort_keys=True)
            if key not in seen:
                seen.add(key)
                events.append(event)
        if len(events) > EVENT_LIMIT:
            del events[:-EVENT_LIMIT]
            self.seen[name] = {event.get("id") or json.dumps(event, sort_keys=True) for event in events}
        self.status[name] = STATUSES.get(isolation.worker_status(worker).upper(), "running")

    def _rows(self, entries: dict[str, dict]) -> list[dict]:
        rows = []
        for name, entry in entries.items():
            events = self.events.get(name) or []
            usage = entry.get("broker_usage") or {}
            rows.append({
                "container": name, "repo": entry.get("repo"), "issue": entry.get("issue"),
                "title": entry.get("title"), "tier": entry.get("tier"), "attempt": entry.get("attempt"),
                "status": self.status.get(name, "stopped" if entry.get("stopped_at") else "running"),
                "started_at": entry.get("started_at"),
                "last_activity": view_events.utc(events[-1].get("timestamp") or "") if events
                                 else entry.get("started_at"),
                "tokens": (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)) if usage else None,
            })
        rows.sort(key=lambda row: row["started_at"] or "", reverse=True)
        return rows

    def _prune(self, now: datetime) -> list[str]:
        """Forget attempts that stopped over a day ago, before they reach the index."""
        gone = view_registry.prune(now - RETAIN)
        for name in gone:
            for store in (self.events, self.seen, self.conversation, self.status):
                store.pop(name, None)
            (self.view_dir / "workers" / f"{name}.json").unlink(missing_ok=True)
        return gone


def main() -> None:
    viewer = Viewer()
    while True:
        try:
            viewer.cycle()
        except Exception as exc:  # noqa: BLE001 - the page must outlive one bad cycle
            print(f"view cycle failed ({exc})", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest test_fleet_view -v`
Expected: 9 tests, `OK`.

- [ ] **Step 5: Checkpoint**

```bash
git add OpenHands/devhost/fleet/view.py OpenHands/devhost/test_fleet_view.py
# Commit only if the user has authorized commits:
git commit -m "feat: add fleet-view, which publishes worker activity for Canvas"
```

---

### Task 4: Scanner records workers for the view

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py` (import line 43; `start_isolated` ~938-975; `stop_and_revoke` ~990-1000; `dispatch` ~1166; `repair_retained_candidate` ~1607; `spawn_ci_fix` ~1698-1729; CI call site ~1941; `spawn` ~1833-1891)
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `view_registry.record(...)`, `view_registry.stopped(...)` (Task 1).
- Produces:
  - `start_isolated(..., on_worker=None, view=None)`, where `view` is `{"repo", "issue", "title", "bead", "attempt"}` or `None`
  - `spawn(..., on_worker=None, view=None)` and `spawn_ci_fix(..., on_worker=None, view=None)` pass it through
  - `record_view(worker, tier, broker_token, view) -> worker`
  - `note_view_stopped(container, usage) -> None`

- [ ] **Step 1: Point the scanner tests at a temporary registry**

The existing scanner tests call `start_isolated` and `stop_and_revoke`. Without this step they would write into the developer's real `~/agent-fleet/view`. At the top of `test_agent_fleet_scan.py`, directly after `sys.path.insert(...)` and before the module is loaded, add:

```python
import atexit
import shutil

# start_isolated and stop_and_revoke now write the fleet view registry; keep
# every test in this process away from the real ~/agent-fleet/view.
_VIEW_TMP = tempfile.mkdtemp(prefix="fleet-view-test-")
atexit.register(shutil.rmtree, _VIEW_TMP, True)
os.environ["FLEET_VIEW_REGISTRY"] = os.path.join(_VIEW_TMP, "registry.json")
```

- [ ] **Step 2: Write the failing tests**

Add to `class BrokerLaunchTests`:

```python
    VIEW = {"repo": "o/r", "issue": 4, "title": "t", "bead": "fleet-4", "attempt": "normal"}

    def test_launch_records_the_worker_for_the_fleet_view(self):
        with patch.object(scan.isolation, "start_worker", return_value=worker()), \
                patch.object(scan.view_registry, "record") as record:
            scan.start_isolated("/w", "prompt", "local", {}, 10, self.SETTINGS, view=self.VIEW)
        record.assert_called_once_with(worker(), tier="local", broker_token="", **self.VIEW)

    def test_frontier_launch_gives_the_view_its_token_for_redaction_only(self):
        with patch.object(scan.isolation, "new_worker_name", return_value="fleet-worker-0123456789abcdef"), \
                patch.object(scan.broker_client, "register", return_value="grant-token"), \
                patch.object(scan.isolation, "start_worker", return_value=worker()), \
                patch.object(scan.beads, "set_metadata") as metadata, \
                patch("builtins.print") as printed, \
                patch.object(scan.view_registry, "record") as record:
            scan.start_isolated("/w", "prompt", "claude", {}, 10, self.SETTINGS, view=self.VIEW)
        self.assertEqual(record.call_args.kwargs["broker_token"], "grant-token")
        self.assertNotIn("grant-token", str(metadata.call_args_list) + str(printed.call_args_list))

    def test_a_registry_failure_never_fails_the_launch(self):
        with patch.object(scan.isolation, "start_worker", return_value=worker()), \
                patch.object(scan.view_registry, "record", side_effect=OSError("disk full")), \
                patch("builtins.print"):
            self.assertEqual(scan.start_isolated("/w", "prompt", "local", {}, 10, self.SETTINGS,
                                                 view=self.VIEW), worker())

    def test_no_view_records_nothing(self):
        with patch.object(scan.isolation, "start_worker", return_value=worker()), \
                patch.object(scan.view_registry, "record") as record:
            scan.start_isolated("/w", "prompt", "local", {}, 10, self.SETTINGS)
        record.assert_not_called()
```

Add to `class BrokerStopTests`:

```python
    def test_stop_marks_the_view_stopped_with_usage(self):
        usage = {"input_tokens": 5, "output_tokens": 6, "requests": 2}
        with patch.object(scan.isolation, "stop_worker"), \
                patch.object(scan.broker_client, "revoke", return_value=usage), \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan.view_registry, "stopped") as stopped:
            scan.stop_and_revoke({"id": "fleet-1"}, worker())
        stopped.assert_called_once_with("fleet-test-worker", usage)

    def test_stop_with_the_broker_down_still_marks_the_view(self):
        with patch.object(scan.isolation, "stop_worker"), \
                patch.object(scan.broker_client, "revoke",
                             side_effect=scan.broker_client.BrokerUnavailable("no socket")), \
                patch.object(scan.view_registry, "stopped") as stopped, \
                patch("builtins.print"):
            scan.stop_and_revoke({"id": "fleet-1"}, worker())
        stopped.assert_called_once_with("fleet-test-worker", None)

    def test_a_view_failure_never_blocks_the_stop(self):
        with patch.object(scan.isolation, "stop_worker"), \
                patch.object(scan.broker_client, "revoke", return_value={}), \
                patch.object(scan.view_registry, "stopped", side_effect=OSError("disk full")), \
                patch("builtins.print"):
            scan.stop_and_revoke({"id": "fleet-1"}, worker())
```

Add to `class BrokerWiringTests`:

```python
    def test_spawn_passes_the_view_through(self):
        settings = {"verify_command": "true", "broker_budget": 1000, "broker_deadline_seconds": 60}
        view = {"repo": "o/r", "issue": 4, "title": "t", "bead": "fleet-4", "attempt": "normal"}
        with patch.object(scan, "project_settings", return_value=settings), \
                patch.object(scan, "beads_workspace", return_value=None), \
                patch.object(scan, "prepare_worker_workspace", return_value=(None, "base")), \
                patch.object(scan, "start_isolated", return_value=worker()) as start:
            scan.spawn("o/r", {"number": 4, "title": "t", "body": "b"}, "bot", "token", "key", False,
                       base="master", tier="local", used={}, view=view)
        self.assertEqual(start.call_args.kwargs["view"], view)

    def test_ci_fix_passes_the_view_through(self):
        settings = {"broker_budget": 1000, "broker_deadline_seconds": 60}
        view = {"repo": "o/r", "issue": 7, "title": "t", "bead": "fleet-7", "attempt": "ci"}
        with patch.object(scan, "project_settings", return_value=settings), \
                patch.object(scan, "prepare_worker_workspace", return_value=(None, "base")), \
                patch.object(scan, "start_isolated", return_value=worker()) as start:
            scan.spawn_ci_fix("o/r", pull(7), {"statuses": [{"state": "failure"}]}, "bot", "token",
                              "key", False, tier="local", view=view)
        self.assertEqual(start.call_args.kwargs["view"], view)

    def test_repair_launch_describes_itself_to_the_view(self):
        bead = self._repair_bead("local")
        bead["metadata"]["issue_title"] = "Storage"
        with patch.object(scan, "project_settings", return_value=self.SETTINGS), \
                patch.object(scan, "start_isolated", return_value=worker("repair-1")) as start, \
                patch.object(scan.beads, "set_metadata"):
            scan.repair_retained_candidate(bead, "token", "key")
        self.assertEqual(start.call_args.kwargs["view"], {
            "repo": "o/r", "issue": 9, "title": "Storage", "bead": "fleet-repair", "attempt": "repair"})
```

Add to `class DispatchTests`:

```python
    def test_dispatch_describes_the_launch_to_the_view(self):
        with patch.object(scan.beads, "ready_claim", side_effect=[self._bead(1), None]), \
                patch.object(scan.beads, "set_metadata"), \
                patch.object(scan, "gitea", return_value={"number": 1, "title": "Storage", "body": ""}), \
                patch.object(scan, "project_settings", return_value={"integration_branch": "integration"}), \
                patch.object(scan, "canvas"), \
                patch.object(scan, "spawn", return_value=(worker("conv-1"), "/w", "base")) as spawn:
            scan.dispatch("token", "key", "bot", max_spawn=1, dry_run=False)
        self.assertEqual(spawn.call_args.kwargs["view"], {
            "repo": "o/r", "issue": 1, "title": "Storage", "bead": "fleet-1", "attempt": "normal"})
```

If `dispatch` needs more patches than `test_claims_and_spawns_until_the_cap_is_reached` uses (compare the two), copy that test's patch list exactly and add only the `spawn` assertion.

- [ ] **Step 3: Run the tests to verify they fail**

Run: `python3 -m unittest test_agent_fleet_scan -v 2>&1 | tail -15`
Expected: the new tests FAIL (`AttributeError: ... has no attribute 'view_registry'`, or `unexpected keyword argument 'view'`). All existing tests still pass.

- [ ] **Step 4: Implement the wiring**

Import (line 43):

```python
from fleet import beads, broker_client, isolation, merge, project, recovery, subscription, sync, usage, view_registry
```

Add the two helpers directly above `start_isolated`:

```python
def record_view(worker, tier, broker_token, view):
    """Tell the Canvas fleet view about a launched worker; never fails a launch.

    The broker token goes to the controller-only registry so fleet-view can
    redact it from anything the worker prints; it never reaches Canvas.
    """
    if view is not None:
        try:
            view_registry.record(worker, tier=tier, broker_token=broker_token, **view)
        except Exception as exc:  # noqa: BLE001 - visibility must not block a scan
            print(f"  fleet view: could not record {worker.container} ({exc})", file=sys.stderr)
    return worker


def note_view_stopped(container, usage):
    try:
        view_registry.stopped(container, usage)
    except Exception as exc:  # noqa: BLE001 - visibility must not block a stop
        print(f"  fleet view: could not mark {container} stopped ({exc})", file=sys.stderr)
```

Replace `start_isolated`. Its signature and docstring gain `view`, and each launch returns through `record_view`:

```python
def start_isolated(workdir, prompt, tier, used, max_iterations, settings, on_launch=None,
                   on_worker=None, view=None):
    """Launch one worker, minting a broker grant first for subscription tiers.

    No grant, no launch: a broker that is down or logged out fails the frontier
    attempt closed. A failed launch revokes its grant immediately.

    *on_launch* runs once the grant exists and just before the worker starts,
    so durable bookkeeping (an attempt counter, a crash-window phase) is never
    spent on a launch the broker refused.

    *on_worker* receives a subscription worker's container name just before
    *on_launch*, so a crash after `docker run` still leaves the name of the
    container holding the grant on record for recovery to stop and revoke.

    *view* (repo, issue, title, bead, attempt) describes the attempt to the
    Canvas fleet view; ``None`` launches without recording it.
    """
    body = isolated_worker_payload(prompt, tier, used, max_iterations)
    if tier not in usage.PROVIDERS:
        if on_launch:
            on_launch()
        return record_view(isolation.start_worker(workdir, body), tier, "", view)
    name = isolation.new_worker_name()
    token = broker_client.register(name, tier, settings["broker_budget"],
                                   settings["broker_deadline_seconds"])
    try:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        worker = isolation.start_worker(workdir, body, name=name,
                                        env=broker_client.worker_env(tier, token))
    except BaseException as exc:
        try:
            broker_client.revoke(name)
        except (broker_client.BrokerUnavailable, RuntimeError):
            pass
        # A failed `docker run` renders its argv, which carries the token.
        if token in str(exc):
            raise RuntimeError(str(exc).replace(token, "[redacted]")) from None
        raise
    return record_view(worker, tier, token, view)
```

Replace `stop_and_revoke`:

```python
def stop_and_revoke(bead, worker):
    """Stop a worker and end its broker grant, recording what it spent."""
    isolation.stop_worker(worker.container)
    try:
        spent = broker_client.revoke(worker.container)
    except (broker_client.BrokerUnavailable, RuntimeError) as exc:
        # A down broker holds no grants; its usage record stays on disk.
        print(f"  broker: could not revoke {worker.container} ({exc})", file=sys.stderr)
        spent = None
    note_view_stopped(worker.container, spent or None)
    if bead is not None and spent and spent.get("requests"):
        beads.set_metadata(bead["id"], broker_usage=spent)
```

`spawn`: add `view=None` to the signature (`on_worker=None, view=None):`) and pass it on the final launch:

```python
    return (start_isolated(workdir, prompt, resolved_tier, used, 100, settings, on_worker=on_worker,
                           view=view),
            workdir, starting_sha)
```

`spawn_ci_fix`: add `view=None` after `on_worker=None` in the signature, and:

```python
    return (start_isolated(workdir, prompt, resolved_tier, used, CI_FIX_MAX_ITERATIONS, settings,
                           on_launch=on_launch, on_worker=on_worker, view=view),
            workdir, starting_sha)
```

`dispatch`: add `view=` to the `spawn(...)` call:

```python
            worker, workspace, starting_sha = spawn(
                repo, issue, bot, token, key, False, base=settings["integration_branch"],
                tier=current_tier(bead), used=used,
                on_worker=lambda name, bead_id=bead["id"]: beads.set_metadata(
                    bead_id, worker_container=name),
                view={"repo": repo, "issue": number, "title": issue.get("title", ""),
                      "bead": bead["id"], "attempt": "normal"})
```

CI call site (reconcile loop, `spawn_ci_fix(...)` ~line 1941):

```python
                spawned_fix = spawn_ci_fix(repo, pr, status, bot, token, key, dry_run,
                                           tier=tier, attempt=attempts + 1, used=used,
                                           on_launch=record, on_worker=name_worker,
                                           view=None if dry_run else {
                                               "repo": repo, "issue": issue_number,
                                               "title": metadata.get("issue_title", ""),
                                               "bead": bead["id"], "attempt": "ci"})
```

`repair_retained_candidate`:

```python
        worker = start_isolated(workspace, prompt, tier, used, 40, settings, on_launch=preparing,
                                on_worker=names.append,
                                view={"repo": metadata["repo"], "issue": metadata["issue"],
                                      "title": metadata.get("issue_title", ""),
                                      "bead": bead["id"], "attempt": "repair"})
```

- [ ] **Step 5: Run the scanner tests and the full suite**

Run: `python3 -m unittest test_agent_fleet_scan -v 2>&1 | tail -5`
Expected: `OK`, including the new tests.
Run: `python3 -m unittest discover -p 'test_*.py' 2>&1 | tail -3`
Expected: `OK`, with the Task 0 count plus the new tests.
Run: `ls ~/agent-fleet/view 2>&1`
Expected: no such directory (the tests did not touch the real home).

- [ ] **Step 6: Checkpoint**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
# Commit only if the user has authorized commits:
git commit -m "feat: record launched and stopped workers for the Canvas fleet view"
```

---

### Task 5: The Canvas Fleet extension

**Files:**
- Create: `OpenHands/devhost/canvas-extension/fleet/canvas-extension.json`
- Create: `OpenHands/devhost/canvas-extension/fleet/index.js`
- Test: `OpenHands/devhost/test_fleet_canvas_extension.py`

**Interfaces:**
- Consumes: `index.json` and `workers/<container>.json` (Task 3 formats), read via `host.agentServer.request({ path: "/api/file/download?path=..." })`. Canvas host contract as proven by the spike: `activate(host)`, `host.registerPage(id, ({ container }) => cleanup)`.
- Produces: the Canvas page "Fleet" at `/canvas/extensions/fleet/fleet`.

- [ ] **Step 1: Write the failing tests**

```python
"""The Canvas Fleet extension package: manifest contract and read-only rendering."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

PACKAGE = Path(__file__).parent / "canvas-extension" / "fleet"
KEBAB = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class ExtensionTests(unittest.TestCase):
    def manifest(self):
        return json.loads((PACKAGE / "canvas-extension.json").read_text())

    def test_manifest_matches_the_canvas_contract(self):
        manifest = self.manifest()
        self.assertEqual(manifest["schema_version"], 1)
        self.assertEqual(manifest["name"], "fleet")
        self.assertTrue(KEBAB.fullmatch(manifest["name"]))
        self.assertTrue((PACKAGE / manifest["entrypoint"]).is_file())
        (page,) = manifest["contributes"]["pages"]
        self.assertEqual((page["id"], page["path"]), ("fleet", "/fleet"))

    def test_page_renders_text_only_and_writes_nothing(self):
        source = (PACKAGE / "index.js").read_text()
        self.assertIn('registerPage("fleet"', source)
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                          'method: "POST"', 'method: "PATCH"', 'method: "DELETE"', "/api/conversations"):
            self.assertNotIn(forbidden, source)

    def test_bundle_is_valid_javascript(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "index.mjs"
            shutil.copy(PACKAGE / "index.js", copy)
            result = subprocess.run([node, "--check", str(copy)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest test_fleet_canvas_extension -v`
Expected: FAIL with `FileNotFoundError` on `canvas-extension.json`.

- [ ] **Step 3: Write the manifest**

`canvas-extension/fleet/canvas-extension.json`:

```json
{
  "schema_version": 1,
  "name": "fleet",
  "display_name": "Fleet",
  "version": "1.0.0",
  "description": "Read-only view of what each fleet worker is doing",
  "entrypoint": "index.js",
  "contributes": {
    "pages": [{"id": "fleet", "title": "Fleet", "path": "/fleet"}]
  }
}
```

- [ ] **Step 4: Write the page**

`canvas-extension/fleet/index.js`:

```js
// Canvas Fleet page: a read-only view of fleet workers.
//
// fleet-view on the host writes redacted JSON under /projects/.fleet-view; this
// page only reads it through Canvas's own file API. It has no controls that
// write anything, and it renders every worker-derived string with textContent,
// never as HTML, because a worker controls what its commands print.

const VIEW = "/projects/.fleet-view";
const POLL_MS = 3000;
const STALE_SECONDS = 15;
const CONTAINER = /^fleet-[a-z0-9-]+$/;
const LABELS = {
  task: ["task", "#7aa2f7"],
  command: ["$", "#9ece6a"],
  file: ["file", "#e0af68"],
  message: ["note", "#a9b1d6"],
  plan: ["plan", "#bb9af7"],
  error: ["error", "#f7768e"],
  finish: ["done", "#73daca"],
};

function el(tag, style, text) {
  const node = document.createElement(tag);
  if (style) node.style.cssText = style;
  if (text !== undefined) node.textContent = text;
  return node;
}

function parse(response) {
  // The host helper returned the body text in the spike; accept a parsed body
  // or a {data} wrapper too, so a helper change does not blank the page.
  const body = response && typeof response === "object" && "data" in response ? response.data : response;
  return typeof body === "string" ? JSON.parse(body) : body;
}

async function readJson(host, name) {
  const path = `/api/file/download?path=${encodeURIComponent(`${VIEW}/${name}`)}`;
  return parse(await host.agentServer.request({ path }));
}

function ago(iso) {
  const seconds = (Date.now() - Date.parse(iso)) / 1000;
  if (!Number.isFinite(seconds)) return "?";
  if (seconds < 90) return `${Math.max(0, Math.round(seconds))}s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)}m`;
  return `${Math.round(seconds / 3600)}h`;
}

function clock(iso) {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleTimeString([], { hour12: false });
}

export function activate(host) {
  return host.registerPage("fleet", ({ container }) => {
    const root = el("section", "display:flex;height:100%;min-height:0;color:var(--oh-text-primary,#ddd);" +
      "background:var(--oh-color-base,#111);font:13px/1.45 system-ui,sans-serif;");
    const list = el("div", "width:440px;flex:none;overflow:auto;border-right:1px solid #333;");
    const pane = el("div", "flex:1;min-width:0;display:flex;flex-direction:column;");
    const banner = el("div", "display:none;padding:6px 12px;background:#4a3a00;color:#ffd666;");
    const heading = el("div", "padding:10px 12px;border-bottom:1px solid #333;font-weight:600;", "Fleet");
    const stream = el("div", "flex:1;overflow:auto;padding:8px 12px;font-family:ui-monospace,monospace;");
    pane.append(banner, heading, stream);
    root.append(list, pane);
    container.append(root);

    let workers = [];
    let selected = null;
    let shown = "";
    let stopped = false;
    let timer = null;
    const expanded = new Set();

    function warn(text) {
      banner.textContent = text;
      banner.style.display = text ? "block" : "none";
    }

    function select(name) {
      selected = name;
      shown = "";
      expanded.clear();
      stream.replaceChildren();
      renderList();
      refreshWorker();
    }

    function renderList() {
      list.replaceChildren();
      if (!workers.length) {
        list.append(el("div", "padding:12px;opacity:.7;", "No fleet workers in the last 24 hours."));
      }
      for (const w of workers) {
        const row = el("div", "padding:8px 12px;border-bottom:1px solid #2a2a2a;cursor:pointer;" +
          (w.container === selected ? "background:#26324a;" : ""));
        const tokens = w.tokens == null ? "—" : Number(w.tokens).toLocaleString();
        row.append(
          el("div", "font-weight:600;", `${w.repo}#${w.issue} ${w.title || ""}`),
          el("div", "opacity:.75;", [w.tier, w.attempt, w.status, `started ${ago(w.started_at)} ago`,
            `active ${ago(w.last_activity)} ago`, `tokens ${tokens}`].join(" · ")),
        );
        row.addEventListener("click", () => select(w.container));
        list.append(row);
      }
      const current = workers.find((w) => w.container === selected);
      heading.textContent = current
        ? `${current.repo}#${current.issue} ${current.title || ""} · ${current.tier} · ${current.status}`
        : "Fleet";
    }

    function renderWorker(data) {
      const text = JSON.stringify(data);
      if (text === shown) return;
      shown = text;
      const follow = stream.scrollTop + stream.clientHeight >= stream.scrollHeight - 24;
      stream.replaceChildren();
      const hidden = Number(data.hidden_steps) || 0;
      if (hidden) stream.append(el("div", "opacity:.6;padding-bottom:6px;", `${hidden} earlier steps hidden`));
      if (!data.steps.length) stream.append(el("div", "opacity:.6;", "No steps yet."));
      data.steps.forEach((step, i) => {
        const key = String(hidden + i);
        const [label, color] = LABELS[step.type] || [String(step.type), "#a9b1d6"];
        const line = el("div", "display:flex;gap:8px;padding:2px 0;" + (step.detail ? "cursor:pointer;" : ""));
        line.append(
          el("span", "opacity:.5;flex:none;", clock(step.time)),
          el("span", `color:${color};flex:none;width:3.5em;`, label),
          el("span", "white-space:pre-wrap;word-break:break-word;", step.summary),
        );
        stream.append(line);
        if (step.detail) {
          const detail = el("pre", "margin:2px 0 8px 5em;padding:8px;background:#1b1b1b;" +
            "white-space:pre-wrap;word-break:break-word;", step.detail);
          detail.style.display = expanded.has(key) ? "block" : "none";
          line.addEventListener("click", () => {
            if (expanded.has(key)) expanded.delete(key);
            else expanded.add(key);
            detail.style.display = expanded.has(key) ? "block" : "none";
          });
          stream.append(detail);
        }
      });
      if (follow) stream.scrollTop = stream.scrollHeight;
    }

    async function refreshWorker() {
      if (!selected || !CONTAINER.test(selected)) return;
      try {
        renderWorker(await readJson(host, `workers/${selected}.json`));
      } catch {
        // A worker that stopped before fleet-view saw any event has no file.
        renderWorker({ hidden_steps: 0, steps: [] });
      }
    }

    async function tick() {
      try {
        const index = await readJson(host, "index.json");
        workers = (Array.isArray(index.workers) ? index.workers : []).filter((w) => CONTAINER.test(w.container));
        if (!workers.some((w) => w.container === selected)) {
          selected = workers.length ? workers[0].container : null;
          shown = "";
          expanded.clear();
        }
        renderList();
        const age = (Date.now() - Date.parse(index.generated_at)) / 1000;
        warn(age > STALE_SECONDS ? `View data ${Math.round(age)} s old: fleet-view may be down.` : "");
        await refreshWorker();
      } catch (error) {
        warn(`Fleet view unavailable: ${error && error.message ? error.message : error}`);
      } finally {
        if (!stopped) timer = setTimeout(tick, POLL_MS);
      }
    }

    tick();
    return () => {
      stopped = true;
      clearTimeout(timer);
      root.remove();
    };
  });
}
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m unittest test_fleet_canvas_extension -v`
Expected: 3 tests, `OK` (or 2 OK plus 1 skip if `node` is missing; it is installed on the laptop).

- [ ] **Step 6: Checkpoint**

```bash
git add OpenHands/devhost/canvas-extension OpenHands/devhost/test_fleet_canvas_extension.py
# Commit only if the user has authorized commits:
git commit -m "feat: add the read-only Fleet page for Canvas"
```

---

### Task 6: Service unit and deploy

**Files:**
- Create: `OpenHands/devhost/fleet-view.service`
- Modify: `OpenHands/devhost/deploy.sh` (insert before the scan-timer block that starts `# Keep the host timer and the mounted scanner in lockstep.`)
- Test: `OpenHands/devhost/test_deploy.py`

**Interfaces:**
- Consumes: `python3 -m fleet.view` (Task 3); `canvas-extension/fleet` (Task 5). `fleet/view*.py` ship automatically, because `deploy.sh` already stages every `fleet/*.py`.
- Produces: `fleet-view.service` running on devhost; Canvas extension `fleet` installed and enabled.

- [ ] **Step 1: Write the failing tests**

Add to `class DeployTests`:

```python
    def test_fleet_view_dirs_then_service_then_extension(self):
        _, log = self.deploy()
        dirs = self.index(log, "agent-fleet/view")
        service = self.index(log, "restart fleet-view.service")
        install = self.index(log, "canvas-extensions/install")
        self.assertIn("-m 0700", log[dirs])
        self.assertIn(".fleet-view", log[dirs])
        self.assertLess(self.index(log, "enable --now fleet-broker.service"), service)
        self.assertLess(dirs, service)
        self.assertLess(service, install)
        self.assertIn("installed/fleet", log[install])

    def test_extension_install_keeps_the_canvas_key_off_command_lines(self):
        _, log = self.deploy()
        line = log[self.index(log, "canvas-extensions/install")]
        # The key reaches curl on stdin (-H @-), read inside the remote shell.
        self.assertIn("-H @-", line)
        self.assertIn('printf "X-Session-API-Key: %s', line)
        self.assertIn("rm -rf /tmp/fleet-extension", line)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest test_deploy -v 2>&1 | tail -8`
Expected: the two new tests FAIL with `StopIteration` (needle not found).

- [ ] **Step 3: Write the unit**

`fleet-view.service`:

```ini
[Unit]
Description=Fleet view (read-only worker activity for the Canvas Fleet page)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/agent-fleet/controller
Environment=FLEET_VIEW_DIR=%h/openhands/projects/.fleet-view
ExecStart=/usr/bin/python3 -u -m fleet.view
Restart=on-failure
RestartSec=5
# View files must be world-readable for Canvas; the registry sets its own 0600.
UMask=0022
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
```

- [ ] **Step 4: Add the deploy steps**

Insert into `deploy.sh`, directly before `# Keep the host timer and the mounted scanner in lockstep.`:

```bash
# The Canvas Fleet page. fleet-view writes where Canvas already mounts
# /projects; its registry holds worker keys, so that directory is
# controller-only. fleet-view keeps nothing a restart loses, so it is simply
# restarted on every deploy.
ssh "$HOST" "sudo install -d -o \$(id -u) -g \$(id -g) -m 0700 \$HOME/agent-fleet/view \
  && sudo install -d -o \$(id -u) -g \$(id -g) -m 0755 \$HOME/openhands/projects/.fleet-view"
scp "$SRC/fleet-view.service" "$HOST:/tmp/fleet-view.service"
ssh "$HOST" "install -m 0644 /tmp/fleet-view.service \$HOME/.config/systemd/user/fleet-view.service \
  && rm -f /tmp/fleet-view.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable fleet-view.service \
  && systemctl --user restart fleet-view.service"
# Canvas installs extensions only from a path it can read, and the controller
# cannot write Canvas's ~/.openhands, so the package goes in through the
# container. The session key is piped to curl, never put on a command line.
tar -C "$SRC/canvas-extension" -cf - fleet | ssh "$HOST" "docker exec -i openhands-agent-canvas \
  sh -c 'rm -rf /tmp/fleet-extension && mkdir -p /tmp/fleet-extension && tar -C /tmp/fleet-extension -xf -'"
ssh "$HOST" 'header() { printf "X-Session-API-Key: %s\n" "$(docker exec openhands-agent-canvas cat /home/openhands/.openhands/agent-canvas/api-key.txt)"; } \
  && header | curl -fsS -o /dev/null -H @- -H "Content-Type: application/json" -X POST \
       -d "{\"source\":\"/tmp/fleet-extension/fleet\",\"force\":true}" http://127.0.0.1:8000/api/canvas-extensions/install \
  && header | curl -fsS -o /dev/null -H @- -H "Content-Type: application/json" -X PATCH \
       -d "{\"enabled\":true}" http://127.0.0.1:8000/api/canvas-extensions/installed/fleet \
  && docker exec openhands-agent-canvas rm -rf /tmp/fleet-extension'
echo "fleet view deployed"
```

- [ ] **Step 5: Run the deploy tests and the full suite**

Run: `python3 -m unittest test_deploy -v 2>&1 | tail -4`
Expected: `OK`.
Run: `bash -n deploy.sh && python3 -m unittest discover -p 'test_*.py' 2>&1 | tail -3`
Expected: no syntax error; `OK`.

- [ ] **Step 6: Checkpoint**

```bash
git add OpenHands/devhost/fleet-view.service OpenHands/devhost/deploy.sh OpenHands/devhost/test_deploy.py
# Commit only if the user has authorized commits:
git commit -m "feat: deploy fleet-view and the Canvas Fleet page"
```

---

### Task 7: Deploy and prove it live

**Files:** none (a Playwright script in the session scratchpad, not the repo)

- [ ] **Step 1: Ask the user before deploying**

Deploying restarts `fleet-view`, reinstalls the Canvas extension, and redeploys scanner source to devhost. Confirm with the user first. Also check `ssh yalt@192.168.1.154 'docker ps --filter name=fleet-worker- -q'`. The broker is restarted only when its files changed; this plan changes none.

- [ ] **Step 2: Deploy**

Run (repo root): `bash OpenHands/devhost/deploy.sh`
Expected: ends with `fleet view deployed` then `deploy OK`; `broker unchanged; not restarted`.

- [ ] **Step 3: Check the service and files**

Run:
```bash
ssh yalt@192.168.1.154 'systemctl --user is-active fleet-view.service; journalctl --user -u fleet-view.service -n 20 -o cat; stat -c "%a %n" ~/agent-fleet/view ~/openhands/projects/.fleet-view; cat ~/openhands/projects/.fleet-view/index.json | head -c 600'
```
Expected: `active`; no tracebacks; `700` and `755`; an `index.json` with a recent `generated_at`. Workers launched before this deploy are not in the registry, so the list may be empty until the next launch. That is expected.

- [ ] **Step 4: Get a live worker onto the page**

Wait for the next scan to launch a worker (timer every 15 minutes; Allstotle #1 is re-running on the local tier). Or ask the user whether to trigger a scan now with `ssh yalt@192.168.1.154 systemctl --user start agent-fleet-scan.service`. Then confirm: `ssh yalt@192.168.1.154 'python3 -c "import json;print(list(json.load(open(\"/home/user/openhands/projects/.fleet-view/index.json\"))[\"workers\"])[:1])"'`.

- [ ] **Step 5: Playwright check**

In the scratchpad (the `node_modules/playwright` symlinks from the spike are already there), write `fleet-check.mjs`:

```js
import { chromium } from 'playwright';
import { execSync } from 'node:child_process';
const b = await chromium.launch({ executablePath: '/usr/bin/chromium-browser' });
const p = await b.newPage({ viewport: { width: 1400, height: 900 } });
await p.addInitScript(() => localStorage.setItem('openhands-onboarded', '1'));
await p.goto('http://192.168.1.154:8000/', { waitUntil: 'networkidle' });
await p.getByText('Fleet', { exact: true }).first().click();
await p.waitForTimeout(4000);
const first = await p.innerText('body');
await p.waitForTimeout(20000);
const second = await p.innerText('body');
await p.screenshot({ path: 'fleet.png' });
const registry = execSync("ssh yalt@192.168.1.154 cat agent-fleet/view/registry.json").toString();
const secrets = Object.values(JSON.parse(registry)).flatMap((e) => [e.key, e.broker_token, e.endpoint]).filter(Boolean);
console.log('url', p.url());
console.log('has worker row', /tier|local|claude|codex/.test(first));
console.log('stream grew', second.length > first.length);
console.log('leaked', secrets.filter((s) => second.includes(s)).length);
await b.close();
```

Run: `node fleet-check.mjs`
Expected: url ends `/canvas/extensions/fleet/fleet`; `has worker row true`; `stream grew true` while the worker is active; `leaked 0`. Read `fleet.png` to confirm the layout. If the worker was idle for those 20 seconds, `stream grew` may be false. Rerun while it is working rather than treating that as a failure.

- [ ] **Step 6: Record the outcome**

```bash
bd update lads-mcj --notes="Fleet page live on devhost Canvas: fleet-view.service + extension 'fleet'. Proven: <paste Step 5 output>."
bd close lads-mcj
```

Report the files changed, test counts, the live check result, and the still-open `lads-jug` (the old Canvas automation still appears in the sidebar) to the user. Propose the commit and PR commands; don't run them without approval.
