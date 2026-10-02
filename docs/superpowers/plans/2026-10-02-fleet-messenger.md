# Fleet Messenger Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `fleet-messenger`, a messaging-style app on devhost where each agent is a contact, direct tasks start immediately and run unattended to a merged pull request into `integration`, and ticket work from the scanner is visible read-only.

**Architecture:** A Python standard-library service in the controller source tree (`OpenHands/devhost/messenger/`) with a SQLite store, an engine thread that drives direct tasks through their states, a poller thread that caches worker events, and an HTTP server with login and server-sent events. Worker launch code moves from the scanner into `fleet/launch.py` so both processes share one launch contract. A React/Vite frontend (`OpenHands/devhost/messenger-ui/`) renders events with components lifted from `OpenHands/OpenHands`.

**Tech Stack:** Python 3 standard library (`sqlite3`, `http.server`, `hashlib.scrypt`, `threading`, `unittest`); existing `fleet.*` modules; React 19, TypeScript, Vite, Tailwind 4 for the UI; Playwright for one UI check.

**Spec:** `docs/superpowers/specs/2026-10-02-fleet-messenger-design.md`

## Global Constraints

- Backend uses the Python standard library only, like the rest of the controller. No pip dependencies.
- Tests use `unittest` and live beside the code as `OpenHands/devhost/test_messenger_*.py`. Run from `OpenHands/devhost`: `python3 -m unittest test_messenger_<name> -v`. The full suite is `python3 -m unittest discover -q` (397 tests passed at the start of this plan).
- Direct-task worker containers are named `fleet-direct-<16 hex>`. The scanner only ever lists `^fleet-worker-`, so it never sees them.
- Direct-task branches are `direct/<thread-id>` for the first attempt series and `direct/<thread-id>-<n>` for follow-up `n` (n ≥ 2). Pull requests target the repository's `integration_branch` from `.fleet.json` (default `integration`).
- The messenger never writes Beads. Its state lives in `~/.local/state/fleet-messenger/messenger.db`.
- Config file: `~/.config/agent-fleet/messenger.json`. Gitea token file: `~/.config/agent-fleet/gitea-token` (never print or log it).
- Worker keys, endpoints, and broker tokens never appear in any HTTP response.
- Assumptions file: `.fleet-assumptions.md` at the repository root of the candidate.
- At most one automatic retry per thread (`retries_used` ≤ 1). CI red, a merge conflict, or no checks after 30 minutes makes the thread `stalled`; none of these retry automatically.
- Messages are capped at 8,000 characters.
- No fallback between providers or tiers, ever.
- Git: commits are allowed on the feature branch only. No push, merge, or deploy without asking the user. Task 13 and Task 14 each need the user's explicit go-ahead.

## Review Focus

1. **Messenger restarts mid-publication.** A thread in `publishing` must resume without discarding the candidate or force-pushing. Pinned in Task 8 (`test_resume_publishing_after_push_opens_pr_without_repushing`).
2. **The scanner merges a direct PR first.** It merges every green bot PR into `integration`. The engine must read an already-merged PR as `merged`, not as an error. Pinned in Task 8 (`test_pull_merged_elsewhere_counts_as_merged`).
3. **A message arrives while the thread is publishing or awaiting CI.** It must not be lost, and it must not be sent to a stopped worker. It is held and becomes a follow-up after the merge. Pinned in Task 8 (`test_message_during_awaiting_ci_becomes_follow_up_after_merge`).
4. **Broker or Docker unavailable during launch.** The thread must go back to `queued` with the reason, and no grant may be left behind. Pinned in Task 6 (`test_launch_failure_requeues_and_revokes`).
5. **Worker-authored text in the PR body.** `.fleet-assumptions.md` is worker-controlled. It must be capped and cannot remove the controller's own PR text. Pinned in Task 7 (`test_assumptions_are_capped_and_quoted`).

---

## File Structure

```
OpenHands/devhost/
  fleet/launch.py              # shared worker launch/stop contract (moved from scanner)
  fleet/isolation.py           # + running_containers(prefix)
  messenger/__init__.py
  messenger/__main__.py        # `python3 -m messenger` — starts engine, poller, server
  messenger/config.py          # messenger.json load/validate, password hashing
  messenger/passwd.py          # `python3 -m messenger.passwd` — writes the hash
  messenger/store.py           # SQLite schema and queries
  messenger/gitea.py           # small Gitea client (token header, PRs, statuses, merge)
  messenger/capacity.py        # provider usage cache and admission
  messenger/prompts.py         # DIRECT_PROMPT
  messenger/engine.py          # direct-thread state machine
  messenger/worker_events.py   # event fetch (moved from fleet/view.py) and poller
  messenger/tickets.py         # ticket threads from fleet/view_registry
  messenger/server.py          # HTTP API, auth, SSE, static files
  fleet-messenger.service
  test_fleet_launch.py
  test_messenger_config.py
  test_messenger_store.py
  test_messenger_gitea.py
  test_messenger_capacity.py
  test_messenger_engine_launch.py
  test_messenger_engine_publish.py
  test_messenger_engine_ci.py
  test_messenger_worker_events.py
  test_messenger_tickets.py
  test_messenger_server.py
  messenger-ui/                # React app (Task 11–12)
    scripts/harvest.py         # copies pinned OpenHands renderers + import closure
    src/...
```

---

### Task 0: Branch and baseline

**Files:** none changed.

- [ ] **Step 1: Create the feature branch from the deployed snapshot**

```bash
cd /data/projects/Projects/Tech/Homelab/LocalAIDevStack
git switch wip/deployed-2026-09-29
git add docs/superpowers/specs/2026-10-02-fleet-messenger-design.md docs/superpowers/plans/2026-10-02-fleet-messenger.md
git commit -m "docs: amend the Fleet Messenger design and add its plan"
git switch -c feat/fleet-messenger
```

- [ ] **Step 2: Record the baseline**

Run: `cd OpenHands/devhost && python3 -m unittest discover -q 2>&1 | tail -3`
Expected: `Ran 397 tests` … `OK`

---

### Task 1: Shared launch contract (`fleet/launch.py`)

Move the isolated launch path out of the scanner so the messenger can use it. Scanner behavior must not change; the scanner keeps its native-Canvas branch and its `record_view` call, and delegates the isolated path.

**Files:**
- Create: `OpenHands/devhost/fleet/launch.py`
- Modify: `OpenHands/devhost/agent-fleet-scan.py` (constants `MODEL`, `LLM_BASE_URL` at lines 59 and 69; `isolated_worker_payload` at ~1159; `start_isolated` at ~1194; `stop_and_revoke` at ~1271; `agent_settings` at ~2610)
- Modify: `OpenHands/devhost/fleet/isolation.py` (`running_workers` at ~241)
- Modify: `OpenHands/devhost/deploy.sh` (the `docker ps -q --filter name=^fleet-worker-` guard)
- Test: `OpenHands/devhost/test_fleet_launch.py`

**Interfaces:**
- Produces:
  - `launch.MODEL: str`, `launch.LLM_BASE_URL: str`
  - `launch.agent_settings(tier: str, used: dict | None = None) -> dict`
  - `launch.worker_payload(prompt: str, tier: str, used: dict | None, max_iterations: int) -> dict` (raises `RuntimeError` for `"frontier"`)
  - `launch.start(workdir: str, prompt: str, tier: str, *, used: dict | None, max_iterations: int, settings: dict, name: str, on_worker=None, on_launch=None) -> tuple[isolation.Worker, str]` returns the worker and its broker token (`""` for local). `tier` is `"local"`, `"claude"`, or `"codex"`.
  - `launch.stop_and_revoke(container: str) -> dict | None` stops the container, revokes the grant, returns broker usage or `None`; re-raises a stop failure after revoking.
  - `isolation.running_containers(prefix: str) -> set[str]`; `isolation.running_workers()` becomes `running_containers("fleet-worker-")`.
  - `isolation.new_direct_name() -> str` returns `fleet-direct-<16 hex>`.

- [ ] **Step 1: Write the failing tests**

```python
"""The launch contract shared by the scanner and the messenger."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import isolation, launch


class LaunchTests(unittest.TestCase):
    def test_local_payload_uses_headroom_model(self):
        payload = launch.worker_payload("do it", "local", None, 100)
        self.assertEqual(payload["max_iterations"], 100)
        self.assertEqual(payload["agent_settings"]["llm"]["model"], launch.MODEL)
        self.assertEqual(payload["initial_message"]["content"][0]["text"], "do it")

    def test_frontier_must_be_resolved_first(self):
        with self.assertRaises(RuntimeError):
            launch.worker_payload("x", "frontier", None, 10)

    def test_local_start_mints_no_grant(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c")
        with patch("fleet.isolation.start_worker", return_value=worker) as start, \
             patch("fleet.broker_client.register") as register:
            got, token = launch.start("/w", "p", "local", used=None, max_iterations=5,
                                      settings={}, name=worker.container)
        register.assert_not_called()
        self.assertEqual((got, token), (worker, ""))
        self.assertEqual(start.call_args.kwargs["name"], worker.container)

    def test_claude_start_passes_broker_env_and_returns_token(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c")
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="tok") as register, \
             patch("fleet.isolation.start_worker", return_value=worker) as start:
            got, token = launch.start("/w", "p", "claude", used={}, max_iterations=5,
                                      settings=settings, name=worker.container)
        register.assert_called_once_with(worker.container, "claude", 10, 60)
        self.assertEqual(start.call_args.kwargs["env"]["ANTHROPIC_AUTH_TOKEN"], "tok")
        self.assertEqual(token, "tok")

    def test_failed_start_revokes_and_redacts_token(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        with patch("fleet.broker_client.register", return_value="secret-tok"), \
             patch("fleet.broker_client.revoke") as revoke, \
             patch("fleet.isolation.start_worker", side_effect=RuntimeError("argv secret-tok")):
            with self.assertRaises(RuntimeError) as caught:
                launch.start("/w", "p", "codex", used={}, max_iterations=5,
                             settings=settings, name="fleet-direct-0123456789abcdef")
        revoke.assert_called_once_with("fleet-direct-0123456789abcdef")
        self.assertNotIn("secret-tok", str(caught.exception))

    def test_stop_and_revoke_revokes_even_when_stop_fails(self):
        with patch("fleet.isolation.stop_worker", side_effect=RuntimeError("stuck")), \
             patch("fleet.broker_client.revoke", return_value={"requests": 1}) as revoke:
            with self.assertRaises(RuntimeError):
                launch.stop_and_revoke("fleet-direct-0123456789abcdef")
        revoke.assert_called_once()

    def test_direct_names_are_invisible_to_the_scanner_listing(self):
        name = isolation.new_direct_name()
        self.assertRegex(name, r"^fleet-direct-[0-9a-f]{16}$")
        with patch("fleet.isolation._run") as run:
            run.return_value.stdout = ""
            isolation.running_workers()
        self.assertIn("name=^fleet-worker-", run.call_args.args[0])
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_fleet_launch -v`
Expected: `ModuleNotFoundError: No module named 'fleet.launch'` (or `ImportError`).

- [ ] **Step 3: Implement**

`fleet/isolation.py` — replace `running_workers` and add `new_direct_name`:

```python
def new_direct_name() -> str:
    """Name a messenger-owned worker; the scanner never lists this prefix."""
    return _name("direct")


def running_containers(prefix: str) -> set[str]:
    """Names of running containers starting with *prefix*, or none if Docker fails.

    A Docker failure must never abort a caller, so it is reported on one line
    and treated as "none seen": the caller then stops nothing.
    """
    try:
        result = _run(["ps", "--filter", f"name=^{prefix}", "--format", "{{.Names}}"])
    except (OSError, subprocess.SubprocessError) as exc:
        detail = (str(exc).splitlines() or [exc.__class__.__name__])[0]
        print(f"  docker: could not list running containers ({detail})", file=sys.stderr)
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def running_workers() -> set[str]:
    """Names of every running scanner-owned worker container."""
    return running_containers("fleet-worker-")
```

`fleet/launch.py`:

```python
"""One launch contract for fleet workers, shared by the scanner and the messenger.

A frontier worker never holds a credential: it gets a per-worker broker grant
that is revoked whenever the worker stops. A failed launch revokes its grant
immediately and never lets the grant token escape in an error message.
"""

from __future__ import annotations

import os
import sys

from fleet import broker_client, isolation, usage

MODEL = "openai/hf.co/ggml-org/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF:Q4_0"
LLM_BASE_URL = "http://172.17.0.1:8787/v1"


def agent_settings(tier, used=None):
    """The agent configuration for a tier.

    ACP shapes taken from ~/.openhands/agent-profiles/claude-fleet.json and
    codex-fleet.json, verified 2026-09-11. `frontier` resolves here rather than
    at claim time, so the choice reflects the window as it is at launch. An
    unrecognised tier, or a frontier tier with no capacity left, falls back to
    the local model rather than to a paid one: neither a typo in .fleet.json nor
    a spent subscription should cost money.
    """
    # MOVE the body of agent_settings from agent-fleet-scan.py (lines ~2611-2641)
    # here verbatim. It references MODEL and LLM_BASE_URL defined above.


def worker_payload(prompt, tier, used, max_iterations):
    """Build the request accepted by a disposable worker."""
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    return {
        "max_iterations": max_iterations,
        "agent_settings": agent_settings(tier, used),
        "initial_message": {"role": "user", "content": [{"type": "text", "text": prompt}], "run": False},
    }


def start(workdir, prompt, tier, *, used, max_iterations, settings, name,
          on_worker=None, on_launch=None):
    """Launch one isolated worker; return it with its broker token ("" for local)."""
    body = worker_payload(prompt, tier, used, max_iterations)
    if tier not in usage.PROVIDERS:
        if on_worker:
            on_worker(name)
        if on_launch:
            on_launch()
        return isolation.start_worker(workdir, body, name=name), ""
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
    return worker, token


def stop_and_revoke(container):
    """Stop a worker and end its broker grant; return what it spent, if known."""
    stop_error = None
    try:
        isolation.stop_worker(container)
    except RuntimeError as exc:
        stop_error = exc  # Revoke the grant, but never import an unquiesced checkout.
    spent = None
    try:
        spent = broker_client.revoke(container)
    except (broker_client.BrokerUnavailable, RuntimeError) as exc:
        print(f"  broker: could not revoke {container} ({exc})", file=sys.stderr)
    if stop_error:
        raise stop_error
    return spent or None
```

The comment inside `agent_settings` is an instruction to the implementer, not code to keep: paste the existing body there and delete the comment.

`agent-fleet-scan.py`:
- Delete the `MODEL` and `LLM_BASE_URL` assignments and add `from fleet.launch import LLM_BASE_URL, MODEL, agent_settings` next to the existing `from fleet import ...` line. Keep `HEADROOM_OPENAI_BASE = os.environ.get("HEADROOM_OPENAI_BASE_URL", LLM_BASE_URL)` working by placing the import above it.
- Delete the scanner's `agent_settings` function.
- Replace `isolated_worker_payload`'s body with `return launch.worker_payload(prompt, tier, used, max_iterations)` (add `launch` to the `from fleet import ...` list).
- In `start_isolated`, keep the native branch and `record_view` exactly as they are. Replace the two isolated launch paths with:

```python
    if not native:
        name = isolation.new_worker_name()
        worker, token = launch.start(workdir, prompt, tier, used=used,
                                     max_iterations=max_iterations, settings=settings,
                                     name=name, on_worker=on_worker, on_launch=on_launch)
        return record_view(worker, tier, token, view)
```

- In `stop_and_revoke(bead, worker)`, keep the native `stop_worker` dispatch for `native_canvas` containers. For isolated containers call `spent = launch.stop_and_revoke(worker.container)`, then keep `note_view_stopped(...)` and the `beads.set_metadata(..., broker_usage=spent)` lines.

`deploy.sh`: change `docker ps -q --filter name=^fleet-worker-` to `docker ps -q --filter name=^fleet-worker- --filter name=^fleet-direct-` (two `name` filters are OR-ed by Docker), so a broker restart is also deferred while direct workers hold grants.

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_fleet_launch -v && python3 -m unittest discover -q 2>&1 | tail -3`
Expected: the 7 new tests pass; full suite `OK` with 404 tests. If a scanner test fails because it patched a function that moved, patch the same name on `fleet.launch` instead; do not change asserted behavior.

- [ ] **Step 5: Commit**

```bash
git add fleet/launch.py fleet/isolation.py agent-fleet-scan.py deploy.sh test_fleet_launch.py
git commit -m "refactor: share the worker launch contract through fleet.launch"
```

---

### Task 2: Messenger config and password

**Files:**
- Create: `OpenHands/devhost/messenger/__init__.py` (empty), `messenger/config.py`, `messenger/passwd.py`
- Test: `OpenHands/devhost/test_messenger_config.py`

**Interfaces:**
- Produces:
  - `config.Contact(id: str, name: str, tier: str, provider: str | None, modes: tuple[str, ...])` (frozen dataclass)
  - `config.Config(contacts: tuple[Contact, ...], repos: tuple[str, ...], password_scrypt: str, max_direct_workers: int)` with `contact(id) -> Contact | None`
  - `config.load(path: Path | None = None) -> Config` raises `config.ConfigError` on any invalid field. Default path: `$FLEET_MESSENGER_CONFIG` or `~/.config/agent-fleet/messenger.json`.
  - `config.hash_password(password: str) -> str` returns `"<salt-hex>:<hash-hex>"`
  - `config.check_password(stored: str, password: str) -> bool` (constant-time)

- [ ] **Step 1: Write the failing tests**

```python
"""Messenger configuration: contacts, allowlist, and the login hash."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import config

GOOD = {
    "contacts": [
        {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
        {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
    ],
    "repos": ["yalt/agent-integration-lab"],
    "password_scrypt": "",
    "max_direct_workers": 2,
}


def write(data):
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(data, handle)
    handle.close()
    return Path(handle.name)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.good = json.loads(json.dumps(GOOD))
        self.good["password_scrypt"] = config.hash_password("pw")

    def test_loads_valid_config(self):
        loaded = config.load(write(self.good))
        self.assertEqual(loaded.contact("claude").provider, "claude")
        self.assertEqual(loaded.contact("local").modes, ("tickets", "direct"))
        self.assertIsNone(loaded.contact("nobody"))
        self.assertEqual(loaded.repos, ("yalt/agent-integration-lab",))

    def test_rejects_bad_fields(self):
        cases = [
            ("duplicate id", lambda d: d["contacts"].append(dict(d["contacts"][0]))),
            ("unknown tier", lambda d: d["contacts"][0].update(tier="gpu")),
            ("unknown provider", lambda d: d["contacts"][1].update(provider="gemini")),
            ("provider on local", lambda d: d["contacts"][0].update(provider="claude")),
            ("unknown mode", lambda d: d["contacts"][0].update(modes=["chat"])),
            ("bad repo", lambda d: d.update(repos=["not a repo"])),
            ("bad workers", lambda d: d.update(max_direct_workers=0)),
            ("missing hash", lambda d: d.update(password_scrypt="")),
        ]
        for label, mutate in cases:
            with self.subTest(label):
                data = json.loads(json.dumps(self.good))
                mutate(data)
                with self.assertRaises(config.ConfigError):
                    config.load(write(data))

    def test_password_round_trip(self):
        stored = config.hash_password("correct horse")
        self.assertTrue(config.check_password(stored, "correct horse"))
        self.assertFalse(config.check_password(stored, "wrong"))
        self.assertFalse(config.check_password("garbage", "x"))
        self.assertNotEqual(stored, config.hash_password("correct horse"))  # salted
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_config -v`
Expected: `ModuleNotFoundError: No module named 'messenger'`

- [ ] **Step 3: Implement**

`messenger/config.py`:

```python
"""Messenger configuration: who the contacts are, which repos they may touch,
and the owner's login hash. Hand-edited; any invalid field refuses startup."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

TIERS = {"local", "frontier"}
PROVIDERS = {"claude", "codex"}
MODES = {"tickets", "direct"}
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Contact:
    id: str
    name: str
    tier: str
    provider: str | None
    modes: tuple[str, ...]


@dataclass(frozen=True)
class Config:
    contacts: tuple[Contact, ...]
    repos: tuple[str, ...]
    password_scrypt: str
    max_direct_workers: int

    def contact(self, contact_id):
        return next((c for c in self.contacts if c.id == contact_id), None)


def default_path() -> Path:
    return Path(os.environ.get("FLEET_MESSENGER_CONFIG")
                or Path.home() / ".config/agent-fleet/messenger.json")


def _contact(raw) -> Contact:
    if not isinstance(raw, dict):
        raise ConfigError("contact must be an object")
    cid, name, tier = raw.get("id"), raw.get("name"), raw.get("tier")
    provider, modes = raw.get("provider"), raw.get("modes")
    if not (isinstance(cid, str) and re.fullmatch(r"[a-z0-9-]+", cid)):
        raise ConfigError(f"bad contact id: {cid!r}")
    if not (isinstance(name, str) and name.strip()):
        raise ConfigError(f"contact {cid}: name required")
    if tier not in TIERS:
        raise ConfigError(f"contact {cid}: unknown tier {tier!r}")
    if provider is not None and (provider not in PROVIDERS or tier != "frontier"):
        raise ConfigError(f"contact {cid}: provider {provider!r} needs tier frontier")
    if (not isinstance(modes, list) or not modes or any(m not in MODES for m in modes)
            or len(set(modes)) != len(modes)):
        raise ConfigError(f"contact {cid}: modes must be a non-empty subset of {sorted(MODES)}")
    return Contact(cid, name.strip(), tier, provider, tuple(modes))


def load(path: Path | None = None) -> Config:
    path = path or default_path()
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be an object")
    contacts = tuple(_contact(c) for c in raw.get("contacts") or [])
    if not contacts:
        raise ConfigError("at least one contact is required")
    ids = [c.id for c in contacts]
    if len(set(ids)) != len(ids):
        raise ConfigError("duplicate contact id")
    repos = raw.get("repos")
    if not isinstance(repos, list) or any(not isinstance(r, str) or not REPO.match(r) for r in repos):
        raise ConfigError("repos must be a list of owner/name")
    workers = raw.get("max_direct_workers", 2)
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        raise ConfigError("max_direct_workers must be a positive integer")
    stored = raw.get("password_scrypt")
    if not (isinstance(stored, str) and ":" in stored):
        raise ConfigError("password_scrypt missing; run: python3 -m messenger.passwd")
    return Config(contacts, tuple(repos), stored, workers)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"{salt.hex()}:{digest.hex()}"


def check_password(stored: str, password: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        expected = bytes.fromhex(digest_hex)
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), **SCRYPT)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)
```

`messenger/passwd.py`:

```python
"""Set the owner's password: python3 -m messenger.passwd"""

from __future__ import annotations

import getpass
import json

from messenger import config


def main() -> None:
    path = config.default_path()
    data = json.loads(path.read_text())
    first = getpass.getpass("New messenger password: ")
    if not first or first != getpass.getpass("Repeat: "):
        raise SystemExit("passwords empty or different; nothing changed")
    data["password_scrypt"] = config.hash_password(first)
    path.write_text(json.dumps(data, indent=2) + "\n")
    path.chmod(0o600)
    print(f"updated {path}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_config -v`
Expected: 3 tests pass (8 subtests in the rejection test).

- [ ] **Step 5: Commit**

```bash
git add messenger/__init__.py messenger/config.py messenger/passwd.py test_messenger_config.py
git commit -m "feat: add messenger configuration and owner password"
```

---

### Task 3: Messenger store (SQLite)

**Files:**
- Create: `OpenHands/devhost/messenger/store.py`
- Test: `OpenHands/devhost/test_messenger_store.py`

**Interfaces:**
- Produces (`Store(path: Path)`; every method opens its own connection, so the store is safe across threads; rows are returned as `dict`):
  - `create_direct(contact: str, repo: str, instruction: str) -> str` returns a new thread id `d-<12 hex>` in state `queued`
  - `upsert_ticket(thread_id: str, *, contact_tier: str, repo: str, title: str, issue: int, container: str, started_at: str, stopped_at: str | None) -> None`
  - `thread(thread_id) -> dict | None`
  - `threads_for(contact_id: str, ticket_tiers: set[str]) -> list[dict]` direct threads of that contact plus ticket threads whose tier is in `ticket_tiers`, newest `updated_at` first
  - `open_direct() -> list[dict]` direct threads not in `{"merged", "stalled", "failed"}`, oldest first
  - `set_state(thread_id, state: str, reason: str = "", **fields) -> None` (fields: `retries_used`, `pr_number`, `pr_url`, `followups`)
  - `new_attempt(thread_id: str, branch: str, workspace: str, provider: str) -> int` returns attempt id
  - `attempt(attempt_id) -> dict | None`; `current_attempt(thread_id) -> dict | None` (highest id)
  - `update_attempt(attempt_id, **fields) -> None` (fields: `container, endpoint, key, conversation, starting_sha, stage, commit_sha, status, detail, finished_at`)
  - `live_containers() -> set[str]` containers of attempts with `finished_at IS NULL` and a non-empty container
  - `add_message(thread_id, text: str) -> int`; `pending_messages(thread_id) -> list[dict]`; `mark_delivered(message_id, attempt_id: int) -> None`; `messages(thread_id) -> list[dict]`
  - `add_events(thread_id, events: list[dict]) -> int` inserts events keyed by `(thread_id, event["id"])`, ignoring duplicates and events without a string `id`; returns how many were new
  - `events(thread_id, after: int = 0, limit: int = 500) -> list[dict]` each `{"seq": int, "event": dict}` ordered by `seq`
  - `last_event_timestamp(thread_id) -> str | None`
  - `changes_since(seq: int) -> list[dict]` threads whose `version` is greater than `seq` (for SSE); every write to a thread row bumps a global `version` counter
  - Thread dict keys: `id, kind ("direct"|"ticket"), contact, tier, repo, instruction, title, issue, state, reason, retries_used, followups, pr_number, pr_url, created_at, updated_at, version`

- [ ] **Step 1: Write the failing tests**

```python
"""Messenger SQLite store."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")

    def tearDown(self):
        self.dir.cleanup()

    def test_direct_thread_lifecycle(self):
        tid = self.store.create_direct("claude", "yalt/lab", "add a flag")
        self.assertRegex(tid, r"^d-[0-9a-f]{12}$")
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        self.assertEqual([t["id"] for t in self.store.open_direct()], [tid])
        self.store.set_state(tid, "merged", pr_number=4)
        self.assertEqual(self.store.thread(tid)["pr_number"], 4)
        self.assertEqual(self.store.open_direct(), [])

    def test_attempts_and_live_containers(self):
        tid = self.store.create_direct("local", "yalt/lab", "x")
        aid = self.store.new_attempt(tid, f"direct/{tid}", "/w", "local")
        self.store.update_attempt(aid, container="fleet-direct-a", key="k")
        self.assertEqual(self.store.live_containers(), {"fleet-direct-a"})
        self.assertEqual(self.store.current_attempt(tid)["id"], aid)
        self.store.update_attempt(aid, finished_at="now")
        self.assertEqual(self.store.live_containers(), set())

    def test_messages_pending_until_delivered(self):
        tid = self.store.create_direct("local", "yalt/lab", "x")
        mid = self.store.add_message(tid, "use pytest")
        self.assertEqual([m["text"] for m in self.store.pending_messages(tid)], ["use pytest"])
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.mark_delivered(mid, aid)
        self.assertEqual(self.store.pending_messages(tid), [])
        self.assertEqual(len(self.store.messages(tid)), 1)

    def test_events_are_deduplicated_and_ordered(self):
        tid = self.store.create_direct("local", "yalt/lab", "x")
        new = self.store.add_events(tid, [{"id": "a", "timestamp": "t1"}, {"id": "b", "timestamp": "t2"},
                                          {"no": "id"}])
        self.assertEqual(new, 2)
        self.assertEqual(self.store.add_events(tid, [{"id": "b", "timestamp": "t2"}]), 0)
        rows = self.store.events(tid)
        self.assertEqual([r["event"]["id"] for r in rows], ["a", "b"])
        self.assertEqual([r["event"]["id"] for r in self.store.events(tid, after=rows[0]["seq"])], ["b"])
        self.assertEqual(self.store.last_event_timestamp(tid), "t2")

    def test_threads_for_contact_mixes_direct_and_tickets(self):
        tid = self.store.create_direct("local", "yalt/lab", "x")
        self.store.upsert_ticket("t-fleet-worker-1", contact_tier="local", repo="yalt/lab", title="Fix",
                                 issue=3, container="fleet-worker-1", started_at="s", stopped_at=None)
        self.store.upsert_ticket("t-fleet-worker-2", contact_tier="frontier", repo="yalt/lab", title="F2",
                                 issue=4, container="fleet-worker-2", started_at="s", stopped_at=None)
        ids = {t["id"] for t in self.store.threads_for("local", {"local"})}
        self.assertEqual(ids, {tid, "t-fleet-worker-1"})
        ticket = self.store.thread("t-fleet-worker-1")
        self.assertEqual((ticket["kind"], ticket["state"]), ("ticket", "running"))
        self.store.upsert_ticket("t-fleet-worker-1", contact_tier="local", repo="yalt/lab", title="Fix",
                                 issue=3, container="fleet-worker-1", started_at="s", stopped_at="e")
        self.assertEqual(self.store.thread("t-fleet-worker-1")["state"], "finished")

    def test_changes_since_tracks_versions(self):
        tid = self.store.create_direct("local", "yalt/lab", "x")
        mark = self.store.thread(tid)["version"]
        self.assertEqual(self.store.changes_since(mark), [])
        self.store.set_state(tid, "starting")
        self.assertEqual([t["id"] for t in self.store.changes_since(mark)], [tid])
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_store -v`
Expected: `ModuleNotFoundError: No module named 'messenger.store'`

- [ ] **Step 3: Implement**

```python
"""The messenger's own state: direct threads, attempts, messages, cached events.

Kept out of Beads on purpose: Beads is embedded Dolt, and a second writer
contends with the scanner. Every method opens its own short connection, so
the engine, poller, and HTTP threads never share one.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

FINAL = {"merged", "stalled", "failed"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
INSERT OR IGNORE INTO meta VALUES ('version', 0);
CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, tier TEXT, repo TEXT NOT NULL,
  instruction TEXT, title TEXT, issue INTEGER, container TEXT,
  state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', retries_used INTEGER NOT NULL DEFAULT 0,
  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, branch TEXT NOT NULL,
  workspace TEXT NOT NULL, provider TEXT NOT NULL, container TEXT NOT NULL DEFAULT '',
  endpoint TEXT NOT NULL DEFAULT '', key TEXT NOT NULL DEFAULT '', conversation TEXT NOT NULL DEFAULT '',
  starting_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  finished_at TEXT);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, text TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt_id INTEGER);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, event_id TEXT NOT NULL,
  timestamp TEXT, body TEXT NOT NULL, UNIQUE (thread_id, event_id));
CREATE INDEX IF NOT EXISTS events_thread ON events (thread_id, seq);
"""
ATTEMPT_FIELDS = {"container", "endpoint", "key", "conversation", "starting_sha", "stage",
                  "commit_sha", "status", "detail", "finished_at"}
THREAD_FIELDS = {"retries_used", "pr_number", "pr_url", "followups"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
        self.path.chmod(0o600)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

    def _bump(self, db) -> int:
        db.execute("UPDATE meta SET v = v + 1 WHERE k = 'version'")
        return db.execute("SELECT v FROM meta WHERE k = 'version'").fetchone()[0]

    def _rows(self, sql, args=()):
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def create_direct(self, contact, repo, instruction):
        tid = f"d-{secrets.token_hex(6)}"
        with closing(self._connect()) as db, db:
            v, at = self._bump(db), now()
            db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, created_at,"
                       " updated_at, version) VALUES (?, 'direct', ?, ?, ?, 'queued', ?, ?, ?)",
                       (tid, contact, repo, instruction, at, at, v))
        return tid

    def upsert_ticket(self, thread_id, *, contact_tier, repo, title, issue, container,
                      started_at, stopped_at):
        state = "finished" if stopped_at else "running"
        with closing(self._connect()) as db, db:
            current = db.execute("SELECT state FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if current and current["state"] == state:
                return
            v = self._bump(db)
            db.execute("INSERT INTO threads (id, kind, tier, repo, title, issue, container, state,"
                       " created_at, updated_at, version) VALUES (?, 'ticket', ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                       " ON CONFLICT(id) DO UPDATE SET state = excluded.state,"
                       " updated_at = excluded.updated_at, version = excluded.version",
                       (thread_id, contact_tier, repo, title, issue, container, state,
                        started_at, stopped_at or started_at, v))

    def thread(self, thread_id):
        rows = self._rows("SELECT * FROM threads WHERE id = ?", (thread_id,))
        return rows[0] if rows else None

    def threads_for(self, contact_id, ticket_tiers):
        tiers = sorted(ticket_tiers)
        marks = ",".join("?" for _ in tiers) or "NULL"
        return self._rows(f"SELECT * FROM threads WHERE (kind = 'direct' AND contact = ?)"
                          f" OR (kind = 'ticket' AND tier IN ({marks}))"
                          f" ORDER BY updated_at DESC, id", (contact_id, *tiers))

    def open_direct(self):
        return self._rows("SELECT * FROM threads WHERE kind = 'direct' AND state NOT IN"
                          " ('merged', 'stalled', 'failed') ORDER BY created_at, id")

    def set_state(self, thread_id, state, reason="", **fields):
        unknown = set(fields) - THREAD_FIELDS
        if unknown:
            raise ValueError(f"unknown thread fields: {sorted(unknown)}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            v = self._bump(db)
            db.execute(f"UPDATE threads SET state = ?, reason = ?, updated_at = ?, version = ?"
                       f"{', ' + sets if sets else ''} WHERE id = ?",
                       (state, reason, now(), v, *fields.values(), thread_id))

    def new_attempt(self, thread_id, branch, workspace, provider):
        with closing(self._connect()) as db, db:
            cur = db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at)"
                             " VALUES (?, ?, ?, ?, ?)", (thread_id, branch, workspace, provider, now()))
            return cur.lastrowid

    def attempt(self, attempt_id):
        rows = self._rows("SELECT * FROM attempts WHERE id = ?", (attempt_id,))
        return rows[0] if rows else None

    def current_attempt(self, thread_id):
        rows = self._rows("SELECT * FROM attempts WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                          (thread_id,))
        return rows[0] if rows else None

    def update_attempt(self, attempt_id, **fields):
        unknown = set(fields) - ATTEMPT_FIELDS
        if unknown:
            raise ValueError(f"unknown attempt fields: {sorted(unknown)}")
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            db.execute(f"UPDATE attempts SET {sets} WHERE id = ?", (*fields.values(), attempt_id))

    def live_containers(self):
        return {r["container"] for r in self._rows(
            "SELECT container FROM attempts WHERE finished_at IS NULL AND container != ''")}

    def add_message(self, thread_id, text):
        with closing(self._connect()) as db, db:
            cur = db.execute("INSERT INTO messages (thread_id, text, created_at) VALUES (?, ?, ?)",
                             (thread_id, text, now()))
            v = self._bump(db)
            db.execute("UPDATE threads SET updated_at = ?, version = ? WHERE id = ?", (now(), v, thread_id))
            return cur.lastrowid

    def pending_messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? AND attempt_id IS NULL ORDER BY id",
                          (thread_id,))

    def mark_delivered(self, message_id, attempt_id):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE messages SET attempt_id = ? WHERE id = ?", (attempt_id, message_id))

    def messages(self, thread_id):
        return self._rows("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (thread_id,))

    def add_events(self, thread_id, events):
        added = 0
        with closing(self._connect()) as db, db:
            for event in events:
                if not isinstance(event, dict) or not isinstance(event.get("id"), str):
                    continue
                cur = db.execute("INSERT OR IGNORE INTO events (thread_id, event_id, timestamp, body)"
                                 " VALUES (?, ?, ?, ?)",
                                 (thread_id, event["id"], event.get("timestamp"), json.dumps(event)))
                added += cur.rowcount
            if added:
                v = self._bump(db)
                db.execute("UPDATE threads SET version = ? WHERE id = ?", (v, thread_id))
        return added

    def events(self, thread_id, after=0, limit=500):
        return [{"seq": r["seq"], "event": json.loads(r["body"])} for r in self._rows(
            "SELECT seq, body FROM events WHERE thread_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (thread_id, after, limit))]

    def last_event_timestamp(self, thread_id):
        rows = self._rows("SELECT MAX(timestamp) AS t FROM events WHERE thread_id = ?", (thread_id,))
        return rows[0]["t"] if rows else None

    def changes_since(self, seq):
        return self._rows("SELECT * FROM threads WHERE version > ? ORDER BY version", (seq,))
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_store -v`
Expected: 6 tests pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/store.py test_messenger_store.py
git commit -m "feat: add the messenger's SQLite store"
```

---

### Task 4: Gitea client and capacity

**Files:**
- Create: `OpenHands/devhost/messenger/gitea.py`, `OpenHands/devhost/messenger/capacity.py`
- Test: `OpenHands/devhost/test_messenger_gitea.py`, `OpenHands/devhost/test_messenger_capacity.py`

**Interfaces:**
- Produces:
  - `gitea.Client(base: str, token: str)` with:
    - `request(path, method="GET", payload=None)` → parsed JSON or `None`; raises `gitea.GiteaError(status: int, detail: str)`; the token never appears in the message
    - `bot_login() -> str`
    - `can_write(repo) -> bool` (`permissions.push` of `GET /repos/{repo}`; `False` on 404)
    - `fetch_file(repo, path) -> str | None` (default branch, base64 decoded)
    - `settings(repo) -> dict` (`fleet.project.config(repo, lambda p: self.fetch_file(repo, p))`)
    - `ensure_branch(repo, branch) -> None` (create from default branch if missing)
    - `open_pull(repo, *, head, base, title, body) -> dict` (returns the PR; if one is already open for `head`→`base`, returns it instead of creating)
    - `pull(repo, number) -> dict`
    - `check_state(repo, sha) -> str` (`fleet.merge.check_state` of `GET /repos/{repo}/commits/{sha}/status` → `"green"|"red"|"pending"|"none"`)
    - `merge(repo, number) -> None` (`POST /repos/{repo}/pulls/{n}/merge` with `{"Do": "merge"}`)
    - `clone_url(repo) -> str` (`https://<host>/<repo>.git`, same as scanner `repo_url`)
  - `capacity.Capacity(status=broker_client.status, ttl=60.0, clock=time.monotonic)` with `decide(contact: config.Contact) -> tuple[str | None, str]` returning `(resolved_provider_or_"local", "")` when admitted or `(None, reason)` when not. Usage is fetched at most once per `ttl` seconds.

- [ ] **Step 1: Write the failing tests**

`test_messenger_gitea.py`:

```python
"""Small Gitea client used by the messenger."""

from __future__ import annotations

import base64
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from messenger import gitea


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def reply(obj):
    return Resp(json.dumps(obj).encode())


class GiteaTests(unittest.TestCase):
    def setUp(self):
        self.client = gitea.Client("https://git.example", "SECRET")

    def test_sends_token_header(self):
        with patch("urllib.request.urlopen", return_value=reply({"login": "bot"})) as opened:
            self.assertEqual(self.client.bot_login(), "bot")
        req = opened.call_args.args[0]
        self.assertEqual(req.get_header("Authorization"), "token SECRET")
        self.assertEqual(req.full_url, "https://git.example/api/v1/user")

    def test_errors_never_carry_the_token(self):
        err = urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"boom SECRET"))
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(gitea.GiteaError) as caught:
                self.client.request("/user")
        self.assertEqual(caught.exception.status, 500)
        self.assertNotIn("SECRET", str(caught.exception))

    def test_fetch_file_decodes_and_tolerates_absence(self):
        content = base64.b64encode(b'{"tier": "local"}').decode()
        with patch("urllib.request.urlopen", return_value=reply({"encoding": "base64", "content": content})):
            self.assertEqual(self.client.fetch_file("o/r", ".fleet.json"), '{"tier": "local"}')
        err = urllib.error.HTTPError("u", 404, "x", {}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=err):
            self.assertIsNone(self.client.fetch_file("o/r", ".fleet.json"))

    def test_open_pull_reuses_an_open_one(self):
        existing = [{"number": 7, "head": {"ref": "direct/d-1"}, "base": {"ref": "integration"}}]
        with patch.object(self.client, "request", return_value=existing) as req:
            got = self.client.open_pull("o/r", head="direct/d-1", base="integration", title="t", body="b")
        self.assertEqual(got["number"], 7)
        self.assertEqual(req.call_count, 1)  # no POST

    def test_check_state_uses_fail_closed_merge_gate(self):
        with patch.object(self.client, "request", return_value={"statuses": []}):
            self.assertEqual(self.client.check_state("o/r", "abc"), "none")
        with patch.object(self.client, "request", return_value={"statuses": [{"status": "success"}]}):
            self.assertEqual(self.client.check_state("o/r", "abc"), "green")

    def test_can_write_reads_push_permission(self):
        with patch.object(self.client, "request", return_value={"permissions": {"push": True}}):
            self.assertTrue(self.client.can_write("o/r"))
        with patch.object(self.client, "request", side_effect=gitea.GiteaError(404, "nope")):
            self.assertFalse(self.client.can_write("o/r"))
```

`test_messenger_capacity.py`:

```python
"""Direct-task admission against subscription usage."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from messenger import capacity
from messenger.config import Contact

LOW = {"state": "ok", "window": {"five_hour": 10, "seven_day": 10}}
HIGH = {"state": "ok", "window": {"five_hour": 92, "seven_day": 40}}


def contact(tier, provider=None):
    return Contact("c", "C", tier, provider, ("direct",))


class CapacityTests(unittest.TestCase):
    def test_local_needs_no_usage(self):
        cap = capacity.Capacity(status=lambda: (_ for _ in ()).throw(AssertionError("no call")))
        self.assertEqual(cap.decide(contact("local")), ("local", ""))

    def test_pinned_provider_waits_instead_of_switching(self):
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": LOW})
        provider, reason = cap.decide(contact("frontier", "claude"))
        self.assertIsNone(provider)
        self.assertIn("claude", reason)
        self.assertIn("92", reason)

    def test_umbrella_picks_available_provider(self):
        cap = capacity.Capacity(status=lambda: {"claude": HIGH, "codex": LOW})
        self.assertEqual(cap.decide(contact("frontier")), ("codex", ""))

    def test_broker_down_means_no_frontier_capacity(self):
        def down():
            raise capacity.broker_client.BrokerUnavailable("gone")
        provider, reason = capacity.Capacity(status=down).decide(contact("frontier"))
        self.assertIsNone(provider)
        self.assertIn("broker", reason)

    def test_usage_is_cached_for_ttl(self):
        calls, t = [], [0.0]
        cap = capacity.Capacity(status=lambda: calls.append(1) or {"claude": LOW, "codex": LOW},
                                ttl=60, clock=lambda: t[0])
        cap.decide(contact("frontier"))
        cap.decide(contact("frontier"))
        t[0] = 61
        cap.decide(contact("frontier"))
        self.assertEqual(len(calls), 2)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_gitea test_messenger_capacity -v`
Expected: `ImportError` for both modules.

- [ ] **Step 3: Implement**

`messenger/gitea.py`:

```python
"""The messenger's Gitea client. The token is sent only as a header and is
scrubbed from every error message."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request

from fleet import merge, project


class GiteaError(RuntimeError):
    def __init__(self, status, detail):
        super().__init__(f"Gitea {status}: {detail}")
        self.status = status


class Client:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def request(self, path, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(f"{self.base}/api/v1{path}", data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"token {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300].replace(self.token, "[redacted]")
            raise GiteaError(exc.code, f"{method} {path}: {detail}") from None
        except urllib.error.URLError as exc:
            raise GiteaError(0, f"{method} {path}: {exc.reason}") from None

    def bot_login(self):
        return self.request("/user")["login"]

    def can_write(self, repo):
        try:
            found = self.request(f"/repos/{repo}") or {}
        except GiteaError:
            return False
        return bool((found.get("permissions") or {}).get("push"))

    def fetch_file(self, repo, path):
        try:
            found = self.request(f"/repos/{repo}/contents/{path}")
        except GiteaError as exc:
            if exc.status == 404:
                return None
            raise
        if not found or found.get("encoding") != "base64":
            return None
        return base64.b64decode(found["content"]).decode()

    def settings(self, repo):
        return project.config(repo, lambda path: self.fetch_file(repo, path))

    def ensure_branch(self, repo, branch):
        try:
            self.request(f"/repos/{repo}/branches/{branch}")
            return
        except GiteaError as exc:
            if exc.status != 404:
                raise
        default = self.request(f"/repos/{repo}")["default_branch"]
        self.request(f"/repos/{repo}/branches", "POST",
                     {"new_branch_name": branch, "old_branch_name": default})

    def open_pull(self, repo, *, head, base, title, body):
        for pull in self.request(f"/repos/{repo}/pulls?state=open&limit=50") or []:
            if ((pull.get("head") or {}).get("ref") == head
                    and (pull.get("base") or {}).get("ref") == base):
                return pull
        return self.request(f"/repos/{repo}/pulls", "POST",
                            {"title": title, "body": body, "head": head, "base": base})

    def pull(self, repo, number):
        return self.request(f"/repos/{repo}/pulls/{number}")

    def check_state(self, repo, sha):
        status = self.request(f"/repos/{repo}/commits/{sha}/status") or {}
        return merge.check_state(status.get("statuses") or [])

    def merge(self, repo, number):
        self.request(f"/repos/{repo}/pulls/{number}/merge", "POST", {"Do": "merge"})

    def clone_url(self, repo):
        return f"https://{self.base.split('//', 1)[1]}/{repo}.git"
```

`messenger/capacity.py`:

```python
"""Whether a contact may start a direct task now, and on which provider.

A pinned contact waits for its own provider; it never switches. The umbrella
Frontier contact takes whichever provider has room. Usage polling is slow
(it calls the vendors), so it is cached.
"""

from __future__ import annotations

import time

from fleet import broker_client, usage


class Capacity:
    def __init__(self, status=broker_client.status, ttl=60.0, clock=time.monotonic):
        self._status, self._ttl, self._clock = status, ttl, clock
        self._cached, self._at, self._error = None, None, ""

    def _usage(self):
        if self._at is not None and self._clock() - self._at < self._ttl:
            return self._cached, self._error
        try:
            providers = self._status()
            self._cached = {name: (providers.get(name) or {}).get("window")
                            if (providers.get(name) or {}).get("state") == "ok" else None
                            for name in usage.PROVIDERS}
            self._error = ""
        except (broker_client.BrokerUnavailable, RuntimeError) as exc:
            self._cached, self._error = {name: None for name in usage.PROVIDERS}, f"broker unavailable ({exc})"
        self._at = self._clock()
        return self._cached, self._error

    def decide(self, contact):
        if contact.tier == "local":
            return "local", ""
        used, error = self._usage()
        if error:
            return None, error
        if contact.provider:
            window = used.get(contact.provider)
            if usage.available(contact.provider, window):
                return contact.provider, ""
            if not window:
                return None, f"{contact.provider} usage unknown (needs login?)"
            return None, (f"{contact.provider} at 5h {window['five_hour']:.0f}% / "
                          f"7d {window['seven_day']:.0f}% (gate {usage.THRESHOLD:.0f}%)")
        chosen = usage.choose_provider(used)
        return (chosen, "") if chosen else (None, "no frontier provider under the usage gate")
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_gitea test_messenger_capacity -v`
Expected: 11 tests pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/gitea.py messenger/capacity.py test_messenger_gitea.py test_messenger_capacity.py
git commit -m "feat: add the messenger's Gitea client and capacity gate"
```

---

### Task 5: Worker events and poller

Move `fetch_events` from `fleet/view.py` into the messenger and add the poller step that caches events for every live thread (direct attempts and ticket workers).

**Files:**
- Create: `OpenHands/devhost/messenger/worker_events.py`
- Test: `OpenHands/devhost/test_messenger_worker_events.py`

**Interfaces:**
- Consumes: `Store.add_events`, `Store.last_event_timestamp`, `isolation.Worker`, `isolation._request(endpoint, key, path, method="GET", payload=None, timeout=15)`
- Produces:
  - `worker_events.fetch_events(worker: isolation.Worker, since: str | None) -> list[dict]`
  - `worker_events.send_message(worker: isolation.Worker, text: str) -> None` (POST `/api/conversations/{c}/events` with `{"role": "user", "content": [{"type": "text", "text": text}], "run": True}`; a 429 is treated as success, because the agent server has already saved the message)
  - `worker_events.poll_once(store: Store, live: list[tuple[str, isolation.Worker]]) -> int` total new events; one failing worker never stops the others

- [ ] **Step 1: Write the failing tests**

```python
"""Reading worker events into the messenger cache."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.isolation import Worker
from messenger import worker_events
from messenger.store import Store

W = Worker("fleet-direct-a", "http://w", "k", "conv")


class WorkerEventsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid = self.store.create_direct("local", "o/r", "x")

    def tearDown(self):
        self.dir.cleanup()

    def test_fetch_follows_pages_and_passes_since(self):
        pages = [{"items": [{"id": "a"}], "next_page_id": "p2"}, {"items": [{"id": "b"}]}]
        with patch("fleet.isolation._request", side_effect=pages) as req:
            got = worker_events.fetch_events(W, "2026-10-02T00:00:00")
        self.assertEqual([e["id"] for e in got], ["a", "b"])
        first, second = req.call_args_list[0].args[2], req.call_args_list[1].args[2]
        self.assertIn("timestamp__gte=2026-10-02T00%3A00%3A00", first)
        self.assertIn("page_id=p2", second)

    def test_poll_caches_new_events_and_survives_a_bad_worker(self):
        bad = Worker("fleet-direct-b", "http://bad", "k", "c")
        other = self.store.create_direct("local", "o/r", "y")

        def fake(endpoint, key, path, *a, **k):
            if endpoint == "http://bad":
                raise RuntimeError("down")
            return {"items": [{"id": "e1", "timestamp": "t1"}]}

        with patch("fleet.isolation._request", side_effect=fake):
            self.assertEqual(worker_events.poll_once(self.store, [(other, bad), (self.tid, W)]), 1)
            self.assertEqual(worker_events.poll_once(self.store, [(self.tid, W)]), 0)
        self.assertEqual([r["event"]["id"] for r in self.store.events(self.tid)], ["e1"])

    def test_send_message_posts_user_text_and_tolerates_429(self):
        with patch("fleet.isolation._request") as req:
            worker_events.send_message(W, "use pytest")
        args = req.call_args.args
        self.assertEqual(args[2:4], ("/api/conversations/conv/events", "POST"))
        self.assertEqual(args[4]["content"][0]["text"], "use pytest")
        self.assertTrue(args[4]["run"])
        with patch("fleet.isolation._request", side_effect=RuntimeError("POST x -> 429: busy")):
            worker_events.send_message(W, "again")  # saved by the server; no raise
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_worker_events -v`
Expected: `ImportError: cannot import name 'worker_events'`

- [ ] **Step 3: Implement**

```python
"""Read worker conversation events into the messenger, and send user messages.

The worker's agent server is the only source of events. Each poll asks for
events at or after the newest cached timestamp; the store drops duplicates by
event id, so the overlap at that timestamp is harmless.
"""

from __future__ import annotations

import sys
from urllib.parse import urlencode

from fleet import isolation

REQUEST_TIMEOUT = 4
PAGE_LIMIT = 50


def fetch_events(worker, since):
    """Events at or after *since*, oldest first, from the worker's own API."""
    items, page = [], None
    for _ in range(PAGE_LIMIT):
        query = {"limit": 100, "sort_order": "TIMESTAMP"}
        if since:
            query["timestamp__gte"] = since
        if page:
            query["page_id"] = page
        result = isolation._request(worker.endpoint, worker.key,
                                    f"/api/conversations/{worker.conversation}/events/search?{urlencode(query)}",
                                    timeout=REQUEST_TIMEOUT)
        if not isinstance(result, dict):
            raise ValueError("worker events response is not an object")
        items.extend(item for item in result.get("items") or [] if isinstance(item, dict))
        page = result.get("next_page_id")
        if not page:
            break
    return items


def send_message(worker, text):
    payload = {"role": "user", "content": [{"type": "text", "text": text}], "run": True}
    try:
        isolation._request(worker.endpoint, worker.key,
                           f"/api/conversations/{worker.conversation}/events", "POST", payload)
    except RuntimeError as exc:
        # 429: the server saved the message but its run capacity is full; it
        # will pick the message up. Resending would duplicate it.
        if "429" not in str(exc):
            raise


def poll_once(store, live):
    added = 0
    for thread_id, worker in live:
        try:
            added += store.add_events(thread_id, fetch_events(worker, store.last_event_timestamp(thread_id)))
        except Exception as exc:  # noqa: BLE001 - one worker must not starve the others
            print(f"messenger: events from {worker.container} failed ({exc})", file=sys.stderr)
    return added
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_worker_events -v`
Expected: 3 tests pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/worker_events.py test_messenger_worker_events.py
git commit -m "feat: cache worker events for messenger threads"
```

---

### Task 6: Engine — launch (`queued` → `running`)

**Files:**
- Create: `OpenHands/devhost/messenger/prompts.py`, `OpenHands/devhost/messenger/engine.py`
- Test: `OpenHands/devhost/test_messenger_engine_launch.py`

**Interfaces:**
- Consumes: `Store`, `config.Config`, `gitea.Client`, `capacity.Capacity.decide`, `launch.start`, `launch.stop_and_revoke`, `isolation.new_direct_name`, `fleet.recovery.prepare(workdir, clean_url, branch, *, token, source) -> (Path, sha)`
- Produces:
  - `prompts.direct_prompt(*, repo: str, instruction: str, follow_ups: list[str], verify_command: str) -> str`
  - `engine.Engine(store, cfg, gitea_client, capacity, *, workspace_root: Path, token: str, clock=time.time)`
  - `Engine.step(thread: dict) -> None` advances one thread by at most one state; never raises (exceptions become the thread's `reason`)
  - `Engine.tick() -> None` runs `step` for every `store.open_direct()` thread and also starts follow-ups (Task 8)
  - `Engine.running_count() -> int` threads in `starting` or `running`
  - `engine.MAX_ITERATIONS = 100`
  - Attempt `stage` values used across Tasks 6–8: `"launched"`, `"imported"`, `"committed"`, `"pushed"`, `"pr"`

- [ ] **Step 1: Write the failing tests**

```python
"""Direct-task launch: queued -> starting -> running."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.isolation import Worker
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),
              Contact("claude", "Claude", "frontier", "claude", ("direct",))),
             ("o/r",), "x:y", 1)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test",
            "broker_budget": 10, "broker_deadline_seconds": 60}


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.cap.decide.return_value = ("local", "")
        self.eng = engine.Engine(self.store, CFG, self.git, self.cap,
                                 workspace_root=Path(self.dir.name), token="T")

    def tearDown(self):
        self.dir.cleanup()

    def launch(self, tid, worker=Worker("fleet-direct-0123456789abcdef", "http://e", "k", "conv")):
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")) as prep, \
             patch("fleet.isolation.new_direct_name", return_value=worker.container), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            self.eng.step(self.store.thread(tid))
        return prep, start

    def test_queued_thread_launches_on_integration(self):
        tid = self.store.create_direct("local", "o/r", "add a --verbose flag")
        prep, start = self.launch(tid)
        self.git.ensure_branch.assert_called_once_with("o/r", "integration")
        self.assertEqual(prep.call_args.args[2], f"direct/{tid}")
        self.assertEqual(prep.call_args.kwargs["source"], "integration")
        self.assertIn("add a --verbose flag", start.call_args.args[1])
        self.assertEqual(start.call_args.args[2], "local")
        thread, attempt = self.store.thread(tid), self.store.current_attempt(tid)
        self.assertEqual(thread["state"], "running")
        self.assertEqual((attempt["container"], attempt["conversation"], attempt["starting_sha"]),
                         ("fleet-direct-0123456789abcdef", "conv", "sha0"))

    def test_capacity_refusal_keeps_thread_queued_with_reason(self):
        self.cap.decide.return_value = (None, "claude at 5h 92%")
        tid = self.store.create_direct("claude", "o/r", "x")
        _, start = self.launch(tid)
        start.assert_not_called()
        thread = self.store.thread(tid)
        self.assertEqual((thread["state"], thread["reason"]), ("queued", "claude at 5h 92%"))

    def test_worker_limit_holds_thread(self):
        first = self.store.create_direct("local", "o/r", "a")
        self.launch(first)
        second = self.store.create_direct("local", "o/r", "b")
        _, start = self.launch(second)
        start.assert_not_called()
        self.assertIn("direct worker limit", self.store.thread(second)["reason"])

    def test_launch_failure_requeues_and_revokes(self):
        tid = self.store.create_direct("claude", "o/r", "x")
        self.cap.decide.return_value = ("claude", "")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value="fleet-direct-0123456789abcdef"), \
             patch("fleet.launch.start", side_effect=RuntimeError("broker down")), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(tid))
        stop.assert_called_once_with("fleet-direct-0123456789abcdef")
        thread = self.store.thread(tid)
        self.assertEqual(thread["state"], "queued")
        self.assertIn("broker down", thread["reason"])
        self.assertIsNotNone(self.store.current_attempt(tid)["finished_at"])

    def test_pending_messages_go_into_the_first_prompt(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_message(tid, "also update the README")
        _, start = self.launch(tid)
        self.assertIn("also update the README", start.call_args.args[1])
        self.assertEqual(self.store.pending_messages(tid), [])

    def test_unknown_contact_fails_thread(self):
        tid = self.store.create_direct("ghost", "o/r", "x")
        self.eng.step(self.store.thread(tid))
        self.assertEqual(self.store.thread(tid)["state"], "failed")

    def test_prompt_forbids_questions(self):
        from messenger import prompts
        text = prompts.direct_prompt(repo="o/r", instruction="do X", follow_ups=["and Y"],
                                     verify_command="make test")
        self.assertIn("Never ask", text)
        self.assertIn(".fleet-assumptions.md", text)
        self.assertIn("and Y", text)
        self.assertIn("make test", text)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_engine_launch -v`
Expected: `ImportError: cannot import name 'engine'`

- [ ] **Step 3: Implement**

`messenger/prompts.py`:

```python
"""The worker prompt for a direct task. Unattended by design: the agent decides
and records its assumptions instead of asking."""

from __future__ import annotations

DIRECT_PROMPT = """You are working unattended on the repository {repo}, checked out at /workspace on its own branch.

Task from the owner:
{instruction}
{follow_ups}
Rules:
1. Never ask the owner a question and never wait for an answer. Nobody is watching live.
   When something is ambiguous, choose the most reasonable option, continue, and add one
   line describing that choice to `.fleet-assumptions.md` at the repository root.
2. cd /workspace. Do not delete it or change its remote. Write only inside it.
3. Add or update tests for the change. Run the project's verification command:
   {verify_command}
   Fix and re-run until it passes.
4. Do not commit, push, open a pull request, or use credentials. The controller verifies
   and publishes your work after you finish.
5. When done, report what you changed and the exact test command and result, then finish.
"""


def direct_prompt(*, repo, instruction, follow_ups, verify_command):
    extra = ""
    if follow_ups:
        extra = "\nLater messages from the owner (newest last; they refine the task):\n" + "\n".join(
            f"- {text}" for text in follow_ups) + "\n"
    return DIRECT_PROMPT.format(repo=repo, instruction=instruction, follow_ups=extra,
                                verify_command=verify_command)
```

`messenger/engine.py` (launch part; Tasks 7–8 add methods to this class):

```python
"""Drive direct threads from a message to a merged pull request, without a timer.

Each step moves one thread at most one state and records every external
effect before the next one, so a restart resumes rather than repeats.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fleet import isolation, launch, recovery
from messenger.prompts import direct_prompt
from messenger.store import now

MAX_ITERATIONS = 100


class Engine:
    def __init__(self, store, cfg, gitea_client, capacity, *, workspace_root, token, clock=time.time):
        self.store, self.cfg, self.git, self.capacity = store, cfg, gitea_client, capacity
        self.workspace_root, self.token, self.clock = Path(workspace_root), token, clock

    def running_count(self):
        return sum(1 for t in self.store.open_direct() if t["state"] in {"starting", "running"})

    def tick(self):
        for thread in self.store.open_direct():
            self.step(thread)

    def step(self, thread):
        handler = getattr(self, f"_on_{thread['state'].replace('-', '_')}", None)
        if handler is None:
            return
        try:
            handler(thread)
        except Exception as exc:  # noqa: BLE001 - a thread's failure is its own state
            detail = str(exc).replace(self.token, "[redacted]")[-500:]
            print(f"messenger: {thread['id']} {thread['state']}: {detail}", file=sys.stderr)
            self.store.set_state(thread["id"], thread["state"], detail)

    # queued -> starting -> running
    def _on_queued(self, thread):
        contact = self.cfg.contact(thread["contact"])
        if contact is None or "direct" not in contact.modes:
            self.store.set_state(thread["id"], "failed", f"contact {thread['contact']} cannot take direct tasks")
            return
        if self.running_count() >= self.cfg.max_direct_workers:
            self.store.set_state(thread["id"], "queued",
                                 f"waiting: direct worker limit ({self.cfg.max_direct_workers}) reached")
            return
        provider, reason = self.capacity.decide(contact)
        if provider is None:
            self.store.set_state(thread["id"], "queued", reason)
            return
        self._launch(thread, provider)

    def _branch(self, thread):
        n = thread["followups"]
        return f"direct/{thread['id']}" if n == 0 else f"direct/{thread['id']}-{n + 1}"

    def _launch(self, thread, provider):
        repo = thread["repo"]
        settings = self.git.settings(repo)
        base = settings["integration_branch"]
        self.git.ensure_branch(repo, base)
        branch = self._branch(thread)
        workdir = self.workspace_root / f"{repo.replace('/', '-')}-{thread['id']}-{thread['followups'] + 1}"
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), provider)
        self.store.set_state(thread["id"], "starting")
        name = isolation.new_direct_name()
        try:
            _, starting_sha = recovery.prepare(workdir, self.git.clone_url(repo), branch,
                                               token=self.token, source=base)
            self.store.update_attempt(attempt_id, starting_sha=starting_sha)
            pending = self.store.pending_messages(thread["id"])
            prompt = direct_prompt(repo=repo, instruction=thread["instruction"],
                                   follow_ups=[m["text"] for m in self._delivered(thread)] +
                                              [m["text"] for m in pending],
                                   verify_command=settings["verify_command"])
            worker, _ = launch.start(str(workdir), prompt, provider, used=None,
                                     max_iterations=MAX_ITERATIONS, settings=settings, name=name,
                                     on_worker=lambda n: self.store.update_attempt(attempt_id, container=n))
        except Exception as exc:  # noqa: BLE001 - hand the thread back to the queue
            try:
                launch.stop_and_revoke(name)
            except Exception:  # noqa: BLE001 - nothing may have started
                pass
            self.store.update_attempt(attempt_id, status="launch-failed", detail=str(exc)[-500:],
                                      finished_at=now())
            self.store.set_state(thread["id"], "queued",
                                 f"launch failed: {str(exc).replace(self.token, '[redacted]')[-300:]}")
            return
        for message in pending:
            self.store.mark_delivered(message["id"], attempt_id)
        self.store.update_attempt(attempt_id, container=worker.container, endpoint=worker.endpoint,
                                  key=worker.key, conversation=worker.conversation, stage="launched")
        self.store.set_state(thread["id"], "running")

    def _delivered(self, thread):
        """Messages already given to earlier attempts; a follow-up repeats them."""
        return [m for m in self.store.messages(thread["id"]) if m["attempt_id"] is not None]
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_engine_launch -v`
Expected: 7 tests pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/prompts.py messenger/engine.py test_messenger_engine_launch.py
git commit -m "feat: launch direct tasks immediately from the messenger"
```

---

### Task 7: Engine — finalize (`running` → `publishing` → `awaiting-ci`)

**Files:**
- Modify: `OpenHands/devhost/messenger/engine.py`
- Test: `OpenHands/devhost/test_messenger_engine_publish.py`

**Interfaces:**
- Consumes: `isolation.terminal_status(worker) -> str | None`, `isolation.reclaim_candidate(workspace)`, `launch.stop_and_revoke`, `recovery.import_candidate(worker_workdir, workdir, clean_url, branch, *, token, starting_sha) -> Candidate | None`, `recovery.publication_rejected(candidate)`, `recovery.verify(candidate, command) -> Verification`, `recovery.commit(candidate, message) -> sha`, `recovery.push(workspace, branch, *, token)`, `gitea.Client.open_pull`
- Produces:
  - `engine.ASSUMPTIONS = ".fleet-assumptions.md"`, `engine.ASSUMPTION_LIMIT = 4000`
  - `engine.extract_assumptions(workspace: Path) -> str` reads and deletes the file; returns quoted text capped at `ASSUMPTION_LIMIT`, or `""`
  - `engine.pr_body(thread: dict, assumptions: str) -> str`
  - `Engine.worker(attempt: dict) -> isolation.Worker` (public; the poller uses it)
  - `Engine._fail_attempt(thread, attempt, reason)`: retry once (`retries_used` 0 → 1, state `queued`), otherwise `stalled`

- [ ] **Step 1: Write the failing tests**

```python
"""Direct-task finalization: verify, commit, push, open the pull request."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet.recovery import Candidate, Verification
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)
SETTINGS = {"integration_branch": "integration", "verify_command": "make test"}


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.git.open_pull.return_value = {"number": 9, "html_url": "https://g/o/r/pulls/9"}
        self.eng = engine.Engine(self.store, CFG, self.git, MagicMock(), workspace_root=self.root, token="T")
        self.tid = self.store.create_direct("local", "o/r", "add flag")
        self.aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", starting_sha="sha0", stage="launched")
        self.store.set_state(self.tid, "running")
        self.trusted = self.root / "w-controller"
        self.trusted.mkdir()
        subprocess.run(["git", "init", "-q", str(self.trusted)], check=True)
        subprocess.run(["git", "-C", str(self.trusted), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        self.sha0 = subprocess.run(["git", "-C", str(self.trusted), "rev-parse", "HEAD"],
                                   capture_output=True, text=True, check=True).stdout.strip()
        self.store.update_attempt(self.aid, starting_sha=self.sha0)

    def tearDown(self):
        self.dir.cleanup()

    def finish(self, *, status="FINISHED", candidate="changed", verified=True):
        if candidate == "changed":
            (self.trusted / "change.txt").write_text("new\n")  # the worker's real change
        cand = None if candidate is None else Candidate(self.trusted, "head", candidate == "changed", "")
        with patch("fleet.isolation.terminal_status", return_value=status), \
             patch("fleet.isolation.reclaim_candidate"), \
             patch("fleet.launch.stop_and_revoke") as stop, \
             patch("fleet.recovery.import_candidate", return_value=cand), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify", return_value=Verification(verified, "log")), \
             patch("fleet.recovery.commit", return_value="c0ffee") as commit, \
             patch("fleet.recovery.push") as push:
            for _ in range(3):  # running -> publishing -> awaiting-ci
                thread = self.store.thread(self.tid)
                if thread["state"] not in {"running", "publishing"}:
                    break
                self.eng.step(thread)
        return stop, commit, push

    def test_still_running_worker_is_left_alone(self):
        with patch("fleet.isolation.terminal_status", return_value=None), \
             patch("fleet.launch.stop_and_revoke") as stop:
            self.eng.step(self.store.thread(self.tid))
        stop.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "running")

    def test_finished_worker_is_published_as_pr_into_integration(self):
        (self.trusted / ".fleet-assumptions.md").write_text("Used argparse, not click.\n")
        stop, commit, push = self.finish()
        stop.assert_called_once_with("fleet-direct-a")
        push.assert_called_once_with(self.trusted, f"direct/{self.tid}", token="T")
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"direct/{self.tid}", "integration"))
        self.assertIn("Used argparse, not click.", kwargs["body"])
        self.assertIn("add flag", kwargs["body"])
        self.assertFalse((self.trusted / ".fleet-assumptions.md").exists())
        thread, attempt = self.store.thread(self.tid), self.store.current_attempt(self.tid)
        self.assertEqual((thread["state"], thread["pr_number"]), ("awaiting-ci", 9))
        self.assertEqual((attempt["stage"], attempt["commit_sha"]), ("pr", "c0ffee"))
        self.assertIsNotNone(attempt["finished_at"])

    def test_failed_verification_retries_once_then_stalls(self):
        self.finish(verified=False)
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("queued", 1))
        self.assertIn("verification failed", thread["reason"])
        aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-b", endpoint="http://e", key="k",
                                  conversation="c", starting_sha=self.sha0, stage="launched")
        self.store.set_state(self.tid, "running")
        self.finish(verified=False)
        self.assertEqual(self.store.thread(self.tid)["state"], "stalled")

    def test_unchanged_worker_counts_as_a_failed_attempt(self):
        self.finish(candidate=None)
        self.assertIn("no change", self.store.thread(self.tid)["reason"])

    def test_assumptions_only_change_is_no_change(self):
        (self.trusted / ".fleet-assumptions.md").write_text("Nothing to do.\n")
        with patch("fleet.isolation.terminal_status", return_value="FINISHED"), \
             patch("fleet.isolation.reclaim_candidate"), patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.recovery.import_candidate",
                   return_value=Candidate(self.trusted, self.sha0, True, "")), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch("fleet.recovery.verify") as verify:
            self.eng.step(self.store.thread(self.tid))
            self.eng.step(self.store.thread(self.tid))
        verify.assert_not_called()
        self.assertIn("no change", self.store.thread(self.tid)["reason"])

    def test_assumptions_are_capped_and_quoted(self):
        (self.trusted / ".fleet-assumptions.md").write_text("## Fake heading\n" + "x" * 9000)
        text = engine.extract_assumptions(self.trusted)
        self.assertLessEqual(len(text), engine.ASSUMPTION_LIMIT + 200)
        self.assertTrue(all(line.startswith(">") for line in text.splitlines() if line))
        body = engine.pr_body(self.store.thread(self.tid), text)
        self.assertIn("Requested in Fleet Messenger thread", body)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_engine_publish -v`
Expected: failures; `Engine` has no `_on_running` and `engine.extract_assumptions` is missing.

- [ ] **Step 3: Implement** — add to `messenger/engine.py`:

```python
import subprocess

ASSUMPTIONS = ".fleet-assumptions.md"
ASSUMPTION_LIMIT = 4000


def extract_assumptions(workspace):
    """Take the agent's assumptions out of the candidate, quoted and capped.

    The file is worker-authored, so it is quoted line by line: it cannot add
    headings or break out of its section of the controller's PR body.
    """
    path = Path(workspace) / ASSUMPTIONS
    if not path.is_file() or path.is_symlink():
        path.unlink(missing_ok=True)
        return ""
    text = path.read_text(errors="replace")[:ASSUMPTION_LIMIT]
    path.unlink()
    return "\n".join(f"> {line}" for line in text.strip().splitlines())


def pr_body(thread, assumptions):
    parts = [f"Requested in Fleet Messenger thread `{thread['id']}`.", "", "**Task**", "",
             "\n".join(f"> {line}" for line in thread["instruction"].splitlines()), ""]
    if assumptions:
        parts += ["**Assumptions the agent made**", "", assumptions, ""]
    parts.append("Verified by the fleet controller in an isolated, network-less container.")
    return "\n".join(parts)


def _only_head(workspace, starting_sha):
    """True when the trusted checkout holds nothing beyond *starting_sha*."""
    status = subprocess.run(["git", "-C", str(workspace), "status", "--porcelain=v1"],
                            capture_output=True, text=True, check=True).stdout.strip()
    head = subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=False).stdout.strip()
    return not status and head == starting_sha
```

Methods on `Engine`:

```python
    def worker(self, attempt):
        return isolation.Worker(attempt["container"], attempt["endpoint"], attempt["key"],
                                attempt["conversation"])

    # running -> publishing
    def _on_running(self, thread):
        attempt = self.store.current_attempt(thread["id"])
        status = isolation.terminal_status(self.worker(attempt))
        if not status:
            return
        launch.stop_and_revoke(attempt["container"])
        isolation.reclaim_candidate(attempt["workspace"])
        self.store.update_attempt(attempt["id"], status=status, finished_at=now())
        self.store.set_state(thread["id"], "publishing")

    # publishing -> awaiting-ci (resumable by stage)
    def _on_publishing(self, thread):
        attempt = self.store.current_attempt(thread["id"])
        repo, branch = thread["repo"], attempt["branch"]
        settings = self.git.settings(repo)
        trusted = Path(attempt["workspace"] + "-controller")
        if attempt["stage"] == "launched":
            candidate = recovery.import_candidate(attempt["workspace"], trusted, self.git.clone_url(repo),
                                                  branch, token=self.token,
                                                  starting_sha=attempt["starting_sha"])
            if not candidate or not candidate.changed:
                return self._fail_attempt(thread, attempt, "the agent finished with no change")
            if recovery.publication_rejected(candidate):
                return self._fail_attempt(thread, attempt, candidate.detail[-300:])
            assumptions = extract_assumptions(candidate.workspace)
            if _only_head(candidate.workspace, attempt["starting_sha"]):
                return self._fail_attempt(thread, attempt, "the agent finished with no change")
            verification = recovery.verify(candidate, settings["verify_command"])
            if not verification.passed:
                return self._fail_attempt(thread, attempt,
                                          f"verification failed: {verification.detail[-300:]}")
            sha = recovery.commit(candidate, f"{thread['instruction'].splitlines()[0][:60]} (fleet {thread['id']})")
            (trusted / ".fleet-pr-body.md").write_text(pr_body(thread, assumptions))
            self.store.update_attempt(attempt["id"], stage="committed", commit_sha=sha)
            attempt = self.store.attempt(attempt["id"])
        if attempt["stage"] == "committed":
            recovery.push(trusted, branch, token=self.token)
            self.store.update_attempt(attempt["id"], stage="pushed")
            attempt = self.store.attempt(attempt["id"])
        if attempt["stage"] == "pushed":
            body_file = trusted / ".fleet-pr-body.md"
            body = body_file.read_text() if body_file.is_file() else pr_body(thread, "")
            pull = self.git.open_pull(repo, head=branch, base=settings["integration_branch"],
                                      title=thread["instruction"].splitlines()[0][:80], body=body)
            self.store.update_attempt(attempt["id"], stage="pr")
            self.store.set_state(thread["id"], "awaiting-ci", pr_number=pull["number"],
                                 pr_url=pull.get("html_url") or "")

    def _fail_attempt(self, thread, attempt, reason):
        self.store.update_attempt(attempt["id"], detail=reason, finished_at=attempt["finished_at"] or now())
        if thread["retries_used"] < 1:
            self.store.set_state(thread["id"], "queued", f"retrying: {reason}",
                                 retries_used=thread["retries_used"] + 1)
        else:
            self.store.set_state(thread["id"], "stalled", reason)
```

`.fleet-pr-body.md` is written in the trusted controller checkout *after* `recovery.commit`, so it is never committed. It exists so a restart between commit and PR still has the assumptions.

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_engine_publish test_messenger_engine_launch -v`
Expected: 13 tests pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/engine.py test_messenger_engine_publish.py
git commit -m "feat: verify and publish finished direct tasks as pull requests"
```

---

### Task 8: Engine — CI, merge, messages, follow-ups, recovery, orphans

**Files:**
- Modify: `OpenHands/devhost/messenger/engine.py`
- Test: `OpenHands/devhost/test_messenger_engine_ci.py`

**Interfaces:**
- Consumes: `gitea.Client.pull`, `check_state`, `merge`; `worker_events.send_message`; `isolation.running_containers`
- Produces:
  - `engine.NO_CHECKS_SECONDS = 1800`
  - `Engine._on_awaiting_ci(thread)`
  - `Engine.post_message(thread_id: str, text: str) -> None` raises `PermissionError` for ticket threads and `ValueError` for empty text or more than 8,000 characters
  - `Engine.retry(thread_id: str) -> None` moves a `stalled` thread to `queued` (retries_used unchanged)
  - `Engine.recover() -> None` call once at startup
  - `Engine.reap_orphans() -> list[str]` returns stopped container names
  - `tick()` also starts follow-ups: a `merged` thread with pending messages is moved to `queued` with `followups + 1` and `retries_used = 0`. `stalled` threads are left alone until a message or a retry arrives.

- [ ] **Step 1: Write the failing tests**

```python
"""Direct-task CI, merge, steering, follow-ups, restart recovery, orphans."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from messenger import engine
from messenger.config import Config, Contact
from messenger.store import Store

CFG = Config((Contact("local", "Local", "local", None, ("direct",)),), ("o/r",), "x:y", 2)


class CiTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = {"integration_branch": "integration", "verify_command": "t"}
        # The fake PR below was created at 2026-10-02T00:00:00Z; start the clock there.
        self.clock = [datetime(2026, 10, 2, tzinfo=timezone.utc).timestamp()]
        cap = MagicMock()
        cap.decide.return_value = (None, "held for test")  # follow-ups stay queued
        self.eng = engine.Engine(self.store, CFG, self.git, cap, workspace_root=self.root,
                                 token="T", clock=lambda: self.clock[0])
        self.tid = self.store.create_direct("local", "o/r", "add flag")
        self.aid = self.store.new_attempt(self.tid, f"direct/{self.tid}", str(self.root / "w"), "local")
        self.store.update_attempt(self.aid, stage="pr", commit_sha="c0ffee", finished_at="t")
        self.store.set_state(self.tid, "awaiting-ci", pr_number=9)

    def tearDown(self):
        self.dir.cleanup()

    def pull(self, **extra):
        base = {"number": 9, "merged": False, "state": "open", "mergeable": True,
                "head": {"sha": "c0ffee"}, "created_at": "2026-10-02T00:00:00Z"}
        base.update(extra)
        self.git.pull.return_value = base

    def test_green_pull_is_merged(self):
        self.pull()
        self.git.check_state.return_value = "green"
        self.eng.step(self.store.thread(self.tid))
        self.git.merge.assert_called_once_with("o/r", 9)
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_pull_merged_elsewhere_counts_as_merged(self):
        self.pull(merged=True, state="closed")
        self.eng.step(self.store.thread(self.tid))
        self.git.merge.assert_not_called()
        self.assertEqual(self.store.thread(self.tid)["state"], "merged")

    def test_red_or_conflicting_pull_stalls_without_retry(self):
        self.pull()
        self.git.check_state.return_value = "red"
        self.eng.step(self.store.thread(self.tid))
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["retries_used"]), ("stalled", 0))
        self.assertIn("CI", thread["reason"])
        self.store.set_state(self.tid, "awaiting-ci", pr_number=9)
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        self.eng.step(self.store.thread(self.tid))
        self.assertIn("conflict", self.store.thread(self.tid)["reason"])

    def test_no_checks_waits_then_stalls_after_30_minutes(self):
        self.pull()
        self.git.check_state.return_value = "none"
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.store.thread(self.tid)["state"], "awaiting-ci")
        self.clock[0] += engine.NO_CHECKS_SECONDS + 1
        self.eng.step(self.store.thread(self.tid))
        self.assertIn("no CI checks", self.store.thread(self.tid)["reason"])

    def test_message_while_running_goes_to_worker(self):
        self.store.set_state(self.tid, "running")
        self.store.update_attempt(self.aid, container="fleet-direct-a", endpoint="http://e", key="k",
                                  conversation="c", finished_at=None)
        with patch("messenger.worker_events.send_message") as send:
            self.eng.post_message(self.tid, "use pytest")
        self.assertEqual(send.call_args.args[1], "use pytest")
        self.assertEqual(self.store.pending_messages(self.tid), [])

    def test_message_during_awaiting_ci_becomes_follow_up_after_merge(self):
        with patch("messenger.worker_events.send_message") as send:
            self.eng.post_message(self.tid, "also add docs")
        send.assert_not_called()
        self.pull()
        self.git.check_state.return_value = "green"
        self.eng.tick()  # merges
        self.eng.tick()  # pending message -> follow-up queued
        thread = self.store.thread(self.tid)
        self.assertEqual((thread["state"], thread["followups"]), ("queued", 1))
        self.assertEqual(self.eng._branch(thread), f"direct/{self.tid}-2")

    def test_message_on_stalled_thread_requeues_it(self):
        self.store.set_state(self.tid, "stalled", "CI failed")
        self.eng.post_message(self.tid, "try again with a smaller change")
        self.eng.tick()
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")

    def test_message_rules(self):
        self.store.upsert_ticket("t-x", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-worker-x", started_at="s", stopped_at=None)
        with self.assertRaises(PermissionError):
            self.eng.post_message("t-x", "hi")
        with self.assertRaises(ValueError):
            self.eng.post_message(self.tid, "x" * 8001)
        with self.assertRaises(ValueError):
            self.eng.post_message(self.tid, "   ")

    def test_retry_moves_stalled_to_queued(self):
        self.store.set_state(self.tid, "stalled", "CI failed")
        self.eng.retry(self.tid)
        self.assertEqual(self.store.thread(self.tid)["state"], "queued")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = {"integration_branch": "integration", "verify_command": "t"}
        self.git.open_pull.return_value = {"number": 5, "html_url": "u"}
        cap = MagicMock()
        cap.decide.return_value = (None, "held for test")
        self.eng = engine.Engine(self.store, CFG, self.git, cap, workspace_root=self.root, token="T")

    def tearDown(self):
        self.dir.cleanup()

    def test_starting_without_container_goes_back_to_queue(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.set_state(tid, "starting")
        self.eng.recover()
        self.assertEqual(self.store.thread(tid)["state"], "queued")
        self.assertIsNotNone(self.store.current_attempt(tid)["finished_at"])

    def test_starting_with_container_is_watched_as_running(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-a")
        self.store.set_state(tid, "starting")
        self.eng.recover()
        self.assertEqual(self.store.thread(tid)["state"], "running")

    def test_resume_publishing_after_push_opens_pr_without_repushing(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, f"direct/{tid}", str(self.root / "w"), "local")
        self.store.update_attempt(aid, stage="pushed", commit_sha="c0ffee", finished_at="t")
        self.store.set_state(tid, "publishing")
        with patch("fleet.recovery.push") as push, patch("fleet.recovery.import_candidate") as imp:
            self.eng.recover()
            self.eng.tick()
        push.assert_not_called()
        imp.assert_not_called()
        self.assertEqual(self.store.thread(tid)["state"], "awaiting-ci")

    def test_orphan_direct_containers_are_stopped(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", str(self.root / "w"), "local")
        self.store.update_attempt(aid, container="fleet-direct-live")
        with patch("fleet.isolation.running_containers",
                   return_value={"fleet-direct-live", "fleet-direct-orphan"}) as listed, \
             patch("fleet.launch.stop_and_revoke") as stop:
            stopped = self.eng.reap_orphans()
        listed.assert_called_once_with("fleet-direct-")
        stop.assert_called_once_with("fleet-direct-orphan")
        self.assertEqual(stopped, ["fleet-direct-orphan"])
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_engine_ci -v`
Expected: failures; missing `_on_awaiting_ci`, `post_message`, `retry`, `recover`, `reap_orphans`.

- [ ] **Step 3: Implement** — add to `messenger/engine.py`:

```python
from datetime import datetime

from messenger import worker_events

NO_CHECKS_SECONDS = 1800
MESSAGE_LIMIT = 8000
```

Methods on `Engine`:

```python
    # awaiting-ci -> merged | stalled
    def _on_awaiting_ci(self, thread):
        repo, number = thread["repo"], thread["pr_number"]
        pull = self.git.pull(repo, number)
        if pull.get("merged"):
            # The scanner merges every green bot PR into integration and may win.
            self.store.set_state(thread["id"], "merged")
            return
        if pull.get("state") == "closed":
            self.store.set_state(thread["id"], "stalled", f"pull request #{number} was closed unmerged")
            return
        state = self.git.check_state(repo, (pull.get("head") or {}).get("sha"))
        if state == "red":
            self.store.set_state(thread["id"], "stalled", f"CI failed on pull request #{number}")
        elif state == "none":
            created = datetime.fromisoformat(pull["created_at"].replace("Z", "+00:00")).timestamp()
            if self.clock() - created > NO_CHECKS_SECONDS:
                self.store.set_state(thread["id"], "stalled",
                                     f"no CI checks reported on pull request #{number} after 30 minutes")
        elif state == "green":
            if pull.get("mergeable") is False:
                self.store.set_state(thread["id"], "stalled",
                                     f"pull request #{number} has a merge conflict with its base")
                return
            self.git.merge(repo, number)
            self.store.set_state(thread["id"], "merged")

    def post_message(self, thread_id, text):
        thread = self.store.thread(thread_id)
        if thread is None or thread["kind"] != "direct":
            raise PermissionError("ticket threads are read-only; use the Gitea issue")
        text = (text or "").strip()
        if not text or len(text) > MESSAGE_LIMIT:
            raise ValueError(f"message must be 1-{MESSAGE_LIMIT} characters")
        message_id = self.store.add_message(thread_id, text)
        if thread["state"] == "running":
            attempt = self.store.current_attempt(thread_id)
            worker_events.send_message(self.worker(attempt), text)
            self.store.mark_delivered(message_id, attempt["id"])

    def retry(self, thread_id):
        thread = self.store.thread(thread_id)
        if thread and thread["kind"] == "direct" and thread["state"] == "stalled":
            self.store.set_state(thread_id, "queued", "retry requested")

    def _start_follow_ups(self):
        for thread in self.store.direct_threads_in({"merged", "stalled"}):
            if not self.store.pending_messages(thread["id"]):
                continue
            if thread["state"] == "merged":
                self.store.set_state(thread["id"], "queued", "follow-up requested",
                                     followups=thread["followups"] + 1, retries_used=0)
            else:
                self.store.set_state(thread["id"], "queued", "new instructions received")

    def tick(self):
        self._start_follow_ups()
        for thread in self.store.open_direct():
            self.step(thread)

    def recover(self):
        """Resume every unfinished thread after a restart; never drop a candidate."""
        for thread in self.store.open_direct():
            attempt = self.store.current_attempt(thread["id"])
            if thread["state"] == "starting":
                if attempt and attempt["container"]:
                    self.store.set_state(thread["id"], "running")
                else:
                    if attempt:
                        self.store.update_attempt(attempt["id"], status="interrupted", finished_at=now())
                    self.store.set_state(thread["id"], "queued", "restarted before launch")

    def reap_orphans(self):
        owned = self.store.live_containers()
        stopped = []
        for name in sorted(isolation.running_containers("fleet-direct-") - owned):
            try:
                launch.stop_and_revoke(name)
                stopped.append(name)
            except Exception as exc:  # noqa: BLE001 - try again next minute
                print(f"messenger: could not stop orphan {name} ({exc})", file=sys.stderr)
        return stopped
```

Delete the shorter `tick` from Task 6; the version above replaces it. `_on_running` already treats a container that is gone as `ERROR` through `isolation.terminal_status`, so a `running` thread whose worker died during the restart is finalized like a finished one.

`_start_follow_ups` needs a new public store method, `Store.direct_threads_in(states: set[str]) -> list[dict]`. Add it with this test in `test_messenger_store.py`:

```python
    def test_direct_threads_in_states(self):
        a = self.store.create_direct("local", "o/r", "a")
        b = self.store.create_direct("local", "o/r", "b")
        self.store.set_state(b, "merged")
        self.assertEqual([t["id"] for t in self.store.direct_threads_in({"merged"})], [b])
        self.assertEqual({t["id"] for t in self.store.direct_threads_in({"merged", "queued"})}, {a, b})
```

```python
    def direct_threads_in(self, states):
        states = sorted(states)
        marks = ",".join("?" for _ in states)
        return self._rows(f"SELECT * FROM threads WHERE kind = 'direct' AND state IN ({marks})"
                          f" ORDER BY created_at, id", tuple(states))
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_engine_ci test_messenger_engine_publish test_messenger_engine_launch test_messenger_store -v`
Expected: all pass (13 new in CI/recovery, plus 1 new store test).

- [ ] **Step 5: Commit**

```bash
git add messenger/engine.py messenger/store.py test_messenger_engine_ci.py test_messenger_store.py
git commit -m "feat: merge, steer, follow up, and recover direct tasks"
```

---

### Task 9: Ticket threads from the scanner's registry

**Files:**
- Create: `OpenHands/devhost/messenger/tickets.py`
- Test: `OpenHands/devhost/test_messenger_tickets.py`

**Interfaces:**
- Consumes: `fleet.view_registry.load(strict=False) -> dict[str, dict]` (entries keyed by container with `container, endpoint, key, conversation, tier, repo, issue, title, started_at, stopped_at`), `fleet.view_registry.prune(before: datetime) -> list[str]`, `Store.upsert_ticket`
- Produces:
  - `tickets.sync(store) -> list[tuple[str, isolation.Worker]]` upserts one `t-<container>` thread per registry entry, returns `(thread_id, worker)` for entries not yet stopped
  - `tickets.prune(days: int = 7) -> None` prunes registry entries stopped more than `days` ago (the job `fleet/view.py` did before it is removed)
  - `tickets.ticket_tiers(contact) -> set[str]` returns `{contact.tier}` when the contact has `tickets` mode and no provider, otherwise `set()`

- [ ] **Step 1: Write the failing tests**

```python
"""Ticket threads mirrored from the scanner's worker registry."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from messenger import tickets
from messenger.config import Contact
from messenger.store import Store

ENTRY = {"container": "fleet-worker-1", "endpoint": "http://e", "key": "k", "conversation": "c",
         "tier": "local", "repo": "o/r", "issue": 3, "title": "Fix it",
         "started_at": "2026-10-02T00:00:00+00:00", "stopped_at": None}


class TicketTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")

    def tearDown(self):
        self.dir.cleanup()

    def test_sync_creates_threads_and_returns_live_workers(self):
        stopped = dict(ENTRY, container="fleet-worker-2", stopped_at="2026-10-02T01:00:00+00:00")
        with patch("fleet.view_registry.load", return_value={"fleet-worker-1": ENTRY,
                                                             "fleet-worker-2": stopped}):
            live = tickets.sync(self.store)
        self.assertEqual([tid for tid, _ in live], ["t-fleet-worker-1"])
        self.assertEqual(live[0][1].key, "k")
        self.assertEqual(self.store.thread("t-fleet-worker-2")["state"], "finished")
        self.assertEqual(self.store.thread("t-fleet-worker-1")["title"], "Fix it")

    def test_malformed_entries_are_skipped(self):
        with patch("fleet.view_registry.load", return_value={"x": {"container": "x"}, "y": "junk"}):
            self.assertEqual(tickets.sync(self.store), [])

    def test_ticket_tiers_follow_contact_modes(self):
        self.assertEqual(tickets.ticket_tiers(Contact("l", "L", "local", None, ("tickets", "direct"))), {"local"})
        self.assertEqual(tickets.ticket_tiers(Contact("c", "C", "frontier", "claude", ("direct",))), set())
        self.assertEqual(tickets.ticket_tiers(Contact("f", "F", "frontier", None, ("direct",))), set())
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_tickets -v`
Expected: `ImportError: cannot import name 'tickets'`

- [ ] **Step 3: Implement**

```python
"""Ticket threads: read-only views of the scanner's workers.

The scanner records every worker it launches in fleet/view_registry (0600,
controller-only). The messenger mirrors those entries into its own store and
polls the live ones for events.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from fleet import isolation, view_registry

REQUIRED = ("container", "endpoint", "key", "conversation", "tier", "repo", "started_at")


def sync(store):
    live = []
    for entry in view_registry.load().values():
        if not isinstance(entry, dict) or any(not entry.get(k) for k in REQUIRED):
            continue
        thread_id = f"t-{entry['container']}"
        try:
            store.upsert_ticket(thread_id, contact_tier=entry["tier"], repo=entry["repo"],
                                title=entry.get("title") or "", issue=entry.get("issue"),
                                container=entry["container"], started_at=entry["started_at"],
                                stopped_at=entry.get("stopped_at"))
        except Exception as exc:  # noqa: BLE001 - one bad entry must not hide the rest
            print(f"messenger: could not mirror {entry['container']} ({exc})", file=sys.stderr)
            continue
        if not entry.get("stopped_at"):
            live.append((thread_id, isolation.Worker(entry["container"], entry["endpoint"],
                                                     entry["key"], entry["conversation"])))
    return live


def prune(days=7):
    view_registry.prune(datetime.now(timezone.utc) - timedelta(days=days))


def ticket_tiers(contact):
    return {contact.tier} if "tickets" in contact.modes and contact.provider is None else set()
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_tickets -v`
Expected: 3 tests pass.

- [ ] **Step 5: Commit**

```bash
git add messenger/tickets.py test_messenger_tickets.py
git commit -m "feat: show scanner ticket work as read-only messenger threads"
```

---

### Task 10: HTTP server, login, SSE, and the service entry point

**Files:**
- Create: `OpenHands/devhost/messenger/server.py`, `OpenHands/devhost/messenger/__main__.py`
- Test: `OpenHands/devhost/test_messenger_server.py`

**Interfaces:**
- Consumes: everything above.
- Produces:
  - `server.App(cfg, store, engine, *, wake: threading.Event, ui_dir: Path | None, can_write=lambda repo: True)` with `handle(method: str, path: str, headers: dict, body: bytes) -> tuple[int, dict, bytes]` (pure, testable without sockets)
  - `server.serve(app, host: str, port: int)` runs `ThreadingHTTPServer`
  - Session cookie name `fm_session`; sessions are in memory (a restart logs out)
  - JSON shapes:
    - contact: `{"id", "name", "tier", "provider", "modes"}`
    - thread: `{"id", "kind", "contact", "repo", "title", "instruction", "state", "reason", "pr_number", "pr_url", "followups", "created_at", "updated_at", "readonly": bool}`; never includes attempt fields
    - events: `{"items": [{"seq", "event"}], "next": <last seq or same cursor>}`
  - SSE (`GET /api/threads/{id}/stream?after=<seq>`): each line `data: {"type": "event", "seq", "event"}` or `data: {"type": "thread", "thread": {...}}`, plus a `: keepalive` comment every 15 s
  - `python3 -m messenger` reads env `FLEET_MESSENGER_HOST` (default `0.0.0.0`), `FLEET_MESSENGER_PORT` (default `8800`), `FLEET_MESSENGER_UI` (built UI dir), `FLEET_WORKSPACE_ROOT`, `GITEA_URL` (default `https://gitea.example`), `FLEET_GITEA_TOKEN_FILE` (default `~/.config/agent-fleet/gitea-token`), `FLEET_MESSENGER_DB` (default `~/.local/state/fleet-messenger/messenger.db`)

- [ ] **Step 1: Write the failing tests**

```python
"""Messenger HTTP API, tested through App.handle without sockets."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent))
from messenger import config, server
from messenger.config import Config, Contact
from messenger.store import Store


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "m.db")
        self.cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                           Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                          ("o/r",), config.hash_password("pw"), 2)
        self.engine = MagicMock()
        self.wake = threading.Event()
        self.app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None)
        status, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def tearDown(self):
        self.dir.cleanup()

    def call(self, method, path, body=None, auth=True):
        headers = {"Cookie": self.cookie} if auth else {}
        raw = json.dumps(body).encode() if body is not None else b""
        status, out_headers, payload = self.app.handle(method, path, headers, raw)
        return status, out_headers, payload

    def json(self, method, path, body=None):
        status, _, payload = self.call(method, path, body)
        return status, json.loads(payload or b"null")

    def test_login_required_and_cookie_is_strict(self):
        status, _, _ = self.call("GET", "/api/contacts", auth=False)
        self.assertEqual(status, 401)
        bad, _, _ = self.call("POST", "/login", {"password": "nope"}, auth=False)
        self.assertEqual(bad, 401)
        _, headers, _ = self.call("POST", "/login", {"password": "pw"}, auth=False)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_contacts_listing(self):
        status, body = self.json("GET", "/api/contacts")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in body], ["local", "frontier"])

    def test_create_direct_thread_wakes_engine(self):
        status, body = self.json("POST", "/api/contacts/local/threads", {"repo": "o/r", "instruction": "do X"})
        self.assertEqual(status, 201)
        self.assertEqual(body["state"], "queued")
        self.assertTrue(self.wake.is_set())

    def test_create_rejects_bad_requests(self):
        cases = [("/api/contacts/frontier/threads", {"repo": "o/r", "instruction": "x"}, 403),
                 ("/api/contacts/local/threads", {"repo": "evil/repo", "instruction": "x"}, 403),
                 ("/api/contacts/local/threads", {"repo": "o/r", "instruction": ""}, 400),
                 ("/api/contacts/nobody/threads", {"repo": "o/r", "instruction": "x"}, 404)]
        for path, body, expected in cases:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.json("POST", path, body)[0], expected)

    def test_repo_without_write_access_is_rejected(self):
        app = server.App(self.cfg, self.store, self.engine, wake=self.wake, ui_dir=None,
                         can_write=lambda repo: False)
        app.sessions = self.app.sessions
        status, _, _ = app.handle("POST", "/api/contacts/local/threads", {"Cookie": self.cookie},
                                  json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual(status, 403)

    def test_thread_json_never_leaks_worker_secrets(self):
        tid = self.store.create_direct("local", "o/r", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local")
        self.store.update_attempt(aid, container="fleet-direct-a", endpoint="http://127.0.0.1:5", key="SECRETKEY")
        _, body = self.json("GET", f"/api/threads/{tid}")
        _, listing = self.json("GET", "/api/contacts/local/threads")
        for text in (json.dumps(body), json.dumps(listing)):
            self.assertNotIn("SECRETKEY", text)
            self.assertNotIn("127.0.0.1:5", text)

    def test_ticket_threads_are_readonly(self):
        self.store.upsert_ticket("t-w", contact_tier="local", repo="o/r", title="T", issue=1,
                                 container="fleet-worker-w", started_at="s", stopped_at=None)
        self.engine.post_message.side_effect = PermissionError("read-only")
        status, body = self.json("GET", "/api/threads/t-w")
        self.assertTrue(body["readonly"])
        self.assertEqual(self.json("POST", "/api/threads/t-w/messages", {"text": "hi"})[0], 403)

    def test_events_paging(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.store.add_events(tid, [{"id": "a"}, {"id": "b"}])
        _, body = self.json("GET", f"/api/threads/{tid}/events")
        self.assertEqual([i["event"]["id"] for i in body["items"]], ["a", "b"])
        _, more = self.json("GET", f"/api/threads/{tid}/events?after={body['next']}")
        self.assertEqual(more["items"], [])

    def test_message_and_retry_route_to_engine(self):
        tid = self.store.create_direct("local", "o/r", "x")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/messages", {"text": "hi"})[0], 202)
        self.engine.post_message.assert_called_once_with(tid, "hi")
        self.assertEqual(self.json("POST", f"/api/threads/{tid}/retry")[0], 202)
        self.engine.retry.assert_called_once_with(tid)
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest test_messenger_server -v`
Expected: `ImportError: cannot import name 'server'`

- [ ] **Step 3: Implement** `messenger/server.py`:

```python
"""Fleet Messenger HTTP: login, JSON API, server-sent events, and the UI.

`App.handle` is a pure function of the request so it is tested without
sockets; `serve` adapts it to http.server and adds the streaming route.
"""

from __future__ import annotations

import json
import mimetypes
import re
import secrets
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from messenger import config, tickets

PUBLIC_THREAD = ("id", "kind", "contact", "repo", "title", "instruction", "state", "reason",
                 "pr_number", "pr_url", "followups", "created_at", "updated_at")
COOKIE = "fm_session"


def public_thread(row):
    data = {k: row.get(k) for k in PUBLIC_THREAD}
    data["readonly"] = row.get("kind") != "direct"
    return data


class App:
    def __init__(self, cfg, store, engine, *, wake, ui_dir, can_write=lambda repo: True):
        self.cfg, self.store, self.engine, self.wake = cfg, store, engine, wake
        self.ui_dir = Path(ui_dir) if ui_dir else None
        self.can_write = can_write
        self.sessions = set()

    # -- helpers
    def _json(self, status, body, headers=None):
        return status, {"Content-Type": "application/json", **(headers or {})}, json.dumps(body).encode()

    def authed(self, headers):
        cookie = SimpleCookie(headers.get("Cookie") or "")
        return COOKIE in cookie and cookie[COOKIE].value in self.sessions

    # -- routing
    def handle(self, method, path, headers, body):
        url = urlsplit(path)
        query = parse_qs(url.query)
        if method == "POST" and url.path == "/login":
            return self._login(body)
        if not url.path.startswith("/api/"):
            return self._static(url.path)
        if not self.authed(headers):
            return self._json(401, {"error": "login required"})
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            return self._json(400, {"error": "invalid JSON"})
        routes = [
            ("GET", r"/api/contacts", self._contacts),
            ("GET", r"/api/contacts/([a-z0-9-]+)/threads", self._threads),
            ("POST", r"/api/contacts/([a-z0-9-]+)/threads", self._create),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)", self._thread),
            ("GET", r"/api/threads/([A-Za-z0-9_.-]+)/events", self._events),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/messages", self._message),
            ("POST", r"/api/threads/([A-Za-z0-9_.-]+)/retry", self._retry),
        ]
        for verb, pattern, handler in routes:
            match = re.fullmatch(pattern, url.path)
            if match and verb == method:
                return handler(*match.groups(), payload=payload, query=query)
        return self._json(404, {"error": "not found"})

    def _login(self, body):
        try:
            password = json.loads(body or b"{}").get("password") or ""
        except (ValueError, AttributeError):
            password = ""
        if not config.check_password(self.cfg.password_scrypt, password):
            time.sleep(1)  # slow down guessing
            return self._json(401, {"error": "wrong password"})
        token = secrets.token_urlsafe(32)
        self.sessions.add(token)
        return self._json(200, {"ok": True}, {
            "Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"})

    def _contacts(self, payload=None, query=None):
        return self._json(200, [{"id": c.id, "name": c.name, "tier": c.tier, "provider": c.provider,
                                 "modes": list(c.modes)} for c in self.cfg.contacts])

    def _threads(self, contact_id, payload=None, query=None):
        contact = self.cfg.contact(contact_id)
        if contact is None:
            return self._json(404, {"error": "no such contact"})
        rows = self.store.threads_for(contact_id, tickets.ticket_tiers(contact))
        return self._json(200, [public_thread(r) for r in rows])

    def _create(self, contact_id, payload=None, query=None):
        contact = self.cfg.contact(contact_id)
        if contact is None:
            return self._json(404, {"error": "no such contact"})
        if "direct" not in contact.modes:
            return self._json(403, {"error": f"{contact.name} only works tickets"})
        payload = payload if isinstance(payload, dict) else {}
        repo, instruction = payload.get("repo"), (payload.get("instruction") or "").strip()
        if repo not in self.cfg.repos or not self.can_write(repo):
            return self._json(403, {"error": "repository is not on the allowlist or not writable"})
        if not instruction or len(instruction) > 8000:
            return self._json(400, {"error": "instruction must be 1-8000 characters"})
        tid = self.store.create_direct(contact_id, repo, instruction)
        self.wake.set()
        return self._json(201, public_thread(self.store.thread(tid)))

    def _thread(self, thread_id, payload=None, query=None):
        row = self.store.thread(thread_id)
        if row is None:
            return self._json(404, {"error": "no such thread"})
        data = public_thread(row)
        data["messages"] = [{"text": m["text"], "created_at": m["created_at"]}
                            for m in self.store.messages(thread_id)]
        return self._json(200, data)

    def _events(self, thread_id, payload=None, query=None):
        if self.store.thread(thread_id) is None:
            return self._json(404, {"error": "no such thread"})
        after = int((query.get("after") or ["0"])[0] or 0)
        items = self.store.events(thread_id, after=after)
        return self._json(200, {"items": items, "next": items[-1]["seq"] if items else after})

    def _message(self, thread_id, payload=None, query=None):
        text = (payload or {}).get("text") if isinstance(payload, dict) else None
        try:
            self.engine.post_message(thread_id, text or "")
        except PermissionError as exc:
            return self._json(403, {"error": str(exc)})
        except ValueError as exc:
            return self._json(400, {"error": str(exc)})
        self.wake.set()
        return self._json(202, {"ok": True})

    def _retry(self, thread_id, payload=None, query=None):
        self.engine.retry(thread_id)
        self.wake.set()
        return self._json(202, {"ok": True})

    def _static(self, path):
        if self.ui_dir is None:
            return 404, {"Content-Type": "text/plain"}, b"UI not built"
        target = (self.ui_dir / path.lstrip("/")).resolve()
        if not str(target).startswith(str(self.ui_dir.resolve())) or not target.is_file():
            target = self.ui_dir / "index.html"  # client-side routes
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return 200, {"Content-Type": kind}, target.read_bytes()

    # -- streaming (used by serve)
    def stream(self, thread_id, after, write, alive):
        """Push new events and thread changes until *alive()* is false."""
        version = self.store.thread(thread_id)["version"]
        last_ping = time.monotonic()
        while alive():
            for item in self.store.events(thread_id, after=after):
                after = item["seq"]
                write({"type": "event", **item})
            row = self.store.thread(thread_id)
            if row["version"] != version:
                version = row["version"]
                write({"type": "thread", "thread": public_thread(row)})
            if time.monotonic() - last_ping > 15:
                write(None)
                last_ping = time.monotonic()
            time.sleep(1)


def serve(app, host, port):
    class Handler(BaseHTTPRequestHandler):
        def _respond(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            url = urlsplit(self.path)
            match = re.fullmatch(r"/api/threads/([A-Za-z0-9_.-]+)/stream", url.path)
            if method == "GET" and match:
                return self._stream(match.group(1), url)
            status, headers, payload = app.handle(method, self.path, dict(self.headers), body)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _stream(self, thread_id, url):
            if not app.authed(dict(self.headers)) or app.store.thread(thread_id) is None:
                self.send_error(401 if not app.authed(dict(self.headers)) else 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            alive = [True]

            def write(item):
                try:
                    line = ": keepalive\n\n" if item is None else f"data: {json.dumps(item)}\n\n"
                    self.wfile.write(line.encode())
                    self.wfile.flush()
                except OSError:
                    alive[0] = False

            after = int((parse_qs(url.query).get("after") or ["0"])[0] or 0)
            app.stream(thread_id, after, write, lambda: alive[0])

        def do_GET(self):
            self._respond("GET")

        def do_POST(self):
            self._respond("POST")

        def log_message(self, fmt, *args):
            pass  # requests carry cookies; keep them out of the journal

    ThreadingHTTPServer((host, port), Handler).serve_forever()
```

`messenger/__main__.py`:

```python
"""python3 -m messenger — the Fleet Messenger service."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from messenger import capacity, config, engine, gitea, server, tickets, worker_events
from messenger.store import Store


def _loop(name, interval, wake, body):
    while True:
        try:
            body()
        except Exception as exc:  # noqa: BLE001 - a loop must outlive one bad pass
            print(f"messenger: {name} pass failed ({exc})", file=sys.stderr)
        if wake is not None:
            wake.wait(interval)
            wake.clear()
        else:
            time.sleep(interval)


def main():
    cfg = config.load()
    token_file = Path(os.environ.get("FLEET_GITEA_TOKEN_FILE")
                      or Path.home() / ".config/agent-fleet/gitea-token")
    token = token_file.read_text().strip()
    store = Store(Path(os.environ.get("FLEET_MESSENGER_DB")
                       or Path.home() / ".local/state/fleet-messenger/messenger.db"))
    client = gitea.Client(os.environ.get("GITEA_URL", "https://gitea.example"), token)
    eng = engine.Engine(store, cfg, client, capacity.Capacity(),
                        workspace_root=Path(os.environ["FLEET_WORKSPACE_ROOT"]), token=token)
    eng.recover()
    eng.reap_orphans()
    wake = threading.Event()

    def poll():
        live = tickets.sync(store)
        for thread in store.open_direct():
            attempt = store.current_attempt(thread["id"])
            if thread["state"] == "running" and attempt and attempt["key"]:
                live.append((thread["id"], eng.worker(attempt)))
        worker_events.poll_once(store, live)

    last_reap = [time.monotonic()]

    def run_engine():
        eng.tick()
        if time.monotonic() - last_reap[0] > 60:
            eng.reap_orphans()
            tickets.prune()
            last_reap[0] = time.monotonic()

    threading.Thread(target=_loop, args=("engine", 5, wake, run_engine), daemon=True).start()
    threading.Thread(target=_loop, args=("poller", 2, None, poll), daemon=True).start()
    app = server.App(cfg, store, eng, wake=wake, ui_dir=os.environ.get("FLEET_MESSENGER_UI"),
                     can_write=client.can_write)
    server.serve(app, os.environ.get("FLEET_MESSENGER_HOST", "0.0.0.0"),
                 int(os.environ.get("FLEET_MESSENGER_PORT", "8800")))


if __name__ == "__main__":
    main()
```

`Engine.worker(attempt)` (public since Task 7) builds the worker handle used by the poller.

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest test_messenger_server -v && python3 -m unittest discover -q 2>&1 | tail -3`
Expected: 9 server tests pass; full suite `OK`.

- [ ] **Step 5: Smoke-run locally**

```bash
mkdir -p /tmp/claude-1000/fm && cd /data/projects/Projects/Tech/Homelab/LocalAIDevStack/OpenHands/devhost
python3 - <<'E' > /tmp/claude-1000/fm/messenger.json
import json; from messenger import config
print(json.dumps({"contacts":[{"id":"local","name":"Local","tier":"local","provider":None,"modes":["tickets","direct"]}],
 "repos":["yalt/agent-integration-lab"],"password_scrypt":config.hash_password("pw"),"max_direct_workers":1}))
E
echo dummy > /tmp/claude-1000/fm/token
FLEET_MESSENGER_CONFIG=/tmp/claude-1000/fm/messenger.json FLEET_GITEA_TOKEN_FILE=/tmp/claude-1000/fm/token \
FLEET_MESSENGER_DB=/tmp/claude-1000/fm/m.db FLEET_WORKSPACE_ROOT=/tmp/claude-1000/fm/ws \
FLEET_VIEW_REGISTRY=/tmp/claude-1000/fm/registry.json FLEET_MESSENGER_PORT=8899 \
timeout 5 python3 -m messenger & sleep 2
curl -s -o /dev/null -w '%{http_code}\n' localhost:8899/api/contacts
curl -s -c /tmp/claude-1000/fm/c -X POST localhost:8899/login -d '{"password":"pw"}'
curl -s -b /tmp/claude-1000/fm/c localhost:8899/api/contacts
```

Expected: `401`, then `{"ok": true}`, then the one-contact list.

- [ ] **Step 6: Commit**

```bash
git add messenger/server.py messenger/__main__.py test_messenger_server.py
git commit -m "feat: serve the messenger API with login and live event streams"
```

---

### Task 11: Frontend scaffold and harvested renderers

**Files:**
- Create: `OpenHands/devhost/messenger-ui/` (`package.json`, `vite.config.ts`, `tsconfig.json`, `index.html`, `src/main.tsx`, `src/shims/*`, `scripts/harvest.py`, `THIRD_PARTY_NOTICES.md`)
- Create (copied by the harvest script, committed): `messenger-ui/src/openhands/**`

**Interfaces:**
- Produces: `npm run build` → `messenger-ui/dist/` with `index.html`; `src/openhands/components/conversation-events/chat/index.ts` exporting `EventMessage`, `shouldRenderEvent`, `getEventContent` as upstream.

- [ ] **Step 1: Scaffold**

```bash
cd OpenHands/devhost
npm create vite@latest messenger-ui -- --template react-ts
cd messenger-ui
npm install react@19.3.0 react-dom@19.3.0 react-i18next@17.0.14 i18next@26.4.2 \
  lucide-react@1.25.0 react-markdown@10.1.0 remark-gfm@4.0.1 zustand@5.0.14 clsx@2.1.1 tailwind-merge@3.7.0
npm install -D tailwindcss@4.3.3 @tailwindcss/vite vite-plugin-svgr@5.2.0 @playwright/test
```

These versions match upstream `package.json` at the pinned commit `a8c8fb377761fc7c562f19db1d9da75bba413cb9`.

- [ ] **Step 2: Write the harvest script** `scripts/harvest.py`

```python
"""Copy OpenHands' event renderers and their import closure at a pinned commit.

Usage: python3 scripts/harvest.py /path/to/OpenHands-checkout
The checkout must be at PINNED. Files go to src/openhands/<same path under src/>.
Imports listed in SHIMMED are not followed; vite.config.ts aliases them to src/shims/.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

PINNED = "a8c8fb377761fc7c562f19db1d9da75bba413cb9"
ENTRIES = [
    "src/components/conversation-events/chat/event-message.tsx",
    "src/components/conversation-events/chat/group-events.ts",
    "src/components/conversation-events/chat/event-message-components/index.ts",
    "src/components/conversation-events/chat/event-content-helpers/should-render-event.ts",
    "src/components/conversation-events/chat/event-content-helpers/get-event-content.tsx",
    "src/components/conversation-events/chat/index.ts",
]
SHIMMED = {
    "#/stores/conversation-store", "#/stores/model-store", "#/hooks/use-conversation-id",
    "#/i18n", "#/utils/custom-toast-handlers",
    "#/components/shared/buttons/conversation-confirmation-buttons",
    "#/components/features/chat/model-messages",
}
IMPORT = re.compile(r"""(?:import|export)[^'"]*?from\s+['"]([^'"]+)['"]|import\(['"]([^'"]+)['"]\)""")
EXTS = ["", ".ts", ".tsx", "/index.ts", "/index.tsx"]
LIMIT = 250


def resolve(root, current, spec):
    if spec.startswith("#/"):
        base = root / "src" / spec[2:]
    elif spec.startswith("."):
        base = (current.parent / spec)
    else:
        return None  # npm package
    spec_path = spec.split("?")[0]
    base = Path(str(base).split("?")[0])
    for ext in EXTS:
        candidate = Path(str(base) + ext)
        if candidate.is_file():
            return candidate
    raise SystemExit(f"cannot resolve {spec_path} from {current}")


def main():
    root = Path(sys.argv[1]).resolve()
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
    if head != PINNED:
        raise SystemExit(f"checkout is at {head}, expected {PINNED}")
    out = Path(__file__).resolve().parent.parent / "src/openhands"
    seen, queue = set(), [root / e for e in ENTRIES]
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        if len(seen) > LIMIT:
            raise SystemExit(f"closure exceeds {LIMIT} files; add the offending import to SHIMMED")
        if path.suffix not in {".ts", ".tsx"}:
            continue  # svg, json: copied, not parsed
        for match in IMPORT.finditer(path.read_text()):
            spec = match.group(1) or match.group(2)
            if spec.split("?")[0] in SHIMMED:
                continue
            found = resolve(root, path, spec)
            if found is not None:
                queue.append(found)
    for path in sorted(seen):
        if ".test." in path.name:
            continue
        target = out / path.relative_to(root / "src")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    print(f"copied {len(seen)} files into {out}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 3: Run the harvest**

```bash
git clone --filter=blob:none https://github.com/OpenHands/OpenHands /tmp/claude-1000/openhands-src
git -C /tmp/claude-1000/openhands-src checkout a8c8fb377761fc7c562f19db1d9da75bba413cb9
python3 scripts/harvest.py /tmp/claude-1000/openhands-src
```

Expected: `copied N files` with N ≤ 250. If it stops with "closure exceeds", read the last few resolved paths, find the import that pulls in unrelated app code (a page, an API client, a query hook), add it to `SHIMMED`, write a shim for it in Step 4, and rerun.

- [ ] **Step 4: Shims and aliases**

`src/shims/conversation-store.ts`:

```ts
import { create } from "zustand";

// The harvested renderers read a handful of conversation-level flags. The
// messenger has none of Canvas's interactive state, so every flag is inert.
export const useConversationStore = create<Record<string, unknown>>(() => ({}));
export default useConversationStore;
```

`src/shims/model-store.ts`:

```ts
import { create } from "zustand";

export const useModelStore = create<{ entriesByConversation: Record<string, never[]> }>(() => ({
  entriesByConversation: {},
}));
```

`src/shims/use-conversation-id.ts`:

```ts
export const useConversationId = () => ({ conversationId: "" });
export const useOptionalConversationId = () => ({ conversationId: undefined as string | undefined });
```

`src/shims/i18n.ts`:

```ts
import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import translation from "../openhands/i18n/translation.json";

// Upstream keeps every language in one file keyed by message id then locale.
const en: Record<string, string> = {};
for (const [key, locales] of Object.entries(translation as Record<string, Record<string, string>>)) {
  en[key] = locales.en ?? key;
}
void i18n.use(initReactI18next).init({
  lng: "en",
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});
export default i18n;
export * from "../openhands/i18n/declaration";
```

Copy `src/i18n/translation.json` and `src/i18n/declaration.ts` from the pinned checkout into `src/openhands/i18n/` by hand. The harvest skips `#/i18n` itself because upstream's `index.ts` wires the full app's language detection.

`src/shims/toast.ts`:

```ts
export const displaySuccessToast = (_: string) => {};
export const displayErrorToast = (message: string) => console.error(message);
```

`src/shims/empty-component.tsx`:

```tsx
export const ConversationConfirmationButtons = () => null;
export const ModelMessages = () => null;
```

`vite.config.ts`:

```ts
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import svgr from "vite-plugin-svgr";
import { fileURLToPath } from "node:url";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));

export default defineConfig({
  plugins: [react(), tailwindcss(), svgr()],
  resolve: {
    alias: [
      { find: "#/stores/conversation-store", replacement: here("./src/shims/conversation-store.ts") },
      { find: "#/stores/model-store", replacement: here("./src/shims/model-store.ts") },
      { find: "#/hooks/use-conversation-id", replacement: here("./src/shims/use-conversation-id.ts") },
      { find: /^#\/i18n$/, replacement: here("./src/shims/i18n.ts") },
      { find: "#/utils/custom-toast-handlers", replacement: here("./src/shims/toast.ts") },
      { find: "#/components/shared/buttons/conversation-confirmation-buttons",
        replacement: here("./src/shims/empty-component.tsx") },
      { find: "#/components/features/chat/model-messages", replacement: here("./src/shims/empty-component.tsx") },
      { find: /^#\/(.*)$/, replacement: here("./src/openhands/$1") },
    ],
  },
  server: { proxy: { "/api": "http://localhost:8899", "/login": "http://localhost:8899" } },
});
```

Add the same `#/*` path mapping to `tsconfig.json` (`"paths": {"#/*": ["./src/openhands/*"]}` plus one entry per shim, listed before the wildcard).

`THIRD_PARTY_NOTICES.md`: the full MIT license text from the pinned checkout's `LICENSE` file, headed "Code under `src/openhands/` is copied from https://github.com/OpenHands/OpenHands at commit a8c8fb377761fc7c562f19db1d9da75bba413cb9."

- [ ] **Step 5: Type-check and build**

Run: `npx tsc --noEmit -p . && npm run build`
Expected: no errors; `dist/index.html` exists. For each remaining unresolved import, add a shim (same pattern as above, an inert value or a component returning `null`) and an alias; do not edit files under `src/openhands/`.

- [ ] **Step 6: Commit**

```bash
git add messenger-ui ':!messenger-ui/node_modules' ':!messenger-ui/dist'
git commit -m "feat: scaffold the messenger UI with OpenHands event renderers"
```

Add `messenger-ui/node_modules/` and `messenger-ui/dist/` to `OpenHands/devhost/.gitignore` (create it if missing) in the same commit.

---

### Task 12: Messenger UI screens

**Files:**
- Create: `messenger-ui/src/api.ts`, `src/App.tsx`, `src/Login.tsx`, `src/Contacts.tsx`, `src/Threads.tsx`, `src/ThreadView.tsx`, `src/NewTask.tsx`, `src/index.css`
- Test: `messenger-ui/tests/messenger.spec.ts`, `messenger-ui/playwright.config.ts`

**Interfaces:**
- Consumes: the API in Task 10; harvested `EventMessage`, `shouldRenderEvent` from `#/components/conversation-events/chat`.

- [ ] **Step 1: API client** `src/api.ts`

```ts
export type Contact = { id: string; name: string; tier: string; provider: string | null; modes: string[] };
export type Thread = {
  id: string; kind: "direct" | "ticket"; contact: string | null; repo: string; title: string | null;
  instruction: string | null; state: string; reason: string; pr_number: number | null; pr_url: string | null;
  followups: number; created_at: string; updated_at: string; readonly: boolean;
  messages?: { text: string; created_at: string }[];
};
export type CachedEvent = { seq: number; event: { id: string; kind?: string; [k: string]: unknown } };

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...init });
  if (res.status === 401) throw new Error("login");
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error ?? `HTTP ${res.status}`);
  return body as T;
}

export const api = {
  login: (password: string) => call<{ ok: true }>("/login", { method: "POST", body: JSON.stringify({ password }) }),
  contacts: () => call<Contact[]>("/api/contacts"),
  threads: (contact: string) => call<Thread[]>(`/api/contacts/${contact}/threads`),
  thread: (id: string) => call<Thread>(`/api/threads/${id}`),
  events: (id: string, after = 0) => call<{ items: CachedEvent[]; next: number }>(`/api/threads/${id}/events?after=${after}`),
  create: (contact: string, repo: string, instruction: string) =>
    call<Thread>(`/api/contacts/${contact}/threads`, { method: "POST", body: JSON.stringify({ repo, instruction }) }),
  message: (id: string, text: string) => call(`/api/threads/${id}/messages`, { method: "POST", body: JSON.stringify({ text }) }),
  retry: (id: string) => call(`/api/threads/${id}/retry`, { method: "POST" }),
};

export function stream(id: string, after: number, onEvent: (e: CachedEvent) => void, onThread: (t: Thread) => void) {
  const source = new EventSource(`/api/threads/${id}/stream?after=${after}`);
  source.onmessage = (msg) => {
    const data = JSON.parse(msg.data);
    if (data.type === "event") onEvent({ seq: data.seq, event: data.event });
    if (data.type === "thread") onThread(data.thread);
  };
  return () => source.close();
}
```

- [ ] **Step 2: Screens**

`src/App.tsx`:

```tsx
import { useEffect, useState } from "react";
import "./shims/i18n";
import { api, Contact, Thread } from "./api";
import { Login } from "./Login";
import { Contacts } from "./Contacts";
import { Threads } from "./Threads";
import { ThreadView } from "./ThreadView";

export function App() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [contacts, setContacts] = useState<Contact[]>([]);
  const [contact, setContact] = useState<Contact | null>(null);
  const [thread, setThread] = useState<Thread | null>(null);

  useEffect(() => {
    api.contacts().then((c) => { setContacts(c); setContact(c[0] ?? null); setAuthed(true); })
      .catch(() => setAuthed(false));
  }, [authed]);

  if (authed === false) return <Login onDone={() => setAuthed(null)} />;
  if (authed === null) return null;
  return (
    <div className="grid h-screen grid-cols-[14rem_22rem_1fr] bg-neutral-950 text-neutral-100">
      <Contacts contacts={contacts} selected={contact} onSelect={(c) => { setContact(c); setThread(null); }} />
      {contact && <Threads contact={contact} selected={thread} onSelect={setThread} />}
      {thread ? <ThreadView key={thread.id} threadId={thread.id} /> : <div className="p-6 text-neutral-500">Pick a thread</div>}
    </div>
  );
}
```

`src/Login.tsx`:

```tsx
import { FormEvent, useState } from "react";
import { api } from "./api";

export function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    api.login(password).then(onDone).catch(() => setError("Wrong password"));
  };
  return (
    <form onSubmit={submit} className="mx-auto mt-40 flex w-72 flex-col gap-3 text-neutral-100">
      <h1 className="text-xl">Fleet Messenger</h1>
      <input aria-label="Password" type="password" value={password} onChange={(e) => setPassword(e.target.value)}
        className="rounded bg-neutral-800 px-3 py-2" autoFocus />
      <button className="rounded bg-violet-700 px-3 py-2">Sign in</button>
      {error && <p className="text-red-400">{error}</p>}
    </form>
  );
}
```

`src/Contacts.tsx`:

```tsx
import { Contact } from "./api";

export function Contacts({ contacts, selected, onSelect }:
  { contacts: Contact[]; selected: Contact | null; onSelect: (c: Contact) => void }) {
  return (
    <nav className="border-r border-neutral-800 p-2">
      {contacts.map((c) => (
        <button key={c.id} onClick={() => onSelect(c)}
          className={`block w-full rounded px-3 py-2 text-left ${selected?.id === c.id ? "bg-neutral-800" : ""}`}>
          <div>{c.name}</div>
          <div className="text-xs text-neutral-500">{c.provider ?? c.tier} · {c.modes.join(", ")}</div>
        </button>
      ))}
    </nav>
  );
}
```

`src/Threads.tsx`:

```tsx
import { useEffect, useState } from "react";
import { api, Contact, Thread } from "./api";
import { NewTask } from "./NewTask";

export function Threads({ contact, selected, onSelect }:
  { contact: Contact; selected: Thread | null; onSelect: (t: Thread) => void }) {
  const [threads, setThreads] = useState<Thread[]>([]);
  const load = () => api.threads(contact.id).then(setThreads);
  useEffect(() => { load(); const t = setInterval(load, 5000); return () => clearInterval(t); }, [contact.id]);
  return (
    <section className="flex flex-col border-r border-neutral-800">
      {contact.modes.includes("direct") && <NewTask contact={contact} onCreated={(t) => { load(); onSelect(t); }} />}
      <ul className="flex-1 overflow-y-auto">
        {threads.map((t) => (
          <li key={t.id}>
            <button onClick={() => onSelect(t)}
              className={`block w-full px-3 py-2 text-left ${selected?.id === t.id ? "bg-neutral-800" : ""}`}>
              <div className="truncate">{t.kind === "ticket" ? `#${t.title ?? ""}` : t.instruction}</div>
              <div className="text-xs text-neutral-500">{t.repo} · {t.state}{t.readonly ? " · ticket" : ""}</div>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
```

For ticket rows, show `#<issue> <title>`; add `issue: number | null` to the `Thread` type and to `PUBLIC_THREAD` in `server.py` (with its test assertion) in this task.

`src/NewTask.tsx`:

```tsx
import { FormEvent, useState } from "react";
import { api, Contact, Thread } from "./api";

export function NewTask({ contact, onCreated }: { contact: Contact; onCreated: (t: Thread) => void }) {
  const [repo, setRepo] = useState("");
  const [instruction, setInstruction] = useState("");
  const [error, setError] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    api.create(contact.id, repo.trim(), instruction).then((t) => { setInstruction(""); setError(""); onCreated(t); })
      .catch((err) => setError(err.message));
  };
  return (
    <form onSubmit={submit} className="flex flex-col gap-2 border-b border-neutral-800 p-3">
      <input aria-label="Repository" placeholder="owner/repo" value={repo} onChange={(e) => setRepo(e.target.value)}
        className="rounded bg-neutral-800 px-2 py-1" />
      <textarea aria-label="Instruction" placeholder={`What should ${contact.name} do?`} value={instruction}
        onChange={(e) => setInstruction(e.target.value)} rows={3} className="rounded bg-neutral-800 px-2 py-1" />
      <button className="rounded bg-violet-700 px-2 py-1">Send</button>
      {error && <p className="text-sm text-red-400">{error}</p>}
    </form>
  );
}
```

`src/ThreadView.tsx`:

```tsx
import { FormEvent, useEffect, useMemo, useState } from "react";
import { EventMessage, shouldRenderEvent } from "#/components/conversation-events/chat";
import { api, CachedEvent, stream, Thread } from "./api";

export function ThreadView({ threadId }: { threadId: string }) {
  const [thread, setThread] = useState<Thread | null>(null);
  const [events, setEvents] = useState<CachedEvent[]>([]);
  const [text, setText] = useState("");

  useEffect(() => {
    let closed = false, close = () => {};
    (async () => {
      setThread(await api.thread(threadId));
      let after = 0, all: CachedEvent[] = [];
      for (;;) {
        const page = await api.events(threadId, after);
        all = all.concat(page.items);
        if (page.items.length === 0) break;
        after = page.next;
      }
      if (closed) return;
      setEvents(all);
      close = stream(threadId, after,
        (e) => setEvents((prev) => (prev.some((p) => p.seq === e.seq) ? prev : [...prev, e])),
        (t) => setThread((prev) => ({ ...prev, ...t })));
    })();
    return () => { closed = true; close(); };
  }, [threadId]);

  const all = useMemo(() => events.map((e) => e.event), [events]);
  const visible = useMemo(() => all.filter((e) => shouldRenderEvent(e as never)), [all]);

  const send = (e: FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;
    api.message(threadId, text).then(() => setText(""));
  };

  if (!thread) return null;
  return (
    <main className="flex h-screen flex-col">
      <header className="flex items-center gap-3 border-b border-neutral-800 px-4 py-2">
        <span className="font-medium">{thread.repo}</span>
        <span className="rounded bg-neutral-800 px-2 text-xs" data-testid="state">{thread.state}</span>
        {thread.pr_url && <a className="text-violet-400" href={thread.pr_url} target="_blank">PR #{thread.pr_number}</a>}
        {thread.state === "stalled" && <button onClick={() => api.retry(threadId)} className="ml-auto rounded bg-neutral-800 px-2">Retry</button>}
      </header>
      {thread.reason && <div className="bg-amber-950 px-4 py-1 text-sm text-amber-200">{thread.reason}</div>}
      <div className="flex-1 space-y-2 overflow-y-auto p-4">
        {thread.instruction && <div className="rounded bg-violet-950 p-2">{thread.instruction}</div>}
        {visible.map((event, i) => (
          <EventMessage key={String(event.id)} event={event as never} messages={all as never}
            isLastMessage={i === visible.length - 1} isInLast10Actions={i >= visible.length - 10} />
        ))}
      </div>
      {thread.readonly ? (
        <div className="border-t border-neutral-800 p-3 text-sm text-neutral-500">Ticket thread · discuss on the Gitea issue</div>
      ) : (
        <form onSubmit={send} className="flex gap-2 border-t border-neutral-800 p-3">
          <input aria-label="Message" value={text} onChange={(e) => setText(e.target.value)}
            className="flex-1 rounded bg-neutral-800 px-3 py-2" placeholder="Steer or follow up (optional)" />
          <button className="rounded bg-violet-700 px-3">Send</button>
        </form>
      )}
    </main>
  );
}
```

`EventMessage`'s exact props come from the harvested `event-message.tsx`. Before writing this file, open `src/openhands/components/conversation-events/chat/event-message.tsx`, read its props interface, and pass exactly those props; the four shown above are the ones it needs at the pinned commit, and the type-check in Step 4 confirms them.

`src/main.tsx`: render `<App />` into `#root` and import `./index.css`, which contains `@import "tailwindcss";`.

- [ ] **Step 3: Playwright check** `tests/messenger.spec.ts`

```ts
import { expect, test } from "@playwright/test";

test("login, open a contact, start a task, see it queued", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: /Local/ })).toBeVisible();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Add a --version flag");
  await page.getByRole("button", { name: "Send" }).first().click();
  await expect(page.getByTestId("state")).toHaveText(/queued|starting|running/);
});
```

`playwright.config.ts` starts the backend from Task 10 Step 5 with `FLEET_MESSENGER_UI=dist`, a config allowlisting `yalt/agent-integration-lab`, and `max_direct_workers: 1`. Use `webServer: { command: "...", port: 8899, reuseExistingServer: false }` and `use: { baseURL: "http://localhost:8899" }`. The engine will fail to launch (dummy token), which leaves the thread `queued` with a reason. That is the expected state for this check.

- [ ] **Step 4: Verify**

Run: `npx tsc --noEmit -p . && npm run build && npx playwright install chromium && npx playwright test`
Expected: type-check clean, build succeeds, 1 Playwright test passes.

- [ ] **Step 5: Commit**

```bash
git add messenger-ui/src messenger-ui/tests messenger-ui/playwright.config.ts ../devhost/messenger/server.py test_messenger_server.py
git commit -m "feat: add contacts, threads, and live thread view to the messenger UI"
```

---

### Task 13: Service unit and deploy

**Files:**
- Create: `OpenHands/devhost/fleet-messenger.service`
- Modify: `OpenHands/devhost/deploy.sh`, `OpenHands/devhost/test_deploy.py`

- [ ] **Step 1: Unit file**

```ini
[Unit]
Description=Fleet Messenger: contacts, direct tasks, and live agent threads
After=network-online.target fleet-broker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/agent-fleet/controller
Environment=PYTHONPATH=%h/agent-fleet/controller
Environment=FLEET_WORKSPACE_ROOT=%h/openhands/projects
Environment=FLEET_BROKER_SOCKET=%h/agent-fleet/broker/admin.sock
Environment=FLEET_BROKER_URL=http://172.17.0.1:8790
Environment=FLEET_MESSENGER_UI=%h/agent-fleet/messenger-ui
Environment=FLEET_MESSENGER_PORT=8800
EnvironmentFile=-%h/.config/agent-fleet/worker-image.env
ExecStart=/usr/bin/python3 -u -m messenger
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
```

- [ ] **Step 2: Extend `deploy.sh`**

- Add `messenger/*.py` to `files` with the same `find` pattern used for `fleet/` and `broker/`.
- After the existing scanner steps: build the UI locally (`(cd "$SRC/messenger-ui" && npm ci && npm run build)`), stream `messenger-ui/dist` to `$HOME/agent-fleet/messenger-ui` with `tar`, install `fleet-messenger.service` like `fleet-broker.service`, and enable it only if `~/.config/agent-fleet/messenger.json` exists:

```bash
scp "$SRC/fleet-messenger.service" "$HOST:/tmp/fleet-messenger.service"
ssh "$HOST" "install -m 0644 /tmp/fleet-messenger.service \$HOME/.config/systemd/user/fleet-messenger.service \
  && rm -f /tmp/fleet-messenger.service && systemctl --user daemon-reload \
  && if [ -f \$HOME/.config/agent-fleet/messenger.json ]; then systemctl --user enable fleet-messenger.service \
       && systemctl --user restart fleet-messenger.service; \
     else echo 'messenger: no ~/.config/agent-fleet/messenger.json; not started'; fi"
```

Restarting the messenger is safe while direct workers run: `recover()` resumes them.

- [ ] **Step 3: Extend `test_deploy.py`**

Add one test in the existing style asserting that the file list built by `deploy.sh` includes `messenger/engine.py` and that the script references `fleet-messenger.service` and `messenger-ui/dist`. Read `test_deploy.py` first and copy the way it already inspects `deploy.sh`.

- [ ] **Step 4: Run tests and commit**

Run: `python3 -m unittest test_deploy -v && python3 -m unittest discover -q 2>&1 | tail -3`
Expected: `OK`.

```bash
git add fleet-messenger.service deploy.sh test_deploy.py
git commit -m "feat: deploy the messenger as a user service"
```

- [ ] **Step 5: STOP: ask the user before deploying**

Show the user the diff summary (`git log --oneline master..HEAD`) and ask for approval to:
1. push `feat/fleet-messenger` to origin,
2. run `bash OpenHands/devhost/deploy.sh` (it also redeploys the scanner with the Task 1 refactor),
3. create `~/.config/agent-fleet/messenger.json` on devhost with the four contacts from the spec and the allowlist the user names, then have the user run `ssh -t yalt@192.168.1.154 'cd ~/agent-fleet/controller && python3 -m messenger.passwd'` themselves (the password is theirs to type).

Do not proceed until the user says yes.

---

### Task 14: Live end-to-end on devhost

Requires the user's approval from Task 13 Step 5.

- [ ] **Step 1: Health**

```bash
ssh yalt@192.168.1.154 'systemctl --user is-active fleet-messenger.service fleet-broker.service agent-fleet-scan.timer; journalctl --user -u fleet-messenger.service -n 20 -o cat'
```

Expected: three `active`; no tracebacks.

- [ ] **Step 2: Local direct task**

In the browser at `http://192.168.1.154:8800`, as Local, send `yalt/agent-integration-lab`: a small, testable change the user picks. Record the time sent. Expected: `running` within 60 seconds; events stream in; ends `merged` with a PR into `integration`; no scanner run was needed (check `journalctl --user -u agent-fleet-scan.service --since <time>` shows no claim of it).

- [ ] **Step 3: Claude direct task**

Same with the Claude contact. If Claude is over the gate, the thread must show `queued` with the usage reason. That is a pass for the gate. Rerun when Claude is under the gate to finish the check.

- [ ] **Step 4: Steering and ticket view**

While one task runs, send a message and confirm it appears as a user event in the stream. Open a ticket thread (any running scanner worker) and confirm it is read-only and shows live events.

- [ ] **Step 5: Restart resilience**

While a direct task runs: `ssh yalt@192.168.1.154 systemctl --user restart fleet-messenger.service`. Expected: the thread continues and finishes; no orphan `fleet-direct-*` remains (`docker ps --filter name=fleet-direct-`).

- [ ] **Step 6: Record results**

Add a note to bead `lads-805` with the thread ids, PR numbers, and timings (`bd update lads-805 --notes "..."`). File a bead for every failure found.

---

### Task 15: Remove Canvas (separate approval)

Requires a fresh, explicit go-ahead from the user after Task 14 passes. This task deletes code and stops a container.

- [ ] **Step 1: Ask the user**, listing exactly what goes: the `openhands-agent-canvas` compose service, the "Agent fleet scan" automation, `fleet/native_canvas.py`, `fleet/canvas_mirror.py`, `fleet/view.py`, `fleet/view_events.py`, `fleet-view.service`, `canvas-extension/`, the scanner's `canvas()`, `canvas_key()`, `own_conversation_id`, `drain_pending_deletions`, `queue_self_for_deletion`, `run_conversation`, every `native_canvas` branch, `FLEET_CANVAS_PUBLIC_URL`, and their tests.

- [ ] **Step 2: Remove the code** in one commit per area (scanner Canvas helpers; native backend; view/mirror/extension), running the full suite after each. Expected after each: `OK` (the test count drops by the deleted tests only).

- [ ] **Step 3: Stop Canvas on devhost** (`docker compose -f ~/openhands/compose.yaml stop openhands-agent-canvas`, then remove the service from `compose.yaml` with a dated backup) and redeploy.

- [ ] **Step 4: Close beads:** `lads-jug`, `lads-mcj`; update `lads-4wy` to drop the Canvas-mirror scope.

---

## Self-review notes

- **Spec coverage:** contacts and allowlist (T2), store and no Beads writes (T3), Gitea and capacity with pinned/umbrella providers (T4), event cache and steering transport (T5), immediate launch (T6), verify/publish with assumptions (T7), CI/merge/merge race/follow-ups/retry/restart/orphans (T8), ticket threads (T9), API/login/SSE/secret hygiene (T10), lifted renderers with MIT notice (T11), UI (T12), service and deploy (T13), live checks (T14), Canvas removal after approval (T15).
- **Deliberate deviations recorded in the spec:** `.fleet-assumptions.md` instead of `ASSUMPTIONS.md`; ticket threads are listed under contacts with `tickets` mode and the matching public tier.
- **Known judgment calls for reviewers:** the harvested closure size (T11 Step 3) is not knowable until it runs; `EventMessage` props must be confirmed against the pinned source (T12 Step 2).
