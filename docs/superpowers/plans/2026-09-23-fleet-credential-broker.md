# Fleet Credential Broker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let isolated fleet workers run the Claude and Codex tiers on the operator's subscriptions without any reusable credential entering a worker container.

**Architecture:** A stdlib-Python host service, `fleet-broker`, owns the OAuth logins. Workers get a random per-attempt token and a base URL pointing at the broker. The broker checks the token, budget, deadline, path, model, size, and concurrency; swaps in the real OAuth header; forwards to Headroom; and meters usage. The scanner registers a grant before launch and revokes it whenever it stops a worker, over a 0600 Unix socket.

**Tech Stack:** Python 3.13 stdlib only (`http.server`, `http.client`, `socketserver`, `threading`, `unittest`), Docker CLI, systemd user units, Node ACP adapters preinstalled in a derived worker image.

**Spec:** `docs/superpowers/specs/2026-09-23-fleet-credential-broker-design.md`

## Global Constraints

- Stdlib only. No third-party Python dependencies anywhere in `OpenHands/devhost/`.
- Tests use `unittest` and live beside the code as `OpenHands/devhost/test_*.py`, starting with `sys.path.insert(0, str(Path(__file__).parent))`. Run the whole suite with `cd OpenHands/devhost && python -m pytest -q`.
- Worker listener: `172.17.0.1:8790`. Upstream (Headroom): `http://172.17.0.1:8787`.
- Broker home: `~/agent-fleet/broker` (0700). Admin socket `admin.sock` (0600). Credentials `credentials/claude/.credentials.json` and `credentials/codex/auth.json` (files 0600, directories 0700). Usage records `usage/<worker>.json`.
- Worker names match `^fleet-worker-[0-9a-f]{16}$` (what `isolation._name("worker")` already produces).
- Defaults: budget 3,000,000 tokens and deadline 7,200 s per attempt; `.fleet.json` keys `broker_budget` and `broker_deadline_seconds`. Body limit 4 MiB. At most 4 concurrent requests per worker. Truncated Codex streams without `max_output_tokens` are charged 32,000 output tokens.
- Allow-lists. Claude: `POST /v1/messages`, `POST /v1/messages/count_tokens`; models with prefix `claude-opus-`, `claude-sonnet-`, `claude-haiku-`. Codex: `POST /v1/responses`; models with prefix `gpt-5`.
- Refusal statuses: unknown/revoked token 401, deadline 401, budget 429, path/model/size/concurrency 403, provider needs login 503.
- Injected headers. Claude: `Authorization: Bearer <accessToken>`, and `oauth-2025-04-20` appended to `anthropic-beta` (set if absent). Codex: `Authorization: Bearer <access_token>`, `ChatGPT-Account-Id: <account_id>`.
- Never log or persist request bodies, headers, worker tokens, or OAuth tokens. The worker token is never written to Beads.
- Codex tier model: `gpt-5.6-terra`. ACP adapters: `@agentclientprotocol/claude-agent-acp@0.81.1`, `@agentclientprotocol/codex-acp@1.13.1`.
- Git policy: commit after each task on branch `feat/fleet-credential-broker`. Do not push or deploy until the Rollout tasks.

## File Structure

| File | Responsibility |
|------|----------------|
| `OpenHands/devhost/fleet/subscription.py` (modify) | Add public `refresh_claude(home, http, now)` / `refresh_codex(home, http, now)` used by the broker. |
| `OpenHands/devhost/broker/__init__.py` (create) | Package marker. |
| `OpenHands/devhost/broker/grants.py` (create) | Grant table: register, check, admit/finish, charge, deny, revoke, usage records. |
| `OpenHands/devhost/broker/meter.py` (create) | Count tokens from Anthropic/OpenAI JSON and SSE responses, including the truncation charge. |
| `OpenHands/devhost/broker/credentials.py` (create) | Credential store: auth headers per provider, single-flight refresh, `needs-login` state, window status. |
| `OpenHands/devhost/broker/proxy.py` (create) | Worker-facing HTTP proxy: checks, header swap, streaming forward, metering, logging. |
| `OpenHands/devhost/broker/admin.py` (create) | JSON-lines admin protocol over the Unix socket. |
| `OpenHands/devhost/broker/service.py` (create) | Process entry point wiring the pieces together. |
| `OpenHands/devhost/broker/login.py` (create) | Operator login into the broker store via a throwaway container home. |
| `OpenHands/devhost/fleet/broker_client.py` (create) | Scanner-side socket client and per-provider worker environment. |
| `OpenHands/devhost/fleet/project.py` (modify) | `broker_budget` and `broker_deadline_seconds` defaults and validation. |
| `OpenHands/devhost/fleet/isolation.py` (modify) | `new_worker_name()`; `start_worker(..., name=, env=)`. |
| `OpenHands/devhost/agent-fleet-scan.py` (modify) | Broker-backed frontier launch, revoke on stop, broker-backed usage, Codex model and ACP commands. |
| `OpenHands/devhost/worker-image/Dockerfile` (create) | Derived worker image with pinned ACP adapters. |
| `OpenHands/devhost/fleet-broker.service` (create) | systemd user unit for the broker. |
| `OpenHands/devhost/agent-fleet-scan.service` (modify) | Broker socket/URL and worker image environment. |
| `OpenHands/devhost/deploy.sh` (modify) | Ship `broker/`, build the image, install and restart the broker. |
| `OpenHands/devhost/test_fleet_subscription.py` (modify), `test_broker_grants.py`, `test_broker_meter.py`, `test_broker_credentials.py`, `test_broker_proxy.py`, `test_broker_admin.py`, `test_broker_login.py`, `test_fleet_broker_client.py` (create), `test_fleet_project.py`, `test_fleet_isolation.py`, `test_agent_fleet_scan.py` (modify) | Tests. |

---

### Task 1: Public refresh helpers in `fleet/subscription.py`

**Files:**
- Modify: `OpenHands/devhost/fleet/subscription.py` (after `codex_window`)
- Test: `OpenHands/devhost/test_fleet_subscription.py`

**Interfaces:**
- Produces: `subscription.refresh_claude(home: Path, http, now: float) -> dict` (returns the new `claudeAiOauth` mapping, file rewritten atomically); `subscription.refresh_codex(home: Path, http, now: float) -> dict` (returns the new `tokens` mapping). Both raise `PollError` on failure and leave the file unchanged.

- [ ] **Step 1: Write the failing tests** (append to `test_fleet_subscription.py`; match its existing imports and fake-HTTP style)

```python
class PublicRefreshTests(unittest.TestCase):
    def test_refresh_claude_rewrites_credentials(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / ".credentials.json"
            path.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "old-access", "refreshToken": "old-refresh", "expiresAt": 0}}))
            def http(method, url, headers, body):
                self.assertEqual(url, subscription.CLAUDE_TOKEN_URL)
                return 200, json.dumps({"access_token": "new-access", "refresh_token": "new-refresh",
                                        "expires_in": 3600}).encode()
            oauth = subscription.refresh_claude(Path(home), http, 1000.0)
            self.assertEqual(oauth["accessToken"], "new-access")
            saved = json.loads(path.read_text())["claudeAiOauth"]
            self.assertEqual(saved["refreshToken"], "new-refresh")
            self.assertEqual(saved["expiresAt"], 4_600_000)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_failed_claude_refresh_keeps_the_old_file(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / ".credentials.json"
            original = json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 0}})
            path.write_text(original)
            with self.assertRaises(subscription.PollError):
                subscription.refresh_claude(Path(home), lambda *args: (400, b"{}"), 1000.0)
            self.assertEqual(path.read_text(), original)

    def test_refresh_codex_rewrites_tokens(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "auth.json"
            path.write_text(json.dumps({"tokens": {"access_token": "old", "refresh_token": "r",
                                                   "account_id": "acct"}}))
            http = lambda *args: (200, json.dumps({"access_token": "new", "refresh_token": "r2"}).encode())
            tokens = subscription.refresh_codex(Path(home), http, 1000.0)
            self.assertEqual(tokens["access_token"], "new")
            self.assertEqual(json.loads(path.read_text())["tokens"]["account_id"], "acct")
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_subscription.py -k PublicRefresh`
Expected: FAIL with `AttributeError: module 'fleet.subscription' has no attribute 'refresh_claude'`

- [ ] **Step 3: Implement** (insert after `codex_window`)

```python
def refresh_claude(home, http, now):
    """Refresh a Claude login in *home* and return its new OAuth mapping."""
    path = Path(home) / ".credentials.json"
    data = _read_json(path)
    oauth = data.get("claudeAiOauth") or {}
    if not oauth.get("refreshToken"):
        raise PollError(f"{path} has no refreshToken")
    return _refresh_claude(path, data, oauth, http, now)


def refresh_codex(home, http, now):
    """Refresh a Codex login in *home* and return its new token mapping."""
    path = Path(home) / "auth.json"
    data = _read_json(path)
    tokens = data.get("tokens") or {}
    if not tokens.get("refresh_token"):
        raise PollError(f"{path} has no refresh_token")
    return _refresh_codex(path, data, tokens, http, now)
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_subscription.py`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/subscription.py OpenHands/devhost/test_fleet_subscription.py
git commit -m "feat: expose subscription refresh for the credential broker"
```

---

### Task 2: Grant table (`broker/grants.py`)

**Files:**
- Create: `OpenHands/devhost/broker/__init__.py` (empty), `OpenHands/devhost/broker/grants.py`
- Test: `OpenHands/devhost/test_broker_grants.py`

**Interfaces:**
- Produces:
  - `class Refused(Exception)` with attributes `status: int`, `reason: str`.
  - `WORKER_NAME: re.Pattern`, `PROVIDERS = ("claude", "codex")`, `MAX_CONCURRENT = 4`.
  - `@dataclass class Grant` with fields `worker: str`, `provider: str`, `budget: int`, `deadline: float`, `input_tokens: int = 0`, `output_tokens: int = 0`, `requests: int = 0`, `denied: int = 0`, `active: int = 0`.
  - `class GrantTable(usage_dir: Path, clock=time.time)` with methods `register(worker, provider, token_budget, deadline_seconds) -> str`, `check(token: str | None) -> Grant` (raises `Refused`), `admit(grant) -> None` (raises `Refused` 403 at the concurrency limit, and increments `requests`), `finish(grant) -> None`, `charge(grant, input_tokens, output_tokens) -> None`, `deny(grant) -> None`, `revoke(worker) -> dict`, `usage(grant) -> dict`.
  - Usage dict shape: `{"worker", "provider", "input_tokens", "output_tokens", "requests", "denied"}`.

- [ ] **Step 1: Write the failing tests**

```python
"""Grant lifecycle tests for the fleet credential broker."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import grants

WORKER = "fleet-worker-0123456789abcdef"


class GrantTableTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.now = [1000.0]
        self.table = grants.GrantTable(Path(self.tempdir.name), clock=lambda: self.now[0])

    def refused(self, status, reason, call, *args):
        with self.assertRaises(grants.Refused) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), (status, reason))

    def test_registered_token_resolves_to_its_grant(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual(self.table.check(token).worker, WORKER)

    def test_unknown_or_missing_token_is_401(self):
        self.refused(401, "unknown token", self.table.check, "nope")
        self.refused(401, "unknown token", self.table.check, None)

    def test_deadline_is_401(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        self.now[0] += 61
        self.refused(401, "deadline passed", self.table.check, token)

    def test_exhausted_budget_is_429(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        grant = self.table.check(token)
        self.table.charge(grant, 60, 40)
        self.refused(429, "budget exhausted", self.table.check, token)

    def test_concurrency_limit_is_403_and_finish_frees_a_slot(self):
        grant = self.table.check(self.table.register(WORKER, "claude", 100, 60))
        for _ in range(grants.MAX_CONCURRENT):
            self.table.admit(grant)
        self.refused(403, "too many concurrent requests", self.table.admit, grant)
        self.table.finish(grant)
        self.table.admit(grant)
        self.assertEqual(grant.requests, grants.MAX_CONCURRENT + 1)

    def test_invalid_registration_is_rejected(self):
        for args in (("../escape", "claude", 1, 1), (WORKER, "gemini", 1, 1),
                     (WORKER, "claude", 0, 1), (WORKER, "claude", 1, 0), (WORKER, "claude", True, 1)):
            with self.assertRaises(ValueError):
                self.table.register(*args)

    def test_reregistering_a_worker_replaces_its_old_token(self):
        old = self.table.register(WORKER, "claude", 100, 60)
        new = self.table.register(WORKER, "claude", 100, 60)
        self.refused(401, "unknown token", self.table.check, old)
        self.assertEqual(self.table.check(new).worker, WORKER)

    def test_usage_record_is_written_after_each_charge_and_denial(self):
        grant = self.table.check(self.table.register(WORKER, "codex", 100, 60))
        self.table.charge(grant, 3, 4)
        self.table.deny(grant)
        record = json.loads((Path(self.tempdir.name) / f"{WORKER}.json").read_text())
        self.assertEqual(record, {"worker": WORKER, "provider": "codex", "input_tokens": 3,
                                  "output_tokens": 4, "requests": 0, "denied": 1})
        self.assertEqual((Path(self.tempdir.name) / f"{WORKER}.json").stat().st_mode & 0o777, 0o600)

    def test_revoke_kills_the_token_and_is_idempotent(self):
        token = self.table.register(WORKER, "claude", 100, 60)
        self.table.charge(self.table.check(token), 5, 5)
        first = self.table.revoke(WORKER)
        self.refused(401, "unknown token", self.table.check, token)
        self.assertEqual(first["input_tokens"], 5)
        self.assertEqual(self.table.revoke(WORKER), first)

    def test_revoke_of_an_unknown_worker_is_empty(self):
        self.assertEqual(self.table.revoke(WORKER), {})
        self.assertEqual(self.table.revoke("../../etc/passwd"), {})


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_grants.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'broker'`

- [ ] **Step 3: Implement `broker/grants.py`** (and create empty `broker/__init__.py`)

```python
"""In-memory worker grants for the fleet credential broker.

A grant lets exactly one worker spend one provider's subscription until its
budget or deadline runs out. Grants live only in memory, so a broker restart
revokes all of them; usage records on disk outlive the grant for the scanner.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
import secrets
import threading
import time
from pathlib import Path

from fleet.subscription import write_json_atomically

WORKER_NAME = re.compile(r"^fleet-worker-[0-9a-f]{16}$")
PROVIDERS = ("claude", "codex")
MAX_CONCURRENT = 4


class Refused(Exception):
    """A request the broker will not forward, with its HTTP status."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


@dataclass
class Grant:
    worker: str
    provider: str
    budget: int
    deadline: float
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0
    denied: int = 0
    active: int = 0


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class GrantTable:
    def __init__(self, usage_dir: Path, clock=time.time):
        self.usage_dir, self.clock = Path(usage_dir), clock
        self._lock = threading.Lock()
        self._by_digest: dict[str, Grant] = {}
        self._by_worker: dict[str, str] = {}

    def register(self, worker, provider, token_budget, deadline_seconds) -> str:
        if not isinstance(worker, str) or not WORKER_NAME.match(worker):
            raise ValueError("invalid worker name")
        if provider not in PROVIDERS:
            raise ValueError("unknown provider")
        if not (_positive_int(token_budget) and _positive_int(deadline_seconds)):
            raise ValueError("budget and deadline must be positive integers")
        token = secrets.token_urlsafe(32)
        grant = Grant(worker, provider, token_budget, self.clock() + deadline_seconds)
        with self._lock:
            old = self._by_worker.pop(worker, None)
            if old:
                self._by_digest.pop(old, None)
            self._by_digest[_digest(token)] = grant
            self._by_worker[worker] = _digest(token)
        return token

    def check(self, token) -> Grant:
        grant = self._by_digest.get(_digest(token)) if token else None
        if grant is None:
            raise Refused(401, "unknown token")
        if self.clock() >= grant.deadline:
            raise Refused(401, "deadline passed")
        if grant.input_tokens + grant.output_tokens >= grant.budget:
            raise Refused(429, "budget exhausted")
        return grant

    def admit(self, grant: Grant) -> None:
        with self._lock:
            if grant.active >= MAX_CONCURRENT:
                raise Refused(403, "too many concurrent requests")
            grant.active += 1
            grant.requests += 1

    def finish(self, grant: Grant) -> None:
        with self._lock:
            grant.active = max(0, grant.active - 1)

    def charge(self, grant: Grant, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            grant.input_tokens += max(0, int(input_tokens))
            grant.output_tokens += max(0, int(output_tokens))
            record = self.usage(grant)
        self._save(record)

    def deny(self, grant: Grant) -> None:
        with self._lock:
            grant.denied += 1
            record = self.usage(grant)
        self._save(record)

    def usage(self, grant: Grant) -> dict:
        return {"worker": grant.worker, "provider": grant.provider,
                "input_tokens": grant.input_tokens, "output_tokens": grant.output_tokens,
                "requests": grant.requests, "denied": grant.denied}

    def revoke(self, worker) -> dict:
        if not isinstance(worker, str) or not WORKER_NAME.match(worker):
            return {}
        with self._lock:
            digest = self._by_worker.pop(worker, None)
            grant = self._by_digest.pop(digest, None) if digest else None
            record = self.usage(grant) if grant else None
        if record is not None:
            self._save(record)
            return record
        path = self.usage_dir / f"{worker}.json"
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, record: dict) -> None:
        write_json_atomically(self.usage_dir / f"{record['worker']}.json", record)
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_grants.py`
Expected: 10 passed

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/broker OpenHands/devhost/test_broker_grants.py
git commit -m "feat: add credential broker grant table"
```

---

### Task 3: Usage meter (`broker/meter.py`)

**Files:**
- Create: `OpenHands/devhost/broker/meter.py`
- Test: `OpenHands/devhost/test_broker_meter.py`

**Interfaces:**
- Produces: `class Meter(provider: str, streaming: bool, request_max_tokens: int | None)` with `feed(chunk: bytes) -> None` and `finish() -> tuple[int, int]` returning `(input_tokens, output_tokens)`. `CODEX_OUTPUT_ESTIMATE = 32_000`. `Meter.max_tokens_from(provider, body: dict) -> int | None` (static).

- [ ] **Step 1: Write the failing tests**

```python
"""Token metering tests for the fleet credential broker."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker.meter import CODEX_OUTPUT_ESTIMATE, Meter


def sse(*events):
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


CLAUDE_STREAM = sse(
    ("message_start", {"type": "message_start", "message": {"usage": {
        "input_tokens": 10, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 100,
        "output_tokens": 1}}}),
    ("content_block_delta", {"type": "content_block_delta", "delta": {"text": "hi"}}),
    ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 42}}),
    ("message_stop", {"type": "message_stop"}),
)


class MeterTests(unittest.TestCase):
    def test_claude_stream_counts_cache_as_input_and_final_output(self):
        meter = Meter("claude", streaming=True, request_max_tokens=4096)
        for index in range(0, len(CLAUDE_STREAM), 7):  # split across arbitrary chunk borders
            meter.feed(CLAUDE_STREAM[index:index + 7])
        self.assertEqual(meter.finish(), (115, 42))

    def test_claude_json_response(self):
        meter = Meter("claude", streaming=False, request_max_tokens=100)
        meter.feed(json.dumps({"usage": {"input_tokens": 7, "output_tokens": 3}}).encode())
        self.assertEqual(meter.finish(), (7, 3))

    def test_truncated_claude_stream_is_charged_max_tokens(self):
        meter = Meter("claude", streaming=True, request_max_tokens=4096)
        meter.feed(CLAUDE_STREAM.split(b"event: message_delta")[0])
        self.assertEqual(meter.finish(), (115, 4096))

    def test_codex_stream_reads_response_completed(self):
        body = sse(("response.created", {"type": "response.created"}),
                   ("response.completed", {"type": "response.completed",
                                           "response": {"usage": {"input_tokens": 20, "output_tokens": 9}}}))
        meter = Meter("codex", streaming=True, request_max_tokens=None)
        meter.feed(body)
        self.assertEqual(meter.finish(), (20, 9))

    def test_truncated_codex_stream_uses_the_fixed_estimate(self):
        meter = Meter("codex", streaming=True, request_max_tokens=None)
        meter.feed(sse(("response.created", {"type": "response.created"})))
        self.assertEqual(meter.finish(), (0, CODEX_OUTPUT_ESTIMATE))

    def test_unparseable_json_body_is_charged_as_truncated(self):
        meter = Meter("claude", streaming=False, request_max_tokens=50)
        meter.feed(b"not json")
        self.assertEqual(meter.finish(), (0, 50))

    def test_max_tokens_from_request_bodies(self):
        self.assertEqual(Meter.max_tokens_from("claude", {"max_tokens": 64}), 64)
        self.assertEqual(Meter.max_tokens_from("codex", {"max_output_tokens": 8}), 8)
        self.assertIsNone(Meter.max_tokens_from("codex", {}))
        self.assertIsNone(Meter.max_tokens_from("claude", {"max_tokens": "lots"}))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_meter.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'broker.meter'`

- [ ] **Step 3: Implement `broker/meter.py`**

```python
"""Count vendor-reported tokens from a proxied response.

Anthropic streams usage in ``message_start`` and ``message_delta`` events;
OpenAI's Responses API reports it once in ``response.completed``. A response
that ends before its usage arrives is charged the input seen plus the request's
output limit, so cutting a stream short can never dodge the budget.
"""

from __future__ import annotations

import json

CODEX_OUTPUT_ESTIMATE = 32_000


def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


class Meter:
    def __init__(self, provider: str, streaming: bool, request_max_tokens: int | None):
        self.provider, self.streaming = provider, streaming
        self.request_max_tokens = request_max_tokens
        self.input_tokens = self.output_tokens = 0
        self.complete = False
        self._buffer = b""

    @staticmethod
    def max_tokens_from(provider: str, body: dict) -> int | None:
        value = body.get("max_tokens" if provider == "claude" else "max_output_tokens")
        return value if _int(value) else None

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        if not self.streaming:
            return
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if line.startswith(b"data:"):
                self._event(line[5:].strip())

    def _event(self, raw: bytes) -> None:
        try:
            event = json.loads(raw)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if self.provider == "claude":
            if kind == "message_start":
                self._claude_usage((event.get("message") or {}).get("usage") or {})
            elif kind == "message_delta":
                self._claude_usage(event.get("usage") or {})
            elif kind == "message_stop":
                self.complete = True
        elif kind == "response.completed":
            self._openai_usage((event.get("response") or {}).get("usage") or {})

    def _claude_usage(self, usage: dict) -> None:
        if "input_tokens" in usage:
            self.input_tokens = (_int(usage.get("input_tokens")) +
                                 _int(usage.get("cache_creation_input_tokens")) +
                                 _int(usage.get("cache_read_input_tokens")))
        if "output_tokens" in usage:
            self.output_tokens = _int(usage.get("output_tokens"))

    def _openai_usage(self, usage: dict) -> None:
        self.input_tokens = _int(usage.get("input_tokens"))
        self.output_tokens = _int(usage.get("output_tokens"))
        self.complete = True

    def finish(self) -> tuple[int, int]:
        if not self.streaming:
            try:
                usage = (json.loads(self._buffer) or {}).get("usage") or {}
            except (ValueError, AttributeError):
                usage = None
            if isinstance(usage, dict) and usage:
                if self.provider == "claude":
                    self._claude_usage(usage)
                else:
                    self._openai_usage(usage)
                self.complete = True
        if self.complete:
            return self.input_tokens, self.output_tokens
        estimate = self.request_max_tokens or (CODEX_OUTPUT_ESTIMATE if self.provider == "codex" else 0)
        return self.input_tokens, max(self.output_tokens, estimate)
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_meter.py`
Expected: 7 passed

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/broker/meter.py OpenHands/devhost/test_broker_meter.py
git commit -m "feat: meter proxied subscription usage"
```

---

### Task 4: Credential store (`broker/credentials.py`)

**Files:**
- Create: `OpenHands/devhost/broker/credentials.py`
- Test: `OpenHands/devhost/test_broker_credentials.py`

**Interfaces:**
- Consumes: `subscription.refresh_claude`, `subscription.refresh_codex`, `subscription.claude_window`, `subscription.codex_window`, `subscription.PollError`, `subscription.EXPIRY_BUFFER_S`, `subscription.urllib_http`, `subscription.redact`.
- Produces: `class NeedsLogin(Exception)`; `class CredentialStore(root: Path, http=subscription.urllib_http, clock=time.time)` with `home(provider) -> Path`, `state(provider) -> str` (`"ok" | "needs-login" | "error"`), `headers(provider) -> dict[str, str]` (raises `NeedsLogin`), `refresh(provider) -> None` (raises `NeedsLogin`), `status() -> dict` shaped `{provider: {"state": str, "window": dict | None, "detail": str}}`.

- [ ] **Step 1: Write the failing tests**

```python
"""Credential store tests for the fleet credential broker."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import credentials
from fleet import subscription


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.calls = []

    def claude(self, expires_at_ms):
        home = self.root / "claude"
        home.mkdir(exist_ok=True)
        (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "real-access", "refreshToken": "real-refresh", "expiresAt": expires_at_ms}}))

    def codex(self):
        home = self.root / "codex"
        home.mkdir(exist_ok=True)
        (home / "auth.json").write_text(json.dumps({"tokens": {
            "access_token": "codex-access", "refresh_token": "codex-refresh", "account_id": "acct"},
            "last_refresh": "2026-09-23T00:00:00.000000Z"}))

    def store(self, http=None):
        def default(method, url, headers, body):
            self.calls.append(url)
            time.sleep(0.05)
            return 200, json.dumps({"access_token": "fresh-access", "refresh_token": "fresh-refresh",
                                    "expires_in": 3600}).encode()
        return credentials.CredentialStore(self.root, http=http or default, clock=lambda: 1000.0)

    def test_claude_headers_use_the_stored_token(self):
        self.claude(10_000_000)
        self.assertEqual(self.store().headers("claude"), {"Authorization": "Bearer real-access"})

    def test_codex_headers_include_the_account(self):
        self.codex()
        self.assertEqual(self.store().headers("codex"),
                         {"Authorization": "Bearer codex-access", "ChatGPT-Account-Id": "acct"})

    def test_missing_credentials_need_login(self):
        store = self.store()
        with self.assertRaises(credentials.NeedsLogin):
            store.headers("claude")
        self.assertEqual(store.state("claude"), "needs-login")

    def test_expiring_claude_token_is_refreshed_once_under_concurrency(self):
        self.claude(1_000_000)  # expires at t=1000s, inside the buffer
        store = self.store()
        results = []
        threads = [threading.Thread(target=lambda: results.append(store.headers("claude"))) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.calls, [subscription.CLAUDE_TOKEN_URL])
        self.assertEqual({r["Authorization"] for r in results}, {"Bearer fresh-access"})

    def test_failed_refresh_needs_login_and_keeps_the_file(self):
        self.claude(1_000_000)
        path = self.root / "claude" / ".credentials.json"
        before = path.read_text()
        store = self.store(http=lambda *args: (400, b"{}"))
        with self.assertRaises(credentials.NeedsLogin):
            store.headers("claude")
        self.assertEqual(store.state("claude"), "needs-login")
        self.assertEqual(path.read_text(), before)

    def test_status_reports_windows_and_login_state(self):
        self.claude(10_000_000)
        def http(method, url, headers, body):
            return 200, json.dumps({"five_hour": {"utilization": 12}, "seven_day": {"utilization": 34}}).encode()
        status = self.store(http=http).status()
        self.assertEqual(status["claude"], {"state": "ok", "window": {"five_hour": 12.0, "seven_day": 34.0},
                                            "detail": ""})
        self.assertEqual(status["codex"]["state"], "needs-login")
        self.assertIsNone(status["codex"]["window"])

    def test_status_detail_never_contains_a_token(self):
        self.claude(10_000_000)
        status = self.store(http=lambda *args: (500, b"Bearer real-access")).status()
        self.assertEqual(status["claude"]["state"], "error")
        self.assertNotIn("real-access", json.dumps(status))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_credentials.py`
Expected: FAIL with `ImportError: cannot import name 'credentials' from 'broker'`

- [ ] **Step 3: Implement `broker/credentials.py`**

```python
"""The broker's single copy of each provider's OAuth login.

Only this process reads or refreshes these files. Refreshes are single-flight
per provider because a vendor may invalidate the old refresh token when it
issues a new one; two refreshers racing would log the fleet out.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from fleet import subscription

PROVIDERS = ("claude", "codex")
FILES = {"claude": ".credentials.json", "codex": "auth.json"}


class NeedsLogin(Exception):
    """The provider has no usable login; an operator must run broker.login."""


class CredentialStore:
    def __init__(self, root: Path, http=subscription.urllib_http, clock=time.time):
        self.root, self.http, self.clock = Path(root), http, clock
        self._locks = {name: threading.Lock() for name in PROVIDERS}
        self._state = {name: "ok" for name in PROVIDERS}

    def home(self, provider: str) -> Path:
        return self.root / provider

    def state(self, provider: str) -> str:
        if not (self.home(provider) / FILES[provider]).is_file():
            return "needs-login"
        return self._state[provider]

    def _read(self, provider: str) -> dict:
        try:
            return json.loads((self.home(provider) / FILES[provider]).read_text())
        except FileNotFoundError:
            self._state[provider] = "needs-login"
            raise NeedsLogin(provider) from None
        except (OSError, ValueError):
            self._state[provider] = "needs-login"
            raise NeedsLogin(provider) from None

    def _claude_expiring(self) -> bool:
        oauth = self._read("claude").get("claudeAiOauth") or {}
        return float(oauth.get("expiresAt") or 0) / 1000 - self.clock() < subscription.EXPIRY_BUFFER_S

    def headers(self, provider: str) -> dict[str, str]:
        if provider == "claude":
            if self._claude_expiring():
                with self._locks["claude"]:
                    if self._claude_expiring():  # another thread may have refreshed
                        self._refresh_locked("claude")
            oauth = self._read("claude").get("claudeAiOauth") or {}
            if not oauth.get("accessToken"):
                self._state["claude"] = "needs-login"
                raise NeedsLogin("claude")
            return {"Authorization": f"Bearer {oauth['accessToken']}"}
        tokens = self._read("codex").get("tokens") or {}
        if not tokens.get("access_token"):
            self._state["codex"] = "needs-login"
            raise NeedsLogin("codex")
        return {"Authorization": f"Bearer {tokens['access_token']}",
                "ChatGPT-Account-Id": tokens.get("account_id") or ""}

    def refresh(self, provider: str) -> None:
        with self._locks[provider]:
            self._refresh_locked(provider)

    def _refresh_locked(self, provider: str) -> None:
        refresh = subscription.refresh_claude if provider == "claude" else subscription.refresh_codex
        try:
            refresh(self.home(provider), self.http, self.clock())
        except subscription.PollError:
            self._state[provider] = "needs-login"
            raise NeedsLogin(provider) from None
        self._state[provider] = "ok"

    def status(self) -> dict:
        report = {}
        for provider in PROVIDERS:
            if self.state(provider) == "needs-login":
                report[provider] = {"state": "needs-login", "window": None, "detail": "no usable login"}
                continue
            reader = subscription.claude_window if provider == "claude" else subscription.codex_window
            try:
                with self._locks[provider]:
                    window = reader(self.home(provider), self.http, self.clock())
            except subscription.PollError as exc:
                detail = subscription.redact(exc)
                state = "needs-login" if "token endpoint" in detail or "missing" in detail else "error"
                if state == "needs-login":
                    self._state[provider] = state
                report[provider] = {"state": state, "window": None, "detail": detail}
                continue
            self._state[provider] = "ok"
            report[provider] = {"state": "ok", "window": window, "detail": ""}
        return report
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_credentials.py`
Expected: 7 passed

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/broker/credentials.py OpenHands/devhost/test_broker_credentials.py
git commit -m "feat: add broker-owned credential store with single-flight refresh"
```

---

### Task 5: Worker proxy (`broker/proxy.py`)

**Files:**
- Create: `OpenHands/devhost/broker/proxy.py`
- Test: `OpenHands/devhost/test_broker_proxy.py`

**Interfaces:**
- Consumes: `GrantTable`, `Refused` (Task 2); `Meter` (Task 3); `NeedsLogin` and the `headers(provider)` / `refresh(provider)` methods of `CredentialStore` (Task 4).
- Produces: `ROUTES`, `MODEL_PREFIXES`, `MAX_BODY = 4 * 1024 * 1024`; `make_handler(grants, credentials, upstream: str, log=print) -> type[BaseHTTPRequestHandler]`; `serve(address: tuple[str, int], handler) -> ThreadingHTTPServer`.

- [ ] **Step 1: Write the failing tests**

```python
"""End-to-end tests of the broker's worker-facing proxy against a fake upstream."""

from __future__ import annotations

import http.client
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import credentials, grants, proxy

WORKER = "fleet-worker-0123456789abcdef"
STREAM = (b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
          b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":5}}\n\n'
          b'event: message_stop\ndata: {"type":"message_stop"}\n\n')


class FakeCredentials:
    def __init__(self):
        self.refreshed = 0
        self.login = True

    def headers(self, provider):
        if not self.login:
            raise credentials.NeedsLogin(provider)
        token = "real-access" if self.refreshed == 0 else "fresh-access"
        extra = {"ChatGPT-Account-Id": "acct"} if provider == "codex" else {}
        return {"Authorization": f"Bearer {token}", **extra}

    def refresh(self, provider):
        self.refreshed += 1


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.upstream_status = [200]
        test = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                test.seen.append((self.path, dict(self.headers), body))
                status = test.upstream_status.pop(0) if len(test.upstream_status) > 1 else test.upstream_status[0]
                payload = STREAM if status == 200 else b'{"error":"upstream"}'
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.shutdown)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.table = grants.GrantTable(Path(self.tempdir.name))
        self.creds = FakeCredentials()
        self.logs = []
        handler = proxy.make_handler(self.table, self.creds,
                                     f"http://127.0.0.1:{self.upstream.server_address[1]}", log=self.logs.append)
        self.server = proxy.serve(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.token = self.table.register(WORKER, "claude", 1000, 60)

    def request(self, path="/v1/messages?beta=true", body=None, token=None, method="POST", headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        payload = json.dumps(body if body is not None else
                             {"model": "claude-opus-5-5", "max_tokens": 64, "stream": True}).encode()
        connection.request(method, path, body=payload, headers={
            "Authorization": f"Bearer {token or self.token}", "anthropic-beta": "claude-code-20250219",
            "Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        return response.status, response.read()

    def test_forwards_with_real_credentials_and_meters_usage(self):
        status, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(body, STREAM)
        path, headers, _ = self.seen[0]
        self.assertEqual(path, "/v1/messages?beta=true")
        self.assertEqual(headers["Authorization"], "Bearer real-access")
        self.assertEqual(headers["anthropic-beta"], "claude-code-20250219,oauth-2025-04-20")
        self.assertEqual(self.table.revoke(WORKER)["input_tokens"], 10)

    def test_worker_token_never_reaches_upstream_or_logs(self):
        self.request()
        self.assertNotIn(self.token, json.dumps([dict(h) for _, h, _ in self.seen]))
        self.assertNotIn(self.token, "\n".join(self.logs))
        self.assertNotIn("real-access", "\n".join(self.logs))

    def test_refusals(self):
        self.assertEqual(self.request(token="bogus")[0], 401)
        self.assertEqual(self.request(path="/v1/complete")[0], 403)
        self.assertEqual(self.request(method="GET")[0], 403)
        self.assertEqual(self.request(body={"model": "gpt-5.6-terra", "max_tokens": 1})[0], 403)
        self.assertEqual(self.request(headers={"Upgrade": "websocket"})[0], 403)
        self.assertEqual(self.table.revoke(WORKER)["denied"], 4)
        self.assertEqual(self.seen, [])

    def test_oversized_body_is_refused(self):
        big = {"model": "claude-opus-5-5", "pad": "x" * (proxy.MAX_BODY + 1)}
        self.assertEqual(self.request(body=big)[0], 403)

    def test_needs_login_is_503(self):
        self.creds.login = False
        self.assertEqual(self.request()[0], 503)

    def test_upstream_401_refreshes_once_and_retries(self):
        self.upstream_status[:] = [401, 200]
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.creds.refreshed, 1)
        self.assertEqual(self.seen[1][1]["Authorization"], "Bearer fresh-access")

    def test_upstream_5xx_passes_through_uncharged(self):
        self.upstream_status[:] = [502]
        self.assertEqual(self.request()[0], 502)
        usage = self.table.revoke(WORKER)
        self.assertEqual((usage.get("input_tokens", 0), usage.get("output_tokens", 0)), (0, 0))

    def test_budget_exhaustion_refuses_the_next_request(self):
        self.table.charge(self.table.check(self.token), 995, 0)
        self.assertEqual(self.request()[0], 200)  # admitted with 5 tokens left, charged in full
        self.assertEqual(self.request()[0], 429)

    def test_codex_gets_account_header(self):
        token = self.table.register("fleet-worker-fedcba9876543210", "codex", 1000, 60)
        status, _ = self.request(path="/v1/responses", token=token,
                                 body={"model": "gpt-5.6-terra", "stream": True})
        self.assertEqual(status, 200)
        self.assertEqual(self.seen[0][1]["ChatGPT-Account-Id"], "acct")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_proxy.py`
Expected: FAIL with `ImportError: cannot import name 'proxy' from 'broker'`

- [ ] **Step 3: Implement `broker/proxy.py`**

```python
"""Worker-facing HTTP proxy: the only path from a worker to a subscription.

The worker's bearer token is looked up, never forwarded. Every allowed request
gets the provider's real OAuth header here, on the host, and is streamed back
unchanged while its vendor-reported usage is charged to the worker's grant.
"""

from __future__ import annotations

import http.client
import http.server
import json
import time
from urllib.parse import urlsplit

from broker.credentials import NeedsLogin
from broker.grants import Refused
from broker.meter import Meter

ROUTES = {
    "claude": {("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens")},
    "codex": {("POST", "/v1/responses")},
}
MODEL_PREFIXES = {
    "claude": ("claude-opus-", "claude-sonnet-", "claude-haiku-"),
    "codex": ("gpt-5",),
}
MAX_BODY = 4 * 1024 * 1024
OAUTH_BETA = "oauth-2025-04-20"
UPSTREAM_TIMEOUT = 1800
# Hop-by-hop, framing, and credential headers never cross the broker.
DROP_REQUEST = {"authorization", "x-api-key", "host", "content-length", "connection",
                "accept-encoding", "transfer-encoding", "keep-alive", "upgrade",
                "proxy-authorization", "te", "trailer"}
DROP_RESPONSE = {"content-length", "transfer-encoding", "connection", "content-encoding", "keep-alive"}


def _bearer(headers) -> str | None:
    value = headers.get("Authorization") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip() or None
    return headers.get("x-api-key") or None


def make_handler(grants, credentials, upstream: str, log=print):
    target = urlsplit(upstream)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _refuse(self, status: int, reason: str, grant=None) -> None:
            if grant is not None:
                grants.deny(grant)
            payload = json.dumps({"error": {"type": "fleet_broker", "message": reason}}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            log(json.dumps({"worker": grant.worker if grant else None, "path": urlsplit(self.path).path,
                            "status": status, "reason": reason}))

        def _upstream_headers(self, provider: str) -> dict[str, str]:
            headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP_REQUEST}
            headers.update(credentials.headers(provider))
            if provider == "claude":
                beta = next((k for k in headers if k.lower() == "anthropic-beta"), None)
                if beta is None:
                    headers["anthropic-beta"] = OAUTH_BETA
                elif OAUTH_BETA not in headers[beta]:
                    headers[beta] = f"{headers[beta]},{OAUTH_BETA}"
            return headers

        def _send_upstream(self, provider: str, body: bytes):
            headers = self._upstream_headers(provider)
            headers["Content-Length"] = str(len(body))
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=UPSTREAM_TIMEOUT)
            connection.request(self.command, self.path, body=body, headers=headers)
            return connection, connection.getresponse()

        def _handle(self) -> None:
            started = time.monotonic()
            try:
                grant = grants.check(_bearer(self.headers))
            except Refused as refusal:
                return self._refuse(refusal.status, refusal.reason)
            provider = grant.provider
            if self.headers.get("Upgrade"):
                return self._refuse(403, "protocol upgrade not allowed", grant)
            if (self.command, urlsplit(self.path).path) not in ROUTES[provider]:
                return self._refuse(403, "path not allowed", grant)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._refuse(403, "request body too large", grant)
            body = self.rfile.read(length) if length else b""
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                return self._refuse(403, "request body is not JSON", grant)
            model = parsed.get("model") if isinstance(parsed, dict) else None
            if not (isinstance(model, str) and model.startswith(MODEL_PREFIXES[provider])):
                return self._refuse(403, "model not allowed", grant)
            try:
                grants.admit(grant)
            except Refused as refusal:
                return self._refuse(refusal.status, refusal.reason, grant)
            status, charged = 0, (0, 0)
            try:
                try:
                    connection, response = self._send_upstream(provider, body)
                    if response.status == 401:
                        response.read()
                        connection.close()
                        credentials.refresh(provider)
                        connection, response = self._send_upstream(provider, body)
                except NeedsLogin:
                    return self._refuse(503, f"{provider} needs login", grant)
                status = response.status
                streaming = "text/event-stream" in (response.getheader("Content-Type") or "")
                meter = Meter(provider, streaming, Meter.max_tokens_from(provider, parsed))
                self.send_response(status)
                for key, value in response.getheaders():
                    if key.lower() not in DROP_RESPONSE:
                        self.send_header(key, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    while chunk := response.read1(65536):
                        if 200 <= status < 300:
                            meter.feed(chunk)
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                finally:
                    connection.close()
                    if 200 <= status < 300:
                        charged = meter.finish()
                        grants.charge(grant, *charged)
            finally:
                grants.finish(grant)
                log(json.dumps({"worker": grant.worker, "provider": provider,
                                "path": urlsplit(self.path).path, "status": status,
                                "input_tokens": charged[0], "output_tokens": charged[1],
                                "seconds": round(time.monotonic() - started, 3)}))

        do_POST = do_GET = do_PUT = do_DELETE = do_PATCH = _handle

        def log_message(self, *args):
            pass

    return Handler


def serve(address, handler) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(address, handler)
    server.daemon_threads = True
    return server
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_proxy.py`
Expected: 9 passed

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/broker/proxy.py OpenHands/devhost/test_broker_proxy.py
git commit -m "feat: add credential-swapping worker proxy"
```

---

### Task 6: Admin socket and service entry point (`broker/admin.py`, `broker/service.py`)

**Files:**
- Create: `OpenHands/devhost/broker/admin.py`, `OpenHands/devhost/broker/service.py`
- Test: `OpenHands/devhost/test_broker_admin.py`

**Interfaces:**
- Consumes: `GrantTable` (Task 2), `CredentialStore` (Task 4), `proxy.make_handler` / `proxy.serve` (Task 5).
- Produces: `admin.handle(request: dict, grants, credentials) -> dict`; `admin.serve(path: Path, grants, credentials) -> socketserver.ThreadingUnixStreamServer` (socket mode 0600). Wire protocol: one JSON object per line in, one per line out; responses always carry `"ok": bool`, plus `"token"` (register), `"usage"` (revoke), `"providers"` (status), or `"error"`.
- `service.main() -> None` reads `FLEET_BROKER_HOME` (default `~/agent-fleet/broker`), `FLEET_BROKER_LISTEN` (default `172.17.0.1:8790`), `FLEET_BROKER_UPSTREAM` (default `http://172.17.0.1:8787`).

- [ ] **Step 1: Write the failing tests**

```python
"""Admin protocol tests for the fleet credential broker."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import admin, grants

WORKER = "fleet-worker-0123456789abcdef"


class FakeCredentials:
    def __init__(self, state="ok"):
        self._state = state

    def state(self, provider):
        return self._state

    def status(self):
        return {"claude": {"state": self._state, "window": None, "detail": ""}}


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.table = grants.GrantTable(Path(self.tempdir.name))

    def test_register_revoke_status(self):
        creds = FakeCredentials()
        registered = admin.handle({"op": "register", "worker": WORKER, "provider": "claude",
                                   "token_budget": 10, "deadline_seconds": 60}, self.table, creds)
        self.assertTrue(registered["ok"])
        self.assertEqual(self.table.check(registered["token"]).worker, WORKER)
        self.assertEqual(admin.handle({"op": "revoke", "worker": WORKER}, self.table, creds)["usage"]["worker"], WORKER)
        self.assertEqual(admin.handle({"op": "status"}, self.table, creds)["providers"]["claude"]["state"], "ok")

    def test_register_is_refused_when_the_provider_needs_login(self):
        reply = admin.handle({"op": "register", "worker": WORKER, "provider": "claude",
                              "token_budget": 10, "deadline_seconds": 60}, self.table, FakeCredentials("needs-login"))
        self.assertEqual(reply, {"ok": False, "error": "claude needs login"})

    def test_bad_requests_are_errors_not_crashes(self):
        creds = FakeCredentials()
        self.assertFalse(admin.handle({"op": "register", "worker": "../x", "provider": "claude",
                                       "token_budget": 1, "deadline_seconds": 1}, self.table, creds)["ok"])
        self.assertFalse(admin.handle({"op": "explode"}, self.table, creds)["ok"])
        self.assertFalse(admin.handle(["not", "a", "dict"], self.table, creds)["ok"])

    def test_socket_is_private_and_speaks_json_lines(self):
        path = Path(self.tempdir.name) / "admin.sock"
        server = admin.serve(path, self.table, FakeCredentials())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
            client.sendall(b'{"op": "status"}\n')
            reply = json.loads(client.makefile().readline())
        self.assertTrue(reply["ok"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_admin.py`
Expected: FAIL with `ImportError: cannot import name 'admin' from 'broker'`

- [ ] **Step 3: Implement `broker/admin.py`**

```python
"""Controller-only admin protocol for the credential broker.

The socket is created mode 0600 by the broker's own user and is never mounted
into a container, so only the host controller can mint or revoke grants.
"""

from __future__ import annotations

import json
import os
import socketserver
from pathlib import Path


def handle(request, grants, credentials) -> dict:
    if not isinstance(request, dict):
        return {"ok": False, "error": "request must be an object"}
    op = request.get("op")
    try:
        if op == "register":
            provider = request.get("provider")
            if provider in ("claude", "codex") and credentials.state(provider) == "needs-login":
                return {"ok": False, "error": f"{provider} needs login"}
            token = grants.register(request.get("worker"), provider,
                                    request.get("token_budget"), request.get("deadline_seconds"))
            return {"ok": True, "token": token}
        if op == "revoke":
            return {"ok": True, "usage": grants.revoke(request.get("worker"))}
        if op == "status":
            return {"ok": True, "providers": credentials.status()}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": "unknown op"}


def serve(path: Path, grants, credentials) -> socketserver.ThreadingUnixStreamServer:
    path = Path(path)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            for line in self.rfile:
                try:
                    request = json.loads(line)
                except ValueError:
                    reply = {"ok": False, "error": "invalid JSON"}
                else:
                    reply = handle(request, grants, credentials)
                self.wfile.write(json.dumps(reply).encode() + b"\n")
                self.wfile.flush()

    try:
        path.unlink()
    except FileNotFoundError:
        pass
    previous = os.umask(0o177)
    try:
        server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
    finally:
        os.umask(previous)
    os.chmod(path, 0o600)
    server.daemon_threads = True
    return server
```

- [ ] **Step 4: Implement `broker/service.py`**

```python
"""Entry point for fleet-broker.service: python3 -m broker.service"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from broker import admin, proxy
from broker.credentials import CredentialStore
from broker.grants import GrantTable


def main() -> None:
    home = Path(os.environ.get("FLEET_BROKER_HOME", str(Path.home() / "agent-fleet" / "broker")))
    host, _, port = os.environ.get("FLEET_BROKER_LISTEN", "172.17.0.1:8790").rpartition(":")
    upstream = os.environ.get("FLEET_BROKER_UPSTREAM", "http://172.17.0.1:8787")
    for directory in (home, home / "credentials", home / "credentials" / "claude",
                      home / "credentials" / "codex", home / "usage"):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    grants = GrantTable(home / "usage")
    credentials = CredentialStore(home / "credentials")
    control = admin.serve(home / "admin.sock", grants, credentials)
    threading.Thread(target=control.serve_forever, daemon=True).start()
    server = proxy.serve((host, int(port)), proxy.make_handler(grants, credentials, upstream,
                                                              log=lambda line: print(line, flush=True)))
    print(f"fleet-broker listening on {host}:{port}, upstream {upstream}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
```

- [ ] **Step 5: Run tests and a local smoke start**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_admin.py`
Expected: 4 passed

Run: `cd OpenHands/devhost && FLEET_BROKER_HOME=$(mktemp -d) FLEET_BROKER_LISTEN=127.0.0.1:18790 timeout 2 python3 -m broker.service; echo exit=$?`
Expected: prints `fleet-broker listening on 127.0.0.1:18790, upstream http://172.17.0.1:8787`, then `exit=124` (killed by timeout, no traceback)

- [ ] **Step 6: Commit**

```bash
git add OpenHands/devhost/broker/admin.py OpenHands/devhost/broker/service.py OpenHands/devhost/test_broker_admin.py
git commit -m "feat: add broker admin socket and service entry point"
```

---

### Task 7: Operator login (`broker/login.py`)

**Files:**
- Create: `OpenHands/devhost/broker/login.py`
- Test: `OpenHands/devhost/test_broker_login.py`

**Interfaces:**
- Produces: `login.command(provider: str, scratch: Path, image: str) -> list[str]` (the interactive `docker run` argv); `login.install(provider: str, scratch: Path, root: Path) -> Path` (validates and moves the credential file into `root/<provider>/`, returns its path, raises `RuntimeError` if the login produced nothing usable); `login.main(argv) -> int`.

- [ ] **Step 1: Write the failing tests**

```python
"""Tests for moving an operator login into the broker store."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from broker import login


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.scratch = Path(self.tempdir.name) / "scratch"
        self.root = Path(self.tempdir.name) / "credentials"

    def test_claude_login_runs_in_a_throwaway_container_home(self):
        argv = login.command("claude", self.scratch, "fleet-worker:test")
        self.assertIn("-it", argv)
        self.assertIn(f"type=bind,src={self.scratch},dst=/home/openhands", argv)
        self.assertIn("CLAUDE_CONFIG_DIR=/home/openhands/.claude", argv)
        self.assertEqual(argv[-2:], ["-y", "@anthropic-ai/claude-code"])

    def test_codex_login_uses_device_auth(self):
        argv = login.command("codex", self.scratch, "fleet-worker:test")
        self.assertEqual(argv[-3:], ["@openai/codex", "login", "--device-auth"])
        self.assertIn("CODEX_HOME=/home/openhands/.codex", argv)

    def test_install_moves_a_valid_claude_login_privately(self):
        (self.scratch / ".claude").mkdir(parents=True)
        (self.scratch / ".claude" / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 1}}))
        path = login.install("claude", self.scratch, self.root)
        self.assertEqual(path, self.root / "claude" / ".credentials.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "claude").stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.scratch / ".claude" / ".credentials.json").exists())

    def test_install_refuses_a_login_without_a_refresh_token(self):
        (self.scratch / ".codex").mkdir(parents=True)
        (self.scratch / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"access_token": "a"}}))
        with self.assertRaisesRegex(RuntimeError, "no usable"):
            login.install("codex", self.scratch, self.root)
        self.assertFalse((self.root / "codex" / "auth.json").exists())


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_login.py`
Expected: FAIL with `ImportError: cannot import name 'login' from 'broker'`

- [ ] **Step 3: Implement `broker/login.py`**

```python
"""Log a provider in directly to the broker store: python3 -m broker.login claude|codex

The vendor CLI runs interactively in a disposable worker-image container whose
home is a throwaway directory. Only the resulting credential file is kept; it
is moved into the broker store and the rest of the throwaway home is deleted.
The login is never copied from Canvas, so the broker is the only refresher.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fleet.subscription import write_json_atomically

SOURCES = {"claude": Path(".claude") / ".credentials.json", "codex": Path(".codex") / "auth.json"}
TARGETS = {"claude": ".credentials.json", "codex": "auth.json"}


def command(provider: str, scratch: Path, image: str) -> list[str]:
    base = ["docker", "run", "-it", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
            "--mount", f"type=bind,src={scratch},dst=/home/openhands",
            "--env", "HOME=/home/openhands", "--workdir", "/home/openhands"]
    if provider == "claude":
        # Interactive session: run /login, complete it in a browser, then /exit.
        return base + ["--env", "CLAUDE_CONFIG_DIR=/home/openhands/.claude",
                       "--entrypoint", "npx", image, "-y", "@anthropic-ai/claude-code"]
    return base + ["--env", "CODEX_HOME=/home/openhands/.codex",
                   "--entrypoint", "npx", image, "-y", "@openai/codex", "login", "--device-auth"]


def _usable(provider: str, data: dict) -> bool:
    if provider == "claude":
        oauth = data.get("claudeAiOauth") or {}
        return bool(oauth.get("accessToken") and oauth.get("refreshToken"))
    tokens = data.get("tokens") or {}
    return bool(tokens.get("access_token") and tokens.get("refresh_token"))


def install(provider: str, scratch: Path, root: Path) -> Path:
    source = Path(scratch) / SOURCES[provider]
    try:
        data = json.loads(source.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not _usable(provider, data):
        raise RuntimeError(f"{provider} login produced no usable credential")
    home = Path(root) / provider
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    Path(root).chmod(0o700)
    target = home / TARGETS[provider]
    write_json_atomically(target, data)
    source.unlink()
    return target


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in SOURCES:
        print("usage: python3 -m broker.login claude|codex", file=sys.stderr)
        return 2
    provider = argv[0]
    home = Path(os.environ.get("FLEET_BROKER_HOME", str(Path.home() / "agent-fleet" / "broker")))
    image = os.environ.get("FLEET_AGENT_IMAGE", "fleet-worker:latest")
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    scratch = Path(tempfile.mkdtemp(prefix=f"login-{provider}-", dir=home))
    try:
        if provider == "claude":
            print("In the Claude session: run /login, finish it in your browser, then /exit.")
        subprocess.run(command(provider, scratch, image), check=False)
        target = install(provider, scratch, home / "credentials")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print(f"{provider} login stored at {target}. Restart is not needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_broker_login.py`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/broker/login.py OpenHands/devhost/test_broker_login.py
git commit -m "feat: add operator login directly into the broker store"
```

---

### Task 8: Scanner-side broker client (`fleet/broker_client.py`)

**Files:**
- Create: `OpenHands/devhost/fleet/broker_client.py`
- Test: `OpenHands/devhost/test_fleet_broker_client.py`

**Interfaces:**
- Consumes: the admin wire protocol from Task 6.
- Produces: `class BrokerUnavailable(RuntimeError)`; `call(request: dict, socket_path: Path | None = None, timeout: float = 10) -> dict` (raises `BrokerUnavailable` on socket errors, `RuntimeError(error)` on `ok: false`); `register(worker, provider, token_budget, deadline_seconds) -> str`; `revoke(worker) -> dict`; `status() -> dict`; `worker_env(provider: str, token: str) -> dict[str, str]`; module constants `SOCKET`, `BROKER_URL`.

- [ ] **Step 1: Write the failing tests**

```python
"""Tests for the scanner's credential broker client."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from broker import admin, grants
from fleet import broker_client

WORKER = "fleet-worker-0123456789abcdef"


class FakeCredentials:
    def state(self, provider):
        return "ok"

    def status(self):
        return {"claude": {"state": "ok", "window": {"five_hour": 1.0, "seven_day": 2.0}, "detail": ""}}


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "admin.sock"
        self.table = grants.GrantTable(Path(self.tempdir.name))
        server = admin.serve(self.path, self.table, FakeCredentials())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        patcher = patch.object(broker_client, "SOCKET", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_register_revoke_status_round_trip(self):
        token = broker_client.register(WORKER, "claude", 10, 60)
        self.assertEqual(self.table.check(token).worker, WORKER)
        self.assertEqual(broker_client.revoke(WORKER)["worker"], WORKER)
        self.assertEqual(broker_client.status()["claude"]["window"]["seven_day"], 2.0)

    def test_refusal_is_a_runtime_error(self):
        with self.assertRaisesRegex(RuntimeError, "invalid worker name"):
            broker_client.register("bad", "claude", 10, 60)

    def test_missing_socket_is_broker_unavailable(self):
        with patch.object(broker_client, "SOCKET", Path(self.tempdir.name) / "missing.sock"):
            with self.assertRaises(broker_client.BrokerUnavailable):
                broker_client.status()

    def test_worker_env_per_provider(self):
        with patch.object(broker_client, "BROKER_URL", "http://172.17.0.1:8790"):
            self.assertEqual(broker_client.worker_env("claude", "t"), {
                "ANTHROPIC_BASE_URL": "http://172.17.0.1:8790", "ANTHROPIC_AUTH_TOKEN": "t"})
            self.assertEqual(broker_client.worker_env("codex", "t"), {
                "OPENAI_BASE_URL": "http://172.17.0.1:8790/v1", "OPENAI_API_KEY": "t", "CODEX_API_KEY": "t"})


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_broker_client.py`
Expected: FAIL with `ImportError: cannot import name 'broker_client' from 'fleet'`

- [ ] **Step 3: Implement `fleet/broker_client.py`**

```python
"""The scanner's side of the credential broker's admin socket.

The scanner mints a grant just before a frontier worker starts and revokes it
whenever that worker stops. It never sees an OAuth token; the worker token it
receives is handed straight to the container and never stored.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

SOCKET = Path(os.environ.get("FLEET_BROKER_SOCKET",
                             str(Path.home() / "agent-fleet" / "broker" / "admin.sock")))
BROKER_URL = os.environ.get("FLEET_BROKER_URL", "http://172.17.0.1:8790")


class BrokerUnavailable(RuntimeError):
    """The broker's admin socket could not be reached."""


def call(request: dict, socket_path: Path | None = None, timeout: float = 10) -> dict:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(timeout)
            client.connect(str(socket_path or SOCKET))
            client.sendall(json.dumps(request).encode() + b"\n")
            reply = json.loads(client.makefile().readline() or "null")
    except (OSError, ValueError) as exc:
        raise BrokerUnavailable(f"{exc.__class__.__name__}: {exc}") from None
    if not isinstance(reply, dict) or not reply.get("ok"):
        raise RuntimeError((reply or {}).get("error") or "broker returned no reply")
    return reply


def register(worker: str, provider: str, token_budget: int, deadline_seconds: int) -> str:
    return call({"op": "register", "worker": worker, "provider": provider,
                 "token_budget": token_budget, "deadline_seconds": deadline_seconds})["token"]


def revoke(worker: str) -> dict:
    return call({"op": "revoke", "worker": worker})["usage"]


def status() -> dict:
    return call({"op": "status"})["providers"]


def worker_env(provider: str, token: str) -> dict[str, str]:
    """The only credential-related environment a frontier worker receives."""
    if provider == "claude":
        return {"ANTHROPIC_BASE_URL": BROKER_URL, "ANTHROPIC_AUTH_TOKEN": token}
    # Codex ignores OPENAI_BASE_URL itself; the OpenHands SDK converts it into a
    # custom CODEX_CONFIG model provider for codex-acp.
    return {"OPENAI_BASE_URL": f"{BROKER_URL}/v1", "OPENAI_API_KEY": token, "CODEX_API_KEY": token}
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_broker_client.py`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/broker_client.py OpenHands/devhost/test_fleet_broker_client.py
git commit -m "feat: add scanner client for the credential broker"
```

---

### Task 9: Project budget settings (`fleet/project.py`)

**Files:**
- Modify: `OpenHands/devhost/fleet/project.py` (`DEFAULTS` and end of `config`)
- Test: `OpenHands/devhost/test_fleet_project.py`

**Interfaces:**
- Produces: `project.config(...)` always returns positive integers under `broker_budget` (default 3,000,000) and `broker_deadline_seconds` (default 7,200).

- [ ] **Step 1: Write the failing tests** (append to `test_fleet_project.py`, reusing its `project` import)

```python
class BrokerBudgetTests(unittest.TestCase):
    def test_defaults(self):
        settings = project.config("o/r", lambda path: None)
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (3_000_000, 7_200))

    def test_declared_values_are_used(self):
        raw = json.dumps({"broker_budget": 50_000, "broker_deadline_seconds": 600})
        settings = project.config("o/r", lambda path: raw)
        self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (50_000, 600))

    def test_invalid_values_fall_back_to_defaults(self):
        for bad in (0, -5, "lots", True, 1.5):
            settings = project.config("o/r", lambda path: json.dumps({"broker_budget": bad,
                                                                       "broker_deadline_seconds": bad}))
            self.assertEqual((settings["broker_budget"], settings["broker_deadline_seconds"]), (3_000_000, 7_200))
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_project.py -k BrokerBudget`
Expected: FAIL with `KeyError: 'broker_budget'`

- [ ] **Step 3: Implement.** Add to `DEFAULTS` after `"module_summary": ""`:

```python
    # Per-attempt spend limits enforced by the credential broker for the
    # Claude and Codex tiers: vendor-reported tokens and wall-clock seconds.
    "broker_budget": 3_000_000,
    "broker_deadline_seconds": 7_200,
```

and before `return merged` in `config`:

```python
    for key in ("broker_budget", "broker_deadline_seconds"):
        value = merged[key]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            merged[key] = DEFAULTS[key]
```

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_project.py`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/project.py OpenHands/devhost/test_fleet_project.py
git commit -m "feat: add per-project broker budget settings"
```

---

### Task 10: Named workers with environment (`fleet/isolation.py`)

**Files:**
- Modify: `OpenHands/devhost/fleet/isolation.py` (`_name`, `start_worker`)
- Test: `OpenHands/devhost/test_fleet_isolation.py`

**Interfaces:**
- Produces: `isolation.new_worker_name() -> str`; `isolation.start_worker(workspace, payload, *, name: str | None = None, env: dict[str, str] | None = None) -> Worker`. Each `env` item becomes a `--env K=V` argument before the image; `name` (when given) is the container name.

- [ ] **Step 1: Write the failing tests** (append to `IsolationTests`; `_run` and the HTTP helpers are patched as in the existing launch tests in this file)

```python
    def test_new_worker_names_match_the_broker_pattern(self):
        self.assertRegex(isolation.new_worker_name(), r"^fleet-worker-[0-9a-f]{16}$")

    @patch("fleet.isolation._request")
    @patch("fleet.isolation._endpoint", return_value="http://127.0.0.1:1")
    @patch("fleet.isolation._run")
    def test_start_worker_uses_the_given_name_and_environment(self, run, _endpoint, request):
        request.side_effect = [{}, {"id": "conv"}, {}]
        with tempfile.TemporaryDirectory() as directory:
            worker = isolation.start_worker(directory, {}, name="fleet-worker-0123456789abcdef",
                                            env={"ANTHROPIC_AUTH_TOKEN": "t"})
        args = run.call_args.args[0]
        self.assertEqual(worker.container, "fleet-worker-0123456789abcdef")
        self.assertEqual(args[args.index("--name") + 1], "fleet-worker-0123456789abcdef")
        self.assertIn("ANTHROPIC_AUTH_TOKEN=t", args)
        self.assertLess(args.index("ANTHROPIC_AUTH_TOKEN=t"), args.index(isolation.IMAGE))
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_isolation.py`
Expected: FAIL with `AttributeError: module 'fleet.isolation' has no attribute 'new_worker_name'`

- [ ] **Step 3: Implement.** Add after `_name`:

```python
def new_worker_name() -> str:
    """Name a worker before launch so a broker grant can be keyed to it."""
    return _name("worker")
```

Change `start_worker`'s signature and argument list:

```python
def start_worker(workspace: str | Path, payload: dict, *, name: str | None = None,
                 env: dict[str, str] | None = None) -> Worker:
    """Start a fresh agent server and immediately start its job.

    *env* carries only broker-issued values (a base URL and a per-worker
    token); no controller credential is ever passed to a worker.
    """
    checkout = Path(workspace).resolve()
    if not checkout.is_dir():
        raise RuntimeError(f"candidate workspace does not exist: {checkout}")
    name, key = name or _name("worker"), secrets.token_urlsafe(32)
    extra = [arg for item in sorted((env or {}).items()) for arg in ("--env", f"{item[0]}={item[1]}")]
    args = _hardening_args(name, checkout, network="bridge", detached=True) + [
        "--publish", "127.0.0.1::8000", "--env", f"LOCAL_BACKEND_API_KEY={key}", *extra,
        "--entrypoint", "/bin/sh", IMAGE, "-c",
        "umask 0007; git config --global --add safe.directory /workspace; "
        "exec openhands-agent-server --host 0.0.0.0 --port 8000",
    ]
```

The rest of `start_worker` is unchanged.

- [ ] **Step 4: Run to verify they pass**

Run: `cd OpenHands/devhost && python -m pytest -q test_fleet_isolation.py`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/isolation.py OpenHands/devhost/test_fleet_isolation.py
git commit -m "feat: let the controller name workers and pass broker environment"
```

---

### Task 11: Scanner uses the broker (`agent-fleet-scan.py`)

**Files:**
- Modify: `OpenHands/devhost/agent-fleet-scan.py`: imports; `CLAUDE_HOME`/`CODEX_HOME` (lines ~150-151, delete); `isolated_worker_payload` (~925); reconcile's stop (~975); `repair_retained_candidate` launch (~1471-1475); `spawn_ci_fix` launch (~1582-1583); `provider_usage` (~1625); `tier_secrets` (~1632, delete); `agent_settings` Claude/Codex branches (~1661-1668); `spawn` launch (~1738-1739); `finalize_terminal_candidate` stop (~1374).
- Test: `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes: `broker_client.register/revoke/status/worker_env/BrokerUnavailable` (Task 8), `project_settings(...)["broker_budget"|"broker_deadline_seconds"]` (Task 9), `isolation.new_worker_name`, `isolation.start_worker(..., name=, env=)` (Task 10).
- Produces: `start_isolated(workdir, prompt, tier, used, max_iterations, settings) -> isolation.Worker`; `stop_and_revoke(bead, worker) -> None`. `provider_usage()` keeps returning `{provider: window | None}`.

- [ ] **Step 1: Write the failing tests** (append to `test_agent_fleet_scan.py`; `scan`, `patch`, `call`, `worker`, `tempfile`, `Path` are already imported there)

```python
class BrokerLaunchTests(unittest.TestCase):
    SETTINGS = {"broker_budget": 1000, "broker_deadline_seconds": 60}

    def test_local_tiers_launch_without_the_broker(self):
        with patch.object(scan.broker_client, "register") as register, \
                patch.object(scan.isolation, "start_worker", return_value=worker()) as start:
            scan.start_isolated("/w", "prompt", "local", {}, 10, self.SETTINGS)
        register.assert_not_called()
        self.assertNotIn("env", start.call_args.kwargs)

    def test_claude_worker_gets_only_a_broker_grant(self):
        with patch.object(scan.isolation, "new_worker_name", return_value="fleet-worker-0123456789abcdef"), \
                patch.object(scan.broker_client, "register", return_value="grant-token") as register, \
                patch.object(scan.isolation, "start_worker", return_value=worker()) as start, \
                patch.object(scan.beads, "set_metadata") as metadata, \
                patch("builtins.print") as printed:
            scan.start_isolated("/w", "prompt", "claude", {}, 10, self.SETTINGS)
        # The worker token goes to the container only: never to Beads or output.
        self.assertNotIn("grant-token", str(metadata.call_args_list) + str(printed.call_args_list))
        register.assert_called_once_with("fleet-worker-0123456789abcdef", "claude", 1000, 60)
        self.assertEqual(start.call_args.kwargs["name"], "fleet-worker-0123456789abcdef")
        self.assertEqual(start.call_args.kwargs["env"]["ANTHROPIC_AUTH_TOKEN"], "grant-token")
        body = start.call_args.args[1]
        self.assertEqual(body["agent_settings"]["acp_command"], ["claude-agent-acp"])

    def test_failed_launch_revokes_its_grant(self):
        with patch.object(scan.isolation, "new_worker_name", return_value="fleet-worker-0123456789abcdef"), \
                patch.object(scan.broker_client, "register", return_value="grant-token"), \
                patch.object(scan.broker_client, "revoke") as revoke, \
                patch.object(scan.isolation, "start_worker", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                scan.start_isolated("/w", "prompt", "codex", {}, 10, self.SETTINGS)
        revoke.assert_called_once_with("fleet-worker-0123456789abcdef")

    def test_broker_down_fails_the_frontier_launch_closed(self):
        with patch.object(scan.broker_client, "register",
                          side_effect=scan.broker_client.BrokerUnavailable("no socket")), \
                patch.object(scan.isolation, "start_worker") as start:
            with self.assertRaises(scan.broker_client.BrokerUnavailable):
                scan.start_isolated("/w", "prompt", "claude", {}, 10, self.SETTINGS)
        start.assert_not_called()

    def test_codex_runs_the_chatgpt_plan_model(self):
        settings = scan.agent_settings("codex")
        self.assertEqual(settings["acp_model"], "gpt-5.6-terra")
        self.assertEqual(settings["acp_command"], ["codex-acp"])

    def test_unresolved_frontier_is_still_refused(self):
        with self.assertRaises(RuntimeError):
            scan.isolated_worker_payload("prompt", "frontier", {}, 10)


class BrokerStopTests(unittest.TestCase):
    def test_stop_records_usage_on_the_bead(self):
        usage = {"worker": "fleet-test-worker", "provider": "claude", "input_tokens": 5,
                 "output_tokens": 6, "requests": 2, "denied": 0}
        with patch.object(scan.isolation, "stop_worker") as stop, \
                patch.object(scan.broker_client, "revoke", return_value=usage), \
                patch.object(scan.beads, "set_metadata") as metadata:
            scan.stop_and_revoke({"id": "fleet-1"}, worker())
        stop.assert_called_once_with("fleet-test-worker")
        metadata.assert_called_once_with("fleet-1", broker_usage=usage)

    def test_local_worker_stop_writes_nothing(self):
        with patch.object(scan.isolation, "stop_worker"), \
                patch.object(scan.broker_client, "revoke", return_value={}), \
                patch.object(scan.beads, "set_metadata") as metadata:
            scan.stop_and_revoke({"id": "fleet-1"}, worker())
        metadata.assert_not_called()

    def test_broker_down_does_not_stop_finalization(self):
        with patch.object(scan.isolation, "stop_worker") as stop, \
                patch.object(scan.broker_client, "revoke",
                             side_effect=scan.broker_client.BrokerUnavailable("no socket")):
            scan.stop_and_revoke({"id": "fleet-1"}, worker())
        stop.assert_called_once()


class BrokerUsageTests(unittest.TestCase):
    def test_usage_comes_from_broker_status(self):
        status = {"claude": {"state": "ok", "window": {"five_hour": 1.0, "seven_day": 2.0}, "detail": ""},
                  "codex": {"state": "needs-login", "window": None, "detail": "no usable login"}}
        with patch.object(scan.broker_client, "status", return_value=status), \
                patch("builtins.print") as printed:
            used = scan.provider_usage()
        self.assertEqual(used, {"claude": {"five_hour": 1.0, "seven_day": 2.0}, "codex": None})
        self.assertIn(call("broker: codex needs login (run: python3 -m broker.login codex)"),
                      printed.call_args_list)

    def test_broker_down_means_no_frontier_capacity(self):
        with patch.object(scan.broker_client, "status",
                          side_effect=scan.broker_client.BrokerUnavailable("no socket")):
            self.assertEqual(scan.provider_usage(), {"claude": None, "codex": None})
```

- [ ] **Step 2: Run to verify they fail**

Run: `cd OpenHands/devhost && python -m pytest -q test_agent_fleet_scan.py -k "Broker"`
Expected: FAIL with `AttributeError: module 'agent_fleet_scan' has no attribute 'broker_client'` (or on `start_isolated`)

- [ ] **Step 3: Implement.**

Imports: add `broker_client` to the existing `from fleet import ...` line.

Delete the `CLAUDE_HOME` and `CODEX_HOME` constants and the whole `tier_secrets` function (it has no remaining callers).

Replace `isolated_worker_payload`:

```python
def isolated_worker_payload(prompt, tier, used, max_iterations):
    """Build the request accepted by a disposable worker.

    Claude and Codex workers hold no credential: start_isolated gives them a
    broker grant instead. ``frontier`` must be resolved to a provider first.
    """
    if tier == "frontier":
        raise RuntimeError("tier:frontier must be resolved to a provider before launch")
    return {
        "max_iterations": max_iterations,
        "agent_settings": agent_settings(tier, used),
        "initial_message": {"role": "user", "content": [{"type": "text", "text": prompt}], "run": False},
    }


def start_isolated(workdir, prompt, tier, used, max_iterations, settings):
    """Launch one worker, minting a broker grant first for subscription tiers.

    No grant, no launch: a broker that is down or logged out fails the frontier
    attempt closed. A failed launch revokes its grant immediately.
    """
    body = isolated_worker_payload(prompt, tier, used, max_iterations)
    if tier not in usage.PROVIDERS:
        return isolation.start_worker(workdir, body)
    name = isolation.new_worker_name()
    token = broker_client.register(name, tier, settings["broker_budget"],
                                   settings["broker_deadline_seconds"])
    try:
        return isolation.start_worker(workdir, body, name=name,
                                      env=broker_client.worker_env(tier, token))
    except BaseException:
        try:
            broker_client.revoke(name)
        except (broker_client.BrokerUnavailable, RuntimeError):
            pass
        raise


def stop_and_revoke(bead, worker):
    """Stop a worker and end its broker grant, recording what it spent."""
    isolation.stop_worker(worker.container)
    try:
        spent = broker_client.revoke(worker.container)
    except (broker_client.BrokerUnavailable, RuntimeError) as exc:
        # A down broker holds no grants; its usage record stays on disk.
        print(f"  broker: could not revoke {worker.container} ({exc})", file=sys.stderr)
        return
    if spent and spent.get("requests"):
        beads.set_metadata(bead["id"], broker_usage=spent)
```

In `reconcile`, replace `isolation.stop_worker(worker.container)` with `stop_and_revoke(bead, worker)`. In `finalize_terminal_candidate`, do the same.

In `repair_retained_candidate`, replace:

```python
    body = isolated_worker_payload(prompt, current_tier(bead), None, 40)
```
with nothing, and replace `worker = isolation.start_worker(workspace, body)` with:

```python
    worker = start_isolated(workspace, prompt, current_tier(bead), None, 40, settings)
```

In `spawn_ci_fix`, replace the last two lines with:

```python
    settings = project_settings(repo, token)
    return (start_isolated(workdir, prompt, resolved_tier, used, CI_FIX_MAX_ITERATIONS, settings),
            workdir, starting_sha)
```

In `spawn`, replace the last two lines with:

```python
    return start_isolated(workdir, prompt, resolved_tier, used, 100, settings), workdir, starting_sha
```

Replace `provider_usage`'s poll line and keep its trailing `print(subscription.summary(used))` / `return used`:

```python
def provider_usage():
    """Each provider's measured windows, or ``None`` when unmeasured.

    The broker is the only holder of the subscription logins, so it is the
    only thing that can measure them. A broker that is down or logged out
    leaves that provider with no capacity, which keeps frontier work queued.
    """
    try:
        providers = broker_client.status()
    except broker_client.BrokerUnavailable as exc:
        print(f"broker: unavailable ({exc}); frontier tiers have no capacity")
        providers = {}
    used = {}
    for name in usage.PROVIDERS:
        entry = providers.get(name) or {}
        used[name] = entry.get("window") if entry.get("state") == "ok" else None
        if entry.get("state") == "needs-login":
            print(f"broker: {name} needs login (run: python3 -m broker.login {name})")
        elif entry and entry.get("state") != "ok":
            print(f"broker: {name} unavailable ({entry.get('detail')})")
    print(subscription.summary(used))
    return used
```

In `agent_settings`, change the Claude and Codex returns to:

```python
    if tier == "claude":
        return {"agent_kind": "acp", "acp_server": "claude-code", "acp_command": ["claude-agent-acp"],
                "acp_model": "opus", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
    if tier == "codex":
        # ChatGPT-plan accounts reject gpt-5.2-codex (probe, 2026-09-23).
        return {"agent_kind": "acp", "acp_server": "codex", "acp_command": ["codex-acp"],
                "acp_model": "gpt-5.6-terra", "acp_prompt_timeout": 1800.0,
                "acp_startup_timeout": 90.0}
```

Then search for leftovers and fix every hit:

Run: `cd OpenHands/devhost && grep -n "CLAUDE_HOME\|CODEX_HOME\|tier_secrets\|gpt-5.2-codex\|credential broker is proven" agent-fleet-scan.py test_*.py`
Expected: no output. Update any old test that asserted the frontier refusal message or `gpt-5.2-codex` to the new behavior.

- [ ] **Step 4: Run the whole suite**

Run: `cd OpenHands/devhost && python -m pytest -q`
Expected: all pass (216 existing plus the new broker tests)

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat: run frontier tiers through the credential broker"
```

---

### Task 12: Worker image, units, and deploy

**Files:**
- Create: `OpenHands/devhost/worker-image/Dockerfile`, `OpenHands/devhost/fleet-broker.service`
- Modify: `OpenHands/devhost/agent-fleet-scan.service`, `OpenHands/devhost/deploy.sh`

**Interfaces:**
- Produces: host image `fleet-worker:latest` with ID written to `~/.config/agent-fleet/worker-image.env` as `FLEET_AGENT_IMAGE=sha256:...`; `fleet-broker.service` running `python3 -m broker.service` from `~/agent-fleet/controller`.

- [ ] **Step 1: Create `worker-image/Dockerfile`**

```dockerfile
# Fleet worker image: the agent server plus preinstalled ACP adapters.
# The base image fetches adapters with npx at conversation start, which cannot
# run in a worker: /home/openhands is a noexec tmpfs. Pin exact versions.
FROM ghcr.io/openhands/agent-canvas:1.17.0
USER root
RUN npm install -g --no-audit --no-fund \
        @agentclientprotocol/claude-agent-acp@0.81.1 \
        @agentclientprotocol/codex-acp@1.13.1 \
    && npm cache clean --force
USER openhands
```

- [ ] **Step 2: Build it on devhost and check the binaries**

Run: `scp -r OpenHands/devhost/worker-image yalt@192.168.1.154:/tmp/ && ssh yalt@192.168.1.154 'docker build -q -t fleet-worker:latest /tmp/worker-image && docker run --rm --entrypoint /bin/sh fleet-worker:latest -c "command -v claude-agent-acp codex-acp"; rm -rf /tmp/worker-image'`
Expected: an image ID line, then `/usr/local/bin/claude-agent-acp` and `/usr/local/bin/codex-acp`. If either path is missing, run `npm ls -g --depth=0` in the image, use the bin names it reports in `agent_settings` (Task 11), and rerun the Task 11 tests.

- [ ] **Step 3: Create `fleet-broker.service`**

```ini
[Unit]
Description=Fleet credential broker (owns frontier OAuth; per-worker grants)
After=network-online.target headroom-proxy.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/agent-fleet/controller
Environment=FLEET_BROKER_HOME=%h/agent-fleet/broker
Environment=FLEET_BROKER_LISTEN=172.17.0.1:8790
Environment=FLEET_BROKER_UPSTREAM=http://172.17.0.1:8787
ExecStartPre=/bin/sh -c 'for i in $(seq 30); do ip -4 addr show docker0 >/dev/null 2>&1 && exit 0; sleep 2; done; exit 1'
ExecStart=/usr/bin/python3 -u -m broker.service
Restart=on-failure
RestartSec=5
UMask=0077
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
```

- [ ] **Step 4: Add broker settings to `agent-fleet-scan.service`** (after the `BD_BIN` line)

```ini
Environment=FLEET_BROKER_SOCKET=%h/agent-fleet/broker/admin.sock
Environment=FLEET_BROKER_URL=http://172.17.0.1:8790
EnvironmentFile=-%h/.config/agent-fleet/worker-image.env
```

- [ ] **Step 5: Update `deploy.sh`.** After the `fleet` module loop that builds `files`, add:

```bash
while IFS= read -r module; do
  files+=("${module#"$SRC"/}")
done < <(find "$SRC/broker" -name '*.py' -type f | sort)
```

Change the remote `mkdir`/`chown` to cover `broker`:

```bash
ssh "$HOST" "sudo mkdir -p ${DEST}/fleet ${DEST}/broker \
&& sudo tar -C ${DEST} -xf /tmp/fleet-deploy.tar \
&& rm -f /tmp/fleet-deploy.tar \
&& sudo chown -R yalt:yalt ${DEST}/agent-fleet-scan.py ${DEST}/fleet ${DEST}/broker \
&& sudo chmod 755 ${DEST}/agent-fleet-scan.py"
```

Before the final `echo "deploy OK"`, add the image build and broker unit:

```bash
# Workers must run the pinned image the controller was tested against.
tar -C "$SRC" -cf - worker-image | ssh "$HOST" "rm -rf /tmp/worker-image && tar -C /tmp -xf - \
  && image=\$(docker build -q -t fleet-worker:latest /tmp/worker-image) \
  && rm -rf /tmp/worker-image \
  && umask 077 && mkdir -p \$HOME/.config/agent-fleet \
  && echo FLEET_AGENT_IMAGE=\$image > \$HOME/.config/agent-fleet/worker-image.env"

scp "$SRC/fleet-broker.service" "$HOST:/tmp/fleet-broker.service"
ssh "$HOST" "install -m 0644 /tmp/fleet-broker.service \$HOME/.config/systemd/user/fleet-broker.service \
  && rm -f /tmp/fleet-broker.service \
  && systemctl --user daemon-reload \
  && systemctl --user enable fleet-broker.service \
  && systemctl --user restart fleet-broker.service"
```

- [ ] **Step 6: Check the script**

Run: `bash -n OpenHands/devhost/deploy.sh && echo syntax-ok`
Expected: `syntax-ok`

- [ ] **Step 7: Commit**

```bash
git add OpenHands/devhost/worker-image OpenHands/devhost/fleet-broker.service OpenHands/devhost/agent-fleet-scan.service OpenHands/devhost/deploy.sh
git commit -m "feat: deploy the credential broker and pinned worker image"
```

---

### Task 13: Deploy, log in, and host integration check

This task touches the live host. Stop and report if any expected output differs.

- [ ] **Step 1: Deploy while the scanner is idle**

Run: `ssh yalt@192.168.1.154 'systemctl --user is-active agent-fleet-scan.service'`
Expected: `inactive`. Then run `bash OpenHands/devhost/deploy.sh` and expect `deploy OK`.

- [ ] **Step 2: Confirm the broker is up and private**

Run: `ssh yalt@192.168.1.154 'systemctl --user is-active fleet-broker.service; stat -c "%a %U" ~/agent-fleet/broker ~/agent-fleet/broker/admin.sock; ss -ltn | grep 8790'`
Expected: `active`; `700 yalt` and `600 yalt`; a listener on `172.17.0.1:8790` only.

- [ ] **Step 3: Operator logins (interactive; the human runs these)**

Ask the user to run in a terminal:

```bash
ssh -t yalt@192.168.1.154 'cd ~/agent-fleet/controller && set -a && . ~/.config/agent-fleet/worker-image.env && set +a && python3 -m broker.login claude'
ssh -t yalt@192.168.1.154 'cd ~/agent-fleet/controller && set -a && . ~/.config/agent-fleet/worker-image.env && set +a && python3 -m broker.login codex'
```

Expected: each ends with `<provider> login stored at /home/user/agent-fleet/broker/credentials/<provider>/...`.

- [ ] **Step 4: Status through the scanner's client**

Run: `ssh yalt@192.168.1.154 'cd ~/agent-fleet/controller && python3 -c "from fleet import broker_client; import json; print(json.dumps({k: v[\"state\"] for k, v in broker_client.status().items()}))"'`
Expected: `{"claude": "ok", "codex": "ok"}`

- [ ] **Step 5: Container isolation checks with a short-lived grant**

Run (on devhost, from `~/agent-fleet/controller`):

```bash
python3 - <<'EOF'
import subprocess
from fleet import broker_client, isolation
name = isolation.new_worker_name()
token = broker_client.register(name, "claude", 1000, 300)
def probe(script):
    return subprocess.run(["docker", "run", "--rm", "--network", "bridge", "--user", "10001:1000",
                           "--entrypoint", "/bin/sh", isolation.IMAGE, "-c", script],
                          text=True, capture_output=True).stdout.strip()
print("store:", probe("ls /home/user/agent-fleet/broker 2>&1 | head -1"))
print("socket:", probe("test -S /home/user/agent-fleet/broker/admin.sock && echo visible || echo absent"))
call = ("curl -s -o /dev/null -w %{http_code} -X POST http://172.17.0.1:8790/v1/messages "
        f"-H 'Authorization: Bearer {token}' -H 'Content-Type: application/json' "
        "-d '{\"model\":\"claude-haiku-4-5-20251001\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}'")
print("granted:", probe(call))
broker_client.revoke(name)
print("revoked:", probe(call))
EOF
```

Expected: `store: ls: cannot access ...: No such file or directory`, `socket: absent`, `granted: 200`, `revoked: 401`. If the image lacks `curl`, use `python3 -c` with `urllib.request` inside the same `probe` call.

- [ ] **Step 6: No-spawn scan**

Run the service-environment scan used earlier in this project with `--max-spawn 0`:

```bash
ssh yalt@192.168.1.154 'systemd-run --user --wait --pipe --quiet \
  -p Environment=FLEET_WORKSPACE_ROOT=$HOME/openhands/projects -p Environment=BEADS_ROOT=$HOME/agent-fleet/beads \
  -p Environment=FLEET_BEADS_DIR=$HOME/agent-fleet/beads/fleet -p Environment=BD_BIN=$HOME/.local/bin/bd \
  -p Environment=FLEET_BROKER_SOCKET=$HOME/agent-fleet/broker/admin.sock \
  -p EnvironmentFile=$HOME/.config/agent-fleet/worker-image.env \
  /bin/sh -c "exec /usr/bin/python3 -u $HOME/agent-fleet/controller/agent-fleet-scan.py --token-stdin --max-spawn 0 < $HOME/.config/agent-fleet/gitea-token"' | grep -E "usage:|broker:|capacity|Traceback"'
```

Expected: a `usage: claude 5h N% / 7d N%; codex 7d N%` line with numbers (not `unknown`), no `broker:` error lines, no traceback.

- [ ] **Step 7: Record progress**

Run: `bd update lads-il6 --notes "Broker deployed; logins done; isolation checks passed (store absent, socket absent, 200 granted, 401 revoked); no-spawn scan measured both providers."`

---

### Task 14: Controlled end-to-end runs

- [ ] **Step 1: Claude E2E issue.** Create an issue in `yalt/agent-integration-lab` with labels `agent` and `tier:claude`, titled `E2E fleet validation: credential broker`, body: "Dedicated controller E2E validation task. In the README section titled `E2E fleet validation`, add one sentence stating that frontier workers reach their subscription only through the host credential broker, using a per-attempt token. Do not change product behavior. Run the repository verification command and report it. <!-- fleet-e2e-validation-broker-20260923 -->". Use the same token-on-host `curl` pattern as issue #35 (label IDs from `/labels?limit=100`).

- [ ] **Step 2: Wait for the scanner to claim, run, and finalize it**

Run: `ssh yalt@192.168.1.154 'until journalctl --user -u agent-fleet-scan.service --since "-30min" -o cat | grep -qE "#<N>: (verified and published|.*stuck)|could not finalize"; do sleep 60; done; journalctl --user -u agent-fleet-scan.service --since "-30min" -o cat | grep -E "#<N>|broker"'` (replace `<N>` with the issue number)
Expected: `yalt/agent-integration-lab#<N>: verified and published <sha>`; then a later scan merges its PR once CI is green.

- [ ] **Step 3: Confirm usage landed on the bead** (only while `agent-fleet-scan.service` is inactive)

Run: `ssh yalt@192.168.1.154 'cd ~/agent-fleet/beads/fleet && timeout 60 ~/.local/bin/bd list --all --json | python3 -c "import json,sys; [print(b[\"id\"], (b.get(\"metadata\") or {}).get(\"broker_usage\")) for b in json.load(sys.stdin) if (b.get(\"metadata\") or {}).get(\"issue\") == <N>]"'`
Expected: one bead with `broker_usage` showing `provider: claude`, non-zero `input_tokens` and `output_tokens`, `requests` ≥ 1.

- [ ] **Step 4: Low-budget cap run.** Commit `"broker_budget": 20000` into `.fleet.json` on `master` of `yalt/agent-integration-lab` (the controller reads project settings from the default branch), create a second `tier:claude` issue with the same kind of body, and wait as in Step 2.
Expected: the worker's requests start returning 429 `budget exhausted`, the conversation ends in error, and the scanner follows its normal path (retained candidate, retry, or escalation). The bead's `broker_usage.denied` is ≥ 1. Afterwards remove `broker_budget` from `.fleet.json` on `master` and confirm with `git show origin/master:.fleet.json`.

- [ ] **Step 5: Record progress**

Run: `bd update lads-il6 --notes "E2E: Claude issue #<N> published and merged with broker_usage recorded; low-budget issue #<M> hit 429 and followed the retry path; .fleet.json restored."`

---

### Task 15: Security review and retirement of the Canvas homes

- [ ] **Step 1: Focused security review.** Dispatch a reviewer over `git diff origin/master...HEAD -- OpenHands/devhost` with this brief: a worker must never obtain a reusable credential or spend beyond its grant; check token handling and logging, header stripping (`Authorization`, `x-api-key`, `Upgrade`), path/model/size/concurrency checks, refresh single-flight and atomic writes, admin socket permissions, container environment, and every worker stop path calling `stop_and_revoke`. Fix every blocking finding with a test, rerun `python -m pytest -q`, and redeploy with `deploy.sh`.

- [ ] **Step 2: Confirm the fleet no longer reads the Canvas homes**

Run: `cd OpenHands/devhost && grep -rn "claude-home\|codex-home\|FLEET_CLAUDE_HOME\|FLEET_CODEX_HOME" --include=*.py --include=*.service --include=*.sh .`
Expected: no output. The Canvas copies stay on disk untouched; Canvas's own UI may still use them, but no fleet code path does.

- [ ] **Step 3: Update `HANDOFF.md`** with a short section: broker deployed, logins owned by the broker, both frontier tiers enabled, E2E evidence (issue numbers, bead usage), and how to re-login (`python3 -m broker.login claude|codex`).

- [ ] **Step 4: Commit and close**

```bash
git add HANDOFF.md
git commit -m "docs: record the credential broker rollout"
bd close lads-il6 -r "Broker deployed and proven: E2E published and merged with broker_usage recorded; cap enforced; security review clean."
```
