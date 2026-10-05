# Two Local Engines Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a second local engine, so the new llama.cpp server (`qwen3.6-35b-a3b`) takes the `local` tier and Nemotron through Headroom becomes the opt-in `local-small` tier with its own ticket agent, Pip.

**Architecture:** `fleet/settings.py` gains a fifth provider `local-small`, a `fleet.local_small_endpoint`, new defaults, a first migration that adds Pip, and a one-time upgrade of existing settings files (written back by Messenger, in memory for the scanner). `usage.LOCAL_TIERS` becomes the one list of local providers. Every place that special-cases `local` (launch arguments, the Messenger contact tier, the capacity gate, the service OpenCode runtime, `/api/models`, ticket views) reads that list instead. The scanner gets a three-tier ladder `local-small → local → frontier`, a `tier:local-small` label, and maps that tier to Pip's engine. The settings page gains the small engine, per-provider model lists and the second endpoint field.

**Tech Stack:** Python 3 stdlib (`unittest`, `urllib`, `json`), React 19 + Vite + Tailwind 4, Playwright against the real Python backend.

**Spec:** `docs/superpowers/specs/2026-10-05-local-engines-design.md`

All paths below are relative to the repository root. The code lives in `OpenHands/devhost/`. Test commands:

- One backend module: `cd OpenHands/devhost && python3 -m unittest <module> -v`
- Full backend suite: `cd OpenHands/devhost && python3 -m unittest discover -p 'test_*.py'` (baseline before this plan: `Ran 1067 tests`, `OK (skipped=10)`)
- UI: `cd OpenHands/devhost/messenger-ui && npm run build && rm -rf /tmp/claude-1000/le-ui && MESSENGER_UI_TEST_PORT=8996 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/le-ui npx playwright test` (run `npm ci` first if `node_modules` is missing)

Never push. Commit once per task, as each task's last step shows. End every commit message with the line `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Global Constraints

The spec has no section by this name. These are its binding requirements, quoted from its Decisions and sections 1-3. Two rulings are marked.

- Two fixed local providers, not a list of named endpoints: `local` and `local-small`.
- `PROVIDERS` gains `local-small`. `ENGINES` gains `(opencode, local-small)`.
- `fleet` gains `local_small_endpoint` (same validation as `local_endpoint`, required by `validate`, part of `FLEET_KEYS`).
- `engine_for(agent, provider)` returns `fleet.local_endpoint` for provider `local`, `fleet.local_small_endpoint` for `local-small`, and `""` otherwise.
- Both local providers use the same OpenCode `fleet` provider path in the workers, with today's hard-coded limits (131072 context, 16384 output).
- Every place that treats provider `local` specially (passing `base_url`, model lists, capacity) treats `local-small` the same way.
- `DEFAULT_ENDPOINT` = `http://192.168.1.174:8080/v1`, env override `FLEET_OPENCODE_BASE_URL` (unchanged name).
- `DEFAULT_SMALL_ENDPOINT` = `http://172.17.0.1:8787/v1`, env override `FLEET_OPENCODE_SMALL_BASE_URL`.
- `DEFAULT_LOCAL_MODEL` = `qwen3.6-35b-a3b`, env override `FLEET_OPENCODE_MODEL` (unchanged name).
- `DEFAULT_SMALL_MODEL` = `nemotron-lightning:128k`, env override `FLEET_OPENCODE_SMALL_MODEL`.
- Worker-side env defaults (`opencode_worker.BASE_URL`, `opencode_runtime.base_url`, `MODEL`) follow the new `local` defaults.
- One ticket agent per provider, as today. `local-small` gets its own.
- First migration: Forge and the local ticket agent on `local` with the local default model; plus a ticket agent "Pip" (handle `pip`, provider `local-small`, small default model, modes `["tickets"]`, no avatar).
- Upgrade of an existing file without `fleet.local_small_endpoint`: `local_small_endpoint` := the old `local_endpoint`; `local_endpoint` := the default endpoint; `local` agents on the old default `nemotron-lightning:128k` switch to the local default model, other models stay; Pip is added unless an active agent already holds `local-small` tickets (ruling: handles allow no hyphen, so a taken `pip` gives handle `pip_2`, `pip_3`, ... with id `pip-2`, `pip-3`, ...); written back (version + 1, atomic, `.last-good` refreshed) only with `load(create=True)`; in memory only with `create=False`; runs once.
- Headroom key: unchanged ("8787" substring check). mlbox keeps the key, the new server gets none.
- No per-server worker limit. The global direct-worker limit and the scanner's 2-per-cycle spawn cap still apply.
- Valid tiers `{local-small, local, frontier}`; default ladder `["local-small", "local", "frontier"]`; default tier `local`. A two-tier `.fleet.json` ladder still validates; a `.fleet.json` may set `"tier": "local-small"`.
- `TIER_LABELS` adds `tier:local-small`; legacy `tier:local-coder` still maps to `local`. Attempts key `attempts_local_small`.
- `usage.LOCAL_TIERS` gains `local-small` (never excluded for frontier usage).
- `GET /api/models?provider=local|local-small`: default `local`; any other value is a 400 (ruling: a repeated `provider` is also a 400). Cached per endpoint as today.
- UI copy: engine option "OpenCode · local (small)"; Fleet tab fields "Local endpoint" and "Small local endpoint"; the ticket-tier hint names local (small), local and frontier.
- Out of scope: the planner labelling simple beads `tier:local-small` (follow-up bead, filed in Task 7).

## Review Focus

1. A Settings tab opened before the deploy holds a document with no `fleet.local_small_endpoint` at version N. When it saves after Messenger has upgraded the file to N + 1, the owner must get the 409 "settings changed elsewhere; reload and reapply" banner, never a 400 about a missing key and never an overwrite of the upgrade. Pinned in Task 2 (`test_a_tab_opened_before_the_upgrade_gets_a_conflict`).
2. An old-format file that is also broken elsewhere (for example `usage_threshold: 0`) must not be rewritten by the upgrade. Its old-format `.last-good` copy is upgraded in memory and served, and both files stay byte-for-byte as they were. Pinned in Task 2 (`test_a_broken_old_file_is_left_alone_and_the_old_last_good_copy_upgrades_in_memory`).
3. Pip's ticket workers must show up as Pip's ticket threads in Messenger, not Forge's. The scanner records `tier: "local-small"` in the view registry, and Pip's contact lists exactly that ticket tier. Pinned in Task 4 (`test_a_small_engine_agent_is_its_own_local_tier`) and Task 5 (the `record` assertion in `test_small_tickets_run_pips_engine_on_the_small_endpoint`).
4. A `tier:local-small` bead that was claimed before Pip was archived (repair, CI-fix and conflict launches) must still launch on the runtime defaults and must not crash the scan. Pinned in Task 5 (`test_a_claimed_small_ticket_without_pip_still_launches_on_the_runtime_defaults`).
5. The two model lists must never mix. Each provider's list comes from its own endpoint and is cached per endpoint, and an unreachable small server shows its error only under the small engine. Pinned in Task 4 (`test_models_come_from_each_local_providers_own_endpoint`) and Task 6 (`the small engine fills in the small model and lists its own server's models`).

---

## File Structure

No new files. Modified:

- `OpenHands/devhost/fleet/usage.py`: `LOCAL_TIERS = ("local", "local-small")`, the one list of local providers.
- `OpenHands/devhost/fleet/settings.py`: provider, engine, `Fleet.local_small_endpoint` and `Fleet.endpoint()`, the new defaults, Pip in the first migration, and `needs_upgrade()`/`upgrade()` with `load()` writing the upgrade.
- `OpenHands/devhost/settings_fixture.py`: the sample gains `local_small_endpoint`; a `PIP` agent and `with_pip()`.
- `OpenHands/devhost/fleet/launch.py`: `_engine_args` passes `base_url` for both local providers.
- `OpenHands/devhost/fleet/opencode_worker.py`, `OpenHands/devhost/messenger/opencode_runtime.py`: env-free defaults come from `fleet/settings.py`.
- `OpenHands/devhost/messenger/agents.py`: a `local-small` agent is a contact with tier `local-small`.
- `OpenHands/devhost/messenger/capacity.py`: both local tiers skip the usage gate and keep their provider.
- `OpenHands/devhost/messenger/engine.py`: the service OpenCode runtime and bead planning serve both local tiers.
- `OpenHands/devhost/messenger/server.py`: `GET /api/models?provider=`.
- `OpenHands/devhost/fleet/project.py`: three tiers, three-step default ladder.
- `OpenHands/devhost/agent-fleet-scan.py`: `current_tier`, `TIER_LABELS`, `TICKET_PROVIDERS`, `ticket_engine`, `tiers_without_agent`, `record_view`.
- `OpenHands/devhost/messenger-ui/src/api.ts`, `OpenHands/devhost/messenger-ui/src/Settings.tsx`: the small engine, per-provider model lists, the small endpoint field, the tier hint.
- `OpenHands/devhost/messenger-ui/scripts/playwright-backend.py`: clears the two new env vars.
- Tests: `test_fleet_settings.py`, `test_fleet_usage.py`, `test_fleet_launch.py`, `test_opencode_worker.py`, `test_messenger_opencode_runtime.py`, `test_messenger_agents.py`, `test_messenger_capacity.py`, `test_messenger_engine_launch.py`, `test_messenger_settings_api.py`, `test_fleet_project.py`, `test_fleet_sync.py`, `test_agent_fleet_scan.py`, `messenger-ui/tests/messenger.spec.ts`, `messenger-ui/tests/settings.spec.ts`.
- Docs: `OpenHands/devhost/docs/job-api.md`, `devhost-agents-runbook.md`, `agent-fleet-design.md`.

---

### Task 1: Settings core: the small provider, its endpoint, the new defaults and Pip

**Files:**
- Modify: `OpenHands/devhost/fleet/usage.py:7`
- Modify: `OpenHands/devhost/fleet/settings.py:27-54` (constants), `:116-133` (Fleet, ResolvedEngine), `:152-168` (engine_for), `:285-289` (validate), `:327-336` (defaults), `:402-447` (migrate)
- Modify: `OpenHands/devhost/settings_fixture.py`
- Modify: `OpenHands/devhost/messenger-ui/scripts/playwright-backend.py:33`
- Modify: `OpenHands/devhost/messenger-ui/tests/messenger.spec.ts:34,36`
- Test: `OpenHands/devhost/test_fleet_settings.py`, `OpenHands/devhost/test_fleet_usage.py`, `OpenHands/devhost/test_agent_fleet_scan.py` (`FleetSettingsTests`)

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `fleet.usage.LOCAL_TIERS == ("local", "local-small")`.
  - In `fleet.settings`: `PROVIDERS == ("local", "local-small", "claude", "codex", "frontier")`; `LOCAL_PROVIDERS` (the same tuple object as `usage.LOCAL_TIERS`); `ENGINES[("opencode", "local-small")] == "model"`; `DEFAULT_LOCAL_MODEL = "qwen3.6-35b-a3b"`, `DEFAULT_SMALL_MODEL = "nemotron-lightning:128k"`, `DEFAULT_ENDPOINT = "http://192.168.1.174:8080/v1"`, `DEFAULT_SMALL_ENDPOINT = "http://172.17.0.1:8787/v1"`; `FLEET_KEYS` includes `"local_small_endpoint"`.
  - `Fleet(max_direct_workers, usage_threshold, local_endpoint, local_small_endpoint)` with `.endpoint(provider) -> str` (`""` for non-local providers).
  - `default_models() -> dict` with keys `local`, `local-small`, `claude`, `codex`; `default_small_endpoint() -> str`.
  - `_has_small_ticket_agent(agents: list[dict]) -> bool` and `_small_agent(agents: list[dict], model: str) -> dict` (Pip with a free handle `pip`, `pip_2`, ... and an id from `new_agent_id`). Task 2 reuses both.
  - `settings_fixture.SAMPLE["fleet"]["local_small_endpoint"] == "http://mlbox:8787/v1"`; `settings_fixture.PIP` (agent dict, id `pip`, provider `local-small`, model `nemotron-lightning:128k`, modes `["tickets"]`); `settings_fixture.with_pip(raw=None) -> dict` (appends a copy of PIP to *raw*, default a fresh sample, and returns it).

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/settings_fixture.py`, replace the `"fleet"` entry of `SAMPLE` and add `PIP` and `with_pip` after `sample()`:

```python
    "fleet": {"max_direct_workers": 2, "usage_threshold": 70,
              "local_endpoint": "http://172.17.0.1:8787/v1",
              "local_small_endpoint": "http://mlbox:8787/v1"},
}
```

```python
# The local-small ticket agent the migration and the upgrade add.
PIP = {"id": "pip", "name": "Pip", "handle": "pip", "avatar": "",
       "engine": {"runtime": "opencode", "provider": "local-small", "model": "nemotron-lightning:128k"},
       "modes": ["tickets"], "archived": False}


def with_pip(raw=None):
    """*raw* (default: a fresh sample) with a copy of PIP appended; returns *raw*."""
    raw = sample() if raw is None else raw
    raw["agents"].append(copy.deepcopy(PIP))
    return raw
```

In `OpenHands/devhost/test_fleet_settings.py`, change the fixture import to:

```python
from settings_fixture import sample, with_pip
```

In `ValidationTests.test_every_bad_field_is_named`, add these cases after the three `local_endpoint` cases:

```python
            (lambda r: r["fleet"].pop("local_small_endpoint"), "fleet"),
            (lambda r: r["fleet"].update(local_small_endpoint="ftp://host/v1"), "fleet.local_small_endpoint"),
            (lambda r: r["fleet"].update(local_small_endpoint="http://user@host/v1"), "fleet.local_small_endpoint"),
```

Replace `test_only_the_four_engine_pairs_are_allowed` with:

```python
    def test_only_the_five_engine_pairs_are_allowed(self):
        for runtime, provider in (("opencode", "claude"), ("claude-code", "local"), ("auto", "local"),
                                  ("opencode", "frontier"), ("claude-code", "codex"), ("docker", "local"),
                                  ("claude-code", "local-small"), ("auto", "local-small"),
                                  ("opencode", "local-big"), (["opencode"], "local")):
            raw = sample()
            raw["agents"][0]["engine"] = {"runtime": runtime, "provider": provider, "model": "m"}
            with self.subTest(runtime=runtime, provider=provider):
                self.assertEqual(field_of(raw), "agents.0.engine")
        raw = sample()
        raw["agents"][1]["engine"] = {"runtime": "claude-code", "provider": "claude",
                                      "models": {"claude": "opus", "codex": "x"}}
        self.assertEqual(field_of(raw), "agents.1.engine")
        raw = sample()
        raw["agents"][0]["engine"] = {"runtime": "opencode", "provider": "local-small", "model": "m"}
        self.assertIsNone(field_of(raw))

    def test_local_small_is_a_provider_with_one_ticket_agent(self):
        raw = with_pip()
        self.assertIsNone(field_of(raw))
        raw["agents"].append({**raw["agents"][4], "id": "tiny", "name": "Tiny", "handle": "tiny"})
        self.assertEqual(field_of(raw), "agents.5.modes")
        raw["agents"][5]["modes"] = ["direct"]
        self.assertIsNone(field_of(raw))
```

Replace `test_endpoint_loses_its_trailing_slash` with:

```python
    def test_endpoints_lose_their_trailing_slash(self):
        raw = sample()
        raw["fleet"]["local_endpoint"] = "http://mlbox:11434/v1/"
        raw["fleet"]["local_small_endpoint"] = "http://mlbox:8787/v1/"
        fleet = fleet_settings.validate(raw).fleet
        self.assertEqual((fleet.local_endpoint, fleet.local_small_endpoint),
                         ("http://mlbox:11434/v1", "http://mlbox:8787/v1"))
```

In `EngineTests`, add after `test_pinned_engines_need_no_endpoint`:

```python
    def test_each_local_provider_runs_on_its_own_endpoint(self):
        settings = fleet_settings.validate(with_pip())
        pip = settings.agent("pip")
        self.assertEqual(settings.engine_for(pip), fleet_settings.ResolvedEngine(
            "opencode", "local-small", "nemotron-lightning:128k", "http://mlbox:8787/v1"))
        self.assertEqual(settings.engine_for(pip, "local-small").endpoint, "http://mlbox:8787/v1")
        self.assertEqual(settings.engine_for(settings.agent("local")).endpoint, "http://172.17.0.1:8787/v1")
        with self.assertRaises(ValueError):
            settings.engine_for(pip, "local")
        self.assertEqual(settings.ticket_agent("local-small"), pip)
        self.assertEqual([settings.fleet.endpoint(p) for p in fleet_settings.PROVIDERS],
                         ["http://172.17.0.1:8787/v1", "http://mlbox:8787/v1", "", "", ""])
        self.assertEqual(pip.engine.summary(), "OpenCode · local-small · nemotron-lightning:128k")
        self.assertIs(fleet_settings.LOCAL_PROVIDERS, fleet_settings.usage.LOCAL_TIERS)
```

In `FileTests.setUp`, replace the env-pop loop with:

```python
        for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_OPENCODE_BASE_URL",
                     "FLEET_OPENCODE_SMALL_MODEL", "FLEET_OPENCODE_SMALL_BASE_URL"):
            os.environ.pop(name, None)  # patch.dict restores them
```

Replace `test_migration_keeps_todays_agents_models_and_portraits` and `test_migration_reads_model_env_and_defaults_without_messenger_json` with:

```python
    def test_migration_keeps_todays_agents_and_adds_pip_on_the_small_engine(self):
        settings = fleet_settings.validate(fleet_settings.migrate())
        self.assertEqual(settings.version, 1)
        self.assertEqual([(a.id, a.name, a.handle) for a in settings.agents],
                         [("local", "Forge", "forge"), ("claude", "Clio", "clio"), ("frontier", "Nova", "nova"),
                          ("pip", "Pip", "pip")])
        self.assertEqual(settings.engine_for(settings.agent("local")), fleet_settings.ResolvedEngine(
            "opencode", "local", "qwen3.6-35b-a3b", "http://192.168.1.174:8080/v1"))
        pip = settings.agent("pip")
        self.assertEqual(settings.engine_for(pip), fleet_settings.ResolvedEngine(
            "opencode", "local-small", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1"))
        self.assertEqual((pip.avatar, pip.modes, pip.archived), ("", ("tickets",), False))
        self.assertEqual(settings.ticket_agent("local-small"), pip)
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
        os.environ["FLEET_OPENCODE_SMALL_MODEL"] = "tiny:1b"
        os.environ["FLEET_OPENCODE_SMALL_BASE_URL"] = "http://mlbox:8787/v1/"
        settings = fleet_settings.validate(fleet_settings.migrate(copy_avatars=False))
        self.assertEqual([a.id for a in settings.agents], ["local", "claude", "codex", "frontier", "pip"])
        self.assertEqual(settings.agent("local").engine.model, "qwen3-coder:30b")
        self.assertEqual(settings.agent("pip").engine.model, "tiny:1b")
        self.assertEqual(settings.fleet.local_small_endpoint, "http://mlbox:8787/v1")
        self.assertEqual({a.avatar for a in settings.agents}, {""})
        self.assertFalse(self.avatars.exists())

    def test_migration_gives_pip_a_free_handle_and_id(self):
        taken = dict(MESSENGER_JSON, contacts=MESSENGER_JSON["contacts"] + [
            {"id": "pip", "name": "Pip", "tier": "frontier", "provider": "codex", "modes": ["direct"]}])
        (Path(self.dir.name) / "messenger.json").write_text(json.dumps(taken))
        settings = fleet_settings.validate(fleet_settings.migrate(copy_avatars=False))
        small = settings.ticket_agent("local-small")
        self.assertEqual((small.id, small.handle, small.name), ("pip-2", "pip_2", "Pip"))
        self.assertEqual(settings.agent("pip").engine.provider, "codex")
```

In `OpenHands/devhost/test_fleet_usage.py`, add to `UsageTests`:

```python
    def test_both_local_tiers_need_no_usage(self):
        self.assertEqual(usage.LOCAL_TIERS, ("local", "local-small"))
        self.assertEqual(usage.unavailable_tiers({"claude": None, "codex": None}), ["tier:frontier"])
```

In `OpenHands/devhost/test_agent_fleet_scan.py`, `FleetSettingsTests.setUp`, replace the env-pop loop with:

```python
        for name in ("FLEET_OPENCODE_MODEL", "FLEET_OPENCODE_BASE_URL", "FLEET_CLAUDE_MODEL",
                     "FLEET_OPENCODE_SMALL_MODEL", "FLEET_OPENCODE_SMALL_BASE_URL"):
            os.environ.pop(name, None)  # patch.dict restores them
```

and in `test_a_run_before_messenger_migrated_reads_settings_in_memory_and_writes_nothing`, replace the two `start.call_args` assertions with:

```python
        self.assertEqual(start.call_args.kwargs["model"], "qwen3.6-35b-a3b")
        self.assertEqual(start.call_args.kwargs["base_url"], "http://192.168.1.174:8080/v1")
        self.assertEqual(settings.ticket_agent("local-small").id, "pip")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings test_fleet_usage -v`
Expected: FAIL and ERROR, among them `SettingsError: fleet: unknown key 'local_small_endpoint'` (the sample now carries the key), `AttributeError: module 'fleet.settings' has no attribute 'LOCAL_PROVIDERS'`, and `('local',) != ('local', 'local-small')`.

- [ ] **Step 3: Implement**

In `OpenHands/devhost/fleet/usage.py`, replace line 7 with:

```python
# Ticket tiers (and settings providers) that run OpenCode on a fleet endpoint: never usage-gated.
LOCAL_TIERS = ("local", "local-small")
```

In `OpenHands/devhost/fleet/settings.py`, replace lines 27-31 (`PROVIDERS` through `ENGINES`) with:

```python
PROVIDERS = ("local", "local-small", "claude", "codex", "frontier")
# The providers that run OpenCode on a fleet endpoint (fleet.local_endpoint, fleet.local_small_endpoint).
LOCAL_PROVIDERS = usage.LOCAL_TIERS
# The one table of allowed engines: (runtime, provider) -> the model field it takes.
# A new engine type is added here (and taught to fleet/launch.py), nowhere else.
# messenger-ui/src/Settings.tsx copies this list as ENGINES.
ENGINES = {("opencode", "local"): "model", ("opencode", "local-small"): "model",
           ("opencode", "codex"): "model", ("claude-code", "claude"): "model", ("auto", "frontier"): "models"}
```

Replace lines 37-41 (the migration defaults) with:

```python
# Migration defaults. ChatGPT-plan accounts reject the older *-codex models (probe, 2026-09-23).
CODEX_MODEL = "gpt-5.6-terra"
DEFAULT_LOCAL_MODEL = "qwen3.6-35b-a3b"  # the llama.cpp server
DEFAULT_SMALL_MODEL = "nemotron-lightning:128k"  # Nemotron on mlbox, the simplest tasks
DEFAULT_CLAUDE_MODEL = "opus"  # an alias for the current Opus model
DEFAULT_ENDPOINT = "http://192.168.1.174:8080/v1"
DEFAULT_SMALL_ENDPOINT = "http://172.17.0.1:8787/v1"  # Headroom, in front of mlbox
# The local-small ticket agent the migration (and the upgrade) adds: (name, handle).
SMALL_AGENT = ("Pip", "pip")
```

Replace line 54 with:

```python
FLEET_KEYS = {"max_direct_workers", "usage_threshold", "local_endpoint", "local_small_endpoint"}
```

Replace the `Fleet` and `ResolvedEngine` dataclasses (lines 116-133) with:

```python
@dataclass(frozen=True)
class Fleet:
    max_direct_workers: int
    usage_threshold: int
    local_endpoint: str
    local_small_endpoint: str

    def endpoint(self, provider):
        """The fleet endpoint *provider* runs on: one per local provider, "" for the others."""
        return {"local": self.local_endpoint, "local-small": self.local_small_endpoint}.get(provider, "")

    def to_json(self):
        return {"max_direct_workers": self.max_direct_workers, "usage_threshold": self.usage_threshold,
                "local_endpoint": self.local_endpoint, "local_small_endpoint": self.local_small_endpoint}


@dataclass(frozen=True)
class ResolvedEngine:
    """What one launch runs: the runtime, the provider it bills, the model and (local providers only) the endpoint."""
    runtime: str
    provider: str
    model: str
    endpoint: str = ""
```

In `Settings.engine_for`, replace the line `endpoint = self.fleet.local_endpoint if engine.provider == "local" else ""` with:

```python
        endpoint = self.fleet.endpoint(engine.provider)
```

In `validate`, replace the `fleet = Fleet(...)` statement with:

```python
    fleet = Fleet(_int(fleet_raw["max_direct_workers"], 1, 16, "fleet.max_direct_workers"),
                  _int(fleet_raw["usage_threshold"], 1, 100, "fleet.usage_threshold"),
                  _endpoint(fleet_raw["local_endpoint"], "fleet.local_endpoint"),
                  _endpoint(fleet_raw["local_small_endpoint"], "fleet.local_small_endpoint"))
```

Replace `default_models` and `default_endpoint` (lines 327-335) with:

```python
def default_models():
    """Today's models: the env values the runtimes read, else their defaults."""
    return {"local": os.environ.get("FLEET_OPENCODE_MODEL") or DEFAULT_LOCAL_MODEL,
            "local-small": os.environ.get("FLEET_OPENCODE_SMALL_MODEL") or DEFAULT_SMALL_MODEL,
            "claude": os.environ.get("FLEET_CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL,
            "codex": CODEX_MODEL}


def default_endpoint():
    return os.environ.get("FLEET_OPENCODE_BASE_URL") or DEFAULT_ENDPOINT


def default_small_endpoint():
    return os.environ.get("FLEET_OPENCODE_SMALL_BASE_URL") or DEFAULT_SMALL_ENDPOINT
```

Add after `_portrait` (before `migrate`):

```python
def _has_small_ticket_agent(agents):
    """True when an active agent in the raw *agents* list already takes local-small tickets."""
    return any(isinstance(a, dict) and not a.get("archived") and "tickets" in (a.get("modes") or [])
               and isinstance(a.get("engine"), dict) and a["engine"].get("provider") == "local-small"
               for a in agents)


def _small_agent(agents, model):
    """Pip, the local-small ticket agent, with a handle and id no agent in raw *agents* uses.

    Handles allow no hyphen, so a taken "pip" becomes "pip_2", "pip_3", ...;
    the id comes from the handle as for any new agent ("pip-2").
    """
    name, base = SMALL_AGENT
    handles = {a.get("handle") for a in agents if isinstance(a, dict)}
    ids = {a.get("id") for a in agents if isinstance(a, dict)}
    handle, n = base, 1
    while handle in handles:
        n += 1
        handle = f"{base}_{n}"
    return {"id": new_agent_id(handle, ids), "name": name, "handle": handle, "avatar": "",
            "engine": {"runtime": "opencode", "provider": "local-small", "model": model},
            "modes": ["tickets"], "archived": False}
```

In `migrate`, change the docstring's first paragraph to:

```python
    """Today's fleet as a settings document (version 1).

    messenger.json contacts (or today's four when it has none) with the
    hard-coded personas, the env/default models, the worker limit and the
    usage threshold. Every ticket tier keeps an agent, because the scanner
    works local and frontier tickets today whatever the contacts say, and
    Pip takes the opt-in local-small tickets.
```

and replace its final `return {...}` with:

```python
    if not _has_small_ticket_agent(agents):
        agents.append(_small_agent(agents, models["local-small"]))
    return {"version": 1, "agents": agents,
            "fleet": {"max_direct_workers": min(max(workers, 1), 16),
                      "usage_threshold": min(max(int(round(usage.THRESHOLD)), 1), 100),
                      "local_endpoint": default_endpoint(),
                      "local_small_endpoint": default_small_endpoint()}}
```

In `OpenHands/devhost/messenger-ui/scripts/playwright-backend.py`, replace line 33 with:

```python
for name in ("FLEET_OPENCODE_MODEL", "FLEET_CLAUDE_MODEL", "FLEET_OPENCODE_BASE_URL", "FLEET_USAGE_THRESHOLD",
             "FLEET_OPENCODE_SMALL_MODEL", "FLEET_OPENCODE_SMALL_BASE_URL"):
```

In `OpenHands/devhost/messenger-ui/tests/messenger.spec.ts`, lines 34 and 36, replace `nemotron-lightning:128k` with `qwen3.6-35b-a3b` (the backend migrates afresh, so Forge now runs the new default):

```ts
  await expect(forge).toContainText("@forge · OpenCode · local · qwen3.6-35b-a3b");
  await expect(page.getByRole("heading", { name: "Forge" })).toBeVisible();
  await expect(page.getByText("@forge · OpenCode · local · qwen3.6-35b-a3b").last()).toBeVisible();
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings test_fleet_usage -v && python3 -m unittest discover -p 'test_*.py'`
Expected: PASS; the full suite `OK (skipped=10)`.

Run: `cd OpenHands/devhost/messenger-ui && npm run build && rm -rf /tmp/claude-1000/le-ui && MESSENGER_UI_TEST_PORT=8996 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/le-ui npx playwright test`
Expected: all Playwright tests pass.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/usage.py OpenHands/devhost/fleet/settings.py OpenHands/devhost/settings_fixture.py \
  OpenHands/devhost/test_fleet_settings.py OpenHands/devhost/test_fleet_usage.py OpenHands/devhost/test_agent_fleet_scan.py \
  OpenHands/devhost/messenger-ui/scripts/playwright-backend.py OpenHands/devhost/messenger-ui/tests/messenger.spec.ts
git commit -m "feat(fleet): a second local provider, local-small, with its own endpoint and Pip

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Upgrade an existing settings file once

**Files:**
- Modify: `OpenHands/devhost/fleet/settings.py` (imports; new `OLD_LOCAL_MODEL`, `needs_upgrade`, `upgrade`, `_raw`; `_read` and `load` at `:450-473`)
- Test: `OpenHands/devhost/test_fleet_settings.py` (split `FileTests` into `FileCase` + `FileTests`; new `UpgradeTests`)
- Test: `OpenHands/devhost/test_messenger_settings_api.py` (new `UpgradeThroughTheApiTests`)

**Interfaces:**
- Consumes (Task 1): `_has_small_ticket_agent(agents)`, `_small_agent(agents, model)`, `default_models()["local-small"]`, `default_endpoint()`, `save(new, expected_version, path)`.
- Produces:
  - `fleet.settings.OLD_LOCAL_MODEL = "nemotron-lightning:128k"`.
  - `needs_upgrade(raw) -> bool`: True for a dict whose `fleet` is a dict without `local_small_endpoint`.
  - `upgrade(raw) -> dict`: a deep copy moved to two engines, version unchanged.
  - `load(path=None, *, create=True, messenger_config=None)`: an old file is returned upgraded; with `create` it is saved as `version + 1` (file and `.last-good`); without, nothing is written. `current()` serves an old `.last-good` copy upgraded in memory.

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/test_fleet_settings.py`, turn the fixture of `FileTests` into a base class. Replace the line

```python
class FileTests(unittest.TestCase):
```

with

```python
class FileCase(unittest.TestCase):
    """A temp settings path, messenger.json, UI portraits and avatars directory, and no model env."""

```

and insert this line directly above `    def test_migration_keeps_todays_agents_and_adds_pip_on_the_small_engine(self):`

```python
class FileTests(FileCase):
```

(with one blank line before it and the method's indentation unchanged), so `setUp` stays in `FileCase` and every existing file test lives in `FileTests`.

Append at the end of the module, before `if __name__ == "__main__":` if present (otherwise at the end):

```python
def old_settings():
    """A settings document as it was written before the second local engine."""
    raw = sample()
    del raw["fleet"]["local_small_endpoint"]
    return raw


class UpgradeTests(FileCase):
    def write_old(self, raw=None):
        raw = old_settings() if raw is None else raw
        self.path.write_text(json.dumps(raw))
        fleet_settings.last_good_path(self.path).write_text(json.dumps(raw))
        return raw

    def test_the_old_endpoint_becomes_the_small_one_and_the_new_server_the_local_one(self):
        self.write_old()
        fleet = fleet_settings.load().fleet
        self.assertEqual((fleet.local_endpoint, fleet.local_small_endpoint),
                         ("http://192.168.1.174:8080/v1", "http://172.17.0.1:8787/v1"))

    def test_old_default_models_move_to_qwen_and_custom_models_stay(self):
        raw = old_settings()
        raw["agents"].append({"id": "anvil", "name": "Anvil", "handle": "anvil", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "qwen3-coder:30b"},
                              "modes": ["direct"], "archived": False})
        self.write_old(raw)
        settings = fleet_settings.load()
        self.assertEqual(settings.agent("local").engine.model, "qwen3.6-35b-a3b")
        self.assertEqual(settings.agent("anvil").engine.model, "qwen3-coder:30b")
        self.assertEqual(settings.agent("claude").engine.model, "opus")

    def test_pip_is_added_on_the_small_engine(self):
        self.write_old()
        settings = fleet_settings.load()
        self.assertEqual([a.id for a in settings.agents], ["local", "claude", "codex", "frontier", "pip"])
        pip = settings.ticket_agent("local-small")
        self.assertEqual((pip.id, pip.name, pip.handle, pip.avatar, pip.modes, pip.archived),
                         ("pip", "Pip", "pip", "", ("tickets",), False))
        self.assertEqual(settings.engine_for(pip), fleet_settings.ResolvedEngine(
            "opencode", "local-small", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1"))

    def test_a_taken_pip_handle_gives_the_next_free_one(self):
        raw = old_settings()
        raw["agents"][1]["handle"] = "pip"  # Clio renamed @pip
        self.write_old(raw)
        pip = fleet_settings.load().ticket_agent("local-small")
        self.assertEqual((pip.id, pip.handle, pip.name), ("pip-2", "pip_2", "Pip"))

    def test_an_archived_pip_and_a_taken_pip_2_give_pip_3(self):
        raw = old_settings()
        raw["agents"].append({"id": "pip", "name": "Old Pip", "handle": "pip", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local", "model": "m"},
                              "modes": ["direct"], "archived": True})
        raw["agents"][1]["handle"] = "pip_2"
        self.write_old(raw)
        pip = fleet_settings.load().ticket_agent("local-small")
        self.assertEqual((pip.id, pip.handle), ("pip-3", "pip_3"))

    def test_an_active_local_small_ticket_agent_means_no_pip(self):
        raw = old_settings()
        raw["agents"].append({"id": "tiny", "name": "Tiny", "handle": "tiny", "avatar": "",
                              "engine": {"runtime": "opencode", "provider": "local-small", "model": "tiny:1b"},
                              "modes": ["tickets"], "archived": False})
        self.write_old(raw)
        settings = fleet_settings.load()
        self.assertIsNone(settings.agent("pip"))
        self.assertEqual(settings.ticket_agent("local-small").id, "tiny")

    def test_the_upgrade_is_written_once_as_the_next_version(self):
        self.write_old()
        first = fleet_settings.load()
        self.assertEqual(first.version, 2)
        self.assertEqual(json.loads(self.path.read_text()), first.to_json())
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), first.to_json())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        with patch("fleet.settings.save") as save:
            self.assertEqual(fleet_settings.load(), first)
        save.assert_not_called()

    def test_without_create_the_upgrade_stays_in_memory(self):
        raw = self.write_old()
        before = self.path.read_bytes()
        settings = fleet_settings.load(create=False)
        self.assertEqual(settings.version, 1)
        self.assertEqual(settings.ticket_agent("local-small").id, "pip")
        self.assertEqual(settings.fleet.local_small_endpoint, "http://172.17.0.1:8787/v1")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), raw)

    def test_a_broken_old_file_is_left_alone_and_the_old_last_good_copy_upgrades_in_memory(self):
        good = self.write_old()
        broken = old_settings()
        broken["fleet"]["usage_threshold"] = 0
        self.path.write_text(json.dumps(broken))
        before = self.path.read_bytes()
        with patch("sys.stderr"):
            served = fleet_settings.current()
        self.assertEqual(served.fleet.local_small_endpoint, "http://172.17.0.1:8787/v1")
        self.assertEqual(served.ticket_agent("local-small").id, "pip")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(json.loads(fleet_settings.last_good_path(self.path).read_text()), good)

    def test_upgrade_leaves_its_input_unchanged(self):
        raw = old_settings()
        fleet_settings.upgrade(raw)
        self.assertEqual(raw, old_settings())
        self.assertTrue(fleet_settings.needs_upgrade(raw))
        self.assertFalse(fleet_settings.needs_upgrade(sample()))
        self.assertFalse(fleet_settings.needs_upgrade([]))
```

In `OpenHands/devhost/test_messenger_settings_api.py`, add after `ReadAndSaveTests`:

```python
class UpgradeThroughTheApiTests(SettingsApiCase):
    def test_a_tab_opened_before_the_upgrade_gets_a_conflict(self):
        old = sample()
        del old["fleet"]["local_small_endpoint"]
        self.path.write_text(json.dumps(old))
        fleet_settings._cache.pop(self.path, None)
        with patch("sys.stderr"):  # load() announces the upgrade
            status, body = self.put(old, 1)
        self.assertEqual((status, body), (409, {"error": server.CONFLICT, "version": 2}))
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["version"], saved["fleet"]["local_small_endpoint"]),
                         (2, "http://172.17.0.1:8787/v1"))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings test_messenger_settings_api -v`
Expected: `UpgradeTests` and `UpgradeThroughTheApiTests` ERROR with `SettingsError: fleet: missing key 'local_small_endpoint'` or `AttributeError: ... has no attribute 'upgrade'`. Every other test still passes.

- [ ] **Step 3: Implement**

In `OpenHands/devhost/fleet/settings.py`, add `import copy` to the imports (alphabetically, before `import hashlib`). After `SMALL_AGENT = ("Pip", "pip")`, add:

```python
# The local default before the second local engine; the upgrade moves agents still on it.
OLD_LOCAL_MODEL = "nemotron-lightning:128k"
```

Add after `migrate` (before `_read`):

```python
def needs_upgrade(raw):
    """True for a settings document from before the second local engine (no fleet.local_small_endpoint)."""
    return (isinstance(raw, dict) and isinstance(raw.get("fleet"), dict)
            and "local_small_endpoint" not in raw["fleet"])


def upgrade(raw) -> dict:
    """A needs_upgrade() document moved to two local engines; *raw* itself is left as it was.

    The old endpoint (Headroom to Nemotron) becomes the small endpoint and the
    new server the local one. Local agents still on the old default model move
    to the new default; any other model is the owner's choice and stays. Pip is
    added unless an active agent already takes local-small tickets. The version
    is unchanged: load() writes the result as the next version.
    """
    data = copy.deepcopy(raw)
    fleet = data["fleet"]
    fleet["local_small_endpoint"] = fleet.get("local_endpoint")
    fleet["local_endpoint"] = default_endpoint()
    agents = data.get("agents")
    if not isinstance(agents, list):
        return data  # validate() names the problem
    models = default_models()
    for agent in agents:
        engine = agent.get("engine") if isinstance(agent, dict) else None
        if (isinstance(engine, dict) and engine.get("provider") == "local"
                and engine.get("model") == OLD_LOCAL_MODEL):
            engine["model"] = models["local"]
    if not _has_small_ticket_agent(agents):
        agents.append(_small_agent(agents, models["local-small"]))
    return data
```

Replace `_read` with:

```python
def _raw(path):
    try:
        return json.loads(Path(path).read_text())
    except ValueError as exc:
        raise SettingsError(f"not valid JSON ({exc})") from None


def _read(path):
    """The settings in the file at *path*; one from before the second local engine is upgraded in memory."""
    raw = _raw(path)
    return validate(upgrade(raw) if needs_upgrade(raw) else raw)
```

Replace `load` with:

```python
def load(path=None, *, create=True, messenger_config=None) -> Settings:
    """Read and validate the settings file.

    A missing file is migrated from today's configuration. With *create* it
    is written (with its last-good copy, and the portraits copied); without
    it (the scanner, which never writes) the migration stays in memory.

    A file from before the second local engine is upgraded (upgrade()). With
    *create* the upgrade is saved as the next version, with its last-good
    copy, so it runs once; without it the upgrade stays in memory.
    """
    path = Path(path or default_path())
    if not path.exists():
        settings = validate(migrate(messenger_config, copy_avatars=create))
        if create:
            _write_json(path, settings.to_json())
            _write_json(last_good_path(path), settings.to_json())
            print(f"fleet settings: created {path} from today's configuration", file=sys.stderr)
        return settings
    raw = _raw(path)
    if not needs_upgrade(raw):
        return validate(raw)
    settings = validate(upgrade(raw))
    if not create:
        return settings
    try:
        settings = save(settings, settings.version, path)
    except SettingsConflict:
        return _read(path)  # another save won the race; serve what it wrote
    print(f"fleet settings: upgraded {path} to two local engines (version {settings.version})", file=sys.stderr)
    return settings
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_settings test_messenger_settings_api -v && python3 -m unittest discover -p 'test_*.py'`
Expected: PASS; the full suite `OK (skipped=10)`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/settings.py OpenHands/devhost/test_fleet_settings.py OpenHands/devhost/test_messenger_settings_api.py
git commit -m "feat(fleet): upgrade existing settings to two local engines once

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Launches pass the endpoint for both local providers; worker defaults follow the new server

**Files:**
- Modify: `OpenHands/devhost/fleet/launch.py:34-43`
- Modify: `OpenHands/devhost/fleet/opencode_worker.py:26,34-35`
- Modify: `OpenHands/devhost/messenger/opencode_runtime.py:11-15,45-46`
- Test: `OpenHands/devhost/test_fleet_launch.py`, `OpenHands/devhost/test_opencode_worker.py`, `OpenHands/devhost/test_messenger_opencode_runtime.py`

**Interfaces:**
- Consumes (Task 1): `usage.LOCAL_TIERS`, `fleet_settings.DEFAULT_LOCAL_MODEL`, `fleet_settings.DEFAULT_ENDPOINT`, `ResolvedEngine`.
- Produces: `launch.start(workdir, prompt, "local-small", ..., engine=ResolvedEngine("opencode", "local-small", m, url))` starts `opencode_worker.start(workdir, prompt, name=..., model=m, base_url=url)` with no broker grant; an engine whose provider differs from the tier still raises ValueError. `opencode_worker.MODEL`/`BASE_URL` and `OpenCodeRuntime().model`/`.base_url` default to `qwen3.6-35b-a3b` at `http://192.168.1.174:8080/v1` when the env vars are unset.

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/test_fleet_launch.py`, add to `LaunchTests` after `test_an_engine_passes_its_model_and_local_endpoint`:

```python
    def test_a_small_engine_launches_opencode_on_its_own_endpoint_without_a_grant(self):
        worker = isolation.Worker("fleet-worker-0123456789abcdef", "http://e", "k", "c", isolation.OPENCODE)
        engine = ResolvedEngine("opencode", "local-small", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1")
        with patch("fleet.broker_client.register") as register, \
             patch("fleet.opencode_worker.start", return_value=worker) as start:
            self.assertEqual(launch.start("/w", "p", "local-small", settings={}, name=worker.container,
                                          engine=engine), (worker, ""))
        register.assert_not_called()
        start.assert_called_once_with("/w", "p", name=worker.container, model="nemotron-lightning:128k",
                                      base_url="http://172.17.0.1:8787/v1")

    def test_the_two_local_engines_cannot_swap_tiers(self):
        big = ResolvedEngine("opencode", "local", "qwen3.6-35b-a3b", "http://192.168.1.174:8080/v1")
        small = ResolvedEngine("opencode", "local-small", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1")
        for tier, engine in (("local-small", big), ("local", small)):
            with self.subTest(tier=tier):
                with patch("fleet.opencode_worker.start") as start, self.assertRaises(ValueError):
                    launch.start("/w", "p", tier, settings={}, name="fleet-worker-0123456789abcdef", engine=engine)
                start.assert_not_called()
```

In `OpenHands/devhost/test_opencode_worker.py`, add `import os` and `import subprocess` to the imports, and add to `ConfigTests`:

```python
    def test_without_env_the_local_defaults_are_the_new_server_and_qwen(self):
        env = {k: v for k, v in os.environ.items() if k not in ("FLEET_OPENCODE_MODEL", "FLEET_OPENCODE_BASE_URL")}
        code = "from fleet import opencode_worker as w\nprint(w.MODEL, w.BASE_URL)"
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent, env=env,
                             capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out, ["qwen3.6-35b-a3b", "http://192.168.1.174:8080/v1"])

    def test_only_the_headroom_endpoint_gets_the_headroom_key_and_both_keep_the_limits(self):
        def fleet_of(url):
            return json.loads(opencode_worker.config(model="m", base_url=url)[0])["provider"]["fleet"]
        small, big = fleet_of("http://172.17.0.1:8787/v1"), fleet_of("http://192.168.1.174:8080/v1")
        self.assertEqual(small["options"], {"baseURL": "http://172.17.0.1:8787/v1", "apiKey": "headroom-local"})
        self.assertEqual(big["options"], {"baseURL": "http://192.168.1.174:8080/v1"})
        for fleet in (small, big):
            self.assertEqual(fleet["models"]["m"]["limit"], {"context": 131072, "output": 16384})
```

In `OpenHands/devhost/test_messenger_opencode_runtime.py`, add to `RuntimeModelTests`:

```python
    def test_without_env_the_runtime_uses_the_new_local_server_and_qwen(self):
        with patch.dict(os.environ):
            os.environ.pop("FLEET_OPENCODE_MODEL", None)
            os.environ.pop("FLEET_OPENCODE_BASE_URL", None)
            runtime = OpenCodeRuntime(self.store)
        self.addCleanup(runtime.close)
        self.assertEqual((runtime.model, runtime.base_url), ("qwen3.6-35b-a3b", "http://192.168.1.174:8080/v1"))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_launch test_opencode_worker test_messenger_opencode_runtime -v`
Expected: `test_a_small_engine_...` ERROR with `ValueError: engine for local-small cannot launch local`; the two default tests FAIL with `nemotron-lightning:128k` / `http://172.17.0.1:8787/v1`. The Headroom-key test passes already; it pins behaviour that must not change.

- [ ] **Step 3: Implement**

In `OpenHands/devhost/fleet/launch.py`, replace `_engine_args` with:

```python
def _engine_args(tier, engine):
    """The model (and, for a local provider, its endpoint) keyword arguments for one runtime; {} without an engine."""
    if engine is None:
        return {}
    known = tier in usage.PROVIDERS or tier in usage.LOCAL_TIERS
    provider = tier if known else "local"
    if engine.provider != provider:
        raise ValueError(f"engine for {engine.provider} cannot launch {provider}")
    if provider in usage.LOCAL_TIERS:
        return {"model": engine.model, "base_url": engine.endpoint}
    return {"model": engine.model}
```

In `OpenHands/devhost/fleet/opencode_worker.py`, change line 26 to

```python
from fleet import broker_client, isolation, launch, usage
from fleet import settings as fleet_settings
```

and replace lines 34-35 with

```python
MODEL = os.environ.get("FLEET_OPENCODE_MODEL", fleet_settings.DEFAULT_LOCAL_MODEL)
BASE_URL = os.environ.get("FLEET_OPENCODE_BASE_URL", fleet_settings.DEFAULT_ENDPOINT)
```

In `OpenHands/devhost/messenger/opencode_runtime.py`, add to the imports

```python
from fleet import settings as fleet_settings
```

and replace lines 45-46 with

```python
        self.model = model or os.environ.get("FLEET_OPENCODE_MODEL", fleet_settings.DEFAULT_LOCAL_MODEL)
        self.base_url = base_url or os.environ.get("FLEET_OPENCODE_BASE_URL", fleet_settings.DEFAULT_ENDPOINT)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_launch test_opencode_worker test_messenger_opencode_runtime -v && python3 -m unittest discover -p 'test_*.py'`
Expected: PASS; the full suite `OK (skipped=10)`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/launch.py OpenHands/devhost/fleet/opencode_worker.py OpenHands/devhost/messenger/opencode_runtime.py \
  OpenHands/devhost/test_fleet_launch.py OpenHands/devhost/test_opencode_worker.py OpenHands/devhost/test_messenger_opencode_runtime.py
git commit -m "feat(fleet): launch local-small on its endpoint; local defaults move to the new server

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: Messenger: the small agent as a local contact, capacity, the OpenCode runtime and /api/models?provider

**Files:**
- Modify: `OpenHands/devhost/messenger/agents.py:17-27`
- Modify: `OpenHands/devhost/messenger/capacity.py:39-41`
- Modify: `OpenHands/devhost/messenger/engine.py:22,351-354,417`
- Modify: `OpenHands/devhost/messenger/server.py:376-377`
- Test: `OpenHands/devhost/test_messenger_agents.py`, `OpenHands/devhost/test_messenger_capacity.py`, `OpenHands/devhost/test_messenger_engine_launch.py`, `OpenHands/devhost/test_messenger_settings_api.py`

**Interfaces:**
- Consumes (Tasks 1, 3): `fleet_settings.LOCAL_PROVIDERS`, `usage.LOCAL_TIERS`, `Fleet.endpoint(provider)`, `settings_fixture.with_pip`, launches of tier `local-small`.
- Produces:
  - `messenger.agents.contact(agent)` for a `local-small` agent: `Contact(tier="local-small", provider=None, ...)`, so `tickets.ticket_tiers` gives `{"local-small"}` for Pip.
  - `Capacity.decide(contact)` returns `(contact.tier, "")` for both local tiers without polling usage.
  - The engine runs a `local-small` direct task on the service OpenCode runtime when there is one, with the agent's model and small endpoint, and records provider `local-small`. Bead planning applies to both local tiers.
  - `GET /api/models?provider=local|local-small` (default `local`) answers `{"models", "error"}` from that provider's endpoint; anything else is `400 {"error": "provider must be local or local-small", "field": "provider"}`.

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/test_messenger_agents.py`, change the imports to

```python
from messenger import agents, apitoken, config, server, tickets
from settings_fixture import sample, with_pip, write_settings
```

and add to `ContactTests`:

```python
    def test_a_small_engine_agent_is_its_own_local_tier(self):
        settings = fleet_settings.validate(with_pip())
        pip = agents.contact(settings.agent("pip"))
        self.assertEqual((pip.tier, pip.provider, pip.modes), ("local-small", None, ("tickets",)))
        self.assertEqual(pip.engine, "OpenCode · local-small · nemotron-lightning:128k")
        self.assertEqual(tickets.ticket_tiers(pip), {"local-small"})
        self.assertEqual(tickets.ticket_tiers(agents.contact(settings.agent("local"))), {"local"})
```

and to `LiveConfigTests`:

```python
    def test_a_small_agent_runs_on_the_small_endpoint(self):
        self.write(with_pip)
        self.assertEqual(self.cfg.engine_for("pip", "local-small"), ResolvedEngine(
            "opencode", "local-small", "nemotron-lightning:128k", "http://mlbox:8787/v1"))
        self.assertEqual(self.cfg.contact("pip").tier, "local-small")
```

In `OpenHands/devhost/test_messenger_capacity.py`, add to `CapacityTests`:

```python
    def test_a_small_local_contact_needs_no_usage_and_keeps_its_provider(self):
        cap = capacity.Capacity(status=lambda: (_ for _ in ()).throw(AssertionError("no call")))
        self.assertEqual(cap.decide(contact("local-small")), ("local-small", ""))
```

In `OpenHands/devhost/test_messenger_engine_launch.py`, replace the block from `LOCAL_ENGINE = ...` through `SETTINGS_CFG = ...` with:

```python
LOCAL_ENGINE = ResolvedEngine("opencode", "local", "qwen3-coder:30b", "http://mlbox:11434/v1")
SMALL_ENGINE = ResolvedEngine("opencode", "local-small", "nemotron-lightning:128k", "http://172.17.0.1:8787/v1")
CLAUDE_ENGINE = ResolvedEngine("claude-code", "claude", "sonnet")


class SettingsCfg(Config):
    """CFG with fleet settings engines, as messenger.agents.LiveConfig answers them."""

    def engine_for(self, contact_id, provider):
        return {("local", "local"): LOCAL_ENGINE, ("claude", "claude"): CLAUDE_ENGINE,
                ("pip", "local-small"): SMALL_ENGINE}.get((contact_id, provider))


SETTINGS_CFG = SettingsCfg(CFG.contacts, CFG.repos, CFG.password_scrypt, CFG.max_direct_workers)
SMALL_CFG = SettingsCfg(CFG.contacts + (Contact("pip", "Pip", "local-small", None, ("direct",)),),
                        CFG.repos, CFG.password_scrypt, CFG.max_direct_workers)
```

and add to `SettingsEngineTests` after `test_the_service_opencode_runtime_gets_the_model_and_endpoint`:

```python
    def test_a_small_agents_direct_task_runs_on_the_service_runtime_at_the_small_endpoint(self):
        runtime = MagicMock(model="runtime-default")
        runtime.launch.return_value = RuntimeWorker(self.NAME, "http://e", "k", "ses_1")
        tid, start = self.step(self.engine(SMALL_CFG, runtime), "pip", "local-small")
        self.assertEqual(runtime.launch.call_args.kwargs,
                         {"model": "nemotron-lightning:128k", "base_url": "http://172.17.0.1:8787/v1"})
        start.assert_not_called()
        attempt = self.store.current_attempt(tid)
        self.assertEqual((attempt["provider"], attempt["runtime"], attempt["model"]),
                         ("local-small", "opencode", "nemotron-lightning:128k"))

    def test_without_the_service_runtime_a_small_task_launches_on_its_own_tier(self):
        tid, start = self.step(self.engine(SMALL_CFG), "pip", "local-small")
        self.assertEqual(start.call_args.args[2], "local-small")
        self.assertEqual(start.call_args.kwargs["engine"], SMALL_ENGINE)

    def test_both_local_tiers_plan_into_beads(self):
        eng = engine.Engine(self.store, SMALL_CFG, self.git, self.cap, workspace_root=self.root, token="T",
                            beads=True)
        for contact, beaded in (("pip", True), ("local", True), ("claude", False)):
            with self.subTest(contact=contact):
                self.assertEqual(eng.beaded(self.store.thread(self.store.create_direct(contact, "o/r", "x"))), beaded)
```

In `OpenHands/devhost/test_messenger_settings_api.py`, add to `ModelsAndContactsTests` after `test_models_come_from_the_local_endpoint`:

```python
    def test_models_come_from_each_local_providers_own_endpoint(self):
        self.assertEqual(self.call("GET", "/api/models?provider=local")[0], 200)
        status, body = self.call("GET", "/api/models?provider=local-small")
        self.assertEqual((status, body["error"]), (200, ""))
        self.assertEqual(self.fetches, ["http://172.17.0.1:8787/v1", "http://mlbox:8787/v1"])
        self.call("GET", "/api/models?provider=local-small")
        self.call("GET", "/api/models")
        self.assertEqual(len(self.fetches), 2)  # each endpoint cached on its own

    def test_a_down_small_server_reports_only_under_the_small_engine(self):
        def fetch(endpoint):
            self.fetches.append(endpoint)
            if "mlbox" in endpoint:
                raise OSError("connection refused")
            return list(self.listing)
        self.app.model_list = models.ModelList(fetch=fetch)
        small = self.call("GET", "/api/models?provider=local-small")[1]
        self.assertEqual(small["models"], [])
        self.assertIn("connection refused", small["error"])
        self.assertEqual(self.call("GET", "/api/models?provider=local")[1],
                         {"models": ["qwen3-coder:30b", "nemotron-lightning:128k"], "error": ""})

    def test_any_other_provider_is_refused(self):
        for query in ("provider=claude", "provider=frontier", "provider=local-big", "provider=LOCAL",
                      "provider=local&provider=local-small"):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/api/models?{query}"),
                                 (400, {"error": "provider must be local or local-small", "field": "provider"}))
        self.assertEqual(self.fetches, [])
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_agents test_messenger_capacity test_messenger_engine_launch test_messenger_settings_api -v`
Expected: FAIL. Pip's contact reads `('frontier', 'local-small', ...)`, capacity polls the broker for `local-small` (AssertionError "no call"), the service runtime is not used for `local-small` (`runtime.launch` not called), and `/api/models?provider=local-small` fetches the local endpoint while bad providers answer 200.

- [ ] **Step 3: Implement**

In `OpenHands/devhost/messenger/agents.py`, replace the `if provider == "local":` branch of `contact` with:

```python
    if provider in fleet_settings.LOCAL_PROVIDERS:
        # "local" or "local-small": no usage gate, and its own ticket threads.
        tier, pinned = provider, None
```

In `OpenHands/devhost/messenger/capacity.py`, replace the first two lines of `decide` with:

```python
    def decide(self, contact):
        if contact.tier in usage.LOCAL_TIERS:
            return contact.tier, ""
```

In `OpenHands/devhost/messenger/engine.py`, change line 22 to

```python
from fleet import isolation, launch, project, recovery, usage
```

replace the body of `beaded` with

```python
        """True for a direct task that is planned into beads: local contacts (either local engine) only."""
        contact = self.cfg.contact(thread["contact"])
        return bool(self.beads and contact is not None and contact.tier in usage.LOCAL_TIERS)
```

and replace line 417 with

```python
        use_opencode = provider in usage.LOCAL_TIERS and self.opencode_runtime is not None
```

In `OpenHands/devhost/messenger/server.py`, replace `_models` with:

```python
    def _models(self, payload=None, query=None):
        """The models one local engine's server lists: ?provider=local (the default) or local-small."""
        values = (query or {}).get("provider") or ["local"]
        if len(values) != 1 or values[0] not in fleet_settings.LOCAL_PROVIDERS:
            return self._json(400, {"error": "provider must be local or local-small", "field": "provider"})
        fleet = fleet_settings.current(self.settings_path).fleet
        return self._json(200, self.model_list.get(fleet.endpoint(values[0])))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_messenger_agents test_messenger_capacity test_messenger_engine_launch test_messenger_settings_api -v && python3 -m unittest discover -p 'test_*.py'`
Expected: PASS; the full suite `OK (skipped=10)`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger/agents.py OpenHands/devhost/messenger/capacity.py OpenHands/devhost/messenger/engine.py \
  OpenHands/devhost/messenger/server.py OpenHands/devhost/test_messenger_agents.py OpenHands/devhost/test_messenger_capacity.py \
  OpenHands/devhost/test_messenger_engine_launch.py OpenHands/devhost/test_messenger_settings_api.py
git commit -m "feat(messenger): run local-small agents like local ones; models per local provider

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: Scanner: the local-small tier, its label, ladder, escalation and ticket agent

**Files:**
- Modify: `OpenHands/devhost/fleet/project.py:15-18,88`
- Modify: `OpenHands/devhost/agent-fleet-scan.py:499-505` (`current_tier`), `:947` (`TIER_LABELS`), `:997` (`record_view`), `:1014-1017` (`TICKET_PROVIDERS`), `:1033-1055` (`ticket_engine`, `tiers_without_agent`)
- Test: `OpenHands/devhost/test_fleet_project.py`, `OpenHands/devhost/test_fleet_sync.py`, `OpenHands/devhost/test_agent_fleet_scan.py`

**Interfaces:**
- Consumes (Tasks 1, 3): `usage.LOCAL_TIERS`, `Settings.ticket_agent("local-small")`, `Settings.engine_for(agent, "local-small")`, `launch.start(..., "local-small", engine=...)`, `settings_fixture.with_pip`.
- Produces:
  - `project.TIERS == ("local-small", "local", "frontier")`; `project.DEFAULTS["ladder"] == ["local-small", "local", "frontier"]`, `DEFAULTS["tier"] == "local"`.
  - `scan.current_tier(bead)` returns `"local-small"` for `tier:local-small`.
  - `scan.TIER_LABELS` keys in order `tier:local-small`, `tier:local`, `tier:frontier`.
  - `scan.ticket_engine("local-small")`: Pip's `ResolvedEngine`, or None (with a printed line) without an active local-small ticket agent.
  - `scan.tiers_without_agent()`: in order, the labels of `tier:local-small`, `tier:local` and `tier:frontier` that no active agent takes.
  - `record_view` records tier `local-small` for a local-small worker.

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/test_fleet_project.py`, replace the three `["local", "frontier"]` ladder assertions (lines 21, 30, 36) with `["local-small", "local", "frontier"]`, and add to `ConfigTests`:

```python
    def test_a_two_tier_ladder_still_validates(self):
        result = project.config("o/r", lambda path: json.dumps({"ladder": ["local", "frontier"]}))

        self.assertEqual(result["ladder"], ["local", "frontier"])

    def test_a_project_may_default_to_the_small_tier(self):
        result = project.config("o/r", lambda path: json.dumps({"tier": "local-small"}))

        self.assertEqual(result["tier"], "local-small")
        self.assertEqual(result["ladder"], ["local-small", "local", "frontier"])
```

In `OpenHands/devhost/test_fleet_sync.py`, add to `TierLabelTests` (these pin behaviour sync already has):

```python
    def test_a_declared_small_tier_is_kept_and_local_coder_still_maps_to_local(self):
        sync.sync_repo("o/r", [self._issue(1, ["agent", "tier:local-small"]),
                               self._issue(2, ["agent", "tier:local-coder"])], lambda n: [], existing={})

        self.assertEqual(self.created, [("gitea-o/r#1", ["tier:local-small"]), ("gitea-o/r#2", ["tier:local"])])

    def test_a_project_defaulting_to_the_small_tier_labels_new_beads_with_it(self):
        sync.sync_repo("o/r", [self._issue(1, ["agent"])], lambda n: [], existing={}, default_tier="local-small")

        self.assertEqual(self.created, [("gitea-o/r#1", ["tier:local-small"])])
```

In `OpenHands/devhost/test_agent_fleet_scan.py`:

Add to `EscalationTests`:

```python
    def test_small_fails_twice_to_local_then_twice_to_frontier_then_stuck(self):
        ladder = scan.project.DEFAULTS["ladder"]
        steps = [("local-small", "attempts_local_small", ["tier:local"]),
                 ("local", "attempts_local", ["tier:frontier"]),
                 ("frontier", "attempts_frontier", ["tier:frontier", scan.STUCK_LABEL])]
        for tier, key, labels in steps:
            bead = {"id": "fleet-1", "labels": [f"tier:{tier}"],
                    "metadata": {"repo": "o/r", "issue": 1, key: 2}}
            with self.subTest(tier=tier):
                with patch.object(scan.beads, "set_labels") as set_labels, \
                        patch.object(scan, "gitea") as gitea, patch("builtins.print"):
                    scan.escalate(bead, {"ladder": ladder}, "token")
                set_labels.assert_called_once_with("fleet-1", labels)
                self.assertIn(f"tier `{tier}`", gitea.call_args.args[3]["body"])

    def test_one_small_failure_does_not_escalate(self):
        bead = {"id": "fleet-1", "labels": ["tier:local-small"],
                "metadata": {"repo": "o/r", "issue": 1, "attempts_local_small": 1}}
        with patch.object(scan.beads, "set_labels") as set_labels, patch.object(scan, "gitea"):
            scan.escalate(bead, {"ladder": scan.project.DEFAULTS["ladder"]}, "token")
        set_labels.assert_not_called()

    def test_a_small_ticket_in_a_two_tier_project_escalates_to_local(self):
        self.assertEqual(scan.next_tier("local-small", self.LADDER), "local")

    def test_the_small_label_is_its_own_tier_and_local_coder_is_still_local(self):
        self.assertEqual(scan.current_tier({"labels": ["tier:local-small"]}), "local-small")
        self.assertEqual(scan.current_tier({"labels": ["tier:local-coder"]}), "local")
```

In `LocalTierModelTests`, replace `test_public_tier_set_is_local_and_frontier` with

```python
    def test_the_default_ladder_is_small_then_local_then_frontier(self):
        self.assertEqual(scan.project.DEFAULTS["ladder"], ["local-small", "local", "frontier"])
```

and in `test_local_tiers_are_never_excluded_for_lack_of_usage` add `self.assertNotIn("tier:local-small", excluded)` after the `tier:local` assertion.

In `AttemptsKeyTests.test_every_configured_tier_produces_a_key_bd_accepts`, replace `for tier in ("local", "frontier"):` with `for tier in scan.project.TIERS:`, and add to `AttemptsKeyTests`:

```python
    def test_the_small_tier_counts_under_attempts_local_small(self):
        self.assertEqual(scan.attempts_key("local-small"), "attempts_local_small")
```

Add a new class after `AttemptsKeyTests`:

```python
class TierLabelCreationTests(unittest.TestCase):
    def test_missing_tier_and_health_labels_are_created(self):
        with patch.object(scan, "gitea", return_value=[{"name": "tier:local"}]) as gitea, patch("builtins.print"):
            created = scan.ensure_tier_labels("o/r", "token")
        posted = [c.args[3] for c in gitea.call_args_list if c.args[2:3] == ("POST",)]
        self.assertEqual([p["name"] for p in posted],
                         ["tier:local-small", "tier:frontier", "agent-stuck", "agent-blocked"])
        self.assertEqual(posted[0]["description"], "Run this issue on the local-small tier")
        self.assertEqual(created, 4)
```

In `FleetSettingsTests`, replace the first line of `test_a_tier_with_no_ticket_agent_is_left_unclaimed` (`self.write(lambda raw: raw["agents"][3].update(modes=["direct"]))`) with

```python
        from settings_fixture import with_pip
        self.write(lambda raw: (with_pip(raw), raw["agents"][3].update(modes=["direct"])))
```

and add to `FleetSettingsTests`:

```python
    def test_small_tickets_run_pips_engine_on_the_small_endpoint(self):
        from settings_fixture import with_pip
        self.write(with_pip)
        scan.load_fleet_settings()
        self.assertEqual(scan.ticket_engine("local-small"), scan.fleet_settings.ResolvedEngine(
            "opencode", "local-small", "nemotron-lightning:128k", "http://mlbox:8787/v1"))
        self.assertEqual(scan.tiers_without_agent(), [])
        with patch.object(scan.broker_client, "register") as register, \
                worker_start(return_value=worker()) as start, \
                patch.object(scan.view_registry, "record") as record:
            scan.start_isolated("/w", "prompt", "local-small", BrokerLaunchTests.SETTINGS,
                                view=BrokerLaunchTests.VIEW)
        register.assert_not_called()
        self.assertEqual((start.call_args.kwargs["model"], start.call_args.kwargs["base_url"]),
                         ("nemotron-lightning:128k", "http://mlbox:8787/v1"))
        self.assertEqual(record.call_args.kwargs["tier"], "local-small")

    def test_small_tickets_stay_unclaimed_without_pip(self):
        self.write()
        scan.load_fleet_settings()
        self.assertEqual(scan.tiers_without_agent(), ["tier:local-small"])
        with patch.object(scan.beads, "ready_claim", return_value=None) as claim, \
                patch.object(scan, "refuse_unmergeable_work"), patch("builtins.print") as printed:
            scan.dispatch("token", "bot", max_spawn=1, dry_run=False, used=LOW_USAGE)
        excluded = claim.call_args.kwargs["exclude_labels"]
        self.assertIn("tier:local-small", excluded)
        self.assertNotIn("tier:local", excluded)
        self.assertIn("no settings agent takes local-small tickets",
                      " ".join(str(c) for c in printed.call_args_list))

    def test_a_claimed_small_ticket_without_pip_still_launches_on_the_runtime_defaults(self):
        self.write()
        scan.load_fleet_settings()
        with patch("builtins.print") as printed:
            self.assertIsNone(scan.ticket_engine("local-small"))
        self.assertIn("local-small", " ".join(str(c) for c in printed.call_args_list))
        with patch.object(scan.broker_client, "register") as register, \
                worker_start(return_value=worker()) as start, patch("builtins.print"):
            scan.start_isolated("/w", "prompt", "local-small", BrokerLaunchTests.SETTINGS)
        register.assert_not_called()
        self.assertEqual(start.call_args.kwargs, {"name": start.call_args.kwargs["name"]})
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_project test_fleet_sync test_agent_fleet_scan -v`
Expected: FAIL. The project ladder is still two tiers and `{"tier": "local-small"}` falls back to `local`; `current_tier` reads `tier:local-small` as `local`; the small escalation and label tests fail; `ticket_engine("local-small")` returns Forge's engine; `tiers_without_agent()` never names `tier:local-small`. The two `test_fleet_sync` tests already pass.

- [ ] **Step 3: Implement**

In `OpenHands/devhost/fleet/project.py`, add before `DEFAULTS`:

```python
# Every ticket tier, cheapest first. local-small is opt-in (a tier:local-small
# label or a project "tier"); unlabelled tickets start at "tier".
TIERS = ("local-small", "local", "frontier")
```

replace `"ladder": ["local", "frontier"],` with `"ladder": list(TIERS),`, and replace `allowed_tiers = {"local", "frontier"}` with `allowed_tiers = set(TIERS)`.

In `OpenHands/devhost/agent-fleet-scan.py`:

Replace `current_tier` with:

```python
def current_tier(bead):
    for label in bead.get("labels") or []:
        if label.startswith("tier:"):
            tier = label.split(":", 1)[1]
            return {"local-small": "local-small", "local": "local", "frontier": "frontier",
                    "claude": "frontier", "codex": "frontier", "local-coder": "local"}.get(tier, "local")
    return "local"
```

Replace `TIER_LABELS = ...` with:

```python
TIER_LABELS = {"tier:local-small": "8bc34a", "tier:local": "2da44e", "tier:frontier": "7c3aed"}
```

In `record_view`, replace `public_tier = "frontier" if tier in usage.PROVIDERS else "local"` with:

```python
            # Each local tier keeps its own name, so Messenger shows Pip's tickets under Pip.
            public_tier = ("frontier" if tier in usage.PROVIDERS
                           else tier if tier in usage.LOCAL_TIERS else "local")
```

Replace the `TICKET_PROVIDERS` comment and assignment with:

```python
# A resolved launch tier and the ticket provider whose agent it runs: frontier
# tickets resolve to claude or codex before launch, local-small runs its own
# agent (Pip). Every other tier is local.
TICKET_PROVIDERS = {"claude": "frontier", "codex": "frontier", "local-small": "local-small"}
```

Replace the last line of `ticket_engine` (`return FLEET_SETTINGS.engine_for(agent, tier if provider == "frontier" else "local")`) with:

```python
    return FLEET_SETTINGS.engine_for(agent, tier if provider == "frontier" else provider)
```

Replace the body of `tiers_without_agent` after its docstring with:

```python
    if FLEET_SETTINGS is None:
        return []
    return [f"tier:{provider}" for provider in ("local-small", "local", "frontier")
            if FLEET_SETTINGS.ticket_agent(provider) is None]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost && python3 -m unittest test_fleet_project test_fleet_sync test_agent_fleet_scan -v && python3 -m unittest discover -p 'test_*.py'`
Expected: PASS; the full suite `OK (skipped=10)`.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/fleet/project.py OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_fleet_project.py \
  OpenHands/devhost/test_fleet_sync.py OpenHands/devhost/test_agent_fleet_scan.py
git commit -m "feat(scanner): opt-in tier:local-small on Pip, escalating to local then frontier

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: Settings page: the small engine, per-server model lists and the small endpoint

**Files:**
- Modify: `OpenHands/devhost/messenger-ui/src/api.ts:29-36,87`
- Modify: `OpenHands/devhost/messenger-ui/src/Settings.tsx:3,7-17,33-47,95-120,201-203,259,271-277,285-286,312-317`
- Test: `OpenHands/devhost/messenger-ui/tests/settings.spec.ts`

**Interfaces:**
- Consumes (Tasks 1, 4): the settings document's `fleet.local_small_endpoint`, engine `opencode/local-small`, the `GET /api/models?provider=` contract, Pip from the first migration (the Playwright backend migrates afresh).
- Produces: `api.models(provider: LocalProvider = "local")`; types `LocalProvider`, `FleetLimits.local_small_endpoint`. On the page: engine option "OpenCode · local (small)", a model datalist with id `models-<provider>` per local provider, Fleet fields "Local endpoint" (`#fleet-endpoint`) and "Small local endpoint" (`#fleet-small-endpoint`), and field errors `error-local_endpoint` and `error-local_small_endpoint`.

- [ ] **Step 1: Write the failing tests**

In `OpenHands/devhost/messenger-ui/tests/settings.spec.ts`, add after the test `switching the engine prefills that provider's model`:

```ts
test("the small engine fills in the small model and lists its own server's models", async ({ page }) => {
  const asked: string[] = [];
  await page.route((url) => url.pathname === "/api/models", (route) => {
    const provider = new URL(route.request().url()).searchParams.get("provider") ?? "";
    asked.push(provider);
    return route.fulfill({ json: provider === "local-small"
      ? { models: ["nemotron-lightning:128k", "tiny:1b"], error: "" }
      : { models: ["qwen3.6-35b-a3b"], error: "" } });
  });
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("opencode/local-small");
  await expect(page.getByLabel("Engine").locator("option:checked")).toHaveText("OpenCode · local (small)");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("nemotron-lightning:128k");
  await expect(page.locator("#models-local-small option[value='tiny:1b']")).toHaveCount(1);
  expect(asked).toContain("local-small");
  await page.getByLabel("Engine").selectOption("opencode/local");
  await expect(page.getByLabel("Model", { exact: true })).toHaveValue("qwen3.6-35b-a3b");
  await expect(page.locator("#models-local option[value='tiny:1b']")).toHaveCount(0);
});

test("the fleet tab edits both local endpoints, each with its own error", async ({ page }) => {
  await openSettings(page);
  await page.getByRole("tab", { name: "Fleet" }).click();
  await expect(page.getByLabel("Local endpoint", { exact: true })).toHaveValue("http://192.168.1.174:8080/v1");
  await expect(page.getByLabel("Small local endpoint")).toHaveValue("http://172.17.0.1:8787/v1");
  await page.getByLabel("Small local endpoint").fill("ftp://mlbox/v1");
  await page.getByRole("button", { name: "Save fleet settings" }).click();
  await expect(page.getByTestId("error-local_small_endpoint")).toHaveText("must be an http(s) URL with a host");
  await expect(page.getByTestId("error-local_endpoint")).toHaveCount(0);
});

test("the ticket hint names all three tiers", async ({ page }) => {
  await editAnvil(page);
  await page.getByLabel("Engine").selectOption("claude-code/claude");
  await expect(page.getByText("only the local (small), local and frontier ticket tiers exist today")).toBeVisible();
});
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd OpenHands/devhost/messenger-ui && npm run build && rm -rf /tmp/claude-1000/le-ui && MESSENGER_UI_TEST_PORT=8996 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/le-ui npx playwright test tests/settings.spec.ts`
Expected: the three new tests FAIL (no `opencode/local-small` option, no "Small local endpoint" field, old hint text). The earlier tests pass.

- [ ] **Step 3: Implement**

In `OpenHands/devhost/messenger-ui/src/api.ts`, replace the `EngineSettings` and `FleetLimits` types with:

```ts
/** The two local engines: the llama.cpp server and the small model behind Headroom. */
export type LocalProvider = "local" | "local-small";
export type EngineSettings = {
  runtime: "opencode" | "claude-code" | "auto"; provider: LocalProvider | "claude" | "codex" | "frontier";
  model?: string; models?: { claude: string; codex: string };
};
```

```ts
export type FleetLimits = {
  max_direct_workers: number; usage_threshold: number; local_endpoint: string; local_small_endpoint: string;
};
```

and replace the `models:` entry with:

```ts
  models: (provider: LocalProvider = "local") => call<ModelsReply>(`/api/models?provider=${provider}`),
```

In `OpenHands/devhost/messenger-ui/src/Settings.tsx`:

Replace line 3 with:

```tsx
import { AgentSettings, ApiError, api, EngineSettings, FleetLimits, FleetSettings, isAuthLost, LocalProvider, ModelsReply } from "./api";
```

Replace the `ENGINES` constant with:

```tsx
const ENGINES = [
  { value: "opencode/local", label: "OpenCode · local" },
  { value: "opencode/local-small", label: "OpenCode · local (small)" },
  { value: "opencode/codex", label: "OpenCode · codex" },
  { value: "claude-code/claude", label: "Claude Code · claude" },
  { value: "auto/frontier", label: "Auto · frontier" },
];
const LOCAL_PROVIDERS: string[] = ["local", "local-small"];
const isLocal = (provider: string): provider is LocalProvider => LOCAL_PROVIDERS.includes(provider);
```

Replace the `FLEET_FIELDS` line with:

```tsx
const FLEET_FIELDS = ["fleet.max_direct_workers", "fleet.usage_threshold", "fleet.local_endpoint", "fleet.local_small_endpoint"];
```

Replace the `DEFAULT_MODELS` constant and `withEngine` with:

```tsx
// Where a switched engine's model comes from: an agent already on that provider, else these
// (the migration defaults in fleet/settings.py).
const DEFAULT_MODELS: Record<string, string> = {
  local: "qwen3.6-35b-a3b", "local-small": "nemotron-lightning:128k", claude: "opus", codex: "gpt-5.6-terra",
};

/** The new engine for *key*; a provider change prefills that provider's model, never the old one's. */
function withEngine(current: EngineSettings, key: string, agents: AgentSettings[]): EngineSettings {
  const [runtime, provider] = key.split("/") as [EngineSettings["runtime"], EngineSettings["provider"]];
  const modelFor = (target: string) => agents.find((a) => a.engine.provider === target && a.engine.model)?.engine.model
    ?? DEFAULT_MODELS[target] ?? "";
  if (provider === current.provider) {
    if (runtime === "auto") return { runtime, provider, models: current.models ?? { claude: modelFor("claude"), codex: modelFor("codex") } };
    return { runtime, provider, model: current.model ?? "" };
  }
  if (runtime === "auto") return { runtime, provider, models: { claude: modelFor("claude"), codex: modelFor("codex") } };
  return { runtime, provider, model: modelFor(provider) };
}
```

Replace the two state lines

```tsx
  const [models, setModels] = useState<string[]>([]);
  const [modelError, setModelError] = useState("");
```

with

```tsx
  // Each local engine's own server lists its models, fetched once per page.
  const [models, setModels] = useState<Partial<Record<LocalProvider, ModelsReply>>>({});
```

Replace the existing `useEffect(() => { load(null); api.models()... }, []);` block with:

```tsx
  useEffect(() => { load(null); }, []);

  const draftLocal: LocalProvider | null = draft && isLocal(draft.engine.provider) ? draft.engine.provider : null;
  const listProvider: LocalProvider = draftLocal ?? "local";
  useEffect(() => {
    if (models[listProvider]) return;
    api.models(listProvider).then((reply) => setModels((known) => ({ ...known, [listProvider]: reply }))).catch(() => {});
  }, [listProvider]);
```

Replace the `localModel` line (`const localModel = active.find(...)...`) with:

```tsx
  // "Add agent" starts from OpenCode + local and the model the local agent runs today.
  const localModel = active.find((a) => a.engine.provider === "local")?.engine.model ?? DEFAULT_MODELS.local;
  const listing = draftLocal ? models[draftLocal] : undefined;
```

(delete the old comment line above it, which this replaces).

In the engine `<select>`, replace the `onChange` with:

```tsx
            onChange={(e) => update({ engine: withEngine(draft.engine, e.target.value, settings.agents) })}>
```

Replace the single-model block (from `<label htmlFor="agent-model"` through its `FieldMessage`) with:

```tsx
          <label htmlFor="agent-model" className={label}>Model</label>
          <input id="agent-model" className={input} value={draft.engine.model ?? ""}
            list={draftLocal ? `models-${draftLocal}` : undefined}
            onChange={(e) => update({ engine: { ...draft.engine, model: e.target.value } })} />
          {draftLocal && <datalist id={`models-${draftLocal}`}>
            {(listing?.models ?? []).map((model) => <option key={model} value={model} />)}</datalist>}
          {draftLocal && listing?.error && <p className="mt-1 text-xs text-amber-300">{listing.error}</p>}
          <FieldMessage error={error} field={at("engine.model")} name="model" />
```

Replace the tier hint text `only the local and frontier ticket tiers exist today` with `only the local (small), local and frontier ticket tiers exist today`.

After the "Local endpoint" `<div>` in the Fleet tab, add:

```tsx
      <div>
        <label htmlFor="fleet-small-endpoint" className={label}>Small local endpoint</label>
        <input id="fleet-small-endpoint" className={input} value={fleet.local_small_endpoint}
          onChange={(e) => setFleet({ ...fleet, local_small_endpoint: e.target.value })} />
        <FieldMessage error={error} field="fleet.local_small_endpoint" name="local_small_endpoint" />
      </div>
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd OpenHands/devhost/messenger-ui && npm run build && rm -rf /tmp/claude-1000/le-ui && MESSENGER_UI_TEST_PORT=8996 MESSENGER_UI_TEST_ROOT=/tmp/claude-1000/le-ui npx playwright test`
Expected: `tsc -b` clean, all Playwright tests pass.

- [ ] **Step 5: Commit**

```bash
git add OpenHands/devhost/messenger-ui/src/api.ts OpenHands/devhost/messenger-ui/src/Settings.tsx OpenHands/devhost/messenger-ui/tests/settings.spec.ts
git commit -m "feat(messenger-ui): pick the small local engine, list each server's models, edit both endpoints

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Docs name the three tiers and the tier:local-small opt-in

**Files:**
- Modify: `agent-fleet-design.md:3-6,125-134,228-232`
- Modify: `devhost-agents-runbook.md:8-11,26-32,195-203`
- Modify: `OpenHands/devhost/docs/job-api.md:247`

**Interfaces:**
- Consumes: the behaviour of Tasks 1-6.
- Produces: docs only, plus a follow-up bead for planner labelling.

- [ ] **Step 1: Check what the docs say today**

Run: `grep -n 'tier:local\b\|tier:local`\|local-small\|Nemotron (free' agent-fleet-design.md devhost-agents-runbook.md OpenHands/devhost/docs/job-api.md`
Expected: two-tier wording at `agent-fleet-design.md:125` and `devhost-agents-runbook.md:195`, and no `local-small` anywhere.

- [ ] **Step 2: Edit `agent-fleet-design.md`**

Replace the first two sentences of the status paragraph (line 3, `Status: built. The local, codex and claude tiers all run on devhost.`) with:

```markdown
Status: built. The local-small, local, codex and claude tiers all run on devhost.
```

Replace the paragraph and list under `## Backends` from `A bead carries a tier label, ...` through the **claude** bullet with:

```markdown
A bead carries a tier label: `tier:local-small`, `tier:local` or
`tier:frontier`. Frontier resolves at launch to whichever subscription has more
room (`fleet/usage.py`). `local-small` is opt-in. A ticket gets it only when
the owner labels it `tier:local-small`, or when its repository's `.fleet.json`
says `"tier": "local-small"`. Unlabelled tickets start at `local`.

- **local-small**: OpenCode in a detached worker container, pointed at the
  Headroom proxy on devhost (`fleet.local_small_endpoint`) and Nemotron on mlbox.
  Pip, its own ticket agent, runs it. This is for the simplest tasks. Zero cost
  per token.
- **local**: the same OpenCode runtime pointed at the llama.cpp server
  (`fleet.local_endpoint`, `http://192.168.1.174:8080/v1`, `qwen3.6-35b-a3b`).
  It takes everything else that is not worth paying for. Zero cost per token.
- **codex**: the same OpenCode runtime, reaching the ChatGPT subscription
  through the credential broker.
- **claude**: the Claude Code CLI run headless (`claude -p`) in the worker
  container, through the broker. The Claude subscription serves only Claude
  Code, so this tier cannot share OpenCode.

A repository's `.fleet.json` may set the tier its new tickets start at and the
ladder failures climb:

```json
{
  "tier": "local-small",
  "ladder": ["local-small", "local", "frontier"]
}
```

The default is `"tier": "local"` with that three-step ladder. A two-step
`["local", "frontier"]` ladder written before `local-small` existed still
validates; a `tier:local-small` ticket in such a project escalates to `local`.
```

Replace the ladder diagram

```
Nemotron (free, local)  --fails-->  Claude / Codex (subscription)
```

with

```
Nemotron (local-small, opt-in)  --fails twice-->  qwen3.6 (local)  --fails twice-->  Claude / Codex (frontier)
```

- [ ] **Step 3: Edit `devhost-agents-runbook.md`**

In the opening paragraph, replace `local work goes to the models on mlbox through the Headroom proxy, and frontier` with:

```markdown
local work goes to the llama.cpp server (`qwen3.6-35b-a3b`), the opt-in
local-small work to Nemotron on mlbox through the Headroom proxy, and frontier
```

In the diagram, replace the `local tier:` line with the two lines:

```
                 |-- local tier:        OpenCode --> llama.cpp (192.168.1.174:8080) --> qwen3.6-35b-a3b
                 |-- local-small tier:  OpenCode --> headroom (172.17.0.1:8787) --> ollama on mlbox
```

Under `## Agent backends`, replace the first paragraph and the table's `local` row with:

```markdown
A bead carries `tier:local-small`, `tier:local` or `tier:frontier`. Frontier
resolves at launch to whichever subscription has more room (`fleet/usage.py`).
`tier:local-small` is opt-in: the owner adds the label, or a repository's
`.fleet.json` sets `"tier": "local-small"`. Two failures on a tier escalate to
the next (`local-small`, then `local`, then `frontier`), and failing at the top
marks the ticket `agent-stuck`. While no active agent takes local-small tickets
(Pip archived), `tier:local-small` tickets stay unclaimed.

| Tier | Runtime | Model path | Cost |
|---|---|---|---|
| local-small | OpenCode, detached container | Headroom to ollama on mlbox (`fleet.local_small_endpoint`, Pip) | free |
| local | OpenCode, detached container | llama.cpp server on 192.168.1.174:8080 (`fleet.local_endpoint`) | free |
```

(keep the codex and claude rows).

- [ ] **Step 4: Edit `OpenHands/devhost/docs/job-api.md`**

Replace deploying step 4 with:

```markdown
4. Restart `fleet-messenger.service` after editing `messenger.json`. Agents, models, the direct worker limit, the usage threshold and the two local endpoints (`local_endpoint` for the llama.cpp server, `local_small_endpoint` for Nemotron through Headroom) live in `fleet-settings.json` and change from the Settings page without a restart. `contacts` and `max_direct_workers` in `messenger.json` are read only once, to write the first `fleet-settings.json`, and are ignored after that. A settings file written before the second local engine is upgraded once when Messenger starts: its old endpoint becomes `local_small_endpoint`, agents on `nemotron-lightning:128k` move to `qwen3.6-35b-a3b`, and Pip (the `local-small` ticket agent) is added. Tickets run on `local-small` only when labelled `tier:local-small`.
```

- [ ] **Step 5: Verify and file the follow-up bead**

Run: `grep -c 'local-small' agent-fleet-design.md devhost-agents-runbook.md OpenHands/devhost/docs/job-api.md && git diff --check`
Expected: a non-zero count for each file, and no whitespace errors.

Run:

```bash
bd create "Planner labels simple beads tier:local-small" -p 2 --description "The messenger planner (messenger/plan.py, planning_prompt in messenger/prompts.py) and scanner discoveries (agent-fleet-scan.py intake, tier must be local|frontier today) never choose tier:local-small; only the owner or a repo's .fleet.json do. Teach the planner to mark the simplest beads local-small and accept local-small in discoveries. Test: cd OpenHands/devhost && python3 -m unittest test_messenger_plan test_agent_fleet_scan -v"
```

Expected: a new bead id. Label it `size:l` (`bd label add <id> size:l`): the design for choosing "simple" is not settled.

- [ ] **Step 6: Commit**

```bash
git add agent-fleet-design.md devhost-agents-runbook.md OpenHands/devhost/docs/job-api.md
git commit -m "docs: three ticket tiers and the tier:local-small opt-in

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: Live devhost verification (run by the controller)

No code. The controller runs this after Tasks 1-7 are merged into the worktree branch, with the full suite and Playwright green. A failed step stops the checklist; file a bead with the command and its output.

**Files:**
- None changed. Reads `~/.config/agent-fleet/fleet-settings.json`, the Messenger and scanner journals, and Gitea on devhost.

**Interfaces:**
- Consumes: everything above, deployed.
- Produces: evidence that the upgrade ran once and kept custom models, that Forge runs on qwen at the new server, and that a `tier:local-small` ticket runs on Pip.

- [ ] **Step 1: Check the environment, back up and deploy**

Run:

```bash
ssh devhost 'systemctl --user show-environment | grep -E "FLEET_OPENCODE" ; systemctl --user show fleet-messenger.service agent-fleet-scan.service -p Environment; curl -s -m 5 http://192.168.1.174:8080/v1/models | head -c 300; echo; cp -a ~/.config/agent-fleet/fleet-settings.json ~/.config/agent-fleet/fleet-settings.json.pre-local-engines; python3 -c "import json;d=json.load(open(\"$HOME/.config/agent-fleet/fleet-settings.json\"));print(d[\"version\"], d[\"fleet\"])"'
cd OpenHands/devhost && ./deploy.sh
```

Expected: no `FLEET_OPENCODE_*` variable in either environment (otherwise the defaults are overridden; stop and decide with the owner). The model list from the new server names `qwen3.6-35b-a3b`. The settings print shows version N and a `fleet` with no `local_small_endpoint`. Deploy restarts Messenger, or prints a pending-restart notice; if pending, wait until no `fleet-direct-` container runs, then `ssh devhost systemctl --user restart fleet-messenger.service`.

- [ ] **Step 2: The upgrade ran once**

Run:

```bash
ssh devhost 'python3 -m json.tool ~/.config/agent-fleet/fleet-settings.json; journalctl --user -u fleet-messenger.service -n 40 --no-pager | grep -E "upgraded|Traceback"'
```

Expected: `version` is N + 1. `fleet.local_endpoint` is `http://192.168.1.174:8080/v1` and `fleet.local_small_endpoint` is the old endpoint (`http://172.17.0.1:8787/v1`). Forge's model is `qwen3.6-35b-a3b` if it was `nemotron-lightning:128k`, and unchanged otherwise. Pip is present (`provider: local-small`, `nemotron-lightning:128k`, `modes: ["tickets"]`). The journal shows one `upgraded ... to two local engines` line and no traceback. Restart Messenger once more (`systemctl --user restart fleet-messenger.service`) and confirm the version does not move again.

- [ ] **Step 3: Forge runs on qwen at the new server**

In Messenger, choose Forge, "New task", repository `yalt/agent-integration-lab`, instruction `Add a one-line comment to README.md saying this repo is used for fleet tests. Do not change anything else.` Then:

```bash
ssh devhost 'sqlite3 ~/.local/state/fleet-messenger/messenger.db "SELECT thread_id, provider, model, runtime FROM attempts ORDER BY id DESC LIMIT 1"'
```

Expected: provider `local`, model `qwen3.6-35b-a3b`; the thread header shows ` · qwen3.6-35b-a3b`; the llama.cpp server's log or `/slots` shows the request. Let it finish or stop it.

- [ ] **Step 4: A tier:local-small ticket runs on Pip**

Open an issue in `yalt/agent-integration-lab` with labels `agent` and `tier:local-small`, title `Fleet test: add a .editorconfig with indent_style = space`. Then:

```bash
ssh devhost 'systemctl --user start agent-fleet-scan.service; journalctl --user -u agent-fleet-scan.service -n 80 --no-pager | grep -E "\[phase\] settings|local-small|Traceback"; python3 -c "import json,os;r=json.load(open(os.path.expanduser(\"~/.local/state/agent-fleet/view/registry.json\")));print([(k,v[\"tier\"]) for k,v in r.items() if not v.get(\"stopped_at\")])"'
```

Expected: the repository gains a `tier:local-small` label (created by `ensure_tier_labels`). The scan claims the bead with no `no settings agent takes local-small tickets` line, and the registry shows a live worker with tier `local-small`. In Messenger, the ticket thread appears under Pip, not Forge. While the worker runs, `ssh mlbox 'ollama ps'` lists `nemotron-lightning:128k`. (If the registry path differs, use `FLEET_VIEW_REGISTRY` from the scanner unit.)

- [ ] **Step 5: Record the result**

Close the issue. `bd close` the verification bead (or file one bead per failed step with its command output). Report the settings version before and after, the attempt row from Step 3, and the registry line from Step 4.
