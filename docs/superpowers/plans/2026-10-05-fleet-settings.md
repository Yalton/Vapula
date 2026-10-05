# Fleet Settings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the owner configure the fleet from the Messenger UI (agent names, handles, pictures, models, new and archived agents, and three fleet limits) through one settings file that Messenger direct tasks, job-API jobs and scanner tickets all read.

**Architecture:** A new shared module `fleet/settings.py` owns `~/.config/agent-fleet/fleet-settings.json`. It validates the file, migrates today's configuration on first run, caches by mtime and size, keeps a last-good copy, and saves atomically with a version check. Messenger wraps its `messenger.json` Config in a `LiveConfig` that reads agents, the worker limit, the usage threshold and per-agent engines from `settings.current()` on every use. The scanner reads the settings once per run. `fleet/launch.py` and the worker runtimes take a resolved engine (runtime, provider, model, endpoint), and every attempt records the model it launched with. Owner-only HTTP routes and a React settings page edit the file. Avatars are validated by their own headers and served from `~/agent-fleet/avatars/`.

**Tech Stack:** Python 3 stdlib (`http.server`, `sqlite3`, `unittest`, `urllib`), React 19 + Vite + Tailwind 4 + lucide-react, Playwright against the real Python backend.

**Spec:** `docs/superpowers/specs/2026-10-05-fleet-settings-design.md`

All paths below are relative to the repository root. The code lives in `OpenHands/devhost/`. Test commands:

- One backend module: `cd OpenHands/devhost && python3 -m unittest <module> -v`
- Full backend suite: `cd OpenHands/devhost && python3 -m unittest discover -p 'test_*.py'` (baseline before this plan: `OK (skipped=10)`, 963 tests)
- UI: `cd OpenHands/devhost/messenger-ui && npm run build && MESSENGER_UI_TEST_PORT=8991 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/fm-settings npx playwright test` (run `npm ci` first if `node_modules` is missing)

Never push. Commit once per task, as each task's last step shows.

## Global Constraints

- Settings file: `~/.config/agent-fleet/fleet-settings.json`, path overridable with `FLEET_SETTINGS`, owned by `fleet/settings.py`, imported by both Messenger and the scanner.
- `id`: `[a-z][a-z0-9-]{0,31}`, unique, immutable. Existing ids `local|claude|codex|frontier` are kept. A new agent's id is derived from its handle at creation (suffixed `-2`, `-3` on collision) and never changes after.
- `name`: 1-40 printable characters. `handle`: `[a-z0-9_]{1,24}`, unique among non-archived agents.
- `avatar`: a file name inside the avatars directory, or empty for the initial-letter fallback.
- Engine combinations allowed in v1: `opencode` + `local` with `model` (any non-empty string up to 200 chars); `opencode` + `codex` with `model`; `claude-code` + `claude` with `model`; `auto` + `frontier` with `models.claude` and `models.codex`. Anything else is rejected.
- `modes`: subset of `direct`, `tickets`. At most one non-archived agent with `tickets` per provider (`local`, `claude`, `codex`, `frontier`).
- `archived`: archived agents are hidden from the agent list, refuse new direct tasks and job-API jobs, and keep their threads. Hard delete is allowed only for an agent with no threads.
- `fleet.max_direct_workers`: integer 1-16. `fleet.usage_threshold`: integer 1-100. `fleet.local_endpoint`: http(s) URL.
- No secrets in the settings file. The owner password and API clients stay in `messenger.json`; credentials stay with the broker.
- `save(new, expected_version)`: validate, refuse with `SettingsConflict` when the file's version is not `expected_version`, bump `version`, write to a temp file in the same directory with mode 0644, fsync, `os.replace`. The scanner never writes.
- `current()`: re-reads only when the file's mtime or size changes; on a failed re-read it logs and keeps serving the last good value; with no last good value it raises.
- Migration defaults: local model `FLEET_OPENCODE_MODEL` (default `nemotron-lightning:128k`), endpoint `FLEET_OPENCODE_BASE_URL` (default `http://172.17.0.1:8787/v1`), Claude `FLEET_CLAUDE_MODEL` (default `opus`), Codex `gpt-5.6-terra`, usage threshold `FLEET_USAGE_THRESHOLD` (default 70). Behaviour after migration is identical to today.
- `messenger.json` `contacts` and `max_direct_workers` are ignored once the settings file exists (left in place; documented as superseded).
- Settings routes are owner-only: cookie session plus the existing CSRF and JSON content-type checks. Job-API bearer tokens never reach them.
- `GET /api/models`: model names from `{local_endpoint}/models`, 5 s timeout, cached 60 s; on failure an empty list and an error string.
- Avatars: WebP or PNG only, checked by magic bytes and by parsing the image header, at most 1024x1024, at most 512 KB decoded, stored as `<id>-<sha256 prefix>.webp|png` in `~/agent-fleet/avatars/` (mode 0644). Old files are removed when no agent references them. The browser crops square and encodes 256x256 WebP before upload.
- `GET /avatars/<file>`: strict file-name match, no path traversal, `Cache-Control: public, max-age=31536000, immutable`.
- UI 409 banner text: "settings changed elsewhere; reload and reapply". A 400 shows the error next to its field. Existing visual style; single-column layout at phone width.

## Review Focus

1. A model string containing a newline or surrounding whitespace (for example `qwen3-coder:30b\n` pasted from a terminal) must be refused with a 400 at that model's field, never written into a worker's config or env. Pinned in Task 1 (`test_a_model_with_a_newline_or_surrounding_space_is_refused_at_its_field`).
2. A PUT that omits an existing agent, renames an agent's id, or sends a different `avatar` must not silently drop the agent, orphan its threads or point it at another agent's picture: missing and unknown ids get 400, and avatars stay as the server has them. Pinned in Task 7 (`test_a_put_cannot_drop_an_agent_or_change_an_id_or_avatar`).
3. A scanner run that starts before Messenger has ever created the settings file must still work tickets exactly as today, and must not write the settings file or the avatars (the scanner never writes). Pinned in Task 6 (`test_a_run_before_messenger_migrated_reads_settings_in_memory_and_writes_nothing`).
4. After the owner changes an agent's model, a running job's steering messages and its resumed Claude Code turns must keep the model the attempt started with. Pinned in Task 5 (`test_a_resumed_claude_turn_keeps_the_model_it_started_with`, `test_a_steering_message_names_the_attempt_model_not_the_new_setting`).
5. A browser without WebP encoding falls back to PNG, and a 256x256 PNG is often larger than the 64 KB request cap that every other route keeps. Such an upload must be accepted up to the 512 KB limit, and the larger cap must apply only to the avatar route. Pinned in Task 8 (`test_a_png_fallback_above_the_64_kb_body_cap_is_accepted_up_to_512_kb`).

---

## File Structure

Created:

- `OpenHands/devhost/fleet/settings.py`: settings model, validation, engine table, migration, load/current/save, avatar file naming and writing. Shared by Messenger and the scanner.
- `OpenHands/devhost/settings_fixture.py`: test-only sample settings and a writer (not a `test_*` module, so discovery does not run it).
- `OpenHands/devhost/test_fleet_settings.py`: unit tests for `fleet/settings.py`.
- `OpenHands/devhost/messenger/agents.py`: `contact(agent)` and `LiveConfig`, Messenger's live view of the settings.
- `OpenHands/devhost/messenger/models.py`: `fetch_models` and the `ModelList` cache behind `GET /api/models`.
- `OpenHands/devhost/messenger/avatars.py`: avatar decoding, header checks, storage, pruning and strict reads.
- `OpenHands/devhost/test_messenger_agents.py`, `test_messenger_settings_api.py`, `test_messenger_avatars.py`: Messenger tests.
- `OpenHands/devhost/messenger-ui/src/Settings.tsx`: the settings page (Agents and Fleet tabs).
- `OpenHands/devhost/messenger-ui/tests/settings.spec.ts`: Playwright tests for the settings page.

Modified:

- `fleet/launch.py`: `start(..., engine=None)`, `launched_model()`; `CODEX_MODEL` becomes an alias of the migration default.
- `fleet/opencode_worker.py`, `fleet/claude_worker.py`, `messenger/opencode_runtime.py`, `messenger/worker_events.py`: take the model (and the local endpoint) as arguments, with the env values as fallbacks.
- `fleet/usage.py`: `set_threshold()`.
- `messenger/config.py`: `Contact` gains handle, avatar, engine summary and archived; `Config` gains no-op engine hooks; `load(agent_ids=...)`.
- `messenger/capacity.py`: the gate threshold comes from a callable.
- `messenger/__main__.py`: `load_config()` builds the `LiveConfig`.
- `messenger/apitoken.py`: validates client contacts against settings agent ids.
- `messenger/store.py`: `attempts.model` column.
- `messenger/engine.py`: launches with the agent's engine, records the model, and steers or resumes with the attempt's model.
- `messenger/server.py`: archived refusal, thread `model`, settings, agents, models and avatar routes, PUT and DELETE, per-route body cap.
- `agent-fleet-scan.py`: reads the settings each run, maps ticket tiers to ticket agents, excludes tiers with no agent.
- `messenger-ui/src/api.ts`, `AgentIdentity.tsx`, `Contacts.tsx`, `Threads.tsx`, `ThreadView.tsx`, `App.tsx`: render identities from contact data, `/settings` route, gear button, thread model.
- `messenger-ui/scripts/playwright-backend.py`, `messenger-ui/tests/messenger.spec.ts`: four migrated agents, isolated settings and avatars.
- `deploy.sh`, `test_deploy.py`, `docs/job-api.md`: avatars directory, unit guard, superseded keys.

---

### Task 1: Settings model and validation

**Files:**
- Create: `OpenHands/devhost/fleet/settings.py`
- Create: `OpenHands/devhost/settings_fixture.py`
- Test: `OpenHands/devhost/test_fleet_settings.py`

**Interfaces:**
- Consumes: nothing.
- Produces (in `fleet.settings`, imported elsewhere as `from fleet import settings as fleet_settings`):
  - Constants `ID`, `HANDLE`, `AVATAR` (compiled regexes, use `.fullmatch`), `MODES`, `PROVIDERS`, `ENGINES`, `AUTO_PROVIDERS`, `CODEX_MODEL = "gpt-5.6-terra"`, `DEFAULT_LOCAL_MODEL`, `DEFAULT_CLAUDE_MODEL`, `DEFAULT_ENDPOINT`, `PERSONAS`, `DEFAULT_CONTACTS`.
  - `class SettingsError(ValueError)` with `.message: str` and `.field: str` (dotted path such as `agents.0.engine.model`, `fleet.usage_threshold`, `agents`, or `""`).
  - `class SettingsConflict(RuntimeError)` with `.current_version: int`.
  - Frozen dataclasses:
    - `Engine(runtime, provider, model="", models=())` with `.model_for(provider=None) -> str`, `.summary() -> str` and `.to_json() -> dict`.
    - `Agent(id, name, handle, avatar, engine, modes: tuple, archived=False)` with `.to_json()`.
    - `Fleet(max_direct_workers, usage_threshold, local_endpoint)` with `.to_json()`.
    - `ResolvedEngine(runtime, provider, model, endpoint="")`.
    - `Settings(version, agents: tuple[Agent, ...], fleet)` with `.agent(id) -> Agent | None`, `.active() -> tuple[Agent, ...]`, `.ticket_agent(provider) -> Agent | None`, `.engine_for(agent, provider=None) -> ResolvedEngine` (raises ValueError on a provider mismatch) and `.to_json() -> dict`.
  - `validate(raw: dict) -> Settings` (raises SettingsError).
  - `new_agent_id(handle: str, taken: set[str]) -> str`.
  - `settings_fixture.sample() -> dict`.

- [ ] **Step 1: Write the failing test**

Create `OpenHands/devhost/settings_fixture.py`:

```python
"""Test-only: a valid fleet settings document with today's four agents."""

from __future__ import annotations

import copy

SAMPLE = {
    "version": 1,
    "agents": [
        {"id": "local", "name": "Forge", "handle": "forge", "avatar": "local-3f9a1c0b2d4e.webp",
         "engine": {"runtime": "opencode", "provider": "local", "model": "nemotron-lightning:128k"},
         "modes": ["direct", "tickets"], "archived": False},
        {"id": "claude", "name": "Clio", "handle": "clio", "avatar": "",
         "engine": {"runtime": "claude-code", "provider": "claude", "model": "opus"},
         "modes": ["direct"], "archived": False},
        {"id": "codex", "name": "Vector", "handle": "vector", "avatar": "",
         "engine": {"runtime": "opencode", "provider": "codex", "model": "gpt-5.6-terra"},
         "modes": ["direct"], "archived": False},
        {"id": "frontier", "name": "Nova", "handle": "nova", "avatar": "",
         "engine": {"runtime": "auto", "provider": "frontier",
                    "models": {"claude": "opus", "codex": "gpt-5.6-terra"}},
         "modes": ["direct", "tickets"], "archived": False},
    ],
    "fleet": {"max_direct_workers": 2, "usage_threshold": 70,
              "local_endpoint": "http://172.17.0.1:8787/v1"},
}


def sample():
    """A fresh copy of SAMPLE to change freely."""
    return copy.deepcopy(SAMPLE)
```

Create `OpenHands/devhost/test_fleet_settings.py`:

```python
"""Fleet settings: validation, engines, migration, load/save and the live cache."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import settings as fleet_settings
from settings_fixture import sample


def field_of(raw):
    """The field a validation failure names, or None when *raw* is valid."""
    try:
        fleet_settings.validate(raw)
    except fleet_settings.SettingsError as exc:
        return exc.field
    return None


class ValidationTests(unittest.TestCase):
    def test_sample_round_trips(self):
        settings = fleet_settings.validate(sample())
        self.assertEqual(settings.to_json(), sample())
        self.assertEqual(settings.agent("local").engine.model, "nemotron-lightning:128k")
        self.assertIsNone(settings.agent("nobody"))

    def test_every_bad_field_is_named(self):
        cases = [
            (lambda r: r.update(extra=1), ""),
            (lambda r: r.pop("fleet"), ""),
            (lambda r: r.update(version=-1), "version"),
            (lambda r: r.update(agents=[]), "agents"),
            (lambda r: r["agents"][0].update(id="Local"), "agents.0.id"),
            (lambda r: r["agents"][1].update(id="local"), "agents.1.id"),
            (lambda r: r["agents"][0].update(name=""), "agents.0.name"),
            (lambda r: r["agents"][0].update(name="x" * 41), "agents.0.name"),
            (lambda r: r["agents"][0].update(name=" Forge"), "agents.0.name"),
            (lambda r: r["agents"][0].update(handle="Forge"), "agents.0.handle"),
            (lambda r: r["agents"][0].update(handle="f" * 25), "agents.0.handle"),
            (lambda r: r["agents"][0].update(avatar="../etc/passwd"), "agents.0.avatar"),
            (lambda r: r["agents"][0].update(modes=[]), "agents.0.modes"),
            (lambda r: r["agents"][0].update(modes=["direct", "direct"]), "agents.0.modes"),
            (lambda r: r["agents"][0].update(modes=["chat"]), "agents.0.modes"),
            (lambda r: r["agents"][0].update(archived="no"), "agents.0.archived"),
            (lambda r: r["agents"][0].update(colour="red"), "agents.0"),
            (lambda r: r["agents"][0]["engine"].update(model=""), "agents.0.engine.model"),
            (lambda r: r["agents"][0]["engine"].update(model="m" * 201), "agents.0.engine.model"),
            (lambda r: r["agents"][3]["engine"]["models"].pop("codex"), "agents.3.engine.models"),
            (lambda r: r["fleet"].update(max_direct_workers=0), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(max_direct_workers=17), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(max_direct_workers=True), "fleet.max_direct_workers"),
            (lambda r: r["fleet"].update(usage_threshold=101), "fleet.usage_threshold"),
            (lambda r: r["fleet"].update(local_endpoint="ftp://host/v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].update(local_endpoint="http://user@host/v1"), "fleet.local_endpoint"),
            (lambda r: r["fleet"].update(local_endpoint="http:///v1"), "fleet.local_endpoint"),
        ]
        for change, field in cases:
            raw = sample()
            change(raw)
            with self.subTest(field=field, raw=raw):
                self.assertEqual(field_of(raw), field)

    def test_a_model_with_a_newline_or_surrounding_space_is_refused_at_its_field(self):
        for model in ("qwen3\n", "qwen3\nrm -rf /", " qwen3", "qwen3 ", "qwen\t3"):
            raw = sample()
            raw["agents"][0]["engine"]["model"] = model
            with self.subTest(model=model):
                self.assertEqual(field_of(raw), "agents.0.engine.model")
        raw = sample()
        raw["agents"][3]["engine"]["models"]["claude"] = "opus\n"
        self.assertEqual(field_of(raw), "agents.3.engine.models.claude")

    def test_only_the_four_engine_pairs_are_allowed(self):
        for runtime, provider in (("opencode", "claude"), ("claude-code", "local"), ("auto", "local"),
                                  ("opencode", "frontier"), ("claude-code", "codex"), ("docker", "local"),
                                  (["opencode"], "local")):
            raw = sample()
            raw["agents"][0]["engine"] = {"runtime": runtime, "provider": provider, "model": "m"}
            with self.subTest(runtime=runtime, provider=provider):
                self.assertEqual(field_of(raw), "agents.0.engine")
        raw = sample()
        raw["agents"][1]["engine"] = {"runtime": "claude-code", "provider": "claude",
                                      "models": {"claude": "opus", "codex": "x"}}
        self.assertEqual(field_of(raw), "agents.1.engine")

    def test_one_active_ticket_agent_per_provider(self):
        raw = sample()
        raw["agents"].append({**raw["agents"][0], "id": "anvil", "name": "Anvil", "handle": "anvil",
                              "avatar": ""})
        self.assertEqual(field_of(raw), "agents.4.modes")
        raw["agents"][4]["archived"] = True
        self.assertIsNone(field_of(raw))
        raw["agents"][4].update(archived=False, modes=["direct"])
        self.assertIsNone(field_of(raw))

    def test_the_last_active_direct_agent_cannot_be_archived(self):
        raw = sample()
        for agent in raw["agents"]:
            agent["archived"] = True
        self.assertEqual(field_of(raw), "agents.0.archived")
        raw["agents"][2]["archived"] = False
        self.assertIsNone(field_of(raw))

    def test_handles_are_unique_among_active_agents_only(self):
        raw = sample()
        raw["agents"][1]["handle"] = "forge"
        self.assertEqual(field_of(raw), "agents.1.handle")
        raw["agents"][1]["archived"] = True
        self.assertIsNone(field_of(raw))

    def test_endpoint_loses_its_trailing_slash(self):
        raw = sample()
        raw["fleet"]["local_endpoint"] = "http://mlbox:11434/v1/"
        self.assertEqual(fleet_settings.validate(raw).fleet.local_endpoint, "http://mlbox:11434/v1")


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.settings = fleet_settings.validate(sample())

    def test_local_engine_carries_the_fleet_endpoint(self):
        local = self.settings.agent("local")
        self.assertEqual(self.settings.engine_for(local), fleet_settings.ResolvedEngine(
            "opencode", "local", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1"))
        self.assertEqual(self.settings.engine_for(local, "local").model, "nemotron-lightning:128k")
        with self.assertRaises(ValueError):
            self.settings.engine_for(local, "claude")

    def test_auto_engine_resolves_to_the_chosen_provider(self):
        nova = self.settings.agent("frontier")
        self.assertEqual(self.settings.engine_for(nova, "claude"),
                         fleet_settings.ResolvedEngine("claude-code", "claude", "opus"))
        self.assertEqual(self.settings.engine_for(nova, "codex"),
                         fleet_settings.ResolvedEngine("opencode", "codex", "gpt-5.6-terra"))
        for provider in (None, "local", "frontier"):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                self.settings.engine_for(nova, provider)

    def test_pinned_engines_need_no_endpoint(self):
        self.assertEqual(self.settings.engine_for(self.settings.agent("codex"), "codex"),
                         fleet_settings.ResolvedEngine("opencode", "codex", "gpt-5.6-terra"))

    def test_ticket_agent_is_the_active_tickets_agent_of_a_provider(self):
        self.assertEqual(self.settings.ticket_agent("local").id, "local")
        self.assertEqual(self.settings.ticket_agent("frontier").id, "frontier")
        self.assertIsNone(self.settings.ticket_agent("claude"))

    def test_summaries(self):
        self.assertEqual(self.settings.agent("local").engine.summary(),
                         "OpenCode · local · nemotron-lightning:128k")
        self.assertEqual(self.settings.agent("frontier").engine.summary(),
                         "Auto · frontier · opus / gpt-5.6-terra")
        self.assertEqual(self.settings.agent("claude").engine.summary(), "Claude Code · claude · opus")

    def test_new_agent_ids_come_from_the_handle(self):
        self.assertEqual(fleet_settings.new_agent_id("anvil", {"local"}), "anvil")
        self.assertEqual(fleet_settings.new_agent_id("anvil", {"anvil"}), "anvil-2")
        self.assertEqual(fleet_settings.new_agent_id("anvil", {"anvil", "anvil-2"}), "anvil-3")
        self.assertEqual(fleet_settings.new_agent_id("big_forge", set()), "big-forge")
        self.assertEqual(fleet_settings.new_agent_id("7up", set()), "a-7up")
        long = fleet_settings.new_agent_id("x" * 24, {"x" * 24})
        self.assertTrue(fleet_settings.ID.fullmatch(long), long)


if __name__ == "__main__":
    unittest.main()
```

(`json`, `os`, `tempfile`, `replace` and `patch` are used by the Task 2 tests in this file.)

- [ ] **Step 2: Run test to verify it fails**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings -v`
Expected: FAIL with `ImportError: cannot import name 'settings' from 'fleet'`

- [ ] **Step 3: Write minimal implementation**

Create `OpenHands/devhost/fleet/settings.py`:

```python
"""Fleet settings: the agents, their engines and three fleet limits, in one owner-edited file.

Messenger writes it (from its settings page); Messenger and the scanner read
it. It holds no secrets: the owner password and API clients stay in
messenger.json, credentials with the broker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
HANDLE = re.compile(r"[a-z0-9_]{1,24}")
# <agent id>-<12 hex of the image's sha256>.<kind>, as avatar_name() makes them.
AVATAR = re.compile(r"[a-z][a-z0-9-]{0,31}-[0-9a-f]{12}\.(?:webp|png)")
MODES = ("direct", "tickets")
PROVIDERS = ("local", "claude", "codex", "frontier")
# The one table of allowed engines: (runtime, provider) -> the model field it takes.
# A new engine type is added here (and taught to fleet/launch.py), nowhere else.
ENGINES = {("opencode", "local"): "model", ("opencode", "codex"): "model",
           ("claude-code", "claude"): "model", ("auto", "frontier"): "models"}
AUTO_PROVIDERS = ("claude", "codex")
RUNTIME_LABELS = {"opencode": "OpenCode", "claude-code": "Claude Code", "auto": "Auto"}
MODEL_LIMIT = 200
NAME_LIMIT = 40
ENDPOINT_LIMIT = 500
# Migration defaults. ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
CODEX_MODEL = "gpt-5.6-terra"
DEFAULT_LOCAL_MODEL = "nemotron-lightning:128k"
DEFAULT_CLAUDE_MODEL = "opus"  # an alias for the current Opus model
DEFAULT_ENDPOINT = "http://172.17.0.1:8787/v1"
# Today's personas, by contact id: (name, handle, bundled portrait in the UI build).
PERSONAS = {"local": ("Forge", "forge", "forge.webp"), "claude": ("Clio", "clio", "clio.webp"),
            "codex": ("Vector", "vector", "vector.webp"), "frontier": ("Nova", "nova", "nova.webp")}
# Migrated when messenger.json has no contacts: today's four agents.
DEFAULT_CONTACTS = (
    {"id": "local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
    {"id": "claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
    {"id": "codex", "tier": "frontier", "provider": "codex", "modes": ["direct"]},
    {"id": "frontier", "tier": "frontier", "provider": None, "modes": ["tickets", "direct"]},
)
TOP_KEYS = {"version", "agents", "fleet"}
AGENT_KEYS = {"id", "name", "handle", "avatar", "engine", "modes", "archived"}
FLEET_KEYS = {"max_direct_workers", "usage_threshold", "local_endpoint"}


class SettingsError(ValueError):
    """Invalid settings; *field* is the dotted path of the offending value ("" for the whole file)."""

    def __init__(self, message, field=""):
        super().__init__(f"{field}: {message}" if field else message)
        self.message, self.field = message, field


class SettingsConflict(RuntimeError):
    """The file changed since the caller read it (another save won)."""

    def __init__(self, current_version):
        super().__init__(f"settings changed elsewhere (now version {current_version})")
        self.current_version = current_version


@dataclass(frozen=True)
class Engine:
    runtime: str
    provider: str
    model: str = ""
    models: tuple[tuple[str, str], ...] = ()  # auto only: (("claude", m), ("codex", m))

    def model_for(self, provider=None):
        return dict(self.models).get(provider, "") if self.runtime == "auto" else self.model

    def summary(self):
        """A short label such as "OpenCode · local · qwen3-coder:30b"."""
        if self.runtime == "auto":
            models = dict(self.models)
            model = " / ".join(models[name] for name in AUTO_PROVIDERS)
        else:
            model = self.model
        return f"{RUNTIME_LABELS[self.runtime]} · {self.provider} · {model}"

    def to_json(self):
        data = {"runtime": self.runtime, "provider": self.provider}
        if self.runtime == "auto":
            data["models"] = dict(self.models)
        else:
            data["model"] = self.model
        return data


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    handle: str
    avatar: str
    engine: Engine
    modes: tuple[str, ...]
    archived: bool = False

    def to_json(self):
        return {"id": self.id, "name": self.name, "handle": self.handle, "avatar": self.avatar,
                "engine": self.engine.to_json(), "modes": list(self.modes), "archived": self.archived}


@dataclass(frozen=True)
class Fleet:
    max_direct_workers: int
    usage_threshold: int
    local_endpoint: str

    def to_json(self):
        return {"max_direct_workers": self.max_direct_workers, "usage_threshold": self.usage_threshold,
                "local_endpoint": self.local_endpoint}


@dataclass(frozen=True)
class ResolvedEngine:
    """What one launch runs: the runtime, the provider it bills, the model and (local only) the endpoint."""
    runtime: str
    provider: str
    model: str
    endpoint: str = ""


@dataclass(frozen=True)
class Settings:
    version: int
    agents: tuple[Agent, ...]
    fleet: Fleet

    def agent(self, agent_id):
        return next((a for a in self.agents if a.id == agent_id), None)

    def active(self):
        return tuple(a for a in self.agents if not a.archived)

    def ticket_agent(self, provider):
        """The one non-archived agent that takes *provider*'s tickets, or None."""
        return next((a for a in self.active() if a.engine.provider == provider and "tickets" in a.modes), None)

    def engine_for(self, agent, provider=None):
        """The engine one launch of *agent* runs on *provider*.

        An auto agent needs the provider the usage gate chose (claude runs
        Claude Code, codex runs OpenCode). Any other agent runs its own
        provider; naming another one is a ValueError.
        """
        engine = agent.engine
        if engine.runtime == "auto":
            if provider not in AUTO_PROVIDERS:
                raise ValueError(f"{agent.id}: an auto engine needs claude or codex, not {provider!r}")
            runtime = "claude-code" if provider == "claude" else "opencode"
            return ResolvedEngine(runtime, provider, engine.model_for(provider))
        if provider not in (None, engine.provider):
            raise ValueError(f"{agent.id} runs {engine.provider}, not {provider}")
        endpoint = self.fleet.local_endpoint if engine.provider == "local" else ""
        return ResolvedEngine(engine.runtime, engine.provider, engine.model, endpoint)

    def to_json(self):
        return {"version": self.version, "agents": [a.to_json() for a in self.agents],
                "fleet": self.fleet.to_json()}


def _object(raw, keys, field):
    if not isinstance(raw, dict):
        raise SettingsError("must be an object", field)
    unknown = sorted(str(key) for key in set(raw) - keys)
    if unknown:
        raise SettingsError(f"unknown key {unknown[0]!r}", field)
    missing = sorted(keys - set(raw))
    if missing:
        raise SettingsError(f"missing key {missing[0]!r}", field)
    return raw


def _text(value, field, limit, what):
    if (not isinstance(value, str) or not value or len(value) > limit or not value.isprintable()
            or value != value.strip()):
        raise SettingsError(f"{what} must be 1-{limit} printable characters without surrounding spaces",
                            field)
    return value


def _int(value, low, high, field):
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise SettingsError(f"must be an integer {low}-{high}", field)
    return value


def _engine(raw, field):
    if not isinstance(raw, dict):
        raise SettingsError("engine must be an object", field)
    runtime, provider = raw.get("runtime"), raw.get("provider")
    kind = ENGINES.get((runtime, provider)) if isinstance(runtime, str) and isinstance(provider, str) else None
    if kind is None:
        raise SettingsError(f"unsupported engine {runtime!r} + {provider!r}", field)
    _object(raw, {"runtime", "provider", kind}, field)
    if kind == "model":
        return Engine(runtime, provider, _text(raw["model"], f"{field}.model", MODEL_LIMIT, "model"))
    models = _object(raw["models"], set(AUTO_PROVIDERS), f"{field}.models")
    return Engine(runtime, provider, "", tuple(
        (name, _text(models[name], f"{field}.models.{name}", MODEL_LIMIT, "model")) for name in AUTO_PROVIDERS))


def _endpoint(value, field):
    message = "must be an http(s) URL with a host"
    if (not isinstance(value, str) or not value or len(value) > ENDPOINT_LIMIT or not value.isprintable()
            or any(ch.isspace() for ch in value) or "@" in value):
        raise SettingsError(message, field)
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise SettingsError(message, field) from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SettingsError(message, field)
    return value.rstrip("/")


def _agent(item, field):
    _object(item, AGENT_KEYS, field)
    agent_id = item["id"]
    if not isinstance(agent_id, str) or not ID.fullmatch(agent_id):
        raise SettingsError("id must be a-z, 0-9 and -, starting with a letter, at most 32", f"{field}.id")
    name = _text(item["name"], f"{field}.name", NAME_LIMIT, "name")
    handle = item["handle"]
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        raise SettingsError("handle must be 1-24 of a-z, 0-9 and _", f"{field}.handle")
    avatar = item["avatar"]
    if not isinstance(avatar, str) or avatar and not AVATAR.fullmatch(avatar):
        raise SettingsError("avatar must be an uploaded picture's file name or empty", f"{field}.avatar")
    engine = _engine(item["engine"], f"{field}.engine")
    modes = item["modes"]
    if (not isinstance(modes, list) or not modes or any(mode not in MODES for mode in modes)
            or len(set(modes)) != len(modes)):
        raise SettingsError("modes must be a non-empty subset of direct, tickets", f"{field}.modes")
    archived = item["archived"]
    if not isinstance(archived, bool):
        raise SettingsError("archived must be true or false", f"{field}.archived")
    return Agent(agent_id, name, handle, avatar, engine, tuple(modes), archived)


def validate(raw) -> Settings:
    """The Settings in *raw*, or SettingsError naming the first bad field."""
    _object(raw, TOP_KEYS, "")
    version = _int(raw["version"], 0, 10**9, "version")
    items = raw["agents"]
    if not isinstance(items, list) or not items:
        raise SettingsError("at least one agent is required", "agents")
    agents, ids = [], set()
    for index, item in enumerate(items):
        agent = _agent(item, f"agents.{index}")
        if agent.id in ids:
            raise SettingsError(f"duplicate id {agent.id}", f"agents.{index}.id")
        ids.add(agent.id)
        agents.append(agent)
    handles, tickets = {}, {}
    for index, agent in enumerate(agents):
        if agent.archived:
            continue
        if agent.handle in handles:
            raise SettingsError(f"@{agent.handle} is taken by {handles[agent.handle]}", f"agents.{index}.handle")
        handles[agent.handle] = agent.name
        if "tickets" in agent.modes:
            provider = agent.engine.provider
            if provider in tickets:
                raise SettingsError(f"{tickets[provider]} already takes {provider} tickets",
                                    f"agents.{index}.modes")
            tickets[provider] = agent.name
    if not any(not a.archived and "direct" in a.modes for a in agents):
        index = next((i for i, a in enumerate(agents) if "direct" in a.modes), None)
        raise SettingsError("at least one active agent must take direct tasks",
                            f"agents.{index}.archived" if index is not None else "agents.0.modes")
    fleet_raw = _object(raw["fleet"], FLEET_KEYS, "fleet")
    fleet = Fleet(_int(fleet_raw["max_direct_workers"], 1, 16, "fleet.max_direct_workers"),
                  _int(fleet_raw["usage_threshold"], 1, 100, "fleet.usage_threshold"),
                  _endpoint(fleet_raw["local_endpoint"], "fleet.local_endpoint"))
    return Settings(version, tuple(agents), fleet)


def new_agent_id(handle, taken):
    """A new agent's permanent id, from its handle: "big_forge" -> "big-forge", then -2, -3 on collision."""
    base = handle.replace("_", "-")[:29]
    if not base[:1].isalpha():
        base = f"a-{base}"[:29]
    n = 1
    while True:
        suffix = "" if n == 1 else f"-{n}"
        candidate = f"{base[:32 - len(suffix)]}{suffix}"
        if candidate not in taken:
            return candidate
        n += 1
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings -v`
Expected: PASS (all `ValidationTests` and `EngineTests`)

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/settings.py OpenHands/devhost/settings_fixture.py OpenHands/devhost/test_fleet_settings.py
git commit -m "feat(settings): fleet settings model and validation"
```

---

### Task 2: Settings file: migration, load, current, save and portraits

**Files:**
- Modify: `OpenHands/devhost/fleet/settings.py` (import block; append file functions)
- Modify: `OpenHands/devhost/settings_fixture.py` (add `write_settings`)
- Test: `OpenHands/devhost/test_fleet_settings.py` (append `FileTests`)

**Interfaces:**
- Consumes: Task 1 `validate`, `Settings`, `SettingsError`, `SettingsConflict`, `PERSONAS`, `DEFAULT_CONTACTS`, `AVATAR`.
- Produces (in `fleet.settings`):
  - Paths and defaults:
    - `default_path() -> Path` (env `FLEET_SETTINGS`)
    - `avatars_dir() -> Path` (env `FLEET_AVATARS_DIR`, default `~/agent-fleet/avatars`)
    - `messenger_config_path() -> Path` (env `FLEET_MESSENGER_CONFIG`)
    - `ui_dir() -> Path` (env `FLEET_MESSENGER_UI`, default `~/agent-fleet/messenger-ui`)
    - `last_good_path(path) -> Path` (`<name>.last-good`)
    - `default_models() -> dict` and `default_endpoint() -> str`
  - Avatar files:
    - `avatar_name(agent_id: str, data: bytes, kind: str) -> str` (`<id>-<12 hex>.<kind>`)
    - `write_avatar(directory, name: str, data: bytes) -> Path` (atomic, mode 0644)
  - `migrate(messenger_config=None, *, ui=None, avatars=None, copy_avatars=True) -> dict`
  - `load(path=None, *, create=True) -> Settings`
  - `current(path=None, *, create=True) -> Settings`
  - `last_error(path=None) -> str`
  - `save(new: Settings | dict, expected_version: int, path=None) -> Settings` (raises SettingsError or SettingsConflict; a missing file reads as version 0)
  - `agent(agent_id, path=None)`, `ticket_agent(provider, path=None)` and `engine_for(agent, provider=None, path=None)`, module wrappers over `current()`.
  - Module caches `_cache: dict[Path, tuple]` and `_errors: dict[Path, str]` (tests clear them).
  - `settings_fixture.write_settings(path, raw=None) -> Settings` (writes a fresh file at version 1).

- [ ] **Step 1: Write the failing test**

Append to `OpenHands/devhost/test_fleet_settings.py` (above the `if __name__ == "__main__":` block):

```python
MESSENGER_JSON = {
    "contacts": [
        {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
        {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
        {"id": "frontier", "name": "Frontier", "tier": "frontier", "provider": None, "modes": ["tickets"]},
    ],
    "max_direct_workers": 3, "password_scrypt": "a:b", "repos": [],
}


class FileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.ui = root / "ui"
        (self.ui / "avatars").mkdir(parents=True)
        for name in ("forge", "clio", "vector", "nova"):
            (self.ui / "avatars" / f"{name}.webp").write_bytes(f"portrait-{name}".encode())
        self.avatars = root / "avatars"
        (root / "messenger.json").write_text(json.dumps(MESSENGER_JSON))
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path),
                                      "FLEET_MESSENGER_CONFIG": str(root / "messenger.json"),
                                      "FLEET_MESSENGER_UI": str(self.ui),
                                      "FLEET_AVATARS_DIR": str(self.avatars)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_OPENCODE_BASE_URL"):
            os.environ.pop(name, None)  # patch.dict restores them
        fleet_settings._cache.clear()
        fleet_settings._errors.clear()

    def test_migration_keeps_todays_agents_models_and_portraits(self):
        settings = fleet_settings.validate(fleet_settings.migrate())
        self.assertEqual(settings.version, 1)
        self.assertEqual([(a.id, a.name, a.handle) for a in settings.agents],
                         [("local", "Forge", "forge"), ("claude", "Clio", "clio"), ("frontier", "Nova", "nova")])
        self.assertEqual(settings.engine_for(settings.agent("local")), fleet_settings.ResolvedEngine(
            "opencode", "local", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1"))
        self.assertEqual(settings.agent("claude").engine.model, "opus")
        self.assertEqual(dict(settings.agent("frontier").engine.models), {"claude": "opus", "codex": "gpt-5.6-terra"})
        self.assertEqual(settings.agent("frontier").modes, ("tickets",))
        self.assertEqual((settings.fleet.max_direct_workers, settings.fleet.usage_threshold), (3, 70))
        forge = settings.agent("local").avatar
        self.assertRegex(forge, r"^local-[0-9a-f]{12}\.webp$")
        self.assertEqual((self.avatars / forge).read_bytes(), b"portrait-forge")
        self.assertEqual((self.avatars / forge).stat().st_mode & 0o777, 0o644)

    def test_migration_reads_model_env_and_defaults_without_messenger_json(self):
        os.environ["FLEET_MESSENGER_CONFIG"] = str(Path(self.dir.name) / "missing.json")
        os.environ["FLEET_OPENCODE_MODEL"] = "qwen3-coder:30b"
        settings = fleet_settings.validate(fleet_settings.migrate(copy_avatars=False))
        self.assertEqual([a.id for a in settings.agents], ["local", "claude", "codex", "frontier"])
        self.assertEqual(settings.agent("local").engine.model, "qwen3-coder:30b")
        self.assertEqual({a.avatar for a in settings.agents}, {""})
        self.assertFalse(self.avatars.exists())

    def test_migration_adds_a_ticket_agent_a_tier_would_otherwise_lose(self):
        only_direct = dict(MESSENGER_JSON, contacts=[MESSENGER_JSON["contacts"][1]])
        (Path(self.dir.name) / "messenger.json").write_text(json.dumps(only_direct))
        settings = fleet_settings.validate(fleet_settings.migrate(copy_avatars=False))
        self.assertEqual(settings.ticket_agent("local").id, "local")
        self.assertEqual(settings.ticket_agent("frontier").id, "frontier")
        self.assertEqual(settings.agent("local").modes, ("tickets",))

    def test_load_creates_the_file_and_its_last_good_copy(self):
        settings = fleet_settings.load()
        self.assertEqual(json.loads(self.path.read_text()), settings.to_json())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), settings.to_json())
        self.assertEqual(fleet_settings.load(), settings)

    def test_load_without_create_writes_nothing(self):
        settings = fleet_settings.load(create=False)
        self.assertEqual(settings.agent("local").name, "Forge")
        self.assertEqual(settings.agent("local").avatar, "")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.avatars.exists())

    def test_save_bumps_the_version_and_refuses_a_stale_one(self):
        first = fleet_settings.load()
        renamed = replace(first, agents=(replace(first.agents[0], name="Smith"),) + first.agents[1:])
        saved = fleet_settings.save(renamed, first.version)
        self.assertEqual((saved.version, saved.agents[0].name), (2, "Smith"))
        self.assertEqual(fleet_settings.current(), saved)
        with self.assertRaises(fleet_settings.SettingsConflict) as caught:
            fleet_settings.save(renamed, first.version)
        self.assertEqual(caught.exception.current_version, 2)

    def test_save_validates_before_writing(self):
        first = fleet_settings.load()
        bad = replace(first, fleet=replace(first.fleet, max_direct_workers=99))
        with self.assertRaises(fleet_settings.SettingsError):
            fleet_settings.save(bad, first.version)
        self.assertEqual(fleet_settings.load().version, 1)

    def test_save_replaces_the_file_atomically_from_a_temp_in_the_same_directory(self):
        first = fleet_settings.load()
        real, moves = os.replace, []

        def move(source, target):
            moves.append((Path(source), Path(target)))
            real(source, target)

        with patch("fleet.settings.os.replace", side_effect=move):
            fleet_settings.save(first, first.version)
        self.assertEqual([target for _, target in moves], [self.path, fleet_settings.last_good_path(self.path)])
        for source, target in moves:
            self.assertEqual(source.parent, target.parent)
            self.assertFalse(source.exists())
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.startswith(".")], [])

    def test_current_rereads_only_when_the_file_changes(self):
        first = fleet_settings.current()
        with patch("fleet.settings.load", wraps=fleet_settings.load) as load:
            self.assertIs(fleet_settings.current(), first)
            load.assert_not_called()
            raw = first.to_json()
            raw["agents"][0]["name"] = "Smith"
            self.path.write_text(json.dumps(raw))
            stat = self.path.stat()
            os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            self.assertEqual(fleet_settings.current().agents[0].name, "Smith")
            load.assert_called_once()

    def test_a_broken_file_keeps_the_last_good_settings(self):
        good = fleet_settings.current()
        self.path.write_text("{not json")
        with patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)
        self.assertIn("not valid JSON", fleet_settings.last_error())
        fleet_settings._cache.clear()  # a fresh process: the last-good copy serves
        with patch("sys.stderr"):
            self.assertEqual(fleet_settings.current(), good)

    def test_no_good_settings_at_all_raises(self):
        self.path.write_text(json.dumps({"version": 1}))
        with patch("sys.stderr"), self.assertRaises(fleet_settings.SettingsError):
            fleet_settings.current()

    def test_a_save_repairs_a_broken_file_that_kept_its_version(self):
        good = fleet_settings.current()
        raw = good.to_json()
        raw["fleet"]["usage_threshold"] = 0
        self.path.write_text(json.dumps(raw))
        with patch("sys.stderr"):
            served = fleet_settings.current()
        self.assertEqual(served, good)
        self.assertEqual(fleet_settings.save(served, served.version).version, 2)
        self.assertEqual(fleet_settings.last_error(), "")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings -v`
Expected: FAIL. The `FileTests` error with `AttributeError: module 'fleet.settings' has no attribute '_cache'`. Task 1's tests still pass.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/fleet/settings.py`, replace the import block

```python
import re
from dataclasses import dataclass
from urllib.parse import urlsplit
```

with

```python
import hashlib
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from fleet import usage
```

Append to the end of `OpenHands/devhost/fleet/settings.py`:

```python
def default_path() -> Path:
    return Path(os.environ.get("FLEET_SETTINGS") or Path.home() / ".config/agent-fleet/fleet-settings.json")


def avatars_dir() -> Path:
    return Path(os.environ.get("FLEET_AVATARS_DIR") or Path.home() / "agent-fleet/avatars")


def messenger_config_path() -> Path:
    return Path(os.environ.get("FLEET_MESSENGER_CONFIG") or Path.home() / ".config/agent-fleet/messenger.json")


def ui_dir() -> Path:
    return Path(os.environ.get("FLEET_MESSENGER_UI") or Path.home() / "agent-fleet/messenger-ui")


def last_good_path(path) -> Path:
    path = Path(path)
    return path.with_name(path.name + ".last-good")


def default_models():
    """Today's models: the env values the runtimes read, else their defaults."""
    return {"local": os.environ.get("FLEET_OPENCODE_MODEL") or DEFAULT_LOCAL_MODEL,
            "claude": os.environ.get("FLEET_CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL,
            "codex": CODEX_MODEL}


def default_endpoint():
    return os.environ.get("FLEET_OPENCODE_BASE_URL") or DEFAULT_ENDPOINT


def avatar_name(agent_id, data, kind):
    """<id>-<12 hex of sha256>.<kind>: a new picture gets a new name, which busts caches."""
    return f"{agent_id}-{hashlib.sha256(data).hexdigest()[:12]}.{kind}"


def _replace_atomically(path, write):
    """Write through *write(handle)* into a temp file beside *path*, fsync, chmod 0644, os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def write_avatar(directory, name, data):
    """Store one portrait as *directory*/*name*, mode 0644, atomically."""
    return _replace_atomically(Path(directory) / name, lambda handle: handle.write(data))


def _write_json(path, data):
    _replace_atomically(path, lambda handle: handle.write((json.dumps(data, indent=2) + "\n").encode()))


def _contact_engine(contact, models):
    if contact.get("tier") == "local":
        return {"runtime": "opencode", "provider": "local", "model": models["local"]}
    provider = contact.get("provider")
    if provider == "claude":
        return {"runtime": "claude-code", "provider": "claude", "model": models["claude"]}
    if provider == "codex":
        return {"runtime": "opencode", "provider": "codex", "model": models["codex"]}
    return {"runtime": "auto", "provider": "frontier",
            "models": {"claude": models["claude"], "codex": models["codex"]}}


def _persona(agent_id, fallback_name):
    if agent_id in PERSONAS:
        return PERSONAS[agent_id]
    handle = re.sub(r"[^a-z0-9_]", "_", str(agent_id).lower())[:24] or "agent"
    return str(fallback_name or agent_id).strip()[:NAME_LIMIT], handle, ""


def _portrait(agent_id, portrait, ui, avatars):
    """Copy a bundled portrait from the UI build into the avatars directory; "" when it is missing."""
    source = Path(ui or ui_dir()) / "avatars" / portrait
    try:
        data = source.read_bytes()
    except OSError:
        print(f"fleet settings: no portrait at {source}; {agent_id} shows its initial", file=sys.stderr)
        return ""
    name = avatar_name(agent_id, data, "webp")
    write_avatar(avatars or avatars_dir(), name, data)
    return name


def migrate(messenger_config=None, *, ui=None, avatars=None, copy_avatars=True) -> dict:
    """Today's fleet as a settings document (version 1).

    messenger.json contacts (or today's four when it has none) with the
    hard-coded personas, the env/default models, the worker limit and the
    usage threshold. Every ticket tier keeps an agent, because the scanner
    works local and frontier tickets today whatever the contacts say.
    *copy_avatars* copies the bundled portraits from the UI build into the
    avatars directory; without it every agent shows its initial.
    """
    try:
        raw = json.loads(Path(messenger_config or messenger_config_path()).read_text())
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    contacts = ([c for c in raw.get("contacts") or [] if isinstance(c, dict)]
                or [dict(c) for c in DEFAULT_CONTACTS])
    workers = raw.get("max_direct_workers", 2)
    if not isinstance(workers, int) or isinstance(workers, bool):
        workers = 2
    models = default_models()
    agents = []
    for contact in contacts:
        agent_id = contact.get("id")
        name, handle, portrait = _persona(agent_id, contact.get("name"))
        agents.append({"id": agent_id, "name": name, "handle": handle,
                       "avatar": _portrait(agent_id, portrait, ui, avatars) if copy_avatars and portrait else "",
                       "engine": _contact_engine(contact, models),
                       "modes": list(contact.get("modes") or ["direct"]), "archived": False})
    for provider in ("local", "frontier"):
        if any(a["engine"]["provider"] == provider and "tickets" in a["modes"] for a in agents):
            continue
        same = next((a for a in agents if a["id"] == provider), None)
        if same is not None:
            if same["engine"]["provider"] == provider:
                same["modes"].append("tickets")
            continue
        contact = next(c for c in DEFAULT_CONTACTS if c["id"] == provider)
        name, handle, portrait = PERSONAS[provider]
        agents.append({"id": provider, "name": name, "handle": handle,
                       "avatar": _portrait(provider, portrait, ui, avatars) if copy_avatars else "",
                       "engine": _contact_engine(contact, models), "modes": ["tickets"], "archived": False})
    return {"version": 1, "agents": agents,
            "fleet": {"max_direct_workers": min(max(workers, 1), 16),
                      "usage_threshold": min(max(int(round(usage.THRESHOLD)), 1), 100),
                      "local_endpoint": default_endpoint()}}


def _read(path):
    try:
        raw = json.loads(Path(path).read_text())
    except ValueError as exc:
        raise SettingsError(f"not valid JSON ({exc})") from None
    return validate(raw)


def load(path=None, *, create=True) -> Settings:
    """Read and validate the settings file.

    A missing file is migrated from today's configuration. With *create* it
    is written (with its last-good copy, and the portraits copied); without
    it (the scanner, which never writes) the migration stays in memory.
    """
    path = Path(path or default_path())
    if not path.exists():
        settings = validate(migrate(copy_avatars=create))
        if create:
            _write_json(path, settings.to_json())
            _write_json(last_good_path(path), settings.to_json())
            print(f"fleet settings: created {path} from today's configuration", file=sys.stderr)
        return settings
    return _read(path)


_save_lock = threading.Lock()
_cache = {}  # path -> ((mtime_ns, size) or None, Settings)
_errors = {}  # path -> the last load error, until a load succeeds


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size


def current(path=None, *, create=True) -> Settings:
    """load(), re-read only when the file's mtime or size changes.

    A failed re-read is logged once and the last good value keeps serving:
    the one this process cached, else the last-good copy beside the file.
    With neither, SettingsError.
    """
    path = Path(path or default_path())
    stamp = _stamp(path)
    cached = _cache.get(path)
    if cached and stamp is not None and cached[0] == stamp:
        return cached[1]
    try:
        settings = load(path, create=create)
    except (OSError, SettingsError) as exc:
        message = f"{path}: {exc}"
        if _errors.get(path) != message:
            print(f"fleet settings: {message}; keeping the last good settings", file=sys.stderr)
        _errors[path] = message
        if cached:
            return cached[1]
        try:
            good = _read(last_good_path(path))
        except (OSError, SettingsError):
            raise SettingsError(message) from None
        _cache[path] = (None, good)
        return good
    _errors.pop(path, None)
    _cache[path] = (_stamp(path), settings)
    return settings


def last_error(path=None) -> str:
    """Why the file at *path* is not being served as written; "" when it is."""
    return _errors.get(Path(path or default_path()), "")


def _disk_version(path):
    """The version the file says it is: 0 when missing, the last-good copy's when unreadable."""
    try:
        raw = json.loads(path.read_text())
        version = raw.get("version")
        if isinstance(version, int) and not isinstance(version, bool):
            return version
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, AttributeError):
        pass
    try:
        return int(json.loads(last_good_path(path).read_text())["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def save(new, expected_version, path=None) -> Settings:
    """Validate *new*, check the file is still *expected_version*, write it as expected_version + 1.

    Messenger is the only writer; the lock and the version check together
    keep two saves from silently overwriting each other.
    """
    path = Path(path or default_path())
    data = new.to_json() if isinstance(new, Settings) else dict(new)
    data["version"] = expected_version + 1
    settings = validate(data)
    with _save_lock:
        found = _disk_version(path)
        if found != expected_version:
            raise SettingsConflict(found)
        _write_json(path, settings.to_json())
        _write_json(last_good_path(path), settings.to_json())
        _cache[path] = (_stamp(path), settings)
        _errors.pop(path, None)
    return settings


def agent(agent_id, path=None):
    return current(path).agent(agent_id)


def ticket_agent(provider, path=None):
    return current(path).ticket_agent(provider)


def engine_for(agent, provider=None, path=None):
    return current(path).engine_for(agent, provider)
```

Replace `OpenHands/devhost/settings_fixture.py` with:

```python
"""Test-only: a valid fleet settings document with today's four agents."""

from __future__ import annotations

import copy
from pathlib import Path

from fleet import settings as fleet_settings

SAMPLE = {
    "version": 1,
    "agents": [
        {"id": "local", "name": "Forge", "handle": "forge", "avatar": "local-3f9a1c0b2d4e.webp",
         "engine": {"runtime": "opencode", "provider": "local", "model": "nemotron-lightning:128k"},
         "modes": ["direct", "tickets"], "archived": False},
        {"id": "claude", "name": "Clio", "handle": "clio", "avatar": "",
         "engine": {"runtime": "claude-code", "provider": "claude", "model": "opus"},
         "modes": ["direct"], "archived": False},
        {"id": "codex", "name": "Vector", "handle": "vector", "avatar": "",
         "engine": {"runtime": "opencode", "provider": "codex", "model": "gpt-5.6-terra"},
         "modes": ["direct"], "archived": False},
        {"id": "frontier", "name": "Nova", "handle": "nova", "avatar": "",
         "engine": {"runtime": "auto", "provider": "frontier",
                    "models": {"claude": "opus", "codex": "gpt-5.6-terra"}},
         "modes": ["direct", "tickets"], "archived": False},
    ],
    "fleet": {"max_direct_workers": 2, "usage_threshold": 70,
              "local_endpoint": "http://172.17.0.1:8787/v1"},
}


def sample():
    """A fresh copy of SAMPLE to change freely."""
    return copy.deepcopy(SAMPLE)


def write_settings(path, raw=None):
    """Write *raw* (default: SAMPLE) as a fresh settings file at *path*, version 1; return the Settings."""
    raw = sample() if raw is None else raw
    path = Path(path)
    path.unlink(missing_ok=True)
    fleet_settings._cache.pop(path, None)
    fleet_settings._errors.pop(path, None)
    return fleet_settings.save(fleet_settings.validate(dict(raw, version=0)), 0, path)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings -v`
Expected: PASS (all three test classes)

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/settings.py OpenHands/devhost/settings_fixture.py OpenHands/devhost/test_fleet_settings.py
git commit -m "feat(settings): migrate, load, cache and save the settings file"
```

---

### Task 3: Launches take the engine's model and endpoint

**Files:**
- Modify: `OpenHands/devhost/fleet/launch.py:13-86` (import, `CODEX_MODEL`, `start`; add `_engine_args`, `launched_model`)
- Modify: `OpenHands/devhost/fleet/opencode_worker.py` (`config`, `prompt_model`, `start`)
- Modify: `OpenHands/devhost/fleet/claude_worker.py:85-123` (`launch_args`, `start`)
- Modify: `OpenHands/devhost/messenger/opencode_runtime.py:65-104` (`_config`, `launch`, `_launch`, `_start_turn`)
- Modify: `OpenHands/devhost/messenger/worker_events.py:30-40` (`send_message`)
- Test: `OpenHands/devhost/test_fleet_launch.py`, `test_opencode_worker.py`, `test_claude_worker.py`, `test_messenger_opencode_runtime.py`

**Interfaces:**
- Consumes: Task 1 `fleet_settings.ResolvedEngine(runtime, provider, model, endpoint="")`, `fleet_settings.CODEX_MODEL`.
- Produces:
  - `launch.start(workdir, prompt, tier, *, settings, name, on_worker=None, on_launch=None, claude_state=None, read_only=False, writable=(), engine=None)`. *engine* is a `ResolvedEngine` or None. Its provider must equal the launch provider (`"local"` for any non-subscription tier), else ValueError before a grant is minted. Local passes `model=` and `base_url=` to `opencode_worker.start`; claude and codex pass `model=`. With `engine=None` every runtime is called exactly as today.
  - `launch.launched_model(tier, engine=None) -> str`: the model a launch runs, the engine's or the env default.
  - `opencode_worker.config(provider="local", token=None, *, read_only=False, writable=(), model=None, base_url=None)`.
  - `opencode_worker.prompt_model(provider="local", model=None) -> dict`.
  - `opencode_worker.start(workspace, prompt, *, name, provider="local", token=None, read_only=False, writable=(), model=None, base_url=None)`.
  - `claude_worker.launch_args(..., model=None)` and `claude_worker.start(..., model=None)`: the model goes into `FLEET_CLAUDE_MODEL`.
  - `OpenCodeRuntime.launch(workspace, name, *, model=None, base_url=None)`. `start_turn` uses `attempt.get("model") or self.model`.
  - `worker_events.send_message(worker, text, *, provider="local", model=None)`.

- [ ] **Step 1: Write the failing tests**

Append to class `LaunchTests` in `OpenHands/devhost/test_fleet_launch.py`, and add `from fleet.settings import ResolvedEngine` below the existing `from fleet import isolation, launch`:

```python
    def test_an_engine_passes_its_model_and_local_endpoint(self):
        worker = isolation.Worker("fleet-direct-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        engine = ResolvedEngine("opencode", "local", "qwen3-coder:30b", "http://mlbox:11434/v1")
        with patch("fleet.opencode_worker.start", return_value=worker) as start:
            launch.start("/w", "p", "local", settings={}, name=worker.container, engine=engine)
        start.assert_called_once_with("/w", "p", name=worker.container, model="qwen3-coder:30b",
                                      base_url="http://mlbox:11434/v1")

    def test_a_frontier_engine_passes_only_its_model(self):
        settings = {"broker_budget": 10, "broker_deadline_seconds": 60}
        claude = isolation.Worker("fleet-direct-0123456789abcdef", "docker:logs", "none", "c",
                                  isolation.CLAUDE_CODE)
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch("fleet.claude_worker.start", return_value=claude) as start:
            launch.start("/w", "p", "claude", settings=settings, name=claude.container,
                         engine=ResolvedEngine("claude-code", "claude", "sonnet"))
        start.assert_called_once_with("/w", "p", name=claude.container, token="tok", model="sonnet")
        codex = isolation.Worker(claude.container, "http://e", "k", "c", isolation.OPENCODE)
        with patch("fleet.broker_client.register", return_value="tok"), \
             patch("fleet.opencode_worker.start", return_value=codex) as start:
            launch.start("/w", "p", "codex", settings=settings, name=codex.container,
                         engine=ResolvedEngine("opencode", "codex", "gpt-6"))
        start.assert_called_once_with("/w", "p", name=codex.container, provider="codex", token="tok",
                                      model="gpt-6")

    def test_an_engine_for_another_provider_is_refused_before_a_grant(self):
        with patch("fleet.broker_client.register") as register, \
             patch("fleet.claude_worker.start") as start, self.assertRaises(ValueError):
            launch.start("/w", "p", "claude", settings={"broker_budget": 1, "broker_deadline_seconds": 1},
                         name="fleet-direct-0123456789abcdef",
                         engine=ResolvedEngine("opencode", "codex", "gpt-6"))
        register.assert_not_called()
        start.assert_not_called()

    def test_launched_model_names_the_engine_or_the_default(self):
        from fleet import claude_worker, opencode_worker
        self.assertEqual(launch.launched_model("local"), opencode_worker.MODEL)
        self.assertEqual(launch.launched_model("claude"), claude_worker.MODEL)
        self.assertEqual(launch.launched_model("codex"), launch.CODEX_MODEL)
        self.assertEqual(launch.launched_model("local", ResolvedEngine("opencode", "local", "m", "http://h/v1")),
                         "m")
```

Append to class `ConfigTests` in `OpenHands/devhost/test_opencode_worker.py`:

```python
    def test_local_config_takes_the_model_and_endpoint(self):
        content, model = opencode_worker.config(model="qwen3-coder:30b", base_url="http://mlbox:11434/v1")
        fleet = json.loads(content)["provider"]["fleet"]
        self.assertEqual(fleet["options"], {"baseURL": "http://mlbox:11434/v1"})
        self.assertIn("qwen3-coder:30b", fleet["models"])
        self.assertEqual(model, {"providerID": "fleet", "modelID": "qwen3-coder:30b"})

    def test_codex_config_takes_the_model(self):
        content, model = opencode_worker.config("codex", "tok", model="gpt-6")
        self.assertEqual(json.loads(content)["model"], "openai/gpt-6")
        self.assertEqual(model, {"providerID": "openai", "modelID": "gpt-6"})
```

Append to class `SteeringTests` in `OpenHands/devhost/test_opencode_worker.py`:

```python
    def test_messenger_steers_with_the_attempt_model_when_given(self):
        with patch.object(opencode_worker, "send_prompt") as send:
            worker_events.send_message(WORKER, "use pytest", provider="local", model="qwen3-coder:30b")
        self.assertEqual(send.call_args.args[2], {"providerID": "fleet", "modelID": "qwen3-coder:30b"})
```

Append to class `LaunchTests` in `OpenHands/devhost/test_claude_worker.py`:

```python
    def test_the_model_rides_in_the_environment(self):
        _, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess", model="sonnet")
        self.assertEqual(envs["FLEET_CLAUDE_MODEL"], "sonnet")
        _, envs = claude_worker.launch_args(WORKER.container, Path("/w"), "p", "tok", "sess")
        self.assertEqual(envs["FLEET_CLAUDE_MODEL"], claude_worker.MODEL)
        with patch.object(isolation, "_run") as run:
            claude_worker.start(".", "p", name=WORKER.container, token="tok", model="haiku")
        self.assertEqual(run.call_args.kwargs["env"]["FLEET_CLAUDE_MODEL"], "haiku")
```

Append a new class to `OpenHands/devhost/test_messenger_opencode_runtime.py` (above `if __name__ == "__main__":` if present, else at the end):

```python
class RuntimeModelTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "messenger.db")
        self.runtime = OpenCodeRuntime(self.store, model="default-model", base_url="http://127.0.0.1:1/v1")
        self.addCleanup(self.runtime.close)

    def test_launch_uses_the_given_model_and_endpoint(self):
        worker = MagicMock(container="c", endpoint="http://e", password="pw")
        worker.client.return_value.aclose = AsyncMock()
        harness = MagicMock(session_id="ses_1")
        harness.create_session = AsyncMock()
        with patch("messenger.opencode_runtime.start_opencode_worker", AsyncMock(return_value=worker)) as start, \
             patch("messenger.opencode_runtime.OpenCodeHarness", return_value=harness) as make:
            self.runtime.launch("/w", "c", model="qwen3-coder:30b", base_url="http://mlbox:11434/v1")
        fleet = json.loads(start.call_args.args[1])["provider"]["fleet"]
        self.assertEqual(fleet["options"]["baseURL"], "http://mlbox:11434/v1")
        self.assertIn("qwen3-coder:30b", fleet["models"])
        self.assertEqual(make.call_args.kwargs["model"], "qwen3-coder:30b")

    def test_a_turn_runs_the_model_its_attempt_recorded(self):
        harness = MagicMock()
        harness.resume_session = AsyncMock(return_value=False)
        harness_client = MagicMock(aclose=AsyncMock())
        attempt = {"container": "c", "endpoint": "http://e", "key": "k", "conversation": "ses_1",
                   "thread_id": "t", "id": 1, "bead_seq": 0, "series": 0, "model": "qwen3-coder:30b"}
        with patch("messenger.opencode_runtime.OpenCodeDockerWorker") as docker, \
             patch("messenger.opencode_runtime.OpenCodeHarness", return_value=harness) as make:
            docker.return_value.client.return_value = harness_client
            with self.assertRaises(RuntimeError):  # the session vanished; the model was still chosen
                self.runtime.start_turn(attempt, "go")
            self.assertEqual(make.call_args.kwargs["model"], "qwen3-coder:30b")
            with self.assertRaises(RuntimeError):
                self.runtime.start_turn(dict(attempt, model=""), "go")
            self.assertEqual(make.call_args.kwargs["model"], "default-model")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_launch test_opencode_worker test_claude_worker test_messenger_opencode_runtime.RuntimeModelTests -v`
Expected: FAIL. The new tests error with `TypeError: start() got an unexpected keyword argument 'engine'`, `config() got an unexpected keyword argument 'model'`, `launch_args() got an unexpected keyword argument 'model'` and `launch() got an unexpected keyword argument 'model'`. `launched_model` errors with `AttributeError`.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/fleet/launch.py`, change the import and constant:

```python
from fleet import broker_client, isolation, usage
from fleet import settings as fleet_settings
```

```python
# ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
# The settings file now names each agent's model; this is the default it migrates.
CODEX_MODEL = fleet_settings.CODEX_MODEL
```

Add these two functions after `writable_names`:

```python
def _engine_args(tier, engine):
    """The model (and local endpoint) keyword arguments for one runtime; {} without an engine."""
    if engine is None:
        return {}
    provider = tier if tier in usage.PROVIDERS else "local"
    if engine.provider != provider:
        raise ValueError(f"engine for {engine.provider} cannot launch {provider}")
    if provider == "local":
        return {"model": engine.model, "base_url": engine.endpoint}
    return {"model": engine.model}


def launched_model(tier, engine=None):
    """The model a launch on *tier* runs: the engine's, else the runtime's env default."""
    if engine is not None:
        return engine.model
    from fleet import claude_worker, opencode_worker
    if tier == "claude":
        return claude_worker.MODEL
    if tier == "codex":
        return CODEX_MODEL
    return opencode_worker.MODEL
```

Change the signature, docstring tail and body of `start` (only the lines shown change):

```python
def start(workdir, prompt, tier, *, settings, name, on_worker=None, on_launch=None,
          claude_state=None, read_only=False, writable=(), engine=None):
```

Add to the end of the docstring:

```python
    *engine*: the agent's fleet_settings.ResolvedEngine for this provider; its
    model (and, for local, its endpoint) replace the runtime's env defaults.
    None launches exactly as before.
```

Then, directly after the `limits = ...` line, add:

```python
    models = _engine_args(tier, engine)
```

and change the three runtime calls to:

```python
        return opencode_worker.start(workdir, prompt, name=name, **models, **limits), ""
```

```python
            worker = claude_worker.start(workdir, prompt, name=name, token=token, **extra, **models, **limits)
```

```python
            worker = opencode_worker.start(workdir, prompt, name=name, provider=tier, token=token,
                                           **models, **limits)
```

`_engine_args` runs before `broker_client.register`, so a mismatched engine mints no grant.

In `OpenHands/devhost/fleet/opencode_worker.py`, replace `config`, `prompt_model` and `start` with:

```python
def config(provider: str = "local", token: str | None = None, *, read_only: bool = False,
           writable: tuple[str, ...] = (), model: str | None = None,
           base_url: str | None = None) -> tuple[str, dict]:
    """OPENCODE_CONFIG_CONTENT and the prompt's model for one tier.

    Every agent gets headless_permission(), so nothing waits on an answer;
    *read_only* uses read_only_permission(*writable*) instead.

    Codex reaches the subscription only through the broker: the grant token is
    its API key, and the broker swaps in the real credential on the host. The
    title model is pinned to the same model, which the broker allows.

    *model* and *base_url* (local only) come from the agent's settings; the
    env defaults serve when they are not given.
    """
    if provider == "codex":
        if not token:
            raise ValueError("a codex worker needs a broker grant")
        name = f"openai/{model or launch.CODEX_MODEL}"
        content = json.dumps({
            "model": name, "small_model": name,
            "provider": {"openai": {"options": {"baseURL": f"{broker_client.BROKER_URL}/v1",
                                                "apiKey": token}}},
            "permission": headless_permission(),
        })
        return _limited(content, read_only, writable), prompt_model(provider, model)
    if provider in usage.PROVIDERS:
        raise ValueError(f"no OpenCode configuration for {provider}")
    url = base_url or BASE_URL
    content = local_model_config(
        model or MODEL, url, context_tokens=131072, output_tokens=16384,
        api_key="headroom-local" if "8787" in url else None,
    )
    return _limited(content, read_only, writable), prompt_model(provider, model)
```

```python
def prompt_model(provider: str = "local", model: str | None = None) -> dict:
    """The model a prompt to this tier's worker names; needs no grant."""
    if provider == "codex":
        return {"providerID": "openai", "modelID": model or launch.CODEX_MODEL}
    return {"providerID": "fleet", "modelID": model or MODEL}


def start(workspace: str | Path, prompt: str, *, name: str, provider: str = "local",
          token: str | None = None, read_only: bool = False, writable: tuple[str, ...] = (),
          model: str | None = None, base_url: str | None = None) -> isolation.Worker:
    """Start the worker and submit *prompt*; return once OpenCode has accepted it."""
    return asyncio.run(_start(workspace, prompt, name,
                              *config(provider, token, read_only=read_only, writable=writable,
                                      model=model, base_url=base_url)))
```

In `OpenHands/devhost/fleet/claude_worker.py`, change `launch_args`:

```python
def launch_args(name: str, checkout: Path, prompt: str, token: str, session: str, *,
                state: Path | None = None, resume: bool = False, read_only: bool = False,
                writable: tuple[str, ...] = (), model: str | None = None) -> tuple[list[str], dict[str, str]]:
    """The docker argv and the environment values it forwards (`isolation.env_args`).

    *model* is the agent's model from the settings; MODEL (the env default) otherwise.
    """
    command = RESUME_COMMAND if resume else COMMAND
    if read_only:
        command = command.replace("--dangerously-skip-permissions", read_only_flags(writable))
    env = {
        **broker_client.worker_env("claude", token),
        "FLEET_PROMPT": prompt, "FLEET_CLAUDE_MODEL": model or MODEL, "FLEET_SESSION": session,
        # Nothing but model traffic, which the broker carries, leaves the worker.
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
    }
```

(the rest of `launch_args` is unchanged), and in `start` change the signature and the `launch_args` call:

```python
def start(workspace: str | Path, prompt: str, *, name: str, token: str,
          state: Path | None = None, resume: str | None = None, read_only: bool = False,
          writable: tuple[str, ...] = (), model: str | None = None) -> isolation.Worker:
```

```python
        args, values = launch_args(name, checkout, prompt, token, session, state=state, resume=bool(resume),
                                   read_only=read_only, writable=writable, model=model)
```

In `OpenHands/devhost/messenger/opencode_runtime.py`, replace `_config`, `launch` and the start of `_launch`:

```python
    def _config(self, model=None, base_url=None) -> str:
        url = base_url or self.base_url
        return local_model_config(
            model or self.model, url, context_tokens=131072, output_tokens=16384,
            api_key="headroom-local" if "8787" in url else None,
        )

    def launch(self, workspace: str, name: str, *, model=None, base_url=None) -> RuntimeWorker:
        """Return only after health and session creation; prompt submission is separate.

        *model* and *base_url* are the agent's settings; this runtime's defaults otherwise.
        """
        return self._call(self._launch(workspace, name, model, base_url), timeout=75)

    async def _launch(self, workspace: str, name: str, model=None, base_url=None) -> RuntimeWorker:
        worker = await start_opencode_worker(
            workspace, self._config(model, base_url), image=self.image, network=self.network, name=name,
            health_timeout=45,
        )
        client = worker.client()
        try:
            harness = OpenCodeHarness(client, provider="fleet", model=model or self.model,
                                      max_duration_seconds=1800)
```

(the rest of `_launch` is unchanged). In `_start_turn`, change the harness line to:

```python
        # The model the attempt launched with, so a settings change never reaches a running job.
        harness = OpenCodeHarness(client, provider="fleet", model=attempt.get("model") or self.model,
                                  max_duration_seconds=1800)
```

In `OpenHands/devhost/messenger/worker_events.py`, replace `send_message`'s signature, docstring and OpenCode branch:

```python
def send_message(worker, text, *, provider="local", model=None):
    """Give a running worker the owner's message; raises if it was not accepted.

    *provider* picks the model an OpenCode prompt names; *model*, when given,
    is the model the attempt launched with. Headless Claude Code takes no
    input mid-turn: the engine queues its messages for a resumed turn.
    """
    if worker.runtime == isolation.OPENCODE:
        from fleet import opencode_worker
        opencode_worker.send_prompt(worker, text, opencode_worker.prompt_model(provider, model),
                                    timeout=REQUEST_TIMEOUT)
        return
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_launch test_opencode_worker test_claude_worker test_messenger_opencode_runtime test_messenger_worker_events -v`
Expected: PASS. The existing `assert_called_once_with` calls without model kwargs still pass, because `engine=None` adds nothing.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/launch.py OpenHands/devhost/fleet/opencode_worker.py OpenHands/devhost/fleet/claude_worker.py OpenHands/devhost/messenger/opencode_runtime.py OpenHands/devhost/messenger/worker_events.py OpenHands/devhost/test_fleet_launch.py OpenHands/devhost/test_opencode_worker.py OpenHands/devhost/test_claude_worker.py OpenHands/devhost/test_messenger_opencode_runtime.py
git commit -m "feat(launch): run each launch with its engine's model and endpoint"
```

---

### Task 4: Messenger reads its agents and limits from the settings

**Files:**
- Create: `OpenHands/devhost/messenger/agents.py`
- Modify: `OpenHands/devhost/messenger/config.py` (`Contact`, `Config`, `load`)
- Modify: `OpenHands/devhost/messenger/capacity.py` (`Capacity.__init__`, `decide`)
- Modify: `OpenHands/devhost/messenger/__main__.py:11,39-55` (`load_config`, `main`)
- Modify: `OpenHands/devhost/messenger/apitoken.py:17,72-79`
- Modify: `OpenHands/devhost/messenger/server.py:223-227` (`_direct_task`)
- Test: `OpenHands/devhost/test_messenger_agents.py` (new), `test_messenger_capacity.py`, `test_messenger_jobapi.py`

**Interfaces:**
- Consumes:
  - Task 2: `fleet_settings.current(path=None)`, `fleet_settings.last_error(path=None)`, `Settings.agent`, `Settings.active`, `Settings.engine_for` and `AUTO_PROVIDERS`.
  - The fixture's `settings_fixture.write_settings(path, raw=None)` and `sample()`.
- Produces:
  - `config.Contact(id, name, tier, provider, modes, handle="", avatar="", engine="", archived=False)`. `engine` is the agent's `Engine.summary()`.
  - On `config.Config`: `engine_for(contact_id, provider) -> None`, `planner_engine(provider, contact_id=None) -> None` and `usage_threshold() -> None`. These are no-ops, so tests that build a plain Config launch exactly as before.
  - `config.load(path=None, *, agent_ids=None) -> Config`. When *agent_ids* is given, `contacts` and `max_direct_workers` in messenger.json are ignored, and API client contacts must be in *agent_ids*.
  - `agents.contact(agent: fleet_settings.Agent) -> config.Contact`.
  - `agents.LiveConfig(cfg: config.Config, path=None, *, alert=view_registry.record_alert)`:
    - Properties `contacts` (active agents only) and `max_direct_workers`.
    - `contact(contact_id) -> Contact | None` (archived agents included, with `archived=True`).
    - `usage_threshold() -> float`.
    - `engine_for(contact_id, provider) -> ResolvedEngine | None`.
    - `planner_engine(provider, contact_id=None) -> ResolvedEngine | None`.
    - `settings() -> fleet_settings.Settings`.
    - Every other attribute (`repos`, `password_scrypt`, `api_client`, `api_clients`, `public_url`, `new_repo_org`) is read from the wrapped Config.
  - `capacity.Capacity(status=..., ttl=60.0, clock=..., threshold=None)`. *threshold* is a callable returning the gate percentage; None uses `usage.THRESHOLD`.
  - `__main__.load_config(settings_path=None, messenger_config=None) -> agents.LiveConfig`. Raises `SystemExit("messenger: no usable fleet settings (...)")`.
  - `server.App._direct_task` answers 403 `{"error": "<name> is archived"}` for an archived agent.

- [ ] **Step 1: Write the failing tests**

Create `OpenHands/devhost/test_messenger_agents.py`:

```python
"""Messenger's live view of the fleet settings: contacts, limits, engines and startup."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from fleet import settings as fleet_settings
from fleet.settings import ResolvedEngine
from messenger import __main__ as entry
from messenger import agents, apitoken, config, server
from messenger.store import Store
from settings_fixture import sample, write_settings


class LiveSettingsCase(unittest.TestCase):
    """A temp settings file (the sample's four agents) and a messenger.json without contacts."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.messenger = root / "messenger.json"
        self.messenger.write_text(json.dumps({"password_scrypt": config.hash_password("pw"),
                                              "repos": ["o/r"], "max_direct_workers": 9}))
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path),
                                      "FLEET_MESSENGER_CONFIG": str(self.messenger),
                                      "FLEET_AVATARS_DIR": str(root / "avatars"),
                                      "FLEET_VIEW_REGISTRY": str(root / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        write_settings(self.path)

    def write(self, change):
        """Save the current settings after *change(raw)*, as the settings page would."""
        current = fleet_settings.current(self.path)
        raw = current.to_json()
        change(raw)
        return fleet_settings.save(raw, current.version, self.path)


class ContactTests(unittest.TestCase):
    def test_agents_map_to_todays_contact_tiers(self):
        settings = fleet_settings.validate(sample())
        got = {a.id: agents.contact(a) for a in settings.agents}
        self.assertEqual((got["local"].tier, got["local"].provider), ("local", None))
        self.assertEqual((got["claude"].tier, got["claude"].provider), ("frontier", "claude"))
        self.assertEqual((got["codex"].tier, got["codex"].provider), ("frontier", "codex"))
        self.assertEqual((got["frontier"].tier, got["frontier"].provider), ("frontier", None))
        local = got["local"]
        self.assertEqual((local.name, local.handle, local.avatar, local.modes, local.archived),
                         ("Forge", "forge", "local-3f9a1c0b2d4e.webp", ("direct", "tickets"), False))
        self.assertEqual(local.engine, "OpenCode · local · nemotron-lightning:128k")


class LiveConfigTests(LiveSettingsCase):
    def setUp(self):
        super().setUp()
        self.alerts = []
        self.cfg = agents.LiveConfig(config.load(self.messenger, agent_ids={"local", "claude", "codex", "frontier"}),
                                     self.path, alert=self.alerts.append)

    def test_contacts_limits_and_owner_fields(self):
        self.assertEqual([c.id for c in self.cfg.contacts], ["local", "claude", "codex", "frontier"])
        self.assertEqual(self.cfg.max_direct_workers, 2)  # the settings', not messenger.json's 9
        self.assertEqual(self.cfg.usage_threshold(), 70.0)
        self.assertEqual(self.cfg.repos, ("o/r",))
        self.assertTrue(config.check_password(self.cfg.password_scrypt, "pw"))

    def test_a_saved_change_is_seen_on_the_next_read(self):
        self.write(lambda raw: (raw["agents"][0].update(name="Smith"),
                                raw["fleet"].update(max_direct_workers=5, usage_threshold=40)))
        self.assertEqual(self.cfg.contact("local").name, "Smith")
        self.assertEqual(self.cfg.max_direct_workers, 5)
        self.assertEqual(self.cfg.usage_threshold(), 40.0)

    def test_archived_agents_leave_the_list_but_keep_their_contact(self):
        self.write(lambda raw: raw["agents"][1].update(archived=True))
        self.assertNotIn("claude", [c.id for c in self.cfg.contacts])
        self.assertTrue(self.cfg.contact("claude").archived)
        self.assertIsNone(self.cfg.contact("nobody"))

    def test_engines_per_agent_and_provider(self):
        self.assertEqual(self.cfg.engine_for("local", "local"), ResolvedEngine(
            "opencode", "local", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1"))
        self.assertEqual(self.cfg.engine_for("frontier", "codex"),
                         ResolvedEngine("opencode", "codex", "gpt-5.6-terra"))
        self.assertIsNone(self.cfg.engine_for("nobody", "local"))

    def test_planner_engine_prefers_the_threads_agent_then_auto_then_the_provider(self):
        self.assertEqual(self.cfg.planner_engine("local", "local").model, "nemotron-lightning:128k")
        self.assertEqual(self.cfg.planner_engine("claude", "frontier"),
                         ResolvedEngine("claude-code", "claude", "opus"))
        self.write(lambda raw: raw["agents"][3]["engine"]["models"].update(claude="sonnet"))
        self.assertEqual(self.cfg.planner_engine("claude", "local").model, "sonnet")  # auto agent
        self.write(lambda raw: raw["agents"][3].update(archived=True, modes=["direct"]))
        self.assertEqual(self.cfg.planner_engine("claude", "local").model, "opus")  # Clio
        self.assertEqual(self.cfg.planner_engine("local", "claude").model, "nemotron-lightning:128k")

    def test_a_broken_file_alerts_once_and_keeps_serving(self):
        self.path.write_text("{broken")
        with patch("sys.stderr"):
            self.assertEqual(len(self.cfg.contacts), 4)
            self.assertEqual(len(self.cfg.contacts), 4)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("keeping the last good settings", self.alerts[0])

    def test_archived_agents_refuse_new_direct_tasks(self):
        no_broker = patch.object(broker_client, "SOCKET", Path(self.dir.name) / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.write(lambda raw: raw["agents"][1].update(archived=True))
        app = server.App(self.cfg, Store(Path(self.dir.name) / "m.db"), MagicMock(),
                         wake=threading.Event(), ui_dir=None)
        _, headers, _ = app.handle("POST", "/login", {"Content-Type": "application/json"},
                                   json.dumps({"password": "pw"}).encode())
        status, _, body = app.handle("POST", "/api/contacts/claude/threads",
                                     {"Content-Type": "application/json",
                                      "Cookie": headers["Set-Cookie"].split(";")[0]},
                                     json.dumps({"repo": "o/r", "instruction": "x"}).encode())
        self.assertEqual((status, json.loads(body)), (403, {"error": "Clio is archived"}))


class ConfigLoadTests(LiveSettingsCase):
    def test_agent_ids_replace_the_contact_list(self):
        cfg = config.load(self.messenger, agent_ids={"local"})
        self.assertEqual(cfg.contacts, ())
        with self.assertRaises(config.ConfigError):
            config.load(self.messenger)  # still required without agent ids

    def test_client_contacts_must_be_agents(self):
        raw = json.loads(self.messenger.read_text())
        raw["api_clients"] = [{"name": "ancilla", "token_sha256": "a" * 64, "contacts": ["anvil"],
                               "repos": ["o/*"]}]
        self.messenger.write_text(json.dumps(raw))
        with self.assertRaises(config.ConfigError):
            config.load(self.messenger, agent_ids={"local"})
        self.assertEqual(config.load(self.messenger, agent_ids={"anvil"}).api_clients[0].contacts, ("anvil",))

    def test_a_plain_config_has_no_engines(self):
        cfg = config.load(self.messenger, agent_ids={"local"})
        self.assertIsNone(cfg.engine_for("local", "local"))
        self.assertIsNone(cfg.planner_engine("claude"))
        self.assertIsNone(cfg.usage_threshold())


class StartupTests(LiveSettingsCase):
    def test_load_config_wraps_messenger_json_in_the_live_settings(self):
        cfg = entry.load_config()
        self.assertIsInstance(cfg, agents.LiveConfig)
        self.assertEqual(cfg.contact("local").name, "Forge")

    def test_no_usable_settings_refuses_startup(self):
        self.path.write_text(json.dumps({"version": 1}))
        fleet_settings.last_good_path(self.path).unlink()
        fleet_settings._cache.clear()
        with patch("sys.stderr"), self.assertRaises(SystemExit) as caught:
            entry.load_config()
        self.assertIn("no usable fleet settings", str(caught.exception))

    def test_apitoken_checks_contacts_against_the_settings_agents(self):
        out = io.StringIO()
        with redirect_stdout(out):
            apitoken.main(["ancilla", "--contact", "codex", "--repo", "o/*"], path=self.messenger)
        self.assertIn("token", out.getvalue())
        with self.assertRaises(SystemExit):
            apitoken.main(["beta", "--contact", "nobody", "--repo", "o/*"], path=self.messenger)


if __name__ == "__main__":
    unittest.main()
```

Append to class `CapacityTests` in `OpenHands/devhost/test_messenger_capacity.py`:

```python
    def test_the_gate_threshold_comes_from_the_settings(self):
        mid = {"state": "ok", "window": {"five_hour": 60, "seven_day": 55}}
        cap = capacity.Capacity(status=lambda: {"claude": mid, "codex": mid}, threshold=lambda: 50)
        provider, reason = cap.decide(contact("frontier", "claude"))
        self.assertIsNone(provider)
        self.assertIn("gate 50%", reason)
        self.assertIsNone(cap.decide(contact("frontier"))[0])
        cap = capacity.Capacity(status=lambda: {"claude": mid, "codex": mid})
        self.assertEqual(cap.decide(contact("frontier", "claude")), ("claude", ""))
```

In `OpenHands/devhost/test_messenger_jobapi.py`, add `import os` to the imports. Then add these lines at the top of `ApiTokenCliTests.setUp`, so the CLI never reads a real settings file:

```python
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(Path(tempfile.gettempdir()) / "no-such-fleet-settings.json")})
        env.start()
        self.addCleanup(env.stop)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_agents test_messenger_capacity test_messenger_jobapi -v`
Expected: FAIL. `test_messenger_agents` errors with `ImportError: cannot import name 'agents' from 'messenger'`, and the capacity test errors with `TypeError: Capacity.__init__() got an unexpected keyword argument 'threshold'`.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/messenger/config.py`, replace `Contact` with:

```python
@dataclass(frozen=True)
class Contact:
    id: str
    name: str
    tier: str
    provider: str | None
    modes: tuple[str, ...]
    # From the fleet settings (messenger.agents.contact); empty for a messenger.json contact.
    handle: str = ""
    avatar: str = ""
    engine: str = ""  # a short label, e.g. "OpenCode · local · qwen3-coder:30b"
    archived: bool = False
```

Add these methods to `Config`, after `contact`:

```python
    # A plain Config has no fleet settings: launches use the runtime defaults
    # and the gate uses usage.THRESHOLD. messenger.agents.LiveConfig overrides them.
    def engine_for(self, contact_id, provider):
        return None

    def planner_engine(self, provider, contact_id=None):
        return None

    def usage_threshold(self):
        return None
```

Replace the first part of `load`, from its signature through `ids = ...`, with:

```python
def load(path: Path | None = None, *, agent_ids=None) -> Config:
    """messenger.json. With *agent_ids* (the fleet settings' agents) its contacts and
    max_direct_workers are superseded and skipped; API client contacts must be agents."""
    path = path or default_path()
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config must be an object")
    if agent_ids is None:
        contacts = tuple(_contact(c) for c in raw.get("contacts") or [])
        if not contacts:
            raise ConfigError("at least one contact is required")
        ids = [c.id for c in contacts]
        if len(set(ids)) != len(ids):
            raise ConfigError("duplicate contact id")
    else:
        contacts, ids = (), sorted(agent_ids)
```

and replace the `workers` lines with:

```python
    workers = raw.get("max_direct_workers", 2) if agent_ids is None else 2
    if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
        raise ConfigError("max_direct_workers must be a positive integer")
```

The rest of `load` is unchanged (`_api_client(c, set(ids))` now checks against agent ids).

Create `OpenHands/devhost/messenger/agents.py`:

```python
"""Messenger's live view of the fleet settings: agents as contacts, limits and engines.

LiveConfig wraps the messenger.json Config. Agents, the direct worker
limit, the usage threshold and every agent's engine come from
fleet.settings.current() on each read, so a saved change applies to the
next task without a restart. Everything else (password, repos, API
clients) is messenger.json's.
"""

from __future__ import annotations

from fleet import settings as fleet_settings
from fleet import view_registry
from messenger.config import Contact


def contact(agent) -> Contact:
    """The Contact the engine, capacity and ticket code already understand, for one agent."""
    provider = agent.engine.provider
    if provider == "local":
        tier, pinned = "local", None
    elif provider == "frontier":
        tier, pinned = "frontier", None
    else:
        tier, pinned = "frontier", provider
    return Contact(agent.id, agent.name, tier, pinned, agent.modes, agent.handle, agent.avatar,
                   agent.engine.summary(), agent.archived)


class LiveConfig:
    def __init__(self, cfg, path=None, *, alert=view_registry.record_alert):
        self._cfg, self._path, self._alert = cfg, path, alert
        self._alerted = ""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._cfg, name)

    def settings(self):
        """The current settings; a newly broken file raises one controller alert."""
        settings = fleet_settings.current(self._path)
        error = fleet_settings.last_error(self._path)
        if error and error != self._alerted:
            self._alert(f"fleet settings: {error}; keeping the last good settings")
        self._alerted = error
        return settings

    @property
    def contacts(self):
        return tuple(contact(agent) for agent in self.settings().active())

    @property
    def max_direct_workers(self):
        return self.settings().fleet.max_direct_workers

    def contact(self, contact_id):
        """Any agent, archived ones included, so their threads still open."""
        agent = self.settings().agent(contact_id)
        return contact(agent) if agent is not None else None

    def usage_threshold(self):
        return float(self.settings().fleet.usage_threshold)

    def engine_for(self, contact_id, provider):
        settings = self.settings()
        agent = settings.agent(contact_id)
        return settings.engine_for(agent, provider) if agent is not None else None

    def planner_engine(self, provider, contact_id=None):
        """The engine a beaded thread's planner runs on *provider*.

        The thread's own agent when it can run that provider; else the active
        auto agent (claude or codex); else the first active agent pinned to
        the provider; else None (the runtime defaults).
        """
        settings = self.settings()
        own = settings.agent(contact_id) if contact_id else None

        def runs(agent):
            if agent.engine.runtime == "auto":
                return provider in fleet_settings.AUTO_PROVIDERS
            return agent.engine.provider == provider

        candidates = [own] if own is not None else []
        candidates += [a for a in settings.active() if a.engine.runtime == "auto"]
        candidates += [a for a in settings.active() if a.engine.provider == provider]
        for agent in candidates:
            if runs(agent):
                return settings.engine_for(agent, provider)
        return None
```

In `OpenHands/devhost/messenger/capacity.py`, change `__init__` and `decide`:

```python
class Capacity:
    def __init__(self, status=broker_client.status, ttl=60.0, clock=time.monotonic, threshold=None):
        self._status, self._ttl, self._clock = status, ttl, clock
        self._threshold = threshold  # a callable: the settings' usage gate; None: usage.THRESHOLD
        self._cached, self._at, self._error = None, None, ""

    def _gate(self):
        value = self._threshold() if self._threshold is not None else None
        return usage.THRESHOLD if value is None else float(value)
```

```python
    def decide(self, contact):
        if contact.tier == "local":
            return "local", ""
        used, error = self._usage()
        if error:
            return None, error
        gate = self._gate()
        if contact.provider:
            window = used.get(contact.provider)
            if usage.available(contact.provider, window, gate):
                return contact.provider, ""
            if not window:
                return None, f"{contact.provider} usage unknown (needs login?)"
            return None, (f"{contact.provider} at 5h {window['five_hour']:.0f}% / "
                          f"7d {window['seven_day']:.0f}% (gate {gate:.0f}%)")
        chosen = usage.choose_provider(used, threshold=gate)
        return (chosen, "") if chosen else (None, "no frontier provider under the usage gate")
```

In `OpenHands/devhost/messenger/__main__.py`, change the import line and add `load_config` above `main`:

```python
from fleet import settings as fleet_settings
from messenger import agents, callbacks, capacity, config, engine, gitea, server, tickets, worker_events
```

```python
def load_config(settings_path=None, messenger_config=None):
    """messenger.json wrapped in the live fleet settings (created from today's config on first run)."""
    try:
        settings = fleet_settings.current(settings_path)
    except fleet_settings.SettingsError as exc:
        raise SystemExit(f"messenger: no usable fleet settings ({exc})") from None
    cfg = config.load(messenger_config, agent_ids={agent.id for agent in settings.agents})
    return agents.LiveConfig(cfg, settings_path)
```

In `main`, replace `cfg = config.load()` with `cfg = load_config()`, and replace `capacity.Capacity()` in the `engine.Engine(...)` call with `capacity.Capacity(threshold=cfg.usage_threshold)`.

In `OpenHands/devhost/messenger/apitoken.py`, add `from fleet import settings as fleet_settings` below `from messenger import config`, and replace the probe validation block with:

```python
    # Validate the result before writing: a bad scope must not lock the service out.
    probe = path.with_name(f".{path.name}.check")
    try:
        _save(probe, data)
        config.load(probe, agent_ids=_agent_ids())
    except (config.ConfigError, fleet_settings.SettingsError) as exc:
        raise SystemExit(f"refused, nothing changed: {exc}") from None
    finally:
        probe.unlink(missing_ok=True)
```

and add above `main`:

```python
def _agent_ids():
    """The settings' agent ids once the settings file exists; None (messenger.json contacts) before."""
    if not fleet_settings.default_path().exists():
        return None
    return {agent.id for agent in fleet_settings.current(create=False).agents}
```

In `OpenHands/devhost/messenger/server.py` `_direct_task`, after the 404 check, add:

```python
        if contact.archived:
            return self._json(403, {"error": f"{contact.name} is archived"})
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_agents test_messenger_capacity test_messenger_jobapi test_messenger_server test_messenger_main -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger/agents.py OpenHands/devhost/messenger/config.py OpenHands/devhost/messenger/capacity.py OpenHands/devhost/messenger/__main__.py OpenHands/devhost/messenger/apitoken.py OpenHands/devhost/messenger/server.py OpenHands/devhost/test_messenger_agents.py OpenHands/devhost/test_messenger_capacity.py OpenHands/devhost/test_messenger_jobapi.py
git commit -m "feat(messenger): read agents, limits and engines from the fleet settings"
```

---

### Task 5: Every attempt records and keeps its model

**Files:**
- Modify: `OpenHands/devhost/messenger/store.py:35-43,73-74,85-86,338-345` (schema, `ATTEMPT_FIELDS`, `MIGRATIONS`, `new_attempt`)
- Modify: `OpenHands/devhost/messenger/engine.py:392-453` (`_launch`), `:560-600` (`_start_planning`), `:699-706` (`_deliver_pending`), `:754-773` (`_resume_claude`)
- Modify: `OpenHands/devhost/messenger/server.py:256-271` (`_thread_data`)
- Test: `OpenHands/devhost/test_messenger_store.py`, `test_messenger_engine_launch.py`, `test_messenger_engine_beads.py`, `test_messenger_server.py`

**Interfaces:**
- Consumes:
  - Task 3: `launch.start(..., engine=None)`, `launch.launched_model(tier, engine=None)`, `OpenCodeRuntime.launch(workspace, name, *, model=None, base_url=None)` (with `.model` as its default) and `worker_events.send_message(..., model=None)`.
  - Task 4: `cfg.engine_for(contact_id, provider)` and `cfg.planner_engine(provider, contact_id=None)`, both returning `ResolvedEngine | None`.
- Produces:
  - `attempts.model TEXT NOT NULL DEFAULT ''`.
  - `Store.new_attempt(thread_id, branch, workspace, provider, bead_seq=0, runtime="openhands", model="")`.
  - `model` in `ATTEMPT_FIELDS`.
  - `GET /api/threads/<id>` JSON gains `"model"`: the current attempt's model for a direct thread, `""` otherwise. The UI reads it in Task 9.

- [ ] **Step 1: Write the failing tests**

Append to class `StoreTests` in `OpenHands/devhost/test_messenger_store.py`:

```python
    def test_attempts_record_their_model(self):
        tid = self.store.create_direct("local", "yalt/lab", "x")
        aid = self.store.new_attempt(tid, "b", "/w", "local", model="qwen3-coder:30b")
        self.assertEqual(self.store.attempt(aid)["model"], "qwen3-coder:30b")
        other = self.store.new_attempt(tid, "b", "/w", "local")
        self.assertEqual(self.store.attempt(other)["model"], "")
        self.store.update_attempt(other, model="m2")
        self.assertEqual(self.store.attempt(other)["model"], "m2")

    def test_existing_database_gains_the_model_column(self):
        import sqlite3
        path = Path(self.dir.name) / "old-model.db"
        db = sqlite3.connect(path)
        db.executescript(SCHEMA_WITHOUT_BEADS)
        db.execute("INSERT INTO threads (id, kind, repo, state, created_at, updated_at, version)"
                   " VALUES ('d-old', 'direct', 'o/r', 'merged', 't', 't', 1)")
        db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at)"
                   " VALUES ('d-old', 'b', '/w', 'local', 't')")
        db.commit(); db.close()
        store = Store(path)
        self.assertEqual(store.current_attempt("d-old")["model"], "")
```

In `OpenHands/devhost/test_messenger_engine_launch.py`, add `from fleet.settings import ResolvedEngine` and `from messenger.opencode_runtime import RuntimeWorker` to the imports. Then add this after `SETTINGS`:

```python
LOCAL_ENGINE = ResolvedEngine("opencode", "local", "qwen3-coder:30b", "http://mlbox:11434/v1")
CLAUDE_ENGINE = ResolvedEngine("claude-code", "claude", "sonnet")


class SettingsCfg(Config):
    """CFG with fleet settings engines, as messenger.agents.LiveConfig answers them."""

    def engine_for(self, contact_id, provider):
        return {("local", "local"): LOCAL_ENGINE, ("claude", "claude"): CLAUDE_ENGINE}.get((contact_id, provider))


SETTINGS_CFG = SettingsCfg(CFG.contacts, CFG.repos, CFG.password_scrypt, CFG.max_direct_workers)
```

Then append this class (above `if __name__ == "__main__":` if present, else at the end of the file):

```python
class SettingsEngineTests(unittest.TestCase):
    """Launches use the agent's engine and every attempt records the model it ran."""

    NAME = "fleet-direct-0123456789abcdef"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()

    def engine(self, cfg, runtime=None):
        return engine.Engine(self.store, cfg, self.git, self.cap, workspace_root=self.root, token="T",
                             opencode_runtime=runtime)

    def step(self, eng, contact, provider, worker=None):
        self.cap.decide.return_value = (provider, "")
        tid = self.store.create_direct(contact, "o/r", "x")
        worker = worker or Worker(self.NAME, "http://e", "k", "conv")
        with patch("fleet.recovery.prepare", return_value=(Path("/w"), "sha0")), \
             patch("fleet.isolation.new_direct_name", return_value=self.NAME), \
             patch("fleet.launch.start", return_value=(worker, "")) as start:
            eng.step(self.store.thread(tid))
        return tid, start

    def test_a_local_launch_runs_and_records_the_agents_model(self):
        tid, start = self.step(self.engine(SETTINGS_CFG), "local", "local")
        self.assertEqual(start.call_args.kwargs["engine"], LOCAL_ENGINE)
        self.assertEqual(self.store.current_attempt(tid)["model"], "qwen3-coder:30b")

    def test_without_settings_the_launch_is_unchanged_and_records_the_default(self):
        from fleet import opencode_worker
        tid, start = self.step(self.engine(CFG), "local", "local")
        self.assertNotIn("engine", start.call_args.kwargs)
        self.assertEqual(self.store.current_attempt(tid)["model"], opencode_worker.MODEL)

    def test_a_claude_launch_records_the_claude_model(self):
        from fleet import claude_worker
        worker = Worker(self.NAME, claude_worker.ENDPOINT, claude_worker.KEY, "sess-1", "claude-code")
        tid, start = self.step(self.engine(SETTINGS_CFG), "claude", "claude", worker)
        self.assertEqual(start.call_args.kwargs["engine"], CLAUDE_ENGINE)
        self.assertEqual(self.store.current_attempt(tid)["model"], "sonnet")

    def test_the_service_opencode_runtime_gets_the_model_and_endpoint(self):
        runtime = MagicMock(model="runtime-default")
        runtime.launch.return_value = RuntimeWorker(self.NAME, "http://e", "k", "ses_1")
        tid, _ = self.step(self.engine(SETTINGS_CFG, runtime), "local", "local")
        self.assertEqual(runtime.launch.call_args.kwargs,
                         {"model": "qwen3-coder:30b", "base_url": "http://mlbox:11434/v1"})
        self.assertEqual(runtime.start_turn.call_args.args[0]["model"], "qwen3-coder:30b")
        self.store.set_state(tid, "failed", "done")  # free the one direct worker slot
        runtime.reset_mock()
        tid, _ = self.step(self.engine(CFG, runtime), "local", "local")
        self.assertEqual(runtime.launch.call_args.kwargs, {})
        self.assertEqual(self.store.current_attempt(tid)["model"], "runtime-default")

    def running(self, runtime, provider, model):
        tid = self.store.create_direct("claude", "o/r", "x")
        workspace = self.root / f"ws-{tid}"
        workspace.mkdir()
        aid = self.store.new_attempt(tid, "b", str(workspace), provider, model=model)
        self.store.update_attempt(aid, container=self.NAME, endpoint="docker:logs", key="none",
                                  conversation="sess-1", stage="launched", runtime=runtime)
        self.store.set_state(tid, "running")
        return tid, workspace

    def tick(self, eng, tid, status):
        from fleet import claude_worker, opencode_worker
        with patch.object(opencode_worker, "terminal_status", return_value=status), \
             patch.object(claude_worker, "terminal_status", return_value=status), \
             patch.object(claude_worker, "fetch_events", return_value=[]), \
             patch.object(opencode_worker, "fetch_events", return_value=[]), \
             patch.object(opencode_worker, "send_prompt") as send, \
             patch.object(claude_worker, "start") as resume, \
             patch("fleet.isolation.stop_worker"), patch("fleet.launch.stop_and_revoke"), \
             patch("fleet.isolation.reclaim_candidate"):
            eng.step(self.store.thread(tid))
        return send, resume

    def test_a_steering_message_names_the_attempt_model_not_the_new_setting(self):
        eng = self.engine(SETTINGS_CFG)  # the codex agent now names a different model
        tid, _ = self.running("opencode-worker", "codex", "gpt-old")
        self.store.add_message(tid, "use pytest")
        send, _ = self.tick(eng, tid, None)
        self.assertEqual(send.call_args.args[2], {"providerID": "openai", "modelID": "gpt-old"})

    def test_a_resumed_claude_turn_keeps_the_model_it_started_with(self):
        from fleet import claude_worker
        eng = self.engine(SETTINGS_CFG)  # Claude's setting is now "sonnet"
        tid, workspace = self.running("claude-code", "claude", "opus")
        claude_worker.ensure_state_dir(claude_worker.state_dir(workspace))
        eng._grants[self.NAME] = "grant"
        self.store.add_message(tid, "also add docs")
        self.tick(eng, tid, None)
        _, resume = self.tick(eng, tid, "FINISHED")
        self.assertEqual(resume.call_args.kwargs["model"], "opus")
```

In `OpenHands/devhost/test_messenger_engine_beads.py`, add `from fleet.settings import ResolvedEngine` to the imports. Then append this class (above `if __name__ == "__main__":` if present, else at the end of the file):

```python
class SettingsPlanningTests(unittest.TestCase):
    """A planner runs the settings' engine for its provider and records the model."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.return_value = "https://g/o/r.git"
        self.cap = MagicMock()
        self.calls = []

        test = self

        class Cfg(Config):
            def planner_engine(self, provider, contact_id=None):
                test.calls.append((provider, contact_id))
                return {"claude": ResolvedEngine("claude-code", "claude", "sonnet"),
                        "local": ResolvedEngine("opencode", "local", "qwen3-coder:30b",
                                                "http://mlbox:11434/v1")}[provider]

        cfg = Cfg(CFG.contacts, CFG.repos, CFG.password_scrypt, CFG.max_direct_workers)
        self.eng = engine.Engine(self.store, cfg, self.git, self.cap, workspace_root=self.root, token="T",
                                 mirror=MagicMock(), beads=True)
        self.tid = self.store.create_direct("local", "o/r", "Make a calculator")
        for target, kwargs in (("fleet.recovery.prepare", {"side_effect": _prepared}),
                               ("fleet.isolation.new_direct_name", {"return_value": PLANNER.container}),
                               ("fleet.isolation.running_containers", {"return_value": set()})):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("fleet.launch.start", return_value=(PLANNER, ""))
        self.start = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(self.eng, "_head", return_value="sha0")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_frontier_planner_runs_the_settings_engine(self):
        self.cap.decide.side_effect = lambda c: ("claude", "") if c.tier == "frontier" else ("local", "")
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.calls, [("claude", "local")])
        self.assertEqual(self.start.call_args.kwargs["engine"].model, "sonnet")
        self.assertEqual(self.store.current_attempt(self.tid)["model"], "sonnet")

    def test_a_local_planner_runs_the_threads_local_engine(self):
        self.cap.decide.side_effect = lambda c: (None, "busy") if c.tier == "frontier" else ("local", "")
        self.eng.step(self.store.thread(self.tid))
        self.assertEqual(self.calls, [("local", "local")])
        self.assertEqual(self.start.call_args.args[2], "local")
        self.assertEqual(self.store.current_attempt(self.tid)["model"], "qwen3-coder:30b")
```

Append to class `ServerTests` in `OpenHands/devhost/test_messenger_server.py`:

```python
    def test_thread_json_names_the_current_attempts_model(self):
        tid = self.store.create_direct("local", "o/r", "x")
        status, data = self.json("GET", f"/api/threads/{tid}")
        self.assertEqual((status, data["model"]), (200, ""))
        self.store.new_attempt(tid, "b", "/w", "local", model="qwen3-coder:30b")
        self.assertEqual(self.json("GET", f"/api/threads/{tid}")[1]["model"], "qwen3-coder:30b")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_store test_messenger_engine_launch test_messenger_engine_beads test_messenger_server -v`
Expected: FAIL. The new store tests fail with `TypeError: Store.new_attempt() got an unexpected keyword argument 'model'`. The engine tests fail with `KeyError: 'engine'` or `KeyError: 'model'`, and the server test fails with `KeyError: 'model'`.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/messenger/store.py`:

In the `attempts` table of `SCHEMA`, change the runtime line to:

```python
  runtime TEXT NOT NULL DEFAULT 'openhands', model TEXT NOT NULL DEFAULT '',
```

Change `ATTEMPT_FIELDS`:

```python
ATTEMPT_FIELDS = {"container", "endpoint", "key", "conversation", "starting_sha", "stage",
                  "commit_sha", "status", "detail", "finished_at", "runtime", "model"}
```

Change the `attempts` entry of `MIGRATIONS`:

```python
    "attempts": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0",
                 "runtime": "TEXT NOT NULL DEFAULT 'openhands'",
                 # The model the attempt launched with; steering and resumes keep it.
                 "model": "TEXT NOT NULL DEFAULT ''"},
```

Replace `new_attempt`:

```python
    def new_attempt(self, thread_id, branch, workspace, provider, bead_seq=0, runtime="openhands", model=""):
        with closing(self._connect()) as db, db:
            cur = db.execute("INSERT INTO attempts (thread_id, branch, workspace, provider, created_at,"
                             " bead_seq, series, runtime, model)"
                             " SELECT ?, ?, ?, ?, ?, ?, followups, ?, ? FROM threads WHERE id = ?",
                             (thread_id, branch, workspace, provider, now(), bead_seq, runtime, model, thread_id))
            if cur.rowcount != 1:
                raise KeyError(thread_id)
            return cur.lastrowid
```

In `OpenHands/devhost/messenger/engine.py` `_launch`, replace

```python
        use_opencode = provider == "local" and self.opencode_runtime is not None
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), provider,
                                            bead_seq=n, runtime="opencode" if use_opencode else "openhands")
```

with

```python
        use_opencode = provider == "local" and self.opencode_runtime is not None
        # The agent's engine from the fleet settings (None: the runtime defaults).
        resolved = self.cfg.engine_for(thread["contact"], provider)
        if resolved is not None:
            model = resolved.model
        elif use_opencode:
            model = self.opencode_runtime.model
        else:
            model = launch.launched_model(provider)
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), provider,
                                            bead_seq=n, runtime="opencode" if use_opencode else "openhands",
                                            model=model)
```

In the same method, replace

```python
            if use_opencode:
                worker = self.opencode_runtime.launch(str(workdir), name)
```

with

```python
            if use_opencode:
                models = {"model": resolved.model, "base_url": resolved.endpoint} if resolved else {}
                worker = self.opencode_runtime.launch(str(workdir), name, **models)
```

and replace the `launch.start(...)` call in the `else:` branch with

```python
                extra = {"engine": resolved} if resolved is not None else {}
                worker, token = launch.start(str(workdir), prompt, provider, settings=settings, name=name,
                                             on_worker=lambda n: self.store.update_attempt(attempt_id, container=n),
                                             claude_state=claude_state, **extra)
```

In `_start_planning`, replace

```python
        provider, _ = self.capacity.decide(PLANNER_CONTACT)
        planner = provider or "local"
        workdir = self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-plan"
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), planner, bead_seq=0)
```

with

```python
        provider, _ = self.capacity.decide(PLANNER_CONTACT)
        planner = provider or "local"
        resolved = self.cfg.planner_engine(planner, thread["contact"])
        workdir = self.workspace_root / f"{thread['id']}-{thread['followups'] + 1}-plan"
        attempt_id = self.store.new_attempt(thread["id"], branch, str(workdir), planner, bead_seq=0,
                                            model=launch.launched_model(planner, resolved))
```

and change its `launch.start(...)` call to

```python
            extra = {"engine": resolved} if resolved is not None else {}
            worker, _ = launch.start(str(workdir), prompt, planner,
                                     settings=dict(settings, broker_budget=budget), name=name,
                                     on_worker=lambda n: self.store.update_attempt(attempt_id, container=n),
                                     read_only=True, writable=(plan.PLAN_FILE,), **extra)
```

In `_deliver_pending`, replace the `worker_events.send_message(...)` call with

```python
                    # The attempt's own model: a settings change never reaches a running job.
                    extra = {"model": attempt["model"]} if attempt["model"] else {}
                    worker_events.send_message(self.worker(attempt), message["text"],
                                               provider=attempt["provider"], **extra)
```

In `_resume_claude`, replace the `claude_worker.start(...)` call with

```python
            extra = {"model": attempt["model"]} if attempt["model"] else {}
            claude_worker.start(attempt["workspace"], text, name=attempt["container"], token=token,
                                state=state, resume=attempt["conversation"], **extra)
```

In `OpenHands/devhost/messenger/server.py` `_thread_data`, add before `data["live_usage"] = ...`:

```python
        attempt = self.store.current_attempt(row["id"]) if row.get("kind") != "ticket" else None
        data["model"] = attempt["model"] if attempt else ""
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_store test_messenger_engine_launch test_messenger_engine_beads test_messenger_engine_ci test_messenger_server test_messenger_opencode_runtime -v`
Expected: PASS. Existing exact-kwargs assertions still hold, because a plain Config has no engine and attempts created without a model pass none.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger/store.py OpenHands/devhost/messenger/engine.py OpenHands/devhost/messenger/server.py OpenHands/devhost/test_messenger_store.py OpenHands/devhost/test_messenger_engine_launch.py OpenHands/devhost/test_messenger_engine_beads.py OpenHands/devhost/test_messenger_server.py
git commit -m "feat(messenger): launch with the agent's engine and record each attempt's model"
```

---

### Task 6: The scanner reads the settings each run

**Files:**
- Modify: `OpenHands/devhost/fleet/usage.py` (add `set_threshold`)
- Modify: `OpenHands/devhost/agent-fleet-scan.py:43` (import), `:1011-1029` (`start_isolated`), `:1236-1262` (`dispatch`), `:2582-2585` (`_main`); add `FLEET_SETTINGS`, `TICKET_PROVIDERS`, `load_fleet_settings`, `ticket_engine` and `tiers_without_agent` above `start_isolated`
- Test: `OpenHands/devhost/test_agent_fleet_scan.py` (new class `FleetSettingsTests`), `OpenHands/devhost/test_fleet_usage.py`

**Interfaces:**
- Consumes:
  - Task 2: `fleet_settings.current(path=None, *, create=True)` and `fleet_settings.SettingsError`.
  - Task 1: `Settings.ticket_agent(provider)` and `Settings.engine_for(agent, provider)`.
  - Task 3: `launch.start(..., engine=None)`.
- Produces:
  - `usage.set_threshold(value) -> None`, which sets `usage.THRESHOLD` for this process.
  - In the scanner:
    - `scan.FLEET_SETTINGS`, the run's `Settings` or None.
    - `scan.load_fleet_settings() -> Settings | None` (never writes).
    - `scan.ticket_engine(tier) -> ResolvedEngine | None`.
    - `scan.tiers_without_agent() -> list[str]`, labels such as `"tier:local"`.

- [ ] **Step 1: Write the failing tests**

Append to class `UsageTests` in `OpenHands/devhost/test_fleet_usage.py` (add `from unittest.mock import patch` to its imports):

```python
    def test_set_threshold_moves_the_gate(self):
        with patch.object(usage, "THRESHOLD", usage.THRESHOLD):
            usage.set_threshold(40)
            self.assertEqual(usage.THRESHOLD, 40.0)
            self.assertFalse(usage.available("codex", {"five_hour": 0, "seven_day": 45}))
```

Append to `OpenHands/devhost/test_agent_fleet_scan.py` (above `if __name__ == "__main__":`):

```python
LOW_USAGE = {"claude": {"five_hour": 1, "seven_day": 1}, "codex": {"five_hour": 1, "seven_day": 1}}


class FleetSettingsTests(unittest.TestCase):
    """Ticket workers run their ticket agent's engine; the scanner never writes the settings."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.avatars = root / "avatars"
        (root / "ui" / "avatars").mkdir(parents=True)
        (root / "ui" / "avatars" / "forge.webp").write_bytes(b"portrait")
        (root / "messenger.json").write_text(json.dumps({"contacts": [
            {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
            {"id": "frontier", "name": "Frontier", "tier": "frontier", "provider": None, "modes": ["tickets"]}]}))
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path),
                                      "FLEET_MESSENGER_CONFIG": str(root / "messenger.json"),
                                      "FLEET_MESSENGER_UI": str(root / "ui"),
                                      "FLEET_AVATARS_DIR": str(self.avatars)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("FLEET_OPENCODE_MODEL", "FLEET_OPENCODE_BASE_URL", "FLEET_CLAUDE_MODEL"):
            os.environ.pop(name, None)  # patch.dict restores them
        for target, value in ((scan, "FLEET_SETTINGS"), (scan.usage, "THRESHOLD")):
            patcher = patch.object(target, value, getattr(target, value))
            patcher.start()
            self.addCleanup(patcher.stop)
        scan.fleet_settings._cache.clear()
        scan.fleet_settings._errors.clear()

    def write(self, change=None):
        from settings_fixture import sample, write_settings
        raw = sample()
        if change:
            change(raw)
        write_settings(self.path, raw)

    def test_a_run_before_messenger_migrated_reads_settings_in_memory_and_writes_nothing(self):
        settings = scan.load_fleet_settings()
        self.assertEqual(settings.agent("local").name, "Forge")
        self.assertFalse(self.path.exists())
        self.assertFalse(scan.fleet_settings.last_good_path(self.path).exists())
        self.assertFalse(self.avatars.exists())
        with worker_start(return_value=worker()) as start:
            scan.start_isolated("/w", "prompt", "local", BrokerLaunchTests.SETTINGS)
        self.assertEqual(start.call_args.kwargs["model"], "nemotron-lightning:128k")
        self.assertEqual(start.call_args.kwargs["base_url"], "http://172.17.0.1:8787/v1")
        self.assertFalse(self.path.exists())

    def test_local_tickets_run_the_local_ticket_agents_model_and_endpoint(self):
        self.write(lambda raw: (raw["agents"][0]["engine"].update(model="qwen3-coder:30b"),
                                raw["fleet"].update(local_endpoint="http://mlbox:11434/v1")))
        scan.load_fleet_settings()
        with worker_start(return_value=worker()) as start:
            scan.start_isolated("/w", "prompt", "local", BrokerLaunchTests.SETTINGS)
        self.assertEqual((start.call_args.kwargs["model"], start.call_args.kwargs["base_url"]),
                         ("qwen3-coder:30b", "http://mlbox:11434/v1"))

    def test_frontier_tickets_run_the_auto_agents_model_for_the_chosen_provider(self):
        self.write(lambda raw: raw["agents"][3]["engine"]["models"].update(codex="gpt-6"))
        scan.load_fleet_settings()
        with patch.object(scan.broker_client, "register", return_value="grant"), \
                worker_start(return_value=worker()) as start:
            scan.start_isolated("/w", "prompt", "codex", BrokerLaunchTests.SETTINGS)
        self.assertEqual(start.call_args.kwargs["model"], "gpt-6")

    def test_the_usage_threshold_comes_from_the_settings(self):
        self.write(lambda raw: raw["fleet"].update(usage_threshold=55))
        scan.load_fleet_settings()
        self.assertEqual(scan.usage.THRESHOLD, 55.0)

    def test_a_tier_with_no_ticket_agent_is_left_unclaimed(self):
        self.write(lambda raw: raw["agents"][3].update(modes=["direct"]))
        scan.load_fleet_settings()
        self.assertEqual(scan.tiers_without_agent(), ["tier:frontier"])
        with self.assertRaises(RuntimeError):
            scan.ticket_engine("claude")
        with patch.object(scan.beads, "ready_claim", return_value=None) as claim, \
                patch.object(scan, "refuse_unmergeable_work"), patch("builtins.print") as printed:
            scan.dispatch("token", "bot", max_spawn=1, dry_run=False, used=LOW_USAGE)
        self.assertIn("tier:frontier", claim.call_args.kwargs["exclude_labels"])
        self.assertIn("no settings agent takes frontier tickets",
                      " ".join(str(c) for c in printed.call_args_list))

    def test_broken_settings_fall_back_to_the_runtime_defaults(self):
        self.path.write_text("{broken")
        with patch("sys.stderr"):
            self.assertIsNone(scan.load_fleet_settings())
        self.assertIsNone(scan.ticket_engine("local"))
        self.assertEqual(scan.tiers_without_agent(), [])
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan.FleetSettingsTests test_fleet_usage -v`
Expected: FAIL. `FleetSettingsTests` errors with `AttributeError: module 'agent_fleet_scan' has no attribute 'FLEET_SETTINGS'`, and the usage test errors with `AttributeError: module 'fleet.usage' has no attribute 'set_threshold'`.

- [ ] **Step 3: Write minimal implementation**

Append to `OpenHands/devhost/fleet/usage.py`:

```python
def set_threshold(value):
    """Use the fleet settings' usage gate (percent) for the rest of this process."""
    global THRESHOLD
    THRESHOLD = float(value)
```

In `OpenHands/devhost/agent-fleet-scan.py`, change line 43 to:

```python
from fleet import beads, broker_client, isolation, launch, merge, project, recovery, subscription, sync, usage, view_registry
from fleet import settings as fleet_settings
```

Add above `def start_isolated`:

```python
# This run's fleet settings (load_fleet_settings); None runs every worker on
# the runtime defaults, as before the settings file existed.
FLEET_SETTINGS = None
# A resolved launch tier and the ticket provider whose agent it runs: frontier
# tickets resolve to claude or codex before launch. Every other tier is local.
TICKET_PROVIDERS = {"claude": "frontier", "codex": "frontier"}


def load_fleet_settings():
    """Read the fleet settings once for this run; never writes them.

    Before Messenger has created the file the migration is used in memory.
    Unusable settings leave every worker on the runtime defaults.
    """
    global FLEET_SETTINGS
    try:
        FLEET_SETTINGS = fleet_settings.current(create=False)
    except fleet_settings.SettingsError as exc:
        FLEET_SETTINGS = None
        print(f"  fleet settings unusable ({exc}); runtime defaults this run", file=sys.stderr)
        return None
    usage.set_threshold(FLEET_SETTINGS.fleet.usage_threshold)
    return FLEET_SETTINGS


def ticket_engine(tier):
    """The ticket agent's engine for a launch on *tier*; None without settings."""
    if FLEET_SETTINGS is None or tier == "frontier":
        return None
    provider = TICKET_PROVIDERS.get(tier, "local")
    agent = FLEET_SETTINGS.ticket_agent(provider)
    if agent is None:
        raise RuntimeError(f"no settings agent takes {provider} tickets")
    return FLEET_SETTINGS.engine_for(agent, tier if provider == "frontier" else "local")


def tiers_without_agent():
    """Ticket tier labels no active settings agent takes; dispatch leaves them unclaimed."""
    if FLEET_SETTINGS is None:
        return []
    return [f"tier:{provider}" for provider in ("local", "frontier")
            if FLEET_SETTINGS.ticket_agent(provider) is None]
```

In `start_isolated`, replace the `launch.start` call with:

```python
    name = isolation.new_worker_name()
    engine = ticket_engine(tier)
    extra = {"engine": engine} if engine is not None else {}
    worker, token = launch.start(workdir, prompt, tier, settings=settings,
                                 name=name, on_worker=on_worker, on_launch=on_launch, **extra)
```

In `dispatch`, replace the `exclude = ...` line with:

```python
    missing = tiers_without_agent()
    for label in missing:
        print(f"  no settings agent takes {label.split(':', 1)[1]} tickets; left unclaimed")
    exclude = (usage.unavailable_tiers(used) + missing
               + ["tier:claude", "tier:codex", "tier:local-coder", STUCK_LABEL])
```

In `_main`, replace

```python
    arm_watchdog()

    phase("usage-gate")
```

with

```python
    arm_watchdog()

    phase("settings")
    load_fleet_settings()

    phase("usage-gate")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_agent_fleet_scan test_fleet_usage -v`
Expected: PASS. The existing `BrokerLaunchTests` still see no `model` kwargs, because `FLEET_SETTINGS` is None outside `FleetSettingsTests`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/usage.py OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py OpenHands/devhost/test_fleet_usage.py
git commit -m "feat(scanner): run ticket workers on their settings agent's engine"
```

---

### Task 7: Settings, agents and models HTTP API

**Files:**
- Create: `OpenHands/devhost/messenger/models.py`
- Modify: `OpenHands/devhost/messenger/server.py` (imports, `App.__init__`, `handle`, `_contacts`; new `_settings`, `_put_settings`, `_prepared`, `_conflict`, `_delete_agent`, `_models`; `serve` gains `do_PUT` and `do_DELETE`)
- Test: `OpenHands/devhost/test_messenger_settings_api.py` (new)

**Interfaces:**
- Consumes:
  - Task 2: `fleet_settings.current`, `fleet_settings.save(new, expected_version, path=None)`, `SettingsError(.message, .field)`, `SettingsConflict(.current_version)`, `new_agent_id` and `HANDLE`.
  - Task 4: `agents.LiveConfig`; `Contact.handle`, `.avatar` and `.engine`.
- Produces:
  - `models.fetch_models(endpoint: str, timeout: float = 5) -> list[str]`.
  - `models.ModelList(fetch=fetch_models, ttl=60.0, clock=time.monotonic)` with `.get(endpoint) -> {"models": [...], "error": str}`.
  - `server.App(cfg, store, engine, *, wake, ui_dir, can_write=..., live_usage=None, gitea_url="", settings_path=None, model_list=None)`.
  - `CONFLICT = "settings changed elsewhere; reload and reapply"`.
  - Routes (all owner-only; POST, PUT and DELETE pass `_csrf`):
    - `GET /api/settings` → 200, the settings JSON.
    - `PUT /api/settings` (body: the whole settings document with the version it was read at) → 200 with the saved settings, 400 `{"error", "field"}`, or 409 `{"error": CONFLICT, "version": n}`.
    - `DELETE /api/agents/<id>` → 204, 404, 409 `{"error"}` (the agent has threads or an API client uses it), or 400.
    - `GET /api/models` → 200 `{"models": [...], "error": ""}`.
  - `GET /api/contacts` items gain `handle` (the id when empty), `avatar` (`/avatars/<file>` or `""`) and `engine` (summary label).

- [ ] **Step 1: Write the failing tests**

Create `OpenHands/devhost/test_messenger_settings_api.py`:

```python
"""Owner-only settings routes: read, save with a version check, delete, models and contacts."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from fleet import settings as fleet_settings
from messenger import agents, config, models, server
from messenger.config import ApiClient
from messenger.store import Store
from settings_fixture import sample, write_settings


class SettingsApiCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path), "FLEET_AVATARS_DIR": str(root / "avatars"),
                                      "FLEET_VIEW_REGISTRY": str(root / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        no_broker = patch.object(broker_client, "SOCKET", root / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        write_settings(self.path)
        self.fetches = []
        self.listing = ["qwen3-coder:30b", "nemotron-lightning:128k"]
        self.store = Store(root / "m.db")
        self.wake = threading.Event()
        clients = (ApiClient("ancilla", "a" * 64, ("codex",), ("o/*",)),)
        cfg = config.Config((), ("o/r",), config.hash_password("pw"), 2, api_clients=clients)
        self.app = server.App(agents.LiveConfig(cfg, self.path), self.store, MagicMock(), wake=self.wake,
                              ui_dir=None, settings_path=self.path,
                              model_list=models.ModelList(fetch=self.fetch))
        _, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                        json.dumps({"password": "pw"}).encode())
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def fetch(self, endpoint):
        self.fetches.append(endpoint)
        return list(self.listing)

    def call(self, method, path, body=None, headers=None):
        sent = {"Content-Type": "application/json", "Cookie": self.cookie, **(headers or {})}
        raw = json.dumps(body).encode() if body is not None else b""
        status, _, payload = self.app.handle(method, path, sent, raw)
        return status, json.loads(payload) if payload else None

    def settings(self):
        return self.call("GET", "/api/settings")[1]


class ReadAndSaveTests(SettingsApiCase):
    def test_get_returns_the_settings(self):
        self.assertEqual(self.call("GET", "/api/settings"), (200, sample()))

    def test_a_save_bumps_the_version_wakes_the_engine_and_shows_in_contacts(self):
        raw = self.settings()
        raw["agents"][0]["name"] = "  Smith "
        status, saved = self.call("PUT", "/api/settings", raw)
        self.assertEqual((status, saved["version"], saved["agents"][0]["name"]), (200, 2, "Smith"))
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)
        self.assertTrue(self.wake.is_set())
        contacts = self.call("GET", "/api/contacts")[1]
        self.assertEqual(contacts[0]["name"], "Smith")

    def test_a_stale_version_gets_409_with_the_current_version(self):
        raw = self.settings()
        self.call("PUT", "/api/settings", raw)
        status, body = self.call("PUT", "/api/settings", raw)
        self.assertEqual(status, 409)
        self.assertEqual(body, {"error": server.CONFLICT, "version": 2})

    def test_a_bad_field_gets_400_naming_it_and_changes_nothing(self):
        raw = self.settings()
        raw["agents"][0]["engine"]["model"] = "qwen3\n"
        before = self.path.read_text()
        status, body = self.call("PUT", "/api/settings", raw)
        self.assertEqual((status, body["field"]), (400, "agents.0.engine.model"))
        self.assertEqual(self.path.read_text(), before)
        self.assertFalse(self.wake.is_set())
        status, body = self.call("PUT", "/api/settings", {"agents": []})
        self.assertEqual((status, body["field"]), (400, "version"))

    def test_a_new_agent_gets_an_id_from_its_handle_and_no_avatar(self):
        raw = self.settings()
        raw["agents"].append({"name": "Anvil", "handle": "anvil", "avatar": "local-3f9a1c0b2d4e.webp",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "qwen3-coder:30b"},
                              "modes": ["direct"], "archived": False})
        status, saved = self.call("PUT", "/api/settings", raw)
        self.assertEqual(status, 200)
        self.assertEqual((saved["agents"][4]["id"], saved["agents"][4]["avatar"]), ("anvil", ""))
        raw = saved
        raw["agents"].append({"id": "", "name": "Anvil 2", "handle": "anvil_two", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "m"},
                              "modes": ["direct"], "archived": False})
        self.assertEqual(self.call("PUT", "/api/settings", raw)[1]["agents"][5]["id"], "anvil-two")
        raw = self.settings()
        raw["agents"].append({"name": "Bad", "handle": "Bad Handle", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "m"},
                              "modes": ["direct"], "archived": False})
        self.assertEqual(self.call("PUT", "/api/settings", raw)[1]["field"], "agents.6.handle")

    def test_a_put_cannot_drop_an_agent_or_change_an_id_or_avatar(self):
        raw = self.settings()
        del raw["agents"][1]
        status, body = self.call("PUT", "/api/settings", raw)
        self.assertEqual((status, body["field"]), (400, "agents"))
        raw = self.settings()
        raw["agents"][1]["id"] = "clio"
        status, body = self.call("PUT", "/api/settings", raw)
        self.assertEqual((status, body["field"]), (400, "agents.1.id"))
        raw = self.settings()
        raw["agents"][1]["avatar"] = "local-3f9a1c0b2d4e.webp"  # Forge's picture
        status, saved = self.call("PUT", "/api/settings", raw)
        self.assertEqual((status, saved["agents"][1]["avatar"]), (200, ""))

    def test_settings_routes_are_owner_only(self):
        for method, path in (("GET", "/api/settings"), ("PUT", "/api/settings"),
                             ("DELETE", "/api/agents/codex"), ("GET", "/api/models")):
            with self.subTest(method=method, path=path):
                status, _, _ = self.app.handle(method, path, {"Content-Type": "application/json",
                                                              "Authorization": "Bearer vap_x"}, b"{}")
                self.assertEqual(status, 401)
        status, _ = self.call("PUT", "/api/settings", self.settings(), {"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        status, _ = self.call("DELETE", "/api/agents/codex", None, {"Origin": "https://evil.example",
                                                                     "Host": "messenger.lan"})
        self.assertEqual(status, 403)
        self.assertEqual(self.settings()["version"], 1)


class DeleteTests(SettingsApiCase):
    def test_an_agent_with_no_threads_is_deleted(self):
        status, body = self.call("DELETE", "/api/agents/claude")
        self.assertEqual((status, body), (204, None))
        self.assertIsNone(fleet_settings.current(self.path).agent("claude"))
        self.assertEqual(self.call("DELETE", "/api/agents/claude")[0], 404)

    def test_an_agent_with_threads_must_be_archived_instead(self):
        self.store.create_direct("claude", "o/r", "x")
        status, body = self.call("DELETE", "/api/agents/claude")
        self.assertEqual(status, 409)
        self.assertIn("archive it instead", body["error"])

    def test_an_agent_an_api_client_uses_is_kept(self):
        status, body = self.call("DELETE", "/api/agents/codex")
        self.assertEqual(status, 409)
        self.assertIn("ancilla", body["error"])

    def test_the_last_direct_agent_cannot_be_deleted(self):
        raw = self.settings()
        for agent in raw["agents"][1:]:
            agent["archived"] = True
        self.call("PUT", "/api/settings", raw)
        status, body = self.call("DELETE", "/api/agents/local")
        self.assertEqual(status, 400)


class ModelsAndContactsTests(SettingsApiCase):
    def test_models_come_from_the_local_endpoint(self):
        status, body = self.call("GET", "/api/models")
        self.assertEqual((status, body), (200, {"models": ["qwen3-coder:30b", "nemotron-lightning:128k"],
                                                "error": ""}))
        self.assertEqual(self.fetches, ["http://172.17.0.1:8787/v1"])

    def test_contacts_carry_handle_avatar_url_and_engine(self):
        forge = self.call("GET", "/api/contacts")[1][0]
        self.assertEqual((forge["handle"], forge["avatar"], forge["engine"]),
                         ("forge", "/avatars/local-3f9a1c0b2d4e.webp", "OpenCode · local · nemotron-lightning:128k"))
        clio = self.call("GET", "/api/contacts")[1][1]
        self.assertEqual(clio["avatar"], "")


class ModelListTests(unittest.TestCase):
    def test_successes_are_cached_for_the_ttl_and_failures_are_not(self):
        now, calls = [0.0], []

        def fetch(endpoint):
            calls.append(endpoint)
            if len(calls) == 1:
                raise OSError("connection refused")
            return ["a"]

        listing = models.ModelList(fetch=fetch, ttl=60.0, clock=lambda: now[0])
        failed = listing.get("http://h/v1")
        self.assertEqual(failed["models"], [])
        self.assertIn("connection refused", failed["error"])
        self.assertEqual(listing.get("http://h/v1"), {"models": ["a"], "error": ""})
        now[0] = 59.0
        listing.get("http://h/v1")
        self.assertEqual(len(calls), 2)
        now[0] = 61.0
        listing.get("http://h/v1")
        self.assertEqual(len(calls), 3)

    def test_fetch_models_reads_the_openai_listing(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(
            {"data": [{"id": "b"}, {"id": "a"}, {"id": "b"}, {"name": "no id"}]}).encode()
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(models.fetch_models("http://172.17.0.1:8787/v1"), ["a", "b"])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://172.17.0.1:8787/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer headroom-local")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 5)
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            models.fetch_models("http://mlbox:11434/v1")
        self.assertIsNone(urlopen.call_args.args[0].get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_settings_api -v`
Expected: FAIL with `ImportError: cannot import name 'models' from 'messenger'`

- [ ] **Step 3: Write minimal implementation**

Create `OpenHands/devhost/messenger/models.py`:

```python
"""The model names an OpenAI-compatible local endpoint serves, for the settings page."""

from __future__ import annotations

import json
import time
import urllib.request


def fetch_models(endpoint, timeout=5):
    """Sorted unique model ids from GET {endpoint}/models; raises on any failure."""
    request = urllib.request.Request(f"{endpoint.rstrip('/')}/models")
    if "8787" in endpoint:
        request.add_header("Authorization", "Bearer headroom-local")  # Headroom's local key
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read())
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("no model list in the reply")
    return sorted({item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)})


class ModelList:
    """fetch_models, cached per endpoint for *ttl* seconds; a failure is never cached."""

    def __init__(self, fetch=fetch_models, ttl=60.0, clock=time.monotonic):
        self._fetch, self._ttl, self._clock = fetch, ttl, clock
        self._cache = {}  # endpoint -> (at, models)

    def get(self, endpoint):
        cached = self._cache.get(endpoint)
        if cached and self._clock() - cached[0] < self._ttl:
            return {"models": cached[1], "error": ""}
        try:
            names = list(self._fetch(endpoint))
        except Exception as exc:  # noqa: BLE001 - the page shows the error and a free-text field
            return {"models": [], "error": f"could not list models: {str(exc)[:200]}"}
        self._cache[endpoint] = (self._clock(), names)
        return {"models": names, "error": ""}
```

In `OpenHands/devhost/messenger/server.py`:

Change the imports:

```python
from fleet import settings as fleet_settings
from fleet import view_registry
from messenger import capacity, config, jobs, models, tickets
```

Add below `TICKET_REF = ...`:

```python
CONFLICT = "settings changed elsewhere; reload and reapply"
```

Change `App.__init__`:

```python
    def __init__(self, cfg, store, engine, *, wake, ui_dir, can_write=lambda repo: True, live_usage=None,
                 gitea_url="", settings_path=None, model_list=None):
        self.cfg, self.store, self.engine, self.wake = cfg, store, engine, wake
        self.gitea_url = gitea_url
        self.live_usage = live_usage or capacity.LiveUsage()
        self.ui_dir = Path(ui_dir) if ui_dir else None
        self.can_write = can_write
        self.settings_path = settings_path  # None: fleet_settings.default_path()
        self.model_list = model_list or models.ModelList()
        self.sessions = set()
        self.login_lock = threading.Lock()  # one scrypt check at a time
```

In `handle`, change the CSRF guard to cover every writing method:

```python
        if method in ("POST", "PUT", "DELETE"):
            denied = self._csrf(headers, login=url.path == "/login")
            if denied:
                return denied
```

and add to the `routes` list:

```python
            ("GET", r"/api/settings", self._settings),
            ("PUT", r"/api/settings", self._put_settings),
            ("DELETE", r"/api/agents/([a-z][a-z0-9-]{0,31})", self._delete_agent),
            ("GET", r"/api/models", self._models),
```

Replace `_contacts`:

```python
    def _contacts(self, payload=None, query=None):
        return self._json(200, [{"id": c.id, "name": c.name, "tier": c.tier, "provider": c.provider,
                                 "modes": list(c.modes), "handle": c.handle or c.id,
                                 "avatar": f"/avatars/{c.avatar}" if c.avatar else "",
                                 "engine": c.engine} for c in self.cfg.contacts])
```

Add these methods after `_create`:

```python
    # -- fleet settings (owner only)
    def _settings(self, payload=None, query=None):
        return self._json(200, fleet_settings.current(self.settings_path).to_json())

    def _conflict(self, version):
        return self._json(409, {"error": CONFLICT, "version": version})

    def _prepared(self, payload, current):
        """The document to save: new agents get ids, avatars stay the server's, none goes missing.

        Pictures change only through the avatar upload, ids never change, and an
        agent leaves only by DELETE, so a stale or hand-made PUT cannot orphan
        threads or borrow another agent's picture.
        """
        items = payload.get("agents")
        if not isinstance(items, list):
            raise fleet_settings.SettingsError("agents must be a list", "agents")
        taken = {agent.id for agent in current.agents}
        seen, prepared = set(), []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise fleet_settings.SettingsError("must be an object", f"agents.{index}")
            item = dict(item)
            if isinstance(item.get("name"), str):
                item["name"] = item["name"].strip()
            agent_id = item.get("id")
            if agent_id in (None, ""):
                handle = item.get("handle")
                if not isinstance(handle, str) or not fleet_settings.HANDLE.fullmatch(handle):
                    raise fleet_settings.SettingsError("handle must be 1-24 of a-z, 0-9 and _",
                                                       f"agents.{index}.handle")
                item["id"] = fleet_settings.new_agent_id(handle, taken)
                taken.add(item["id"])
                item["avatar"] = ""
            else:
                existing = current.agent(agent_id) if isinstance(agent_id, str) else None
                if existing is None:
                    raise fleet_settings.SettingsError("unknown agent; ids never change", f"agents.{index}.id")
                item["avatar"] = existing.avatar
            seen.add(item["id"])
            prepared.append(item)
        missing = [agent.name for agent in current.agents if agent.id not in seen]
        if missing:
            raise fleet_settings.SettingsError(f"{missing[0]} is missing; archive or delete it instead", "agents")
        return {**payload, "agents": prepared}

    def _put_settings(self, payload=None, query=None):
        payload = payload if isinstance(payload, dict) else {}
        version = payload.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            return self._json(400, {"error": "version must be an integer", "field": "version"})
        current = fleet_settings.current(self.settings_path)
        if version != current.version:
            return self._conflict(current.version)
        try:
            saved = fleet_settings.save(self._prepared(payload, current), version, self.settings_path)
        except fleet_settings.SettingsConflict as exc:
            return self._conflict(exc.current_version)
        except fleet_settings.SettingsError as exc:
            return self._json(400, {"error": exc.message, "field": exc.field})
        self.wake.set()  # a queued task may now fit the new limits
        return self._json(200, saved.to_json())

    def _delete_agent(self, agent_id, payload=None, query=None):
        current = fleet_settings.current(self.settings_path)
        agent = current.agent(agent_id)
        if agent is None:
            return self._json(404, {"error": "no such agent"})
        if self.store.threads_for(agent_id, set()):
            return self._json(409, {"error": f"{agent.name} has threads; archive it instead"})
        users = [client.name for client in self.cfg.api_clients if agent_id in client.contacts]
        if users:
            return self._json(409, {"error": f"API client {users[0]} uses {agent.name}; "
                                             "change its contacts first"})
        raw = current.to_json()
        raw["agents"] = [item for item in raw["agents"] if item["id"] != agent_id]
        try:
            fleet_settings.save(raw, current.version, self.settings_path)
        except fleet_settings.SettingsConflict as exc:
            return self._conflict(exc.current_version)
        except fleet_settings.SettingsError as exc:
            return self._json(400, {"error": exc.message, "field": exc.field})
        self.wake.set()
        return 204, {"Content-Type": "application/json"}, b""

    def _models(self, payload=None, query=None):
        return self._json(200, self.model_list.get(fleet_settings.current(self.settings_path).fleet.local_endpoint))
```

In `serve`, add beside `do_POST`:

```python
        def do_PUT(self):
            self._respond("PUT")

        def do_DELETE(self):
            self._respond("DELETE")
```

In `OpenHands/devhost/messenger/__main__.py`, pass the model list explicitly so it is obvious where the cache lives. Change the `server.App(...)` call's keyword arguments to add `model_list=models.ModelList()`, and add `models` to the `from messenger import ...` line.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_settings_api test_messenger_server test_messenger_jobapi -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger/models.py OpenHands/devhost/messenger/server.py OpenHands/devhost/messenger/__main__.py OpenHands/devhost/test_messenger_settings_api.py
git commit -m "feat(messenger): owner-only settings, agent delete and model list routes"
```

---

### Task 8: Avatar upload, storage and serving

**Files:**
- Create: `OpenHands/devhost/messenger/avatars.py`
- Modify: `OpenHands/devhost/messenger/server.py` (`body_length`, new `request_limit`, `App.__init__`, `handle`, `_delete_agent`, new `_avatar` and `_avatar_file`, `serve._respond`)
- Test: `OpenHands/devhost/test_messenger_avatars.py` (new)

**Interfaces:**
- Consumes:
  - Task 2: `fleet_settings.avatar_name(agent_id, data, kind)`, `fleet_settings.write_avatar(directory, name, data)`, `fleet_settings.AVATAR` and `fleet_settings.avatars_dir()`.
  - Task 7: `App(..., settings_path=None, model_list=None)`, `App._conflict(version)` and `App._delete_agent`.
- Produces:
  - `avatars.MAX_BYTES = 512 * 1024`, `avatars.MAX_SIDE = 1024`, `avatars.MAX_BODY`, and `class avatars.AvatarError(ValueError)`.
  - `avatars.decode(payload: dict) -> bytes`. Reads `payload["data"]`, base64 with an optional `data:image/...;base64,` prefix.
  - `avatars.image_info(data: bytes) -> tuple[str, int, int]`, returning (`"webp"` or `"png"`, width, height).
  - `avatars.store(directory, agent_id, data) -> str` (the file name).
  - `avatars.prune(directory, keep: set[str]) -> None`.
  - `avatars.read(directory, name) -> tuple[bytes, str] | None`.
  - `App(..., avatars_dir=None)`.
  - Routes:
    - `POST /api/agents/<id>/avatar` with body `{"data": "<base64>"}` → 200 `{"avatar": "<file>", "version": n}`, 400 `{"error", "field": "avatar"}`, 404 or 409.
    - `GET /avatars/<file>` (no login) → 200 with the image, or 404.
  - `server.request_limit(method, path) -> int` and `server.body_length(headers, limit=MAX_BODY)`.

- [ ] **Step 1: Write the failing tests**

Create `OpenHands/devhost/test_messenger_avatars.py`:

```python
"""Avatars: header checks, storage, pruning, the upload route and strict serving."""

from __future__ import annotations

import base64
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from fleet import broker_client
from fleet import settings as fleet_settings
from messenger import agents, avatars, config, server
from messenger.store import Store
from settings_fixture import write_settings


def png(width=256, height=256, pad=0):
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height)
            + b"\x08\x06\x00\x00\x00" + b"\x00" * 4 + b"\x00" * pad)


def webp_vp8x(width=256, height=256):
    return (b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8X" + struct.pack("<I", 10) + b"\x00" * 4
            + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little"))


def webp_vp8(width=256, height=256):
    return (b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8 " + struct.pack("<I", 10) + b"\x00\x00\x00"
            + b"\x9d\x01\x2a" + struct.pack("<HH", width, height))


def webp_vp8l(width=256, height=256):
    data = (b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8L" + struct.pack("<I", 5) + b"\x2f"
            + struct.pack("<I", (width - 1) | ((height - 1) << 14)))
    return data + b"\x00" * (30 - len(data))


def b64(data):
    return base64.b64encode(data).decode()


class ImageInfoTests(unittest.TestCase):
    def test_png_and_every_webp_header_report_their_size(self):
        self.assertEqual(avatars.image_info(png(256, 128)), ("png", 256, 128))
        self.assertEqual(avatars.image_info(webp_vp8x(1024, 1)), ("webp", 1024, 1))
        self.assertEqual(avatars.image_info(webp_vp8(300, 200)), ("webp", 300, 200))
        self.assertEqual(avatars.image_info(webp_vp8l(17, 900)), ("webp", 17, 900))

    def test_other_formats_and_bad_headers_are_refused(self):
        for data in (b"GIF89a" + b"\x00" * 30, b"\xff\xd8\xff\xe0" + b"\x00" * 30, b"<svg xmlns='x'/>",
                     png()[:20], webp_vp8x()[:25], webp_vp8(0, 10), webp_vp8(10, 10)[:23] + b"xxx" + b"\x00" * 4,
                     b"RIFF" + b"\x00" * 4 + b"WEBP" + b"VP9 " + b"\x00" * 14, b""):
            with self.subTest(data=data[:16]), self.assertRaises(avatars.AvatarError):
                avatars.image_info(data)

    def test_more_than_1024_on_a_side_is_refused(self):
        for data in (png(1025, 10), webp_vp8x(10, 1025), webp_vp8(2000, 10), webp_vp8l(1025, 1)):
            with self.subTest(data=data[:16]), self.assertRaises(avatars.AvatarError):
                avatars.image_info(data)

    def test_decode_accepts_a_data_url_and_refuses_junk_and_oversize(self):
        self.assertEqual(avatars.decode({"data": "data:image/png;base64," + b64(png())}), png())
        for payload in ({"data": "%%%"}, {"data": ""}, {}, {"data": 7}, None,
                        {"data": b64(b"\x00" * (avatars.MAX_BYTES + 1))}):
            with self.subTest(payload=str(payload)[:40]), self.assertRaises(avatars.AvatarError):
                avatars.decode(payload)


class AvatarRouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.path = root / "fleet-settings.json"
        self.avatars = root / "avatars"
        self.avatars.mkdir()
        (self.avatars / "local-3f9a1c0b2d4e.webp").write_bytes(webp_vp8x())
        (self.avatars / "README").write_text("not an avatar")
        env = patch.dict(os.environ, {"FLEET_SETTINGS": str(self.path), "FLEET_AVATARS_DIR": str(self.avatars),
                                      "FLEET_VIEW_REGISTRY": str(root / "view" / "registry.json")})
        env.start()
        self.addCleanup(env.stop)
        no_broker = patch.object(broker_client, "SOCKET", root / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        write_settings(self.path)
        cfg = config.Config((), ("o/r",), config.hash_password("pw"), 2)
        self.app = server.App(agents.LiveConfig(cfg, self.path), Store(root / "m.db"), MagicMock(),
                              wake=threading.Event(), ui_dir=None, settings_path=self.path,
                              avatars_dir=self.avatars)
        _, headers, _ = self.app.handle("POST", "/login", {"Content-Type": "application/json"},
                                        json.dumps({"password": "pw"}).encode())
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def upload(self, agent_id, data):
        status, _, body = self.app.handle("POST", f"/api/agents/{agent_id}/avatar",
                                          {"Content-Type": "application/json", "Cookie": self.cookie},
                                          json.dumps({"data": b64(data)}).encode())
        return status, json.loads(body)

    def test_an_upload_stores_the_picture_points_the_agent_at_it_and_prunes_the_old_one(self):
        status, body = self.upload("local", png())
        self.assertEqual(status, 200)
        self.assertRegex(body["avatar"], r"^local-[0-9a-f]{12}\.png$")
        self.assertEqual(body["version"], 2)
        stored = self.avatars / body["avatar"]
        self.assertEqual((stored.read_bytes(), stored.stat().st_mode & 0o777), (png(), 0o644))
        self.assertEqual(fleet_settings.current(self.path).agent("local").avatar, body["avatar"])
        self.assertFalse((self.avatars / "local-3f9a1c0b2d4e.webp").exists())
        self.assertTrue((self.avatars / "README").exists())

    def test_a_bad_picture_changes_nothing(self):
        before = self.path.read_text()
        status, body = self.upload("local", b"GIF89a" + b"\x00" * 40)
        self.assertEqual((status, body["field"]), (400, "avatar"))
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(sorted(p.name for p in self.avatars.iterdir()), ["README", "local-3f9a1c0b2d4e.webp"])
        self.assertEqual(self.upload("nobody", png())[0], 404)

    def test_a_png_fallback_above_the_64_kb_body_cap_is_accepted_up_to_512_kb(self):
        big = png(pad=300 * 1024)
        body = json.dumps({"data": b64(big)}).encode()
        self.assertGreater(len(body), server.MAX_BODY)
        limit = server.request_limit("POST", "/api/agents/local/avatar")
        self.assertEqual(server.body_length({"Content-Length": str(len(body))}, limit), len(body))
        self.assertEqual(self.upload("local", big)[0], 200)
        for method, path in (("POST", "/api/contacts/local/threads"), ("PUT", "/api/settings"),
                             ("GET", "/api/agents/local/avatar")):
            with self.subTest(path=path), self.assertRaises(server.RequestError) as caught:
                server.body_length({"Content-Length": str(len(body))}, server.request_limit(method, path))
            self.assertEqual(caught.exception.status, 413)
        too_big = (avatars.MAX_BYTES * 4) // 3 + 2048
        with self.assertRaises(server.RequestError):
            server.body_length({"Content-Length": str(too_big)}, limit)

    def test_avatars_are_served_strictly_and_cached_forever(self):
        name = self.upload("local", png())[1]["avatar"]
        status, headers, body = self.app.handle("GET", f"/avatars/{name}", {}, b"")
        self.assertEqual((status, body), (200, png()))
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        (self.avatars / "local-000000000000.png").symlink_to(self.path)
        for path in ("/avatars/README", "/avatars/../fleet-settings.json", "/avatars/%2e%2e%2ffleet-settings.json",
                     "/avatars/local-000000000000.png", "/avatars/local-ffffffffffff.webp", "/avatars/"):
            with self.subTest(path=path):
                self.assertEqual(self.app.handle("GET", path, {}, b"")[0], 404)

    def test_deleting_an_agent_removes_its_picture(self):
        name = self.upload("claude", png(64, 64))[1]["avatar"]
        status, _, _ = self.app.handle("DELETE", "/api/agents/claude",
                                       {"Content-Type": "application/json", "Cookie": self.cookie}, b"")
        self.assertEqual(status, 204)
        self.assertFalse((self.avatars / name).exists())
        self.assertTrue((self.avatars / "local-3f9a1c0b2d4e.webp").exists())


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_avatars -v`
Expected: FAIL with `ImportError: cannot import name 'avatars' from 'messenger'`

- [ ] **Step 3: Write minimal implementation**

Create `OpenHands/devhost/messenger/avatars.py`:

```python
"""Agent pictures: WebP or PNG only, checked by their own headers, stored by content hash.

The browser crops and encodes 256x256 WebP (PNG where WebP encoding is
missing). The server trusts none of that: it checks the magic bytes, parses
the image header for the size, and caps the decoded bytes.
"""

from __future__ import annotations

import base64
import binascii
import struct
from pathlib import Path

from fleet import settings as fleet_settings

MAX_BYTES = 512 * 1024
MAX_SIDE = 1024
# The upload is base64 in JSON: 4/3 of the picture plus room for the wrapper.
MAX_BODY = (MAX_BYTES * 4) // 3 + 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
TYPES = {"webp": "image/webp", "png": "image/png"}


class AvatarError(ValueError):
    pass


def decode(payload) -> bytes:
    """The picture bytes in an upload body {"data": "<base64>"} (a data: URL prefix is allowed)."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, str) or not data:
        raise AvatarError("data must be a base64 picture")
    if data.startswith("data:"):
        data = data.partition(",")[2]
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise AvatarError("data is not valid base64") from None
    if not raw:
        raise AvatarError("the picture is empty")
    if len(raw) > MAX_BYTES:
        raise AvatarError("the picture is larger than 512 KB")
    return raw


def _webp_size(data):
    chunk = data[12:16]
    if chunk == b"VP8X":
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    if chunk == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            raise AvatarError("not a valid WebP picture")
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L":
        if data[20] != 0x2F:
            raise AvatarError("not a valid WebP picture")
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    raise AvatarError("not a valid WebP picture")


def image_info(data) -> tuple[str, int, int]:
    """(kind, width, height) from the picture's own header; AvatarError for anything else."""
    if data[:8] == PNG_MAGIC and len(data) >= 24 and data[12:16] == b"IHDR":
        kind, (width, height) = "png", struct.unpack(">II", data[16:24])
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind, (width, height) = "webp", _webp_size(data)
    else:
        raise AvatarError("only WebP or PNG pictures are accepted")
    if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
        raise AvatarError(f"the picture must be at most {MAX_SIDE}x{MAX_SIDE}")
    return kind, width, height


def store(directory, agent_id, data) -> str:
    """Check and write one picture; return its file name (<id>-<hash>.<kind>)."""
    kind, _, _ = image_info(data)
    name = fleet_settings.avatar_name(agent_id, data, kind)
    fleet_settings.write_avatar(directory, name, data)
    return name


def prune(directory, keep) -> None:
    """Remove avatar files no agent references; anything not named like an avatar is left alone."""
    try:
        entries = list(Path(directory).iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        if fleet_settings.AVATAR.fullmatch(path.name) and path.name not in keep:
            path.unlink(missing_ok=True)


def read(directory, name):
    """(bytes, content type) of one stored picture, or None for any name that is not one."""
    if not fleet_settings.AVATAR.fullmatch(name):
        return None
    path = Path(directory) / name
    if path.is_symlink() or not path.is_file():
        return None
    return path.read_bytes(), TYPES[name.rsplit(".", 1)[1]]
```

In `OpenHands/devhost/messenger/server.py`:

Add `avatars` to `from messenger import ...`.

Replace `body_length` and add `request_limit` below it:

```python
def body_length(headers, limit=MAX_BODY):
    """Validated Content-Length (0 when absent); raises RequestError(400/413)."""
    raw = headers.get("Content-Length")
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        length = int(str(raw).strip())
    except ValueError:
        raise RequestError(400, "invalid Content-Length") from None
    if length < 0:
        raise RequestError(400, "invalid Content-Length")
    if length > limit:
        raise RequestError(413, "request body too large")
    return length


AVATAR_UPLOAD = re.compile(r"/api/agents/[a-z][a-z0-9-]{0,31}/avatar")


def request_limit(method, path):
    """The body cap for one request: the avatar upload's is larger; every other route keeps MAX_BODY."""
    if method == "POST" and AVATAR_UPLOAD.fullmatch(urlsplit(path).path):
        return avatars.MAX_BODY
    return MAX_BODY
```

`AVATAR_UPLOAD` and `request_limit` use `re`, `urlsplit` and `avatars`, which are all imported at the top of `server.py`.

In `App.__init__`, add the keyword `avatars_dir=None` after `model_list=None`, and add to the body:

```python
        self.avatars_dir = Path(avatars_dir) if avatars_dir else fleet_settings.avatars_dir()
        self.avatar_lock = threading.Lock()  # store, save and prune as one step
```

In `handle`, directly before `if not url.path.startswith("/api/"):`, add:

```python
        if method == "GET" and url.path.startswith("/avatars/"):
            return self._avatar_file(url.path[len("/avatars/"):])
```

and add to the `routes` list:

```python
            ("POST", r"/api/agents/([a-z][a-z0-9-]{0,31})/avatar", self._avatar),
```

Add these methods after `_models`:

```python
    def _prune_avatars(self):
        keep = {agent.avatar for agent in fleet_settings.current(self.settings_path).agents if agent.avatar}
        avatars.prune(self.avatars_dir, keep)

    def _avatar(self, agent_id, payload=None, query=None):
        current = fleet_settings.current(self.settings_path)
        if current.agent(agent_id) is None:
            return self._json(404, {"error": "no such agent"})
        try:
            data = avatars.decode(payload)
        except avatars.AvatarError as exc:
            return self._json(400, {"error": str(exc), "field": "avatar"})
        with self.avatar_lock:
            try:
                name = avatars.store(self.avatars_dir, agent_id, data)
                raw = current.to_json()
                for item in raw["agents"]:
                    if item["id"] == agent_id:
                        item["avatar"] = name
                saved = fleet_settings.save(raw, current.version, self.settings_path)
            except avatars.AvatarError as exc:
                return self._json(400, {"error": str(exc), "field": "avatar"})
            except fleet_settings.SettingsConflict as exc:
                return self._conflict(exc.current_version)
            finally:
                self._prune_avatars()  # the old picture, or this one when the save failed
        return self._json(200, {"avatar": name, "version": saved.version})

    def _avatar_file(self, name):
        found = avatars.read(self.avatars_dir, name)
        if found is None:
            return 404, {"Content-Type": "text/plain"}, b"no such picture"
        data, kind = found
        return 200, {"Content-Type": kind, "Cache-Control": "public, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, data
```

In `_delete_agent`, replace the final `self.wake.set()` / `return 204, ...` lines with:

```python
        with self.avatar_lock:
            self._prune_avatars()
        self.wake.set()
        return 204, {"Content-Type": "application/json"}, b""
```

In `serve`'s `_respond`, change the body read to use the per-route cap:

```python
                body = self.rfile.read(body_length(self.headers, request_limit(method, self.path)) or 0)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_avatars test_messenger_settings_api test_messenger_server -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger/avatars.py OpenHands/devhost/messenger/server.py OpenHands/devhost/test_messenger_avatars.py
git commit -m "feat(messenger): validated avatar uploads served from the avatars directory"
```

---

### Task 9: The UI renders agents from the settings

**Files:**
- Modify: `OpenHands/devhost/messenger-ui/scripts/playwright-backend.py:5,16-21,145-147,224-235`
- Modify: `OpenHands/devhost/messenger-ui/src/api.ts:1-9` (`Contact`, `Thread`)
- Modify: `OpenHands/devhost/messenger-ui/src/AgentIdentity.tsx` (whole file)
- Modify: `OpenHands/devhost/messenger-ui/src/Contacts.tsx:21-24`
- Modify: `OpenHands/devhost/messenger-ui/src/Threads.tsx:50-51`
- Modify: `OpenHands/devhost/messenger-ui/src/ThreadView.tsx:278`
- Test: `OpenHands/devhost/messenger-ui/tests/messenger.spec.ts`

**Interfaces:**
- Consumes:
  - Task 7: `GET /api/contacts` items `{id, name, tier, provider, modes, handle, avatar, engine}`, with `avatar` a URL or `""`.
  - Task 5: thread JSON `model`.
  - Task 2: migration copies `<ui>/avatars/<persona>.webp` to `FLEET_AVATARS_DIR`.
- Produces:
  - TypeScript `Contact = { id; name; tier; provider; modes; handle?: string; avatar?: string; engine?: string }`.
  - `Thread.model?: string`.
  - `agentIdentity(contact)` reads `name`, `handle` and `avatar` from the contact, with no hard-coded personas.
  - Header element `data-testid="thread-model"`.
  - The Playwright backend migrates four agents (Forge, Clio, Vector, Nova) into an isolated settings file and avatars directory on every run.

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/messenger-ui/tests/messenger.spec.ts`, change line 9 from

```ts
  await expect(page.getByRole("button", { name: /Local/ })).toBeVisible();
```

to

```ts
  await expect(page.getByRole("button", { name: /Forge/ })).toBeVisible();
```

Replace the whole test `"each agent has a distinct displayed name and avatar"` (lines 25-43) with:

```ts
test("each agent shows its settings name, handle, engine and avatar", async ({ page }) => {
  await signIn(page);
  for (const [name, id] of [["Forge", "local"], ["Clio", "claude"], ["Vector", "codex"], ["Nova", "frontier"]]) {
    const avatar = page.getByRole("navigation", { name: "Agents" }).getByRole("img", { name: `${name} avatar` });
    await expect(avatar).toBeVisible();
    await expect(avatar).toHaveAttribute("src", new RegExp(`^/avatars/${id}-[0-9a-f]{12}\\.webp$`));
    await expect(avatar).toHaveJSProperty("naturalWidth", 256);
  }
  const forge = page.getByRole("navigation", { name: "Agents" }).getByRole("button", { name: /Forge/ });
  await expect(forge).toContainText("@forge · OpenCode · local · nemotron-lightning:128k");
  await expect(page.getByRole("heading", { name: "Forge" })).toBeVisible();
  await expect(page.getByText("@forge · OpenCode · local · nemotron-lightning:128k").last()).toBeVisible();
});

test("an agent without a picture shows its initial", async ({ page }) => {
  await signIn(page);
  await page.route("**/api/contacts", (route) => route.fulfill({ json: [
    { id: "anvil", name: "Anvil", tier: "local", provider: null, modes: ["direct"], handle: "anvil", avatar: "",
      engine: "OpenCode · local · qwen3-coder:30b" },
  ] }));
  await page.reload();
  const avatar = page.getByRole("navigation", { name: "Agents" }).getByRole("img", { name: "Anvil avatar" });
  await expect(avatar).toHaveText("A");
});
```

Append to the end of `OpenHands/devhost/messenger-ui/tests/messenger.spec.ts`:

```ts
test("a thread header names the model its attempt runs", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: /Beaded progress task/ }).click();
  await expect(page.getByTestId("thread-model")).toHaveText(/seeded-model:7b/);
});
```

`signIn` waits for a "Forge avatar" image, which only appears once the contacts come from the settings, so every test also proves the migration ran.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost/messenger-ui && npm run build && MESSENGER_UI_TEST_PORT=8991 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/fm-settings npx playwright test tests/messenger.spec.ts`
Expected: FAIL. The new identity test fails because the `src` is `/avatars/forge.webp` (hard-coded) rather than the settings file name, and only Forge is listed. The thread-model test fails because no element has `data-testid="thread-model"`.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/messenger-ui/scripts/playwright-backend.py`:

Change line 5 to `import json, os, shutil, socket, sys`.

Replace the `messenger.json` write with:

```python
(root / "messenger.json").write_text(json.dumps({
    "contacts": [
        {"id": "local", "name": "Local", "tier": "local", "provider": None, "modes": ["tickets", "direct"]},
        {"id": "claude", "name": "Claude", "tier": "frontier", "provider": "claude", "modes": ["direct"]},
        {"id": "codex", "name": "Codex", "tier": "frontier", "provider": "codex", "modes": ["direct"]},
        {"id": "frontier", "name": "Frontier", "tier": "frontier", "provider": None, "modes": ["tickets", "direct"]},
    ],
    "repos": ["yalt/agent-integration-lab"],
    "max_direct_workers": 1,
    "password_scrypt": config.hash_password("pw"),
}))
# Fleet settings: migrated afresh from messenger.json on every run (portraits copied
# from dist/avatars), with today's default models whatever the developer's env says.
settings_file = root / "fleet-settings.json"
for stale in (settings_file, settings_file.with_name(settings_file.name + ".last-good")):
    stale.unlink(missing_ok=True)
shutil.rmtree(root / "avatars", ignore_errors=True)
for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_OPENCODE_BASE_URL", "FLEET_USAGE_THRESHOLD"):
    os.environ.pop(name, None)
```

Replace the `beaded_attempt = ...` lines with:

```python
beaded_attempt = store.new_attempt(beaded, f"direct/{beaded}", str(root / "ws" / "beaded"), "local",
                                   bead_seq=2, runtime="claude-code", model="seeded-model:7b")
```

Add two entries to the final `os.environ.update({...})`:

```python
    "FLEET_SETTINGS": str(settings_file),
    "FLEET_AVATARS_DIR": str(root / "avatars"),
```

In `OpenHands/devhost/messenger-ui/src/api.ts`, replace the `Contact` type with:

```ts
/** An agent from the fleet settings. handle, avatar (a URL or "") and engine (a short label) come from the server. */
export type Contact = {
  id: string; name: string; tier: string; provider: string | null; modes: string[];
  handle?: string; avatar?: string; engine?: string;
};
```

and add to the `Thread` type, after `live_usage?: LiveUsage | null;`:

```ts
  /** The model the current attempt launched with; "" before the first launch. */
  model?: string;
```

Replace `OpenHands/devhost/messenger-ui/src/AgentIdentity.tsx` with:

```tsx
import { Contact } from "./api";

type Identified = Pick<Contact, "id" | "name"> & Partial<Pick<Contact, "handle" | "avatar">>;

/** The name, @handle and picture the fleet settings give an agent. A bare id has no picture. */
export function agentIdentity(contact: Identified | string) {
  if (typeof contact === "string") return { name: contact, handle: `@${contact}`, avatar: "" };
  return { name: contact.name, handle: `@${contact.handle || contact.id}`, avatar: contact.avatar ?? "" };
}

export function AgentAvatar({ contact, size = 44 }: { contact: Identified | string; size?: number }) {
  const identity = agentIdentity(contact);
  const className = "shrink-0 rounded-2xl object-cover ring-1 ring-white/10";
  return identity.avatar
    ? <img src={identity.avatar} alt={`${identity.name} avatar`} width={size} height={size} className={className} />
    : <span role="img" aria-label={`${identity.name} avatar`} style={{ width: size, height: size }}
        className={`${className} flex items-center justify-center bg-slate-700 text-sm font-semibold text-white`}>{identity.name.slice(0, 1)}</span>;
}
```

In `OpenHands/devhost/messenger-ui/src/Contacts.tsx`, change the sub-line

```tsx
            <span className="block truncate text-xs text-slate-400">{identity.handle} · {c.name}</span>
```

to

```tsx
            <span className="block truncate text-xs text-slate-400">{identity.handle} · {c.engine || c.provider || c.tier}</span>
```

In `OpenHands/devhost/messenger-ui/src/Threads.tsx`, change line 51

```tsx
          <p className="mt-1 text-xs text-slate-400">{contact.name} · {contact.provider ?? contact.tier}</p></div>
```

to

```tsx
          <p className="mt-1 text-xs text-slate-400">{identity.handle} · {contact.engine || contact.provider || contact.tier}</p></div>
```

In `OpenHands/devhost/messenger-ui/src/ThreadView.tsx`, change line 278

```tsx
          <div className="mt-1 truncate text-xs text-slate-400">{thread.repo || "New repository"}{thread.repo_created && thread.repo ? " · new" : ""}</div>
```

to

```tsx
          <div className="mt-1 truncate text-xs text-slate-400">{thread.repo || "New repository"}{thread.repo_created && thread.repo ? " · new" : ""}
            {thread.model ? <span data-testid="thread-model"> · {thread.model}</span> : null}</div>
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost/messenger-ui && npm run build && MESSENGER_UI_TEST_PORT=8991 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/fm-settings npx playwright test`
Expected: PASS (every spec file, including `long-thread.spec.ts` and `subagent.spec.ts`)

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger-ui/scripts/playwright-backend.py OpenHands/devhost/messenger-ui/src/api.ts OpenHands/devhost/messenger-ui/src/AgentIdentity.tsx OpenHands/devhost/messenger-ui/src/Contacts.tsx OpenHands/devhost/messenger-ui/src/Threads.tsx OpenHands/devhost/messenger-ui/src/ThreadView.tsx OpenHands/devhost/messenger-ui/tests/messenger.spec.ts
git commit -m "feat(messenger-ui): show agent names, handles, pictures and models from the settings"
```

---

### Task 10: The settings page

**Files:**
- Create: `OpenHands/devhost/messenger-ui/src/Settings.tsx`
- Modify: `OpenHands/devhost/messenger-ui/src/api.ts` (`call`, new types, `ApiError`, five `api` methods)
- Modify: `OpenHands/devhost/messenger-ui/src/Contacts.tsx` (gear button, `onSettings` prop)
- Modify: `OpenHands/devhost/messenger-ui/src/App.tsx` (`/settings` route)
- Test: `OpenHands/devhost/messenger-ui/tests/settings.spec.ts` (new)

**Interfaces:**
- Consumes:
  - Task 7: `GET/PUT /api/settings` (400 `{error, field}`, 409 `{error, version}`), `DELETE /api/agents/<id>` and `GET /api/models`.
  - Task 8: `POST /api/agents/<id>/avatar` → `{avatar, version}`.
  - Task 9: `Contact.handle`, `.avatar` and `.engine`, and `AgentAvatar`.
- Produces:
  - TypeScript types `EngineSettings`, `AgentSettings`, `FleetLimits`, `FleetSettings`, `ModelsReply` and `AvatarReply`.
  - `class ApiError extends Error { status; field; version }`, thrown by `call` for every non-2xx except 401.
  - `api.settings()`, `api.saveSettings(settings)`, `api.deleteAgent(id)`, `api.models()` and `api.uploadAvatar(id, dataUrl)`.
  - `Settings({ onBack, onSaved, onAuthLost })`.
  - `Contacts({ ..., onSettings? })`.
  - App path `/settings`.

- [ ] **Step 1: Write the failing test**

Create `OpenHands/devhost/messenger-ui/tests/settings.spec.ts`:

```ts
import { expect, test, type Page } from "@playwright/test";

// One agent, Anvil, carries this file from creation to archive, so the tests run in order.
// Other spec files share the backend and never touch Anvil.
test.describe.configure({ mode: "serial" });

const PNG_1x1 = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lAAAAABJRU5ErkJggg==", "base64");

async function openSettings(page: Page) {
  await page.goto("/");
  await page.getByLabel("Password").fill("pw");
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await expect(page).toHaveURL(/\/settings$/);
  await expect(page.getByRole("heading", { name: "Fleet settings" })).toBeVisible();
}

async function editAnvil(page: Page) {
  await openSettings(page);
  await page.getByRole("main").getByRole("button", { name: /Anvil/ }).click();
}

const nav = (page: Page) => page.getByRole("navigation", { name: "Agents" });

test("add an agent with its own model and give it a task", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("button", { name: "Add agent" }).click();
  await page.getByLabel("Name").fill("Anvil");
  await page.getByLabel("Handle").fill("anvil");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await page.getByLabel("Model", { exact: true }).fill("qwen3-coder:30b");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil");
  const anvil = nav(page).getByRole("button", { name: /Anvil/ });
  await expect(anvil).toContainText("@anvil · OpenCode · local · qwen3-coder:30b");
  await anvil.click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Anvil" })).toBeVisible();
  await page.getByRole("button", { name: "New task" }).click();
  await page.getByLabel("Repository").fill("yalt/agent-integration-lab");
  await page.getByLabel("Instruction").fill("Anvil's first task");
  await page.getByRole("button", { name: "Start task" }).click();
  await expect(page.getByTestId("state")).toHaveText(/queued|starting|running/);
});

test("rename an agent and the agent list follows", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Name").fill("Anvil Prime");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(nav(page).getByRole("button", { name: /Anvil Prime/ })).toBeVisible();
});

test("upload a picture, cropped to a 256 pixel square", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Picture").setInputFiles({ name: "anvil.png", mimeType: "image/png", buffer: PNG_1x1 });
  await expect(page.getByRole("img", { name: "Picture preview" })).toBeVisible();
  await page.getByRole("button", { name: "Use picture" }).click();
  await expect(page.getByRole("status")).toHaveText("Picture updated");
  const avatar = nav(page).getByRole("img", { name: "Anvil Prime avatar" });
  await expect(avatar).toHaveAttribute("src", /^\/avatars\/anvil-[0-9a-f]{12}\.(webp|png)$/);
  await expect(avatar).toHaveJSProperty("naturalWidth", 256);
});

test("a refused field shows its error beside the field", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Handle").fill("forge");
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByTestId("error-handle")).toHaveText("@forge is taken by Forge");
  await page.getByRole("tab", { name: "Fleet" }).click();
  await page.getByLabel("Direct worker limit").fill("0");
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByTestId("error-max_direct_workers")).toHaveText("must be an integer 1-16");
});

test("a save after another change elsewhere asks for a reload", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Name").fill("Anvil X");
  await page.evaluate(async () => {
    const current = await (await fetch("/api/settings")).json();
    await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
                                   body: JSON.stringify(current) });
  });
  await page.getByRole("button", { name: "Save agent" }).click();
  await expect(page.getByRole("alert")).toContainText("settings changed elsewhere; reload and reapply");
  await page.getByRole("button", { name: "Reload" }).click();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByLabel("Name")).toHaveValue("Anvil Prime");
});

test("archive an agent with threads; delete is refused", async ({ page }) => {
  await editAnvil(page);
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Delete" }).click();
  await expect(page.getByRole("alert")).toContainText("Anvil Prime has threads; archive it instead");
  await page.getByRole("button", { name: "Archive" }).click();
  await expect(page.getByRole("status")).toHaveText("Saved Anvil Prime");
  await expect(nav(page).getByRole("button", { name: /Anvil/ })).toHaveCount(0);
  await expect(page.getByText("Archived (1)")).toBeVisible();
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd OpenHands/devhost/messenger-ui && npm run build && MESSENGER_UI_TEST_PORT=8991 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/fm-settings npx playwright test tests/settings.spec.ts`
Expected: FAIL. The first test times out waiting for `getByRole("button", { name: "Settings", exact: true })`, and the remaining serial tests are skipped.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/messenger-ui/src/api.ts`, add after the `MessageResult` type:

```ts
export type EngineSettings = {
  runtime: "opencode" | "claude-code" | "auto"; provider: "local" | "claude" | "codex" | "frontier";
  model?: string; models?: { claude: string; codex: string };
};
export type AgentSettings = {
  id: string; name: string; handle: string; avatar: string; engine: EngineSettings; modes: string[]; archived: boolean;
};
export type FleetLimits = { max_direct_workers: number; usage_threshold: number; local_endpoint: string };
export type FleetSettings = { version: number; agents: AgentSettings[]; fleet: FleetLimits };
export type ModelsReply = { models: string[]; error: string };
export type AvatarReply = { avatar: string; version: number };

/** A refused request: *field* names the bad value (400), *version* is the file's current one (409). */
export class ApiError extends Error {
  status: number;
  field: string;
  version: number | null;
  constructor(message: string, status: number, field = "", version: number | null = null) {
    super(message);
    this.status = status;
    this.field = field;
    this.version = version;
  }
}
```

Replace `call` with:

```ts
async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...init });
  if (res.status === 401) throw new Error("login");
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new ApiError(body.error ?? `HTTP ${res.status}`, res.status, typeof body.field === "string" ? body.field : "",
      typeof body.version === "number" ? body.version : null);
  }
  return body as T;
}
```

Add to the `api` object, after `retry`:

```ts
  settings: () => call<FleetSettings>("/api/settings"),
  saveSettings: (settings: FleetSettings) =>
    call<FleetSettings>("/api/settings", { method: "PUT", body: JSON.stringify(settings) }),
  deleteAgent: (id: string) => call<Record<string, never>>(`/api/agents/${id}`, { method: "DELETE" }),
  models: () => call<ModelsReply>("/api/models"),
  uploadAvatar: (id: string, data: string) =>
    call<AvatarReply>(`/api/agents/${id}/avatar`, { method: "POST", body: JSON.stringify({ data }) }),
```

Create `OpenHands/devhost/messenger-ui/src/Settings.tsx`:

```tsx
import { ChangeEvent, useEffect, useState } from "react";
import { Archive, ArrowLeft, Plus, Trash2, Upload } from "lucide-react";
import { AgentSettings, ApiError, api, EngineSettings, FleetLimits, FleetSettings, isAuthLost } from "./api";
import { AgentAvatar } from "./AgentIdentity";

const ENGINES = [
  { value: "opencode/local", label: "OpenCode · local" },
  { value: "opencode/codex", label: "OpenCode · codex" },
  { value: "claude-code/claude", label: "Claude Code · claude" },
  { value: "auto/frontier", label: "Auto · frontier" },
];
const RUNTIME_LABELS: Record<string, string> = { opencode: "OpenCode", "claude-code": "Claude Code", auto: "Auto" };
const MODES = [{ value: "direct", label: "Direct tasks" }, { value: "tickets", label: "Tickets" }];
const AGENT_FIELDS = ["name", "handle", "engine", "engine.model", "engine.models.claude", "engine.models.codex",
  "modes", "archived"];
const FLEET_FIELDS = ["fleet.max_direct_workers", "fleet.usage_threshold", "fleet.local_endpoint"];
const CONFLICT = "settings changed elsewhere; reload and reapply";
const AVATAR_SIZE = 256;
const input = "mt-1 w-full rounded-xl border border-white/10 bg-[#0e1422] px-3 py-2 text-sm text-slate-100 outline-none focus:border-violet-300/50";
const label = "block text-xs font-medium text-slate-300";
const button = "inline-flex items-center gap-1.5 rounded-xl border border-white/10 px-3 py-2 text-xs text-slate-200 hover:bg-white/5 disabled:opacity-50";

type FieldError = { field: string; message: string };

const engineKey = (engine: EngineSettings) => `${engine.runtime}/${engine.provider}`;

function engineSummary(engine: EngineSettings) {
  const model = engine.runtime === "auto" ? `${engine.models?.claude ?? ""} / ${engine.models?.codex ?? ""}` : engine.model ?? "";
  return `${RUNTIME_LABELS[engine.runtime] ?? engine.runtime} · ${engine.provider} · ${model}`;
}

function withEngine(current: EngineSettings, key: string): EngineSettings {
  const [runtime, provider] = key.split("/") as [EngineSettings["runtime"], EngineSettings["provider"]];
  if (runtime === "auto") {
    const model = current.model ?? "";
    return { runtime, provider, models: current.models ?? { claude: model, codex: model } };
  }
  return { runtime, provider, model: current.model ?? current.models?.claude ?? "" };
}

const blankAgent = (model: string): AgentSettings => ({
  id: "", name: "", handle: "", avatar: "", engine: { runtime: "opencode", provider: "local", model },
  modes: ["direct"], archived: false,
});

/** The agent as AgentAvatar draws it: a stored picture's URL, or its initial. */
const face = (agent: AgentSettings) => ({
  id: agent.id || "new", name: agent.name || "New agent", handle: agent.handle,
  avatar: agent.avatar ? `/avatars/${agent.avatar}` : "",
});

/** Crop the picture to a centred square at 256x256: WebP, or PNG where the browser cannot encode WebP. */
function cropToAvatar(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      URL.revokeObjectURL(url);
      const side = Math.min(image.naturalWidth, image.naturalHeight);
      const canvas = document.createElement("canvas");
      canvas.width = AVATAR_SIZE;
      canvas.height = AVATAR_SIZE;
      const context = canvas.getContext("2d");
      if (!context || side === 0) { reject(new Error("could not read the picture")); return; }
      context.imageSmoothingQuality = "high";
      context.drawImage(image, (image.naturalWidth - side) / 2, (image.naturalHeight - side) / 2, side, side,
        0, 0, AVATAR_SIZE, AVATAR_SIZE);
      const webp = canvas.toDataURL("image/webp", 0.9);
      resolve(webp.startsWith("data:image/webp") ? webp : canvas.toDataURL("image/png"));
    };
    image.onerror = () => { URL.revokeObjectURL(url); reject(new Error("not a picture this browser can read")); };
    image.src = url;
  });
}

function FieldMessage({ error, field, name }: { error: FieldError | null; field: string; name: string }) {
  if (!error || error.field !== field) return null;
  return <p className="mt-1 text-xs text-rose-300" role="alert" data-testid={`error-${name}`}>{error.message}</p>;
}

export function Settings({ onBack, onSaved, onAuthLost }:
  { onBack: () => void; onSaved: () => void; onAuthLost: () => void }) {
  const [settings, setSettings] = useState<FleetSettings | null>(null);
  const [fleet, setFleet] = useState<FleetLimits | null>(null);
  const [draft, setDraft] = useState<AgentSettings | null>(null);
  const [tab, setTab] = useState<"agents" | "fleet">("agents");
  const [models, setModels] = useState<string[]>([]);
  const [modelError, setModelError] = useState("");
  const [picture, setPicture] = useState("");
  const [error, setError] = useState<FieldError | null>(null);
  const [conflict, setConflict] = useState(false);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  const fail = (err: unknown) => {
    if (isAuthLost(err)) { onAuthLost(); return; }
    if (err instanceof ApiError && err.status === 409 && err.version !== null) { setConflict(true); return; }
    if (err instanceof ApiError) { setError({ field: err.field, message: err.message }); return; }
    setError({ field: "", message: err instanceof Error ? err.message : String(err) });
  };

  const load = (keep: string | null) => {
    api.settings().then((loaded) => {
      setSettings(loaded); setFleet(loaded.fleet); setConflict(false); setError(null); setPicture("");
      setDraft(keep ? loaded.agents.find((a) => a.id === keep) ?? null : null);
    }).catch(fail);
  };

  useEffect(() => {
    load(null);
    api.models().then((reply) => { setModels(reply.models); setModelError(reply.error); }).catch(() => {});
  }, []);

  const begin = () => { setBusy(true); setError(null); setNotice(""); };

  const accept = (saved: FleetSettings, id: string | null, message: string) => {
    setSettings(saved); setFleet(saved.fleet); setNotice(message);
    setDraft(id ? saved.agents.find((a) => a.id === id) ?? null : null);
    onSaved();
  };

  const saveAgent = (agent: AgentSettings) => {
    if (!settings) return;
    begin();
    const exists = agent.id !== "" && settings.agents.some((a) => a.id === agent.id);
    const agents = exists ? settings.agents.map((a) => (a.id === agent.id ? agent : a)) : [...settings.agents, agent];
    api.saveSettings({ ...settings, agents }).then((saved) => {
      // A new agent's id is the server's; it is the active agent with this handle.
      const id = exists ? agent.id : saved.agents.find((a) => !a.archived && a.handle === agent.handle)?.id ?? null;
      accept(saved, id, `Saved ${agent.name.trim()}`);
    }).catch(fail).finally(() => setBusy(false));
  };

  const saveFleet = () => {
    if (!settings || !fleet) return;
    begin();
    api.saveSettings({ ...settings, fleet })
      .then((saved) => accept(saved, draft?.id || null, "Saved fleet settings"))
      .catch(fail).finally(() => setBusy(false));
  };

  const deleteAgent = () => {
    if (!draft || !window.confirm(`Delete ${draft.name}? This cannot be undone.`)) return;
    const name = draft.name;
    begin();
    api.deleteAgent(draft.id).then(() => { load(null); setNotice(`Deleted ${name}`); onSaved(); })
      .catch(fail).finally(() => setBusy(false));
  };

  const choosePicture = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    cropToAvatar(file).then(setPicture).catch((err: Error) => setError({ field: "avatar", message: err.message }));
  };

  const usePicture = () => {
    if (!settings || !draft || !picture) return;
    const id = draft.id;
    begin();
    api.uploadAvatar(id, picture).then((reply) => {
      setSettings({ ...settings, version: reply.version,
        agents: settings.agents.map((a) => (a.id === id ? { ...a, avatar: reply.avatar } : a)) });
      setDraft({ ...draft, avatar: reply.avatar });
      setPicture(""); setNotice("Picture updated"); onSaved();
    }).catch(fail).finally(() => setBusy(false));
  };

  const select = (agent: AgentSettings) => { setDraft(agent); setPicture(""); setError(null); setNotice(""); };

  if (!settings || !fleet) {
    return <main className="flex h-full items-center justify-center bg-[#0c1221] text-sm text-slate-400">
      {error ? <span role="alert" className="text-rose-300">{error.message}</span> : <span role="status">Loading settings…</span>}
    </main>;
  }

  const index = !draft ? -1 : draft.id === "" ? settings.agents.length : settings.agents.findIndex((a) => a.id === draft.id);
  const at = (name: string) => `agents.${index}.${name}`;
  const rendered = tab === "fleet" ? FLEET_FIELDS : draft ? [...AGENT_FIELDS.map(at), "avatar"] : [];
  const placed = error !== null && rendered.includes(error.field);
  const update = (change: Partial<AgentSettings>) => { if (draft) setDraft({ ...draft, ...change }); };
  const toggleMode = (mode: string, on: boolean) => {
    if (draft) update({ modes: MODES.map((m) => m.value).filter((m) => (m === mode ? on : draft.modes.includes(m))) });
  };
  const card = (agent: AgentSettings) =>
    <button key={agent.id} onClick={() => select(agent)} aria-current={draft?.id === agent.id ? "true" : undefined}
      className={`flex w-full items-center gap-3 rounded-2xl px-3 py-2.5 text-left transition ${draft?.id === agent.id ? "bg-violet-300/11 ring-1 ring-violet-300/15" : "hover:bg-white/5"}`}>
      <AgentAvatar contact={face(agent)} size={36} />
      <span className="min-w-0">
        <span className="block truncate text-sm font-semibold text-slate-100">{agent.name}</span>
        <span className="block truncate text-xs text-slate-400">@{agent.handle} · {engineSummary(agent.engine)}</span>
      </span>
    </button>;
  const active = settings.agents.filter((a) => !a.archived);
  // "Add agent" starts from OpenCode + local and the model the local agent runs today.
  const localModel = active.find((a) => a.engine.provider === "local")?.engine.model ?? models[0] ?? "";
  const archived = settings.agents.filter((a) => a.archived);

  return <main className="flex h-full min-h-0 flex-col overflow-y-auto bg-[#0c1221]">
    <header className="flex flex-wrap items-center gap-3 border-b border-white/8 bg-[#111827] px-5 py-4">
      <button onClick={onBack} aria-label="Back to conversations" className="rounded-lg p-2 text-slate-400 hover:bg-white/5"><ArrowLeft size={19} /></button>
      <h1 className="text-lg font-semibold tracking-tight text-white">Fleet settings</h1>
      <div role="tablist" aria-label="Settings sections" className="ml-auto flex gap-1 rounded-xl bg-white/5 p-1">
        {(["agents", "fleet"] as const).map((name) =>
          <button key={name} role="tab" aria-selected={tab === name} onClick={() => { setTab(name); setError(null); setNotice(""); }}
            className={`rounded-lg px-3 py-1.5 text-xs font-medium ${tab === name ? "bg-violet-400 text-slate-950" : "text-slate-300 hover:bg-white/5"}`}>
            {name === "agents" ? "Agents" : "Fleet"}</button>)}
      </div>
    </header>
    {conflict && <div role="alert" className="flex items-center gap-3 border-b border-amber-300/20 bg-amber-300/10 px-5 py-3 text-sm text-amber-200">
      <span className="flex-1">{CONFLICT}</span>
      <button onClick={() => load(draft?.id || null)} className={button}>Reload</button>
    </div>}
    {error && !placed && <div role="alert" className="border-b border-rose-300/20 bg-rose-300/10 px-5 py-3 text-sm text-rose-200">{error.message}</div>}
    {notice && <p role="status" className="px-5 pt-3 text-sm text-emerald-300">{notice}</p>}
    {tab === "agents" ? <div className="grid gap-5 p-5 lg:grid-cols-[18rem_minmax(0,1fr)]">
      <section aria-label="Agent list" className="space-y-1.5">
        {active.map(card)}
        <button onClick={() => select(blankAgent(localModel))} className={`${button} mt-2 w-full justify-center`}><Plus size={15} />Add agent</button>
        {archived.length > 0 && <details className="mt-4">
          <summary className="cursor-pointer px-3 text-xs font-semibold uppercase tracking-[.14em] text-slate-500">Archived ({archived.length})</summary>
          <div className="mt-2 space-y-1.5">{archived.map(card)}</div>
        </details>}
      </section>
      {draft ? <section aria-label="Edit agent" className="max-w-xl space-y-4">
        <div className="flex items-center gap-4">
          <AgentAvatar contact={face(draft)} size={64} />
          {draft.id ? <div className="space-y-2">
            <label htmlFor="agent-picture" className={label}>Picture</label>
            <input id="agent-picture" type="file" accept="image/*" onChange={choosePicture} className="text-xs text-slate-400" />
            {picture && <div className="flex items-center gap-3">
              <img src={picture} alt="Picture preview" width={64} height={64} className="rounded-2xl ring-1 ring-white/10" />
              <button onClick={usePicture} disabled={busy} className={button}><Upload size={14} />Use picture</button>
            </div>}
            <FieldMessage error={error} field="avatar" name="avatar" />
          </div> : <p className="text-xs text-slate-400">Save the agent first, then add its picture.</p>}
        </div>
        <div>
          <label htmlFor="agent-name" className={label}>Name</label>
          <input id="agent-name" className={input} value={draft.name} maxLength={40} onChange={(e) => update({ name: e.target.value })} />
          <FieldMessage error={error} field={at("name")} name="name" />
        </div>
        <div>
          <label htmlFor="agent-handle" className={label}>Handle</label>
          <input id="agent-handle" className={input} value={draft.handle} maxLength={24}
            onChange={(e) => update({ handle: e.target.value.toLowerCase() })} />
          <FieldMessage error={error} field={at("handle")} name="handle" />
        </div>
        <div>
          <label htmlFor="agent-engine" className={label}>Engine</label>
          <select id="agent-engine" className={input} value={engineKey(draft.engine)}
            onChange={(e) => update({ engine: withEngine(draft.engine, e.target.value) })}>
            {ENGINES.map((engine) => <option key={engine.value} value={engine.value}>{engine.label}</option>)}
          </select>
          <FieldMessage error={error} field={at("engine")} name="engine" />
        </div>
        {draft.engine.runtime === "auto" ? (["claude", "codex"] as const).map((provider) => <div key={provider}>
          <label htmlFor={`agent-model-${provider}`} className={label}>{provider === "claude" ? "Claude model" : "Codex model"}</label>
          <input id={`agent-model-${provider}`} className={input} value={draft.engine.models?.[provider] ?? ""}
            onChange={(e) => update({ engine: { ...draft.engine, models: { claude: "", codex: "",
              ...draft.engine.models, [provider]: e.target.value } } })} />
          <FieldMessage error={error} field={at(`engine.models.${provider}`)} name={`model-${provider}`} />
        </div>) : <div>
          <label htmlFor="agent-model" className={label}>Model</label>
          <input id="agent-model" className={input} value={draft.engine.model ?? ""}
            list={draft.engine.provider === "local" ? "local-models" : undefined}
            onChange={(e) => update({ engine: { ...draft.engine, model: e.target.value } })} />
          <datalist id="local-models">{models.map((model) => <option key={model} value={model} />)}</datalist>
          {draft.engine.provider === "local" && modelError && <p className="mt-1 text-xs text-amber-300">{modelError}</p>}
          <FieldMessage error={error} field={at("engine.model")} name="model" />
        </div>}
        <fieldset>
          <legend className={label}>Works on</legend>
          <div className="mt-2 flex gap-4">
            {MODES.map((mode) => <label key={mode.value} className="flex items-center gap-2 text-sm text-slate-200">
              <input type="checkbox" checked={draft.modes.includes(mode.value)} onChange={(e) => toggleMode(mode.value, e.target.checked)} />
              {mode.label}</label>)}
          </div>
          <FieldMessage error={error} field={at("modes")} name="modes" />
          <FieldMessage error={error} field={at("archived")} name="archived" />
        </fieldset>
        <div className="flex flex-wrap gap-2 pt-2">
          <button onClick={() => saveAgent(draft)} disabled={busy}
            className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">Save agent</button>
          {draft.id && <button onClick={() => saveAgent({ ...draft, archived: !draft.archived })} disabled={busy} className={button}>
            <Archive size={14} />{draft.archived ? "Unarchive" : "Archive"}</button>}
          {draft.id && <button onClick={deleteAgent} disabled={busy} className={`${button} text-rose-200`}><Trash2 size={14} />Delete</button>}
        </div>
      </section> : <p className="text-sm text-slate-400">Choose an agent to edit it, or add one.</p>}
    </div> : <section aria-label="Fleet limits" className="max-w-xl space-y-4 p-5">
      <div>
        <label htmlFor="fleet-workers" className={label}>Direct worker limit</label>
        <input id="fleet-workers" type="number" min={1} max={16} className={input} value={fleet.max_direct_workers}
          onChange={(e) => setFleet({ ...fleet, max_direct_workers: Number(e.target.value) })} />
        <FieldMessage error={error} field="fleet.max_direct_workers" name="max_direct_workers" />
      </div>
      <div>
        <label htmlFor="fleet-threshold" className={label}>Usage threshold (%)</label>
        <input id="fleet-threshold" type="number" min={1} max={100} className={input} value={fleet.usage_threshold}
          onChange={(e) => setFleet({ ...fleet, usage_threshold: Number(e.target.value) })} />
        <FieldMessage error={error} field="fleet.usage_threshold" name="usage_threshold" />
      </div>
      <div>
        <label htmlFor="fleet-endpoint" className={label}>Local endpoint</label>
        <input id="fleet-endpoint" className={input} value={fleet.local_endpoint}
          onChange={(e) => setFleet({ ...fleet, local_endpoint: e.target.value })} />
        <FieldMessage error={error} field="fleet.local_endpoint" name="local_endpoint" />
      </div>
      <button onClick={saveFleet} disabled={busy}
        className="rounded-xl bg-violet-400 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-violet-300 disabled:opacity-50">Save fleet settings</button>
    </section>}
  </main>;
}
```

In `OpenHands/devhost/messenger-ui/src/Contacts.tsx`, add `Settings as SettingsIcon` to a new lucide import, add the `onSettings` prop, and put the gear button at the bottom of the sidebar. Replace the closing hint line

```tsx
    <div className="mt-auto px-3 pt-5 text-xs leading-5 text-slate-500 max-lg:hidden">Choose an agent to view their tasks and conversations.</div>
```

with the hint (its `mt-auto` keeps everything below it at the bottom) followed by the gear button. The new imports and signature:

```tsx
import { ReactNode } from "react";
import { Settings as SettingsIcon } from "lucide-react";
import { Contact } from "./api";
import { AgentAvatar, agentIdentity } from "./AgentIdentity";

export function Contacts({ contacts, selected, onSelect, alerts, onSettings }:
  { contacts: Contact[]; selected: Contact | null; onSelect: (c: Contact) => void; alerts?: ReactNode;
    onSettings?: () => void }) {
```

The bottom of the sidebar:

```tsx
    <div className="mt-auto px-3 pt-5 text-xs leading-5 text-slate-500 max-lg:hidden">Choose an agent to view their tasks and conversations.</div>
    {onSettings && <button onClick={onSettings} aria-label="Settings" title="Settings"
      className="mt-3 flex items-center gap-2 rounded-xl px-2.5 py-2 text-xs text-slate-400 transition hover:bg-white/5 hover:text-slate-200 max-lg:mt-auto max-lg:justify-center">
      <SettingsIcon size={16} aria-hidden="true" /><span className="max-lg:hidden">Settings</span></button>}
```

In `OpenHands/devhost/messenger-ui/src/App.tsx`, add `import { Settings } from "./Settings";`. Then add after the existing `useState` lines:

```tsx
  const [page, setPage] = useState<"main" | "settings">(window.location.pathname === "/settings" ? "settings" : "main");

  useEffect(() => {
    const onPop = () => setPage(window.location.pathname === "/settings" ? "settings" : "main");
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
```

Add after `openThread`:

```tsx
  const go = (next: "main" | "settings") => {
    if (next !== page) window.history.pushState(null, "", next === "settings" ? "/settings" : "/");
    setPage(next);
  };

  // After a settings save: new names, pictures and agents, keeping the selected agent when it remains.
  const refreshContacts = () => {
    api.contacts().then((list) => {
      setContacts(list);
      setContact((current) => list.find((c) => c.id === current?.id) ?? list[0] ?? null);
    }).catch((err) => { if (isAuthLost(err)) setAuthed(false); });
  };
```

Replace the returned grid's children with:

```tsx
    <Contacts contacts={contacts} selected={page === "settings" ? null : contact}
      onSelect={(c) => { setContact(c); setThread(null); go("main"); }} onSettings={() => go("settings")}
      alerts={<Alerts onOpenThread={(contactId, threadId) => { go("main"); openThread(contactId, threadId); }} onAuthLost={() => setAuthed(false)} />} />
    {page === "settings" ? <div className="col-span-2 min-h-0 min-w-0 max-sm:col-span-1">
      <Settings onBack={() => go("main")} onSaved={refreshContacts} onAuthLost={() => setAuthed(false)} />
    </div> : <>
      {contact && <div className={`min-h-0 ${thread ? "max-sm:hidden" : ""}`}>
        <Threads key={contact.id} contact={contact} selected={thread} onSelect={setThread} onAuthLost={() => setAuthed(false)} />
      </div>}
      {thread ? <div className="min-w-0 max-sm:col-start-2">
        <ThreadView key={thread.id} threadId={thread.id} contact={contact} onBack={() => setThread(null)} onAuthLost={() => setAuthed(false)} />
      </div> : <main className="flex min-w-0 items-center justify-center bg-[#0c1221] max-sm:hidden">
        <div className="max-w-md px-8 text-center">
          <div className="mx-auto mb-7 flex h-20 w-20 items-center justify-center rounded-3xl bg-violet-400/10 text-violet-200 ring-1 ring-violet-300/15"><MessageCircleMore size={35} /></div>
          <h1 className="text-2xl font-semibold tracking-tight text-white">The work, in conversation</h1>
          <p className="mt-3 text-sm leading-7 text-slate-400">Choose a task to see the plan, agent updates, and what happened along the way.</p>
          <div className="mt-7 inline-flex items-center gap-2 rounded-full border border-white/10 bg-white/5 px-4 py-2 text-xs text-slate-400"><Sparkles size={14} /> Your agents are ready when you are</div>
        </div>
      </main>}
    </>}
```

(`Threads` gains `key={contact.id}` so a renamed agent's header re-renders from fresh props, and switching agents never shows the previous agent's list.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost/messenger-ui && npm run build && MESSENGER_UI_TEST_PORT=8991 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/fm-settings npx playwright test`
Expected: PASS (all spec files; `settings.spec.ts` runs its six tests in order)

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger-ui/src/Settings.tsx OpenHands/devhost/messenger-ui/src/api.ts OpenHands/devhost/messenger-ui/src/Contacts.tsx OpenHands/devhost/messenger-ui/src/App.tsx OpenHands/devhost/messenger-ui/tests/settings.spec.ts
git commit -m "feat(messenger-ui): settings page for agents, pictures, models and fleet limits"
```

---

### Task 11: Deploy creates the avatars directory; docs name the settings file

**Files:**
- Modify: `OpenHands/devhost/deploy.sh:199` (the `messenger_state` ssh command)
- Modify: `OpenHands/devhost/docs/job-api.md:34,75,96,242-246`
- Test: `OpenHands/devhost/test_deploy.py` (two tests in `DeployTests`)

**Interfaces:**
- Consumes: Task 2 `avatars_dir()` default `~/agent-fleet/avatars` and `settings_path()` default `~/.config/agent-fleet/fleet-settings.json`; Task 4 `config.load(agent_ids=...)`.
- Produces: `$HOME/agent-fleet/avatars` exists (0755) before `fleet-messenger.service` is enabled. No systemd unit pins a model, endpoint or threshold that the settings own.

- [ ] **Step 1: Write the failing tests**

Add to `DeployTests` in `OpenHands/devhost/test_deploy.py`, after `test_sandboxed_write_paths_exist_before_their_units_start`:

```python
    def test_avatars_directory_exists_before_messenger_is_enabled(self):
        _, log = self.deploy()
        messenger = self.index(log, "install -m 0644 /tmp/fleet-messenger.service")
        line = log[messenger]
        self.assertIn("install -d -m 0755 $HOME/agent-fleet/avatars", line)
        self.assertLess(line.index("agent-fleet/avatars"), line.index("enable fleet-messenger.service"))

    def test_units_leave_models_endpoint_and_threshold_to_the_settings(self):
        for unit in ("fleet-messenger.service", "agent-fleet-scan.service"):
            text = (SRC / unit).read_text()
            for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_OPENCODE_BASE_URL",
                         "FLEET_USAGE_THRESHOLD"):
                self.assertNotIn(name, text, f"{unit} sets {name}; fleet-settings.json owns it")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_deploy.DeployTests.test_avatars_directory_exists_before_messenger_is_enabled test_deploy.DeployTests.test_units_leave_models_endpoint_and_threshold_to_the_settings -v`
Expected: FAIL in `test_avatars_directory_exists_before_messenger_is_enabled` with `AssertionError: 'install -d -m 0755 $HOME/agent-fleet/avatars' not found in ...`. `test_units_leave_models_endpoint_and_threshold_to_the_settings` already passes (the units set none of these today) and stays as a guard.

- [ ] **Step 3: Write minimal implementation**

In `OpenHands/devhost/deploy.sh`, change the `messenger_state` command's first line from

```bash
messenger_state="$(ssh "$HOST" "install -m 0644 /tmp/fleet-messenger.service \$HOME/.config/systemd/user/fleet-messenger.service \
```

to

```bash
messenger_state="$(ssh "$HOST" "install -d -m 0755 \$HOME/agent-fleet/avatars \
  && install -m 0644 /tmp/fleet-messenger.service \$HOME/.config/systemd/user/fleet-messenger.service \
```

and extend the comment above `(cd "$SRC/messenger-ui" && npm ci && npm run build)` with:

```bash
# Agent pictures live in ~/agent-fleet/avatars, outside the UI directory that
# each deploy replaces. On first start Messenger writes
# ~/.config/agent-fleet/fleet-settings.json from messenger.json and the
# bundled portraits; after that the settings page owns agents and models.
```

In `OpenHands/devhost/docs/job-api.md`:

Line 34, replace the `contacts` row with:

```markdown
| `contacts` | Agent ids the client may submit to, from `~/.config/agent-fleet/fleet-settings.json` (the Settings page shows each agent; its id is fixed when the agent is created). Any other id reads as 404. Messenger refuses to start when a client names an id the settings do not have. |
```

Line 75, replace the 403 row with:

```markdown
| 403 | Repo outside `repos`, `new_repo` without `may_create_repo`, an agent that only works tickets, an archived agent, or the bot cannot write to the repo |
```

Line 96, replace the `contact` row with:

```markdown
| `contact` | yes | An agent id in the client's `contacts` that takes direct tasks and is not archived |
```

In `## Deploying`, replace step 4 with:

```markdown
4. Restart `fleet-messenger.service` after editing `messenger.json`. Agents, models, the direct worker limit and the usage threshold live in `fleet-settings.json` and change from the Settings page without a restart; `contacts` and `max_direct_workers` in `messenger.json` are read only once, to write the first `fleet-settings.json`, and are ignored after that.
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_deploy -v && python3 -m unittest discover -p 'test_*.py'`
Expected: PASS (`test_deploy` all OK; the full suite OK with the baseline's 10 skips)

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/deploy.sh OpenHands/devhost/test_deploy.py OpenHands/devhost/docs/job-api.md
git commit -m "chore(deploy): create the avatars directory; document fleet settings for API clients"
```

---

### Task 12: Live devhost verification (run by the controller)

No code. The controller runs this after Tasks 1-11 are merged into the worktree branch, with the full suite and Playwright green. Every step names what to look at and what counts as a pass. A failed step stops the checklist; file a bead with the command and its output.

**Files:**
- None changed. Reads `~/.config/agent-fleet/fleet-settings.json`, `~/agent-fleet/avatars/`, the Messenger journal and the scanner journal on devhost.

**Interfaces:**
- Consumes: everything above, deployed.
- Produces: evidence that the migration reproduced today's configuration and that a model change reaches a live worker.

- [ ] **Step 1: Back up and deploy**

Run:

```bash
ssh devhost 'cp -a ~/.config/agent-fleet/messenger.json ~/.config/agent-fleet/messenger.json.pre-settings; ls ~/.config/agent-fleet/fleet-settings.json 2>&1'
cd OpenHands/devhost && ./deploy.sh
```

Expected: the `ls` reports `No such file or directory` (first migration still ahead). Deploy prints `messenger: enabled` and either `messenger restarted` or a pending-restart notice. If pending, wait until no `fleet-direct-` container runs, then `ssh devhost systemctl --user restart fleet-messenger.service`.

- [ ] **Step 2: The migration matches today's configuration**

Run:

```bash
ssh devhost 'python3 -m json.tool ~/.config/agent-fleet/fleet-settings.json; ls -l ~/agent-fleet/avatars; journalctl --user -u fleet-messenger.service -n 30 --no-pager'
```

Expected:
- `version` is 1. Agents are Forge (`local`, OpenCode · local · `nemotron-lightning:128k` unless the host had `FLEET_OPENCODE_MODEL` set, in which case that value), Clio (`claude`, Claude Code · claude · `opus`), Vector (`codex`, OpenCode · codex), Nova (`frontier`, Auto · frontier). Each one's `modes` equals its contact's `modes` in `messenger.json`, plus `tickets` for any local or frontier ticket agent the migration added.
- `fleet.max_direct_workers` equals `messenger.json`'s value, `fleet.usage_threshold` is 70, `fleet.local_endpoint` is the scanner's current endpoint without a trailing slash.
- `~/agent-fleet/avatars` holds four files named `<id>-<12 hex>.webp`, mode `-rw-r--r--`.
- The journal shows no `messenger: no usable fleet settings` and no traceback.

- [ ] **Step 3: The UI shows the migrated agents**

Open `http://devhost:8800/`, sign in. Expected: the agent list shows Forge, Clio, Vector and Nova with their portraits and sub-lines `@forge · OpenCode · local · nemotron-lightning:128k` and so on. The gear button opens `/settings` with the same four agents.

- [ ] **Step 4: Rename Forge and change its model**

In Settings, choose Forge, set Name to `Forge Test`, Model to `qwen3-coder:30b` (pick it from the suggestion list, which proves `/api/models` reached the local endpoint), and click "Save agent". Expected: status `Saved Forge Test`; the agent list shows `Forge Test` and `@forge · OpenCode · local · qwen3-coder:30b` without a reload; `ssh devhost 'grep -c qwen3-coder ~/.config/agent-fleet/fleet-settings.json; ls ~/.config/agent-fleet/fleet-settings.json.last-good'` prints `1` and the last-good path. No Messenger restart happened (`systemctl --user show fleet-messenger.service -p ActiveEnterTimestamp` unchanged since Step 1).

- [ ] **Step 5: A local direct task runs on the new model**

Choose Forge Test, click "New task", repository `yalt/agent-integration-lab`, instruction `Add a one-line comment to README.md saying this repo is used for fleet tests. Do not change anything else.`, then "Start task". Expected: the thread header shows ` · qwen3-coder:30b` once the attempt launches. Then:

```bash
ssh devhost 'sqlite3 ~/.local/state/fleet-messenger/messenger.db "SELECT thread_id, model, runtime FROM attempts ORDER BY id DESC LIMIT 1"; docker ps --filter name=^fleet-direct- --format "{{.Names}} {{.Command}}"'
```

Expected: the newest attempt's `model` is `qwen3-coder:30b`. While the worker runs, the Headroom/Ollama side shows requests for `qwen3-coder:30b` (`ssh mlbox 'ollama ps'` lists it). Let the task finish or stop it; either way the model is what counts.

- [ ] **Step 6: The scanner reads the settings**

Run:

```bash
ssh devhost 'systemctl --user start agent-fleet-scan.service; journalctl --user -u agent-fleet-scan.service -n 60 --no-pager | grep -E "\[phase\] settings|no settings agent|Traceback"'
```

Expected: one `[phase] settings` line, no `no settings agent takes ... tickets` line (Forge Test still takes local tickets and Nova frontier tickets), no traceback.

- [ ] **Step 7: Restore the names and record the result**

In Settings, set Forge Test back to `Forge` with model `nemotron-lightning:128k` and save. Expected: status `Saved Forge`. Then `bd close` the verification bead (or file one bead per failed step with its command output) and report the attempt id from Step 5 and the scanner journal line from Step 6.
