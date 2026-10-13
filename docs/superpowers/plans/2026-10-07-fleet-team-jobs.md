# Fleet Messenger Team Jobs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add team jobs to Fleet Messenger: a conversation kind where a lead agent splits a task into dependent pieces across listed repositories, builder agents build ready pieces in parallel, a piece reviewer and a final reviewer check the work, and the UI shows the pieces as a graph.

**Architecture:** A new thread kind `team` is ticked by a `TeamRunner` (`messenger/team_engine.py`) that the existing `Engine` owns and calls from `tick()`. Each tick advances every piece, then the lead, then the final review; the job's state is derived from what is live. Lead, builders and reviewers are ordinary isolated workers started through helpers extracted from `Engine._launch`; the lead writes `.fleet-lead.json`, which `messenger/lead.py` validates before the runner applies it. Pure logic (team rules, lead actions, piece readiness, verdicts, prompts) lives in small modules with unit tests; the UI adds a Team sidebar entry, a team form, a Settings tab and an SVG graph strip.

**Tech Stack:** Python 3 stdlib (`unittest`, `sqlite3`), the existing `fleet`/`messenger` packages; React 19 + TypeScript + Tailwind 4 + Playwright in `messenger-ui`.

**Spec:** `docs/superpowers/specs/2026-10-07-fleet-team-jobs-design.md`

> **Superseded (2026-10-13):** `Config.review_models` and `team.reviewer_engine` below were removed (bead vap-snw2).
> A same-model piece review now swaps to another fleet agent, never to a bare model id; see the spec's Reviewer substitution.

All paths below are relative to `OpenHands/devhost/` unless they start with `docs/`.

## Global Constraints

- Thread kind for team jobs: `team`. Team thread ids: `j-` plus 12 hex characters.
- Team JSON shape: `{"lead": id, "builders": [ids], "piece_reviewer": id, "final_reviewer": id, "max_parallel": int}`; `builders` 1 to 8 unique ids; `max_parallel` 1 to 8; the effective cap is `min(max_parallel, fleet.max_direct_workers)`.
- Builder order, cheapest first by tier: `local-small` < `local` < `codex` = `claude` < `frontier`; ties keep the owner's order.
- Limits (defaults, `messenger.json` `"team"` object may override): pieces per job 12; lead runs per job 25; invalid lead batches in a row 2; review rounds per piece 2; final-review rounds 2; frontier lead or final-review grant 200,000 tokens.
- Field limits for pieces: title 80, description 2,000, acceptance 1,000 characters (same as `messenger/plan.py` `FIELDS`).
- Untrusted agent files (`.fleet-lead.json`, `.fleet-review.json`, `.fleet-final-review.json`) are read only through `plan._take` and `plan._json` (regular file, no symlinks, 1 MiB, removed after reading, control characters stripped with `plan._clean`).
- Piece branch: `team/<job id>-<piece id>`. Pull requests target the repository's `integration_branch` setting.
- Lead and reviewers never push, open pull requests or merge; only the runner does.
- Single-agent (`direct`) and ticket threads must behave exactly as before: the full suite stays green after every task.
- Never add a graph library to `messenger-ui`; the graph is plain SVG.
- Backend tests: `python3 -m unittest discover -p 'test_*.py'` from `OpenHands/devhost`. UI tests: `npm run build && npx playwright test` from `OpenHands/devhost/messenger-ui`.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Review Focus

1. **An agent named by a saved team is archived or deleted.** Expected: saving Settings never fails because of the team; deleting an agent rewrites the default team; a running job sends that builder's unstarted pieces back to the lead, or goes to `needs-you` for a lead or reviewer. Tests: Task 1 (`test_deleting_an_agent_rewrites_the_default_team`), Task 11 (`test_removed_builder_returns_unstarted_pieces_to_the_lead`).
2. **A hostile or broken `.fleet-lead.json`** (symlink, oversized, wrong types, unknown action, cycle). Expected: the batch is rejected with reasons and never half-applied. Tests: Task 5.
3. **Two pieces in one repository merge in the wrong order or conflict.** Expected: the second piece's pull request is closed and the piece is rebuilt once from the new `integration`; a second conflict makes it `stuck`. Test: Task 10 (`test_conflict_rebuilds_once_then_sticks`).
4. **Messenger restarts while pieces, a lead run and a final review are live.** Expected: nothing is redone after merging, live workers are found again from their attempts, an unfinished lead run is rerun. Test: Task 12.
5. **The owner's fleet worker limit is lower than the job's cap, or other chats hold workers.** Expected: pieces wait with a visible reason; no more than `min(cap, fleet limit - other running)` start. Test: Task 5 (`test_ready_respects_cap_and_free_slots`), Task 9 (`test_pieces_wait_for_fleet_slots`).

---

## File map

| File | Responsibility |
|------|----------------|
| `fleet/settings.py` (modify) | `team` section: `Team` dataclass, parsing, `default_team`, `scrub_team`, upgrade of old files |
| `settings_fixture.py` (modify) | `SAMPLE["team"]` |
| `messenger/config.py` (modify) | `review_models` and `team` limits from `messenger.json` |
| `messenger/team.py` (create) | team checks against live settings, builder order, reviewer substitution, limits |
| `messenger/store.py` (modify) | team threads, `pieces`, `reviews`, checkpoints, attempt and event tags |
| `messenger/lead.py` (create) | lead state document, action file parsing and validation |
| `messenger/pieces.py` (create) | readiness, active counts, completion |
| `messenger/review.py` (create) | verdict files |
| `messenger/team_prompts.py` (create) | lead, builder, piece-review and final-review prompts |
| `messenger/engine.py` (modify) | extract worker helpers; own a `TeamRunner`; route team messages, retries, tick, recovery |
| `messenger/team_engine.py` (create) | `TeamRunner`: lead runs, piece pipeline, final review, needs-you |
| `messenger/worker_events.py`, `messenger/opencode_runtime.py`, `messenger/__main__.py` (modify) | tag events with piece and role; poll every live team attempt |
| `messenger/server.py` (modify) | team thread create/list/serialize, change team, job API team fields |
| `messenger/bd_mirror.py` (modify) | parent and child beads with dependency links per job |
| `messenger-ui/src/api.ts` (modify) | team types and calls |
| `messenger-ui/src/TeamForm.tsx` (create) | role rows editor shared by Settings, new job and Change team |
| `messenger-ui/src/TeamJobs.tsx` (create) | Team conversation list and new-job dialog |
| `messenger-ui/src/graph.ts` (create) | pure layout of pieces by dependency depth |
| `messenger-ui/src/PieceGraph.tsx` (create) | SVG graph strip |
| `messenger-ui/src/App.tsx`, `Contacts.tsx`, `Settings.tsx`, `ThreadView.tsx`, `index.css` (modify) | wiring |
| `messenger-ui/scripts/playwright-backend.py` (modify) | seed a team job |
| `messenger-ui/tests/team.spec.ts`, `tests/graph.spec.ts` (create) | UI tests |
| `devhost-agents-runbook.md` (modify, repo root) | how to use team jobs |

---

### Task 1: Default team in fleet settings

**Files:**
- Modify: `fleet/settings.py` (constants near L62, dataclasses near L158, `validate` L275, `migrate` L502-508, `needs_upgrade`/`upgrade` L511-541)
- Modify: `settings_fixture.py`
- Modify: `messenger/server.py` `_delete_agent` (L374)
- Test: `test_fleet_settings.py`, `test_messenger_settings_api.py`

**Interfaces:**
- Produces: `fleet_settings.Team(lead: str, builders: tuple[str, ...], piece_reviewer: str, final_reviewer: str, max_parallel: int)` with `to_json() -> dict`; `Settings.team: Team`; `fleet_settings.default_team(agents: list[dict], max_direct_workers: int) -> dict`; `fleet_settings.scrub_team(team: dict, agent_id: str, agents: list[dict], max_direct_workers: int) -> dict`; `fleet_settings.TIER_COST: dict[str, int]`.

- [ ] **Step 1: Write the failing tests** in `test_fleet_settings.py` (inside `ValidationTests`, and add the table rows to `test_every_bad_field_is_named`):

```python
    def test_team_round_trips_and_is_required(self):
        raw = sample()
        self.assertEqual(fleet_settings.validate(raw).to_json()["team"], raw["team"])
        del raw["team"]
        self.assertEqual(field_of(raw), "")

    def test_default_team_puts_frontier_in_charge_and_local_agents_to_work(self):
        agents = [
            {"id": "forge", "engine": {"runtime": "opencode", "provider": "local", "model": "qwen"},
             "modes": ["direct"], "archived": False},
            {"id": "pip", "engine": {"runtime": "opencode", "provider": "local-small", "model": "nemo"},
             "modes": ["direct", "tickets"], "archived": False},
            {"id": "vector", "engine": {"runtime": "opencode", "provider": "local", "model": "gpt-oss"},
             "modes": ["direct"], "archived": False},
            {"id": "nova", "engine": {"runtime": "auto", "provider": "frontier",
                                      "models": {"claude": "c", "codex": "x"}},
             "modes": ["direct"], "archived": False},
            {"id": "old", "engine": {"runtime": "opencode", "provider": "local", "model": "qwen"},
             "modes": ["direct"], "archived": True},
        ]
        self.assertEqual(fleet_settings.default_team(agents, 2),
                         {"lead": "nova", "builders": ["forge", "pip", "vector"],
                          "piece_reviewer": "pip", "final_reviewer": "nova", "max_parallel": 2})

    def test_default_team_without_frontier_or_local_agents_uses_the_first_direct_agent(self):
        agents = [{"id": "clio", "engine": {"runtime": "claude-code", "provider": "claude", "model": "m"},
                   "modes": ["direct"], "archived": False}]
        self.assertEqual(fleet_settings.default_team(agents, 4),
                         {"lead": "clio", "builders": ["clio"], "piece_reviewer": "clio",
                          "final_reviewer": "clio", "max_parallel": 3})

    def test_scrub_team_replaces_a_deleted_agent(self):
        raw = sample()
        team = {"lead": "frontier", "builders": ["local", "codex"], "piece_reviewer": "codex",
                "final_reviewer": "frontier", "max_parallel": 3}
        left = [a for a in raw["agents"] if a["id"] != "codex"]
        scrubbed = fleet_settings.scrub_team(team, "codex", left, 2)
        self.assertEqual(scrubbed["builders"], ["local"])
        self.assertEqual(scrubbed["piece_reviewer"], fleet_settings.default_team(left, 2)["piece_reviewer"])
        self.assertEqual(scrubbed["lead"], "frontier")
```

Rows to add to the `test_every_bad_field_is_named` table:

```python
            (lambda r: r["team"].update(lead="nobody"), "team.lead"),
            (lambda r: r["team"].update(builders=[]), "team.builders"),
            (lambda r: r["team"].update(builders=["local", "local"]), "team.builders"),
            (lambda r: r["team"].update(builders=["local"] * 9), "team.builders"),
            (lambda r: r["team"].update(builders=["local", "ghost"]), "team.builders.1"),
            (lambda r: r["team"].update(piece_reviewer=7), "team.piece_reviewer"),
            (lambda r: r["team"].update(max_parallel=0), "team.max_parallel"),
            (lambda r: r["team"].update(max_parallel=9), "team.max_parallel"),
            (lambda r: r["team"].update(extra=1), "team"),
```

In `UpgradeTests` add:

```python
    def test_a_file_without_a_team_gains_the_default_team(self):
        raw = sample()
        del raw["team"]
        self.path.write_text(json.dumps(raw))
        settings = fleet_settings.load(self.path)
        self.assertEqual(settings.team.to_json(),
                         fleet_settings.default_team(raw["agents"], raw["fleet"]["max_direct_workers"]))
```

In `test_messenger_settings_api.py` `DeleteTests` add:

```python
    def test_deleting_an_agent_rewrites_the_default_team(self):
        raw = self.settings()
        raw["team"]["builders"] = ["local", "codex"]
        raw["team"]["piece_reviewer"] = "codex"
        self.assertEqual(self.put(raw)[0], 200)
        raw = self.settings()
        archived = next(a for a in raw["agents"] if a["id"] == "codex")
        archived["archived"] = True
        self.assertEqual(self.put(raw)[0], 200)
        status, _ = self.call("DELETE", "/api/agents/codex")
        self.assertEqual(status, 200)
        team = self.settings()["team"]
        self.assertNotIn("codex", team["builders"])
        self.assertNotEqual(team["piece_reviewer"], "codex")
```

(If `DeleteTests` requires a different call to archive first, follow the existing delete test in that class; the assertion block is what matters.)

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest test_fleet_settings test_messenger_settings_api -v 2>&1 | tail -20`
Expected: FAIL / ERROR (`KeyError: 'team'`, `AttributeError: ... default_team`).

- [ ] **Step 3: Implement in `fleet/settings.py`**

Constants (next to `TOP_KEYS`):

```python
TOP_KEYS = {"version", "agents", "fleet", "team"}
TEAM_KEYS = {"lead", "builders", "piece_reviewer", "final_reviewer", "max_parallel"}
TEAM_ROLES = ("lead", "piece_reviewer", "final_reviewer")
TEAM_BUILDERS = 8
TEAM_PARALLEL = 8
TIER_COST = {"local-small": 0, "local": 1, "codex": 2, "claude": 2, "frontier": 3}
```

Dataclass (after `Fleet`), and the field on `Settings` (as the last field, so positional construction elsewhere keeps working with a default):

```python
@dataclass(frozen=True)
class Team:
    lead: str
    builders: tuple[str, ...]
    piece_reviewer: str
    final_reviewer: str
    max_parallel: int

    def to_json(self):
        return {"lead": self.lead, "builders": list(self.builders), "piece_reviewer": self.piece_reviewer,
                "final_reviewer": self.final_reviewer, "max_parallel": self.max_parallel}
```

In `Settings` add `team: Team | None = None` and make `to_json` emit `"team": self.team.to_json()` when set.

Parsing (after `_agent`):

```python
def _team(raw, agent_ids, field="team"):
    team = _object(raw, TEAM_KEYS, field)
    def known(value, where):
        if not isinstance(value, str) or not ID.fullmatch(value) or value not in agent_ids:
            raise SettingsError("must name an agent", where)
        return value
    builders = team["builders"]
    if (not isinstance(builders, list) or not 1 <= len(builders) <= TEAM_BUILDERS
            or len(set(map(str, builders))) != len(builders)):
        raise SettingsError(f"builders must be 1-{TEAM_BUILDERS} different agents", f"{field}.builders")
    return Team(known(team["lead"], f"{field}.lead"),
                tuple(known(b, f"{field}.builders.{i}") for i, b in enumerate(builders)),
                known(team["piece_reviewer"], f"{field}.piece_reviewer"),
                known(team["final_reviewer"], f"{field}.final_reviewer"),
                _int(team["max_parallel"], 1, TEAM_PARALLEL, f"{field}.max_parallel"))
```

At the end of `validate`, replace the return with:

```python
    team = _team(raw["team"], {a.id for a in agents})
    return Settings(version, tuple(agents), fleet, team)
```

Archived agents stay valid names here on purpose: archiving an agent must never make the Settings save fail. Use-time checks live in `messenger/team.py` (Task 3).

Defaults (work on raw agent dicts so `upgrade` can call them before validation):

```python
def _provider(agent):
    return agent.get("engine", {}).get("provider", "")


def default_team(agents, max_direct_workers):
    """The team a fresh install or an upgraded file starts with (spec: The team)."""
    usable = [a for a in agents if not a.get("archived") and "direct" in a.get("modes", ())]
    usable = usable or [a for a in agents if not a.get("archived")] or list(agents)
    first = usable[0]["id"]
    lead = next((a["id"] for a in usable if _provider(a) == "frontier"),
                next((a["id"] for a in usable if _provider(a) in AUTO_PROVIDERS), first))
    local = [a for a in usable if _provider(a) in LOCAL_PROVIDERS]
    builders = [a["id"] for a in local] or [lead]
    models = [a.get("engine", {}).get("model", "") for a in local]
    common = max(models, key=models.count) if models else ""
    reviewer = next((a["id"] for a in local if a.get("engine", {}).get("model", "") != common), builders[0])
    return {"lead": lead, "builders": builders[:TEAM_BUILDERS], "piece_reviewer": reviewer,
            "final_reviewer": lead, "max_parallel": max(1, min(3, max_direct_workers))}


def scrub_team(team, agent_id, agents, max_direct_workers):
    """*team* with *agent_id* (being deleted) replaced by the defaults for *agents*."""
    fallback = default_team(agents, max_direct_workers)
    scrubbed = dict(team)
    scrubbed["builders"] = [b for b in team["builders"] if b != agent_id] or fallback["builders"]
    for role in TEAM_ROLES:
        if scrubbed[role] == agent_id:
            scrubbed[role] = fallback[role]
    return scrubbed
```

`migrate` (L502-508): build the document first, then add `"team": default_team(agents, document["fleet"]["max_direct_workers"])`.

Upgrade: `needs_upgrade(raw)` returns true also when `"team" not in raw`; in `upgrade`, after the existing step, add:

```python
    if "team" not in data:
        data["team"] = default_team(data.get("agents", []), data.get("fleet", {}).get("max_direct_workers", 2))
```

(Keep the existing `local_small_endpoint` step guarded by its own check so either upgrade can run alone.)

- [ ] **Step 4: Fixture and delete handler**

`settings_fixture.py`, after `SAMPLE` is defined:

```python
SAMPLE["team"] = fleet_settings.default_team(SAMPLE["agents"], SAMPLE["fleet"]["max_direct_workers"])
```

(import `fleet.settings as fleet_settings` at the top if it is not imported). Do the same in `with_pip` if it rebuilds the document from scratch.

`messenger/server.py` `_delete_agent`: just before the document is saved, after the agent is removed from `document["agents"]`:

```python
        document["team"] = fleet_settings.scrub_team(document["team"], agent_id, document["agents"],
                                                     document["fleet"]["max_direct_workers"])
```

- [ ] **Step 5: Run the tests**

Run: `python3 -m unittest test_fleet_settings test_messenger_settings_api -v 2>&1 | tail -5`
Expected: OK. Then the full suite: `python3 -m unittest discover -p 'test_*.py' 2>&1 | tail -3` → OK (fix any test that compared a whole settings document by adding the `team` key the same way the fixture does).

- [ ] **Step 6: Commit**

```bash
git add fleet/settings.py settings_fixture.py messenger/server.py test_fleet_settings.py test_messenger_settings_api.py
git commit -m "feat(settings): default team section for team jobs"
```

---

### Task 2: Team limits and reviewer pairing in messenger.json

**Files:**
- Modify: `messenger/config.py` (`Config` L85, `load` L197-220)
- Test: `test_messenger_config.py`

**Interfaces:**
- Produces: `config.TEAM_LIMITS: dict[str, int]` = `{"pieces": 12, "lead_runs": 25, "invalid_batches": 2, "review_rounds": 2, "final_rounds": 2, "budget": 200000}`; `Config.review_models: tuple[tuple[str, str], ...]` (default `()`); `Config.team_limits: tuple[tuple[str, int], ...]` (default `()`); `Config.limit(name: str) -> int`.

- [ ] **Step 1: Failing tests** (match the style of the existing `load` tests in `test_messenger_config.py`; they write a JSON file and call `config.load(path)`):

```python
    def test_team_limits_default_and_override(self):
        cfg = self.load_with({})
        self.assertEqual(cfg.limit("pieces"), 12)
        self.assertEqual(cfg.limit("budget"), 200_000)
        cfg = self.load_with({"team": {"pieces": 6}})
        self.assertEqual((cfg.limit("pieces"), cfg.limit("lead_runs")), (6, 25))

    def test_bad_team_limits_and_review_models_are_refused(self):
        for raw in ({"team": {"pieces": 0}}, {"team": {"surprise": 1}}, {"team": []},
                    {"review_models": {"a": 3}}, {"review_models": ["a"]}):
            with self.subTest(raw=raw), self.assertRaises(config.ConfigError):
                self.load_with(raw)

    def test_review_models_keep_their_order(self):
        cfg = self.load_with({"review_models": {"qwen": "gpt-oss", "gpt-oss": "qwen"}})
        self.assertEqual(cfg.review_models, (("qwen", "gpt-oss"), ("gpt-oss", "qwen")))
```

If the test file has no `load_with` helper, add one to the test class:

```python
    def load_with(self, extra):
        raw = {"contacts": [], "repos": [], "password_scrypt": config.hash_password("pw"), **extra}
        path = Path(self.dir.name) / "messenger.json"
        path.write_text(json.dumps(raw))
        return config.load(path, agent_ids=())
```

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_config -v 2>&1 | tail -5` → FAIL.

- [ ] **Step 3: Implement** in `messenger/config.py`:

```python
TEAM_LIMITS = {"pieces": 12, "lead_runs": 25, "invalid_batches": 2, "review_rounds": 2,
               "final_rounds": 2, "budget": 200_000}
```

Add to `Config` (after `public_url`):

```python
    review_models: tuple = ()
    team_limits: tuple = ()

    def limit(self, name):
        return dict(self.team_limits).get(name, TEAM_LIMITS[name])
```

In `load`, before the return:

```python
    team = raw.get("team", {})
    if not isinstance(team, dict) or set(team) - set(TEAM_LIMITS) or any(
            not isinstance(v, int) or isinstance(v, bool) or v < 1 for v in team.values()):
        raise ConfigError(f"team must be an object of positive integers: {', '.join(TEAM_LIMITS)}")
    pairs = raw.get("review_models", {})
    if not isinstance(pairs, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not k or not v
                                          for k, v in pairs.items()):
        raise ConfigError("review_models must map model ids to model ids")
    return Config(contacts, tuple(repos), stored, workers, org, clients, public_url.rstrip("/"),
                  tuple(pairs.items()), tuple(team.items()))
```

`LiveConfig` delegates unknown attributes to the wrapped config, so `cfg.limit(...)` and `cfg.review_models` work in production unchanged.

- [ ] **Step 4: Run** the module tests, then the full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): team limits and reviewer pairing in messenger.json"`

---

### Task 3: Team rules against live settings (`messenger/team.py`)

**Files:**
- Create: `messenger/team.py`
- Test: `test_messenger_team.py`

**Interfaces:**
- Consumes: `fleet_settings.Settings`, `Team`, `TIER_COST`, `ResolvedEngine` (Task 1); `Config.review_models` (Task 2).
- Produces:
  - `team.TeamError(ValueError)` with `.message`, `.field`
  - `team.parse(raw: object) -> dict` (shape check of a job's team JSON; same rules as settings, without the "known agent" check; raises `TeamError`)
  - `team.check(team: dict, settings) -> list[tuple[str, str]]` → `[(field, message)]` for agents that are missing, archived, or lack `direct` mode
  - `team.effective_parallel(team: dict, max_direct_workers: int) -> int`
  - `team.builder_order(team: dict, settings) -> list[dict]` → `[{"agent", "name", "tier", "model"}]`
  - `team.reviewer_engine(builder_model: str, reviewer_model: str, review_models: tuple, local_endpoint: str) -> ResolvedEngine | None`

- [ ] **Step 1: Failing tests** `test_messenger_team.py`:

```python
import unittest

from fleet import settings as fleet_settings
from messenger import team
from settings_fixture import sample


def settings_with(**changes):
    raw = sample()
    for agent in raw["agents"]:
        agent.update(changes.get(agent["id"], {}))
    return fleet_settings.validate(raw)


GOOD = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}


class ParseTests(unittest.TestCase):
    def test_a_good_team_parses(self):
        self.assertEqual(team.parse(GOOD), GOOD)

    def test_bad_shapes_name_their_field(self):
        cases = [({**GOOD, "builders": []}, "team.builders"),
                 ({**GOOD, "builders": ["a", "a"]}, "team.builders"),
                 ({**GOOD, "lead": "Not An Id"}, "team.lead"),
                 ({**GOOD, "max_parallel": 0}, "team.max_parallel"),
                 ({**GOOD, "max_parallel": True}, "team.max_parallel"),
                 ({k: v for k, v in GOOD.items() if k != "lead"}, "team"),
                 ("nope", "team")]
        for raw, field in cases:
            with self.subTest(raw=raw), self.assertRaises(team.TeamError) as caught:
                team.parse(raw)
            self.assertEqual(caught.exception.field, field)


class CheckTests(unittest.TestCase):
    def test_a_team_of_active_direct_agents_passes(self):
        self.assertEqual(team.check(GOOD, settings_with()), [])

    def test_archived_missing_and_ticket_only_agents_are_named(self):
        settings = settings_with(local={"archived": True})
        problems = team.check({**GOOD, "final_reviewer": "ghost"}, settings)
        self.assertIn(("team.builders.0", "Forge is archived"), problems)
        self.assertIn(("team.piece_reviewer", "Forge is archived"), problems)
        self.assertIn(("team.final_reviewer", "no agent ghost"), problems)

    def test_effective_parallel_never_exceeds_the_fleet_limit(self):
        self.assertEqual(team.effective_parallel(GOOD, 2), 2)
        self.assertEqual(team.effective_parallel(GOOD, 10), 3)


class OrderTests(unittest.TestCase):
    def test_builders_are_ordered_cheapest_first_keeping_the_owner_order_within_a_tier(self):
        settings = settings_with()
        order = team.builder_order({**GOOD, "builders": ["frontier", "claude", "local", "codex"]}, settings)
        self.assertEqual([b["agent"] for b in order], ["local", "claude", "codex", "frontier"])
        self.assertEqual(order[0]["tier"], "local")
        self.assertEqual(order[0]["name"], "Forge")


class ReviewerTests(unittest.TestCase):
    PAIRS = (("qwen", "gpt-oss"), ("gpt-oss", "qwen"))

    def test_different_models_keep_the_chosen_reviewer(self):
        self.assertIsNone(team.reviewer_engine("qwen", "gpt-oss", self.PAIRS, "http://l/v1"))

    def test_same_model_swaps_to_the_paired_model_on_the_local_endpoint(self):
        swapped = team.reviewer_engine("qwen", "qwen", self.PAIRS, "http://l/v1")
        self.assertEqual((swapped.runtime, swapped.provider, swapped.model, swapped.endpoint),
                         ("opencode", "local", "gpt-oss", "http://l/v1"))

    def test_unpaired_model_takes_the_first_different_model_in_the_map(self):
        swapped = team.reviewer_engine("mistral", "mistral", self.PAIRS, "http://l/v1")
        self.assertEqual(swapped.model, "qwen")

    def test_no_alternative_means_no_swap(self):
        self.assertIsNone(team.reviewer_engine("qwen", "qwen", (), "http://l/v1"))
```

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_team -v 2>&1 | tail -5` → ERROR (no module).

- [ ] **Step 3: Implement** `messenger/team.py`:

```python
"""Team rules for team jobs: shape, live checks, builder order, reviewer substitution.

The default team lives in fleet settings (fleet/settings.py); a job keeps its
own copy, so these functions take the job's team as a plain dict.
"""

from __future__ import annotations

from fleet import settings as fleet_settings


class TeamError(ValueError):
    def __init__(self, message, field="team"):
        super().__init__(message)
        self.message, self.field = message, field


def parse(raw):
    """The job's team as a clean dict, or TeamError naming the bad field."""
    if not isinstance(raw, dict) or set(raw) != fleet_settings.TEAM_KEYS:
        raise TeamError(f"team needs exactly: {', '.join(sorted(fleet_settings.TEAM_KEYS))}")
    def agent_id(value, field):
        if not isinstance(value, str) or not fleet_settings.ID.fullmatch(value):
            raise TeamError("must name an agent", field)
        return value
    builders = raw["builders"]
    if (not isinstance(builders, list) or not 1 <= len(builders) <= fleet_settings.TEAM_BUILDERS
            or len(set(map(str, builders))) != len(builders)):
        raise TeamError(f"builders must be 1-{fleet_settings.TEAM_BUILDERS} different agents", "team.builders")
    cap = raw["max_parallel"]
    if not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= fleet_settings.TEAM_PARALLEL:
        raise TeamError(f"must be 1-{fleet_settings.TEAM_PARALLEL}", "team.max_parallel")
    return {"lead": agent_id(raw["lead"], "team.lead"),
            "builders": [agent_id(b, f"team.builders.{i}") for i, b in enumerate(builders)],
            "piece_reviewer": agent_id(raw["piece_reviewer"], "team.piece_reviewer"),
            "final_reviewer": agent_id(raw["final_reviewer"], "team.final_reviewer"),
            "max_parallel": cap}


def _slots(team):
    yield "team.lead", team["lead"]
    for i, builder in enumerate(team["builders"]):
        yield f"team.builders.{i}", builder
    yield "team.piece_reviewer", team["piece_reviewer"]
    yield "team.final_reviewer", team["final_reviewer"]


def check(team, settings):
    """[(field, message)] for every slot whose agent cannot work right now."""
    problems = []
    for field, agent_id in _slots(team):
        agent = settings.agent(agent_id)
        if agent is None:
            problems.append((field, f"no agent {agent_id}"))
        elif agent.archived:
            problems.append((field, f"{agent.name} is archived"))
        elif "direct" not in agent.modes:
            problems.append((field, f"{agent.name} does not take direct tasks"))
    return problems


def effective_parallel(team, max_direct_workers):
    return max(1, min(team["max_parallel"], max_direct_workers))


def builder_order(team, settings):
    """The team's usable builders, cheapest first (spec: Builder order)."""
    found = []
    for position, agent_id in enumerate(team["builders"]):
        agent = settings.agent(agent_id)
        if agent is None or agent.archived:
            continue
        tier = agent.engine.provider
        found.append((fleet_settings.TIER_COST.get(tier, 9), position,
                      {"agent": agent.id, "name": agent.name, "tier": tier, "model": agent.engine.model_for()}))
    return [entry for _, _, entry in sorted(found, key=lambda item: item[:2])]


def reviewer_engine(builder_model, reviewer_model, review_models, local_endpoint):
    """A local engine to review with instead, when the reviewer would review its own model."""
    if not builder_model or builder_model != reviewer_model:
        return None
    pairs = dict(review_models)
    model = pairs.get(builder_model) or next(
        (m for pair in review_models for m in pair if m != builder_model), "")
    if not model or model == builder_model:
        return None
    return fleet_settings.ResolvedEngine("opencode", "local", model, local_endpoint)
```

Check `Engine.model_for()` exists with no-arg default (fleet/settings.py L84 lists `model_for(provider=None)`); for an `auto` agent it returns the first model, which is acceptable for the order listing.

- [ ] **Step 4: Run** the module tests → OK; full suite → OK.

- [ ] **Step 5: Commit** `git add messenger/team.py test_messenger_team.py && git commit -m "feat(messenger): team rules for team jobs"`

---

### Task 4: Store support for team jobs

**Files:**
- Modify: `messenger/store.py` (SCHEMA L22-73, `ATTEMPT_FIELDS`/`THREAD_FIELDS` L74-77, `MIGRATIONS` L78-103, `CALLBACK_EVENTS` L21, `request_retry` L324, `new_attempt` L344, `add_events` L432, `settle_opencode_attempt` L448, `events` L467, `last_event_timestamp` L474)
- Test: `test_messenger_store.py`

**Interfaces:**
- Produces (all on `Store`):
  - `create_team(repo: str, instruction: str, team: dict, repos: list[str], *, api_client="", client_ref="", callback_url="") -> str` (state `queued`, kind `team`, `contact = team["lead"]`, id `j-<12 hex>`)
  - `open_team() -> list[dict]` (kind team, state not in `FINAL | {"needs-you"}`, oldest first)
  - `team_threads() -> list[dict]` (all team threads, newest `updated_at` first)
  - `team_threads_in(states) -> list[dict]`
  - `set_team(thread_id, team: dict, repos: list[str])`
  - `team(thread) -> dict` and `repos(thread) -> list[str]` (decode `team_json` / `repos_json`; static helpers usable on rows)
  - `add_checkpoint(thread_id, text)`, `take_checkpoints(thread_id) -> list[str]`, `checkpoints(thread_id) -> list[str]`
  - `add_pieces(thread_id, pieces: list[dict])` (keys `id, repo, title, description, acceptance, builder, depends_on`), `pieces(thread_id) -> list[dict]` (with `depends_on` decoded to a list), `piece(thread_id, piece_id) -> dict | None`, `update_piece(thread_id, piece_id, **fields)` (`PIECE_FIELDS`)
  - `add_review(thread_id, piece_id, kind, round, agent, model, verdict, notes: list[str])`, `reviews(thread_id) -> list[dict]` (`notes` decoded)
  - `record_pull(thread_id, series, pr_number, pr_url, state="open")`
  - `live_attempts(thread_id) -> list[dict]` (finished_at IS NULL, oldest first)
  - `new_attempt(..., piece_id="", role="")`; `add_events(..., piece_id="", role="")`; `settle_opencode_attempt(..., piece_id="", role="")`; `events()` rows gain `piece_id`, `role`; `last_event_timestamp(thread_id, piece_id=None, role=None)`
  - `request_retry` accepts kind `team` in state `needs-you` or `stalled`
  - Constants: `TEAM_STATES = {"queued", "leading", "running", "final-review", "needs-you", "merged", "failed"}`, `PIECE_FIELDS = {"builder", "state", "branch", "starting_sha", "commit_sha", "pr_number", "pr_url", "review_rounds", "rebases", "failures", "note", "checkout", "bd_id"}`; thread columns `lead_runs`, `invalid_batches`, `final_rounds`, `readable_repos_json` (JSON list), `bases_json` (JSON object repo → integration sha when the job started), `bd_parent` (the job's parent bead id) are settable through `set_state(**fields)`

- [ ] **Step 1: Failing tests** in `test_messenger_store.py` (new class; reuse the file's tempdir pattern):

```python
TEAM = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}


class TeamStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "m.db")
        self.tid = self.store.create_team("o/r", "Add co-op", TEAM, ["o/r", "o/kit"])

    def test_a_team_job_is_its_own_kind_and_keeps_its_team(self):
        row = self.store.thread(self.tid)
        self.assertRegex(self.tid, r"^j-[0-9a-f]{12}$")
        self.assertEqual((row["kind"], row["state"], row["contact"]), ("team", "queued", "frontier"))
        self.assertEqual((Store.team(row), Store.repos(row)), (TEAM, ["o/r", "o/kit"]))
        self.assertEqual([t["id"] for t in self.store.open_team()], [self.tid])
        self.assertEqual(self.store.open_direct(), [])

    def test_needs_you_and_final_states_are_not_ticked(self):
        self.store.set_state(self.tid, "needs-you", "lead ran out of runs")
        self.assertEqual(self.store.open_team(), [])
        self.assertEqual([t["id"] for t in self.store.team_threads_in({"needs-you"})], [self.tid])

    def test_pieces_round_trip_and_update(self):
        self.store.add_pieces(self.tid, [
            {"id": "p1", "repo": "o/r", "title": "Sync", "description": "d", "acceptance": "a",
             "builder": "local", "depends_on": []},
            {"id": "p2", "repo": "o/kit", "title": "Lobby", "description": "d", "acceptance": "a",
             "builder": "local", "depends_on": ["p1"]}])
        self.store.update_piece(self.tid, "p2", state="building", branch="team/x-p2")
        pieces = self.store.pieces(self.tid)
        self.assertEqual([(p["id"], p["state"], p["depends_on"]) for p in pieces],
                         [("p1", "pending", []), ("p2", "building", ["p1"])])
        with self.assertRaises(ValueError):
            self.store.update_piece(self.tid, "p1", title="no")

    def test_checkpoints_are_taken_once(self):
        self.store.add_checkpoint(self.tid, "start")
        self.store.add_checkpoint(self.tid, "piece-merged:p1")
        self.assertEqual(self.store.take_checkpoints(self.tid), ["start", "piece-merged:p1"])
        self.assertEqual(self.store.take_checkpoints(self.tid), [])

    def test_attempts_and_events_carry_piece_and_role(self):
        aid = self.store.new_attempt(self.tid, "team/x-p1", "/w", "local", piece_id="p1", role="builder")
        self.assertEqual([a["id"] for a in self.store.live_attempts(self.tid)], [aid])
        self.store.add_events(self.tid, [{"id": "e1", "timestamp": "2026-10-07T10:00:00Z"}],
                              piece_id="p1", role="builder")
        self.store.add_events(self.tid, [{"id": "e2", "timestamp": "2026-10-07T11:00:00Z"}], role="lead")
        events = self.store.events(self.tid)
        self.assertEqual([(e["piece_id"], e["role"]) for e in events], [("p1", "builder"), ("", "lead")])
        self.assertEqual(self.store.last_event_timestamp(self.tid, piece_id="p1", role="builder"),
                         "2026-10-07T10:00:00Z")

    def test_reviews_pulls_and_retry(self):
        self.store.add_review(self.tid, "p1", "piece", 1, "local", "qwen", "changes", ["add a test"])
        self.assertEqual(self.store.reviews(self.tid)[0]["notes"], ["add a test"])
        self.store.record_pull(self.tid, 1, 7, "https://g/o/r/pulls/7")
        self.assertEqual(self.store.pulls(self.tid)[0]["pr_number"], 7)
        self.store.set_state(self.tid, "needs-you", "limit")
        self.assertTrue(self.store.request_retry(self.tid, "retry requested"))

    def test_an_old_database_gains_the_new_columns(self):
        path = Path(self.dir.name) / "old.db"
        with sqlite3.connect(path) as db:
            db.executescript("CREATE TABLE threads (id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, "
                             "tier TEXT, repo TEXT NOT NULL, instruction TEXT, title TEXT, issue INTEGER, "
                             "container TEXT, state TEXT NOT NULL, created_at TEXT NOT NULL, "
                             "updated_at TEXT NOT NULL, version INTEGER NOT NULL);")
        Store(path)
        with sqlite3.connect(path) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
        self.assertTrue({"team_json", "repos_json", "checkpoints_json", "lead_runs"} <= columns)
```

(If the existing migration path cannot start from that minimal `threads` table because other columns are missing too, reuse the old-schema fixture the store tests already have and only assert the new columns.)

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_store -v 2>&1 | tail -5` → FAIL.

- [ ] **Step 3: Implement.** Schema additions (append to `threads`, `attempts`, `events` CREATE statements and to `MIGRATIONS` with identical declarations):

```python
# threads
"team_json": "TEXT NOT NULL DEFAULT ''",
"repos_json": "TEXT NOT NULL DEFAULT '[]'",
"checkpoints_json": "TEXT NOT NULL DEFAULT '[]'",
"readable_repos_json": "TEXT NOT NULL DEFAULT '[]'",
"lead_runs": "INTEGER NOT NULL DEFAULT 0",
"invalid_batches": "INTEGER NOT NULL DEFAULT 0",
"final_rounds": "INTEGER NOT NULL DEFAULT 0",
"bases_json": "TEXT NOT NULL DEFAULT '{}'",
"bd_parent": "TEXT NOT NULL DEFAULT ''",
# attempts
"piece_id": "TEXT NOT NULL DEFAULT ''",
"role": "TEXT NOT NULL DEFAULT ''",
# events
"piece_id": "TEXT NOT NULL DEFAULT ''",
"role": "TEXT NOT NULL DEFAULT ''",
```

New tables in SCHEMA:

```sql
CREATE TABLE IF NOT EXISTS pieces (
  thread_id TEXT NOT NULL, piece_id TEXT NOT NULL, repo TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT NOT NULL, acceptance TEXT NOT NULL, builder TEXT NOT NULL,
  depends_on_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'pending',
  branch TEXT NOT NULL DEFAULT '', starting_sha TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '', pr_number INTEGER, pr_url TEXT NOT NULL DEFAULT '',
  review_rounds INTEGER NOT NULL DEFAULT 0, rebases INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', bd_id TEXT NOT NULL DEFAULT '',
  created_seq INTEGER NOT NULL, PRIMARY KEY (thread_id, piece_id));
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, piece_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL, round INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
  verdict TEXT NOT NULL, notes_json TEXT NOT NULL DEFAULT '[]', merged INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);
```

Field sets:

```python
ATTEMPT_FIELDS = {...existing..., }  # unchanged: piece_id and role are set only at insert
THREAD_FIELDS = {"retries_used", "pr_number", "pr_url", "followups", "planner", "bead_seq",
                 "lead_runs", "invalid_batches", "final_rounds", "readable_repos_json", "bases_json", "bd_parent"}
PIECE_FIELDS = {"builder", "state", "branch", "starting_sha", "commit_sha", "pr_number", "pr_url",
                "review_rounds", "rebases", "failures", "note", "checkout", "bd_id"}
TEAM_STATES = {"queued", "leading", "running", "final-review", "needs-you", "merged", "failed"}
CALLBACK_EVENTS = {"merged": "job.finished", "failed": "job.finished", "stalled": "job.stalled",
                   "needs-you": "job.stalled"}
```

Methods (follow `_connect`/`_bump` usage of the surrounding methods; every write bumps the thread `version` like `set_state` does so the UI stream sees it):

```python
    def create_team(self, repo, instruction, team, repos, *, api_client="", client_ref="", callback_url=""):
        tid = f"j-{secrets.token_hex(6)}"
        stamp = now()
        with closing(self._connect()) as db, db:
            version = self._bump(db)
            db.execute("INSERT INTO threads (id, kind, contact, repo, instruction, state, team_json, "
                       "repos_json, api_client, client_ref, callback_url, created_at, updated_at, version) "
                       "VALUES (?, 'team', ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?)",
                       (tid, team["lead"], repo, instruction, json.dumps(team), json.dumps(repos),
                        api_client, client_ref, callback_url, stamp, stamp, version))
        return tid

    @staticmethod
    def team(row):
        return json.loads(row["team_json"]) if row.get("team_json") else {}

    @staticmethod
    def repos(row):
        return json.loads(row.get("repos_json") or "[]")

    def open_team(self):
        closed = FINAL | {"needs-you"}
        return self._rows(f"SELECT * FROM threads WHERE kind = 'team' AND state NOT IN "
                          f"({','.join('?' * len(closed))}) ORDER BY created_at, rowid", tuple(closed))

    def team_threads(self):
        return self._rows("SELECT * FROM threads WHERE kind = 'team' ORDER BY updated_at DESC, rowid DESC", ())

    def team_threads_in(self, states):
        states = tuple(states)
        return self._rows(f"SELECT * FROM threads WHERE kind = 'team' AND state IN "
                          f"({','.join('?' * len(states))}) ORDER BY created_at, rowid", states)

    def set_team(self, thread_id, team, repos):
        self._touch(thread_id, "team_json = ?, repos_json = ?", (json.dumps(team), json.dumps(repos)))

    def add_checkpoint(self, thread_id, text):
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT checkpoints_json FROM threads WHERE id = ?", (thread_id,)).fetchone()
            pending = json.loads(row["checkpoints_json"]) + [text]
            version = self._bump(db)
            db.execute("UPDATE threads SET checkpoints_json = ?, version = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(pending), version, now(), thread_id))

    def checkpoints(self, thread_id):
        return json.loads(self.thread(thread_id)["checkpoints_json"])

    def take_checkpoints(self, thread_id):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT checkpoints_json FROM threads WHERE id = ?", (thread_id,)).fetchone()
            db.execute("UPDATE threads SET checkpoints_json = '[]' WHERE id = ?", (thread_id,))
        return json.loads(row["checkpoints_json"])
```

Add a private `_touch(thread_id, assignments, params)` helper that runs `UPDATE threads SET <assignments>, version = ?, updated_at = ? WHERE id = ?` inside `_connect` with `_bump`, and use it from `set_team`.

Pieces and reviews:

```python
    def add_pieces(self, thread_id, pieces):
        with closing(self._connect()) as db, db:
            start = db.execute("SELECT COALESCE(MAX(created_seq), 0) FROM pieces WHERE thread_id = ?",
                               (thread_id,)).fetchone()[0]
            for offset, piece in enumerate(pieces, 1):
                db.execute("INSERT INTO pieces (thread_id, piece_id, repo, title, description, acceptance, "
                           "builder, depends_on_json, created_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (thread_id, piece["id"], piece["repo"], piece["title"], piece["description"],
                            piece["acceptance"], piece["builder"], json.dumps(piece["depends_on"]),
                            start + offset))
            self._bump_thread(db, thread_id)

    def pieces(self, thread_id):
        rows = self._rows("SELECT * FROM pieces WHERE thread_id = ? ORDER BY created_seq", (thread_id,))
        for row in rows:
            row["id"] = row.pop("piece_id")
            row["depends_on"] = json.loads(row.pop("depends_on_json"))
        return rows

    def piece(self, thread_id, piece_id):
        return next((p for p in self.pieces(thread_id) if p["id"] == piece_id), None)

    def update_piece(self, thread_id, piece_id, **fields):
        unknown = set(fields) - PIECE_FIELDS
        if unknown:
            raise ValueError(f"not piece fields: {sorted(unknown)}")
        with closing(self._connect()) as db, db:
            sets = ", ".join(f"{name} = ?" for name in fields)
            cursor = db.execute(f"UPDATE pieces SET {sets} WHERE thread_id = ? AND piece_id = ?",
                                (*fields.values(), thread_id, piece_id))
            if cursor.rowcount != 1:
                raise KeyError(piece_id)
            self._bump_thread(db, thread_id)

    def add_review(self, thread_id, piece_id, kind, round_, agent, model, verdict, notes, *, merged=0):
        """*merged*: for a final review, how many pieces were merged when it ran."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO reviews (thread_id, piece_id, kind, round, agent, model, verdict, notes_json, "
                       "merged, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (thread_id, piece_id, kind, round_, agent, model, verdict, json.dumps(notes), merged, now()))
            self._bump_thread(db, thread_id)

    def reviews(self, thread_id):
        rows = self._rows("SELECT * FROM reviews WHERE thread_id = ? ORDER BY id", (thread_id,))
        for row in rows:
            row["notes"] = json.loads(row.pop("notes_json"))
        return rows

    def record_pull(self, thread_id, series, pr_number, pr_url, state="open"):
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO pulls (thread_id, series, pr_number, pr_url, state) VALUES (?, ?, ?, ?, ?) "
                       "ON CONFLICT (thread_id, pr_number) DO UPDATE SET state = excluded.state",
                       (thread_id, series, pr_number, pr_url, state))
            self._bump_thread(db, thread_id)

    def live_attempts(self, thread_id):
        return self._rows("SELECT * FROM attempts WHERE thread_id = ? AND finished_at IS NULL ORDER BY id",
                          (thread_id,))
```

`_bump_thread(db, thread_id)`: `db.execute("UPDATE threads SET version = ?, updated_at = ? WHERE id = ?", (self._bump(db), now(), thread_id))`. The parameter is named `round_` in Python because `round` shadows a builtin; callers pass it positionally.

Tags: `new_attempt` gains `piece_id=""`, `role=""` and inserts them; `add_events` and `settle_opencode_attempt` gain `piece_id=""`, `role=""` and write both columns; `events()` includes `piece_id` and `role` in each returned dict; `last_event_timestamp(thread_id, piece_id=None, role=None)` adds `AND piece_id = ? AND role = ?` when either is given.

`request_retry`: in both statements change `kind = 'direct'` to `kind IN ('direct', 'team')` and `state = 'stalled'` to `state IN ('stalled', 'needs-you')`.

`open_direct`, `direct_threads_in`, `threads_for` and `create_job`'s count already filter `kind = 'direct'`; leave them alone so team jobs never reach the single-agent paths.

- [ ] **Step 4: Run** store tests, then the full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(store): team jobs, pieces, reviews and event tags"`

---

### Task 5: Lead action files and piece readiness (`lead.py`, `pieces.py`)

**Files:**
- Create: `messenger/lead.py`, `messenger/pieces.py`
- Test: `test_messenger_lead.py`, `test_messenger_pieces.py`

**Interfaces:**
- Consumes: `plan._take`, `plan._json`, `plan._clean`, `plan.FIELDS`, `plan.PLAN_LIMIT`.
- Produces:
  - `pieces.ACTIVE = {"building", "reviewing", "publishing", "awaiting-ci"}`; `pieces.active(pieces) -> list`; `pieces.ready(pieces: list[dict], free_slots: int) -> list[dict]`; `pieces.finished(pieces) -> bool` (every non-cancelled piece merged and at least one merged); `pieces.idle(pieces) -> bool` (nothing active and nothing ready)
  - `lead.LEAD_FILE = ".fleet-lead.json"`, `lead.STATE_FILE = ".fleet-lead-state.json"`, `lead.ACTIONS = ("say", "read_repos", "ask_repo", "add_pieces", "reassign", "cancel_pieces", "final_review", "done")`
  - `lead.read_actions(workspace) -> tuple[list[dict] | None, list[str]]` — each action is a one-key dict as in the spec, with text cleaned; `(None, [problem])` for a missing or unreadable file
  - `lead.validate(actions, *, pieces, repos, builders, readable, piece_limit, approved) -> list[str]` (empty list when valid). `pieces`: current piece rows; `repos`: the job's repositories; `builders`: agent ids in the team; `readable`: callable `repo -> bool` (catalog serves it); `piece_limit`: int; `approved`: an approving final review exists since the last merge
  - `lead.lead_state(*, request, messages, repos, builders, pieces, final_reviews, checkpoint, limits) -> dict`

- [ ] **Step 1: Failing tests.** `test_messenger_pieces.py`:

```python
import unittest

from messenger import pieces


def P(pid, state="pending", deps=()):
    return {"id": pid, "state": state, "depends_on": list(deps)}


class ReadyTests(unittest.TestCase):
    def test_ready_needs_every_dependency_merged_and_keeps_creation_order(self):
        rows = [P("p1", "merged"), P("p2", deps=["p1"]), P("p3", deps=["p4"]), P("p4"), P("p5")]
        self.assertEqual([p["id"] for p in pieces.ready(rows, 5)], ["p2", "p4", "p5"])

    def test_ready_respects_cap_and_free_slots(self):
        rows = [P("p1", "building"), P("p2"), P("p3"), P("p4")]
        self.assertEqual([p["id"] for p in pieces.ready(rows, 2)], ["p2", "p3"])
        self.assertEqual(pieces.ready(rows, 0), [])

    def test_stuck_and_cancelled_dependencies_block(self):
        rows = [P("p1", "stuck"), P("p2", deps=["p1"]), P("p3", "cancelled"), P("p4", deps=["p3"])]
        self.assertEqual(pieces.ready(rows, 5), [])
        self.assertTrue(pieces.idle(rows))

    def test_finished_ignores_cancelled_pieces(self):
        self.assertTrue(pieces.finished([P("p1", "merged"), P("p2", "cancelled")]))
        self.assertFalse(pieces.finished([P("p1", "merged"), P("p2", "stuck")]))
        self.assertFalse(pieces.finished([]))
```

`test_messenger_lead.py`:

```python
import json
import os
import tempfile
import unittest
from pathlib import Path

from messenger import lead


def piece(pid, **extra):
    return {"id": pid, "repo": "o/r", "title": "T", "description": "D", "acceptance": "A",
            "builder": "forge", "depends_on": [], **extra}


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ws = Path(self.dir.name)

    def write(self, data):
        (self.ws / lead.LEAD_FILE).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_actions_are_read_cleaned_and_the_file_removed(self):
        self.write({"actions": [{"say": "hi\x07 there"}, {"add_pieces": [piece("p1")]}, {"done": "ok"}]})
        actions, problems = lead.read_actions(self.ws)
        self.assertEqual(problems, [])
        self.assertEqual(actions[0], {"say": "hi there"})
        self.assertEqual(actions[1]["add_pieces"][0]["id"], "p1")
        self.assertFalse((self.ws / lead.LEAD_FILE).exists())

    def test_missing_symlinked_or_malformed_files_are_problems(self):
        self.assertEqual(lead.read_actions(self.ws)[0], None)
        os.symlink("/etc/passwd", self.ws / lead.LEAD_FILE)
        self.assertEqual(lead.read_actions(self.ws)[0], None)
        for bad in ("{", {"actions": "x"}, {"actions": [{"fly": 1}]}, {"actions": [{"say": 1}]},
                    {"actions": [{"say": "a", "done": "b"}]},
                    {"actions": [{"add_pieces": [piece("p1", title="")]}]},
                    {"actions": [{"add_pieces": [piece("P 1")]}]},
                    {"actions": [{"reassign": {"p1": 3}}]}):
            with self.subTest(bad=bad):
                self.write(bad)
                actions, problems = lead.read_actions(self.ws)
                self.assertIsNone(actions)
                self.assertTrue(problems)


class ValidateTests(unittest.TestCase):
    KW = dict(repos=["o/r", "o/kit"], builders=["forge", "clio"], readable=lambda repo: repo.startswith("o/"),
              piece_limit=4, approved=False)

    def check(self, actions, pieces=()):
        return lead.validate(actions, pieces=list(pieces), **self.KW)

    def test_a_good_batch_passes(self):
        self.assertEqual(self.check([{"add_pieces": [piece("p1"), piece("p2", depends_on=["p1"])]},
                                     {"say": "go"}]), [])

    def test_every_rejection_rule(self):
        existing = [dict(piece("p1"), state="merged"), dict(piece("p2"), state="cancelled"),
                    dict(piece("p3"), state="building")]
        cases = {
            "reused id": [{"add_pieces": [piece("p1")]}],
            "unknown dependency": [{"add_pieces": [piece("p4", depends_on=["p9"])]}],
            "cancelled dependency": [{"add_pieces": [piece("p4", depends_on=["p2"])]}],
            "cycle": [{"add_pieces": [piece("p4", depends_on=["p5"]), piece("p5", depends_on=["p4"])]}],
            "repository": [{"add_pieces": [piece("p4", repo="x/y")]}],
            "builder": [{"add_pieces": [piece("p4", builder="nova")]}],
            "limit": [{"add_pieces": [piece("p4"), piece("p5")]}],
            "reassign started": [{"reassign": {"p3": "clio"}}],
            "reassign builder": [{"reassign": {"p9": "clio"}}],
            "cancel merged": [{"cancel_pieces": ["p1"], "why": "x"}],
            "done unapproved": [{"done": "all good"}],
            "read unknown": [{"read_repos": ["z/z"]}],
        }
        for name, actions in cases.items():
            with self.subTest(name):
                self.assertTrue(self.check(actions, existing))

    def test_done_is_allowed_after_an_approving_final_review(self):
        self.assertEqual(lead.validate([{"done": "ok"}], pieces=[], **{**self.KW, "approved": True}), [])


class StateTests(unittest.TestCase):
    def test_state_lists_everything_the_lead_needs(self):
        state = lead.lead_state(request="Add co-op", messages=["also lobby"], repos=["o/r"],
                                builders=[{"agent": "forge", "name": "Forge", "tier": "local", "model": "q"}],
                                pieces=[dict(piece("p1"), state="merged", pr_url="u", note="",
                                             review_notes=["fine"])],
                                final_reviews=[], checkpoint="piece-merged:p1",
                                limits={"pieces_left": 11, "lead_runs_left": 24, "final_reviews_left": 2})
        self.assertEqual(state["request"], "Add co-op")
        self.assertEqual(state["pieces"][0]["review_notes"], ["fine"])
        self.assertEqual(set(state), {"request", "messages", "repos", "builders", "pieces", "final_reviews",
                                      "checkpoint", "limits"})
```

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_pieces test_messenger_lead -v 2>&1 | tail -5` → ERROR.

- [ ] **Step 3: Implement** `messenger/pieces.py`:

```python
"""Piece readiness for team jobs (spec: Pieces)."""

ACTIVE = {"building", "reviewing", "publishing", "awaiting-ci"}


def active(pieces):
    return [p for p in pieces if p["state"] in ACTIVE]


def ready(pieces, free_slots):
    """Pending pieces whose dependencies all merged, in creation order, at most *free_slots*."""
    merged = {p["id"] for p in pieces if p["state"] == "merged"}
    found = [p for p in pieces if p["state"] == "pending" and all(d in merged for d in p["depends_on"])]
    return found[:max(0, free_slots)]


def finished(pieces):
    live = [p for p in pieces if p["state"] != "cancelled"]
    return bool(live) and all(p["state"] == "merged" for p in live)


def idle(pieces):
    return not active(pieces) and not ready(pieces, len(pieces))
```

`messenger/lead.py`:

```python
"""The lead's input and output files for team jobs (spec: Lead actions)."""

from __future__ import annotations

import re

from messenger import plan

LEAD_FILE = ".fleet-lead.json"
STATE_FILE = ".fleet-lead-state.json"
ACTIONS = ("say", "read_repos", "ask_repo", "add_pieces", "reassign", "cancel_pieces", "final_review", "done")
PIECE_ID = re.compile(r"p[0-9]{1,3}")
AGENT_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TEXT_LIMIT = 4000


def _text(value, limit, what):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    cleaned = plan._clean(value)
    if not 1 <= len(cleaned) <= limit:
        raise ValueError(f"{what} needs 1-{limit} characters")
    return cleaned


def _repos(value, what):
    if not isinstance(value, list) or not value or any(not isinstance(r, str) or not REPO.fullmatch(r)
                                                       for r in value):
        raise ValueError(f"{what} must be a list of owner/name")
    return list(value)


def _piece(raw, index):
    if not isinstance(raw, dict):
        raise ValueError(f"piece {index} must be an object")
    pid, repo, builder, deps = raw.get("id"), raw.get("repo"), raw.get("builder"), raw.get("depends_on", [])
    if not isinstance(pid, str) or not PIECE_ID.fullmatch(pid):
        raise ValueError(f"piece {index} needs an id like p1")
    if not isinstance(repo, str) or not REPO.fullmatch(repo):
        raise ValueError(f"piece {pid} needs a repo owner/name")
    if not isinstance(builder, str) or not AGENT_ID.fullmatch(builder):
        raise ValueError(f"piece {pid} needs a builder agent id")
    if not isinstance(deps, list) or any(not isinstance(d, str) or not PIECE_ID.fullmatch(d) for d in deps):
        raise ValueError(f"piece {pid} depends_on must list piece ids")
    clean = {name: _text(raw.get(name), limit, f"piece {pid} {name}") for name, limit in plan.FIELDS.items()}
    return {"id": pid, "repo": repo, "builder": builder, "depends_on": list(dict.fromkeys(deps)), **clean}


def _action(raw):
    if not isinstance(raw, dict) or not raw:
        raise ValueError("each action must be an object")
    kinds = [k for k in raw if k in ACTIONS]
    if len(kinds) != 1:
        raise ValueError(f"each action needs exactly one of: {', '.join(ACTIONS)}")
    kind = kinds[0]
    extra = set(raw) - {kind, "why"}
    if extra:
        raise ValueError(f"unexpected keys in {kind}: {sorted(extra)}")
    value = raw[kind]
    if kind in ("say", "done"):
        return {kind: _text(value, TEXT_LIMIT, kind)}
    if kind == "read_repos":
        return {kind: _repos(value, kind)}
    if kind == "ask_repo":
        return {kind: _repos([value], kind)[0], "why": _text(raw.get("why", "needed"), 500, "why")}
    if kind == "add_pieces":
        if not isinstance(value, list) or not value:
            raise ValueError("add_pieces must be a non-empty list")
        return {kind: [_piece(p, i) for i, p in enumerate(value, 1)]}
    if kind == "reassign":
        if not isinstance(value, dict) or not value or any(
                not isinstance(k, str) or not PIECE_ID.fullmatch(k) or not isinstance(v, str)
                or not AGENT_ID.fullmatch(v) for k, v in value.items()):
            raise ValueError("reassign must map piece ids to agent ids")
        return {kind: dict(value)}
    if kind == "cancel_pieces":
        if not isinstance(value, list) or not value or any(
                not isinstance(p, str) or not PIECE_ID.fullmatch(p) for p in value):
            raise ValueError("cancel_pieces must list piece ids")
        return {kind: list(value), "why": _text(raw.get("why", "cancelled by the lead"), 500, "why")}
    if value is not True:
        raise ValueError("final_review must be true")
    return {kind: True}


def read_actions(workspace):
    """(actions, []) from the lead's file, or (None, [problems]); the file is always removed."""
    raw = plan._take(plan.Path(workspace) / LEAD_FILE, plan.PLAN_LIMIT)
    if raw is None:
        return None, [f"the lead wrote no {LEAD_FILE}"]
    data, problem = plan._json(raw, plan.PLAN_LIMIT)
    if data is None:
        return None, [f"{LEAD_FILE} is {problem}"]
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list):
        return None, [f"{LEAD_FILE} must be {{\"actions\": [...]}}"]
    try:
        return [_action(a) for a in data["actions"]], []
    except ValueError as exc:
        return None, [str(exc)]


def _cycle(edges):
    seen, done = set(), set()
    def visit(node):
        if node in done:
            return False
        if node in seen:
            return True
        seen.add(node)
        found = any(visit(dep) for dep in edges.get(node, ()))
        done.add(node)
        return found
    return any(visit(node) for node in edges)


def validate(actions, *, pieces, repos, builders, readable, piece_limit, approved):
    """Reasons to reject the whole batch (spec: Lead actions); [] when it may be applied."""
    problems = []
    states = {p["id"]: p["state"] for p in pieces}
    edges = {p["id"]: list(p["depends_on"]) for p in pieces}
    added = 0
    for action in actions:
        if "add_pieces" in action:
            for new in action["add_pieces"]:
                if new["id"] in states:
                    problems.append(f"piece id {new['id']} is already used")
                if new["repo"] not in repos:
                    problems.append(f"piece {new['id']}: {new['repo']} is not one of this job's repositories")
                if new["builder"] not in builders:
                    problems.append(f"piece {new['id']}: {new['builder']} is not a builder on this team")
                states[new["id"]] = "pending"
                edges[new["id"]] = new["depends_on"]
                added += 1
            for new in action["add_pieces"]:
                for dep in new["depends_on"]:
                    if dep not in states:
                        problems.append(f"piece {new['id']} depends on unknown piece {dep}")
                    elif states[dep] == "cancelled":
                        problems.append(f"piece {new['id']} depends on cancelled piece {dep}")
        elif "reassign" in action:
            for pid, agent in action["reassign"].items():
                if states.get(pid) not in ("pending", "stuck"):
                    problems.append(f"piece {pid} cannot be reassigned now")
                if agent not in builders:
                    problems.append(f"{agent} is not a builder on this team")
        elif "cancel_pieces" in action:
            for pid in action["cancel_pieces"]:
                if pid not in states or states[pid] in ("merged", "cancelled"):
                    problems.append(f"piece {pid} cannot be cancelled")
        elif "read_repos" in action:
            problems += [f"{r} cannot be read" for r in action["read_repos"] if not readable(r)]
        elif "done" in action and not approved:
            problems.append("done needs an approving final review since the last merge")
    if len(pieces) + added > piece_limit:
        problems.append(f"a job may have at most {piece_limit} pieces")
    if _cycle(edges):
        problems.append("piece dependencies form a cycle")
    return problems


def lead_state(*, request, messages, repos, builders, pieces, final_reviews, checkpoint, limits):
    keep = ("id", "repo", "title", "description", "acceptance", "builder", "depends_on", "state",
            "pr_url", "review_notes", "note")
    return {"request": request, "messages": list(messages), "repos": list(repos), "builders": list(builders),
            "pieces": [{k: p.get(k, "" if k != "review_notes" else []) for k in keep} for p in pieces],
            "final_reviews": list(final_reviews), "checkpoint": checkpoint, "limits": dict(limits)}
```

`plan.Path`: `messenger/plan.py` imports `Path` from `pathlib`; if it does not, import `from pathlib import Path` in `lead.py` and use it directly.

- [ ] **Step 4: Run** both test modules → OK; full suite → OK.

- [ ] **Step 5: Commit** `git add messenger/lead.py messenger/pieces.py test_messenger_lead.py test_messenger_pieces.py && git commit -m "feat(messenger): lead action files and piece readiness"`

---

### Task 6: Verdict files and team prompts (`review.py`, `team_prompts.py`)

**Files:**
- Create: `messenger/review.py`, `messenger/team_prompts.py`
- Test: `test_messenger_review.py`

**Interfaces:**
- Produces:
  - `review.PIECE_FILE = ".fleet-review.json"`, `review.FINAL_FILE = ".fleet-final-review.json"`
  - `review.read_verdict(workspace, kind: "piece" | "final") -> tuple[dict | None, str]` → piece: `{"verdict": "approve" | "changes", "notes": [str]}`; final: `{"verdict": "approve" | "gaps", "gaps": [str]}`; `(None, problem)` otherwise. Notes and gaps: at most 20 items, each cleaned, 1 to 1,000 characters.
  - `team_prompts.lead_prompt(*, main_repo: str, other_repos: list[str]) -> str`
  - `team_prompts.builder_prompt(*, request: str, piece: dict, merged: list[dict], verify_command: str, notes: list[str], previous_failure: str) -> str`
  - `team_prompts.piece_review_prompt(*, request: str, piece: dict, starting_sha: str, lead_note: str) -> str`
  - `team_prompts.final_review_prompt(*, request: str, messages: list[str], pieces: list[dict], bases: dict[str, str]) -> str` (`bases`: repo → starting sha; checkouts under `.fleet-repos/<owner>__<name>/` plus the main repo at the root)

- [ ] **Step 1: Failing tests** `test_messenger_review.py`:

```python
import json
import tempfile
import unittest
from pathlib import Path

from messenger import review, team_prompts


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.ws = Path(self.dir.name)

    def put(self, name, data):
        (self.ws / name).write_text(json.dumps(data))

    def test_piece_verdicts(self):
        self.put(review.PIECE_FILE, {"verdict": "changes", "notes": ["add a test\x00"]})
        self.assertEqual(review.read_verdict(self.ws, "piece"), ({"verdict": "changes", "notes": ["add a test"]}, ""))
        self.assertFalse((self.ws / review.PIECE_FILE).exists())

    def test_final_verdicts(self):
        self.put(review.FINAL_FILE, {"verdict": "gaps", "gaps": ["no lobby"]})
        self.assertEqual(review.read_verdict(self.ws, "final")[0], {"verdict": "gaps", "gaps": ["no lobby"]})

    def test_bad_verdicts(self):
        for data in ({"verdict": "maybe"}, {"verdict": "changes", "notes": "x"}, {"verdict": "approve",
                     "notes": [""]}, [], {"verdict": "gaps", "gaps": ["x"] * 21}):
            with self.subTest(data=data):
                self.put(review.PIECE_FILE, data)
                self.put(review.FINAL_FILE, data)
                self.assertIsNone(review.read_verdict(self.ws, "piece")[0])
                self.assertIsNone(review.read_verdict(self.ws, "final")[0])
        self.assertIsNone(review.read_verdict(self.ws, "piece")[0])


class PromptTests(unittest.TestCase):
    PIECE = {"id": "p2", "repo": "o/r", "title": "Lobby", "description": "Lobby screen", "acceptance": "Two join"}

    def test_lead_prompt_names_its_files_and_rules(self):
        text = team_prompts.lead_prompt(main_repo="o/r", other_repos=["o/kit"])
        for needle in (".fleet-lead-state.json", ".fleet-lead.json", ".fleet-repos/o__kit", "cheapest",
                       "FLEET_CATALOG_URL", "add_pieces", "done"):
            self.assertIn(needle, text)

    def test_builder_prompt_carries_the_piece_and_review_notes(self):
        text = team_prompts.builder_prompt(request="Add co-op", piece=self.PIECE,
                                           merged=[{"title": "Sync", "pr_url": "u1"}],
                                           verify_command="make test", notes=["add a test"], previous_failure="")
        for needle in ("Lobby screen", "Two join", "Sync", "u1", "make test", "add a test", ".fleet-assumptions.md"):
            self.assertIn(needle, text)

    def test_review_prompts_name_their_verdict_files(self):
        self.assertIn(".fleet-review.json", team_prompts.piece_review_prompt(
            request="r", piece=self.PIECE, starting_sha="abc", lead_note=""))
        final = team_prompts.final_review_prompt(request="r", messages=[], pieces=[dict(self.PIECE, pr_url="u")],
                                                 bases={"o/r": "abc", "o/kit": "def"})
        for needle in (".fleet-final-review.json", "git diff abc", ".fleet-repos/o__kit", "git diff def"):
            self.assertIn(needle, final)
```

- [ ] **Step 2: Run** → ERROR.

- [ ] **Step 3: Implement** `messenger/review.py`:

```python
"""Reviewer verdict files for team jobs (spec: Pieces step 3, Final review)."""

from pathlib import Path

from messenger import plan

PIECE_FILE = ".fleet-review.json"
FINAL_FILE = ".fleet-final-review.json"
LIMIT = 65536
ITEMS, ITEM_LIMIT = 20, 1000
SHAPES = {"piece": (PIECE_FILE, ("approve", "changes"), "notes"),
          "final": (FINAL_FILE, ("approve", "gaps"), "gaps")}


def read_verdict(workspace, kind):
    name, verdicts, list_key = SHAPES[kind]
    raw = plan._take(Path(workspace) / name, LIMIT)
    if raw is None:
        return None, f"the reviewer wrote no {name}"
    data, problem = plan._json(raw, LIMIT)
    if not isinstance(data, dict) or data.get("verdict") not in verdicts:
        return None, problem or f"{name} needs a verdict of {' or '.join(verdicts)}"
    items = data.get(list_key, [])
    if not isinstance(items, list) or len(items) > ITEMS:
        return None, f"{list_key} must be a list of at most {ITEMS} items"
    cleaned = [plan._clean(i) if isinstance(i, str) else "" for i in items]
    if any(not 1 <= len(i) <= ITEM_LIMIT for i in cleaned):
        return None, f"each of {list_key} needs 1-{ITEM_LIMIT} characters"
    return {"verdict": data["verdict"], list_key: cleaned}, ""
```

`messenger/team_prompts.py` (keep the existing prompts' tone: never ask questions, never commit or push):

```python
"""Prompts for the lead, builders and reviewers of team jobs."""

from messenger.prompts import PREVIOUS_FAILURE

LEAD_PROMPT = """You lead a team of coding agents on one job. You plan and steer; you never change project files.

Read .fleet-lead-state.json at the workspace root: the owner's request and messages, the job's repositories,
the builders you may use (cheapest first), every piece so far with its state and review notes, past final
reviews, your remaining limits, and the checkpoint that woke you.

The job's main repository {main_repo} is checked out at the workspace root.{others} You may search and read
the owner's other repositories through the catalog at $FLEET_CATALOG_URL (curl $FLEET_CATALOG_URL/ lists its
routes).

Then write .fleet-lead.json at the workspace root and finish:
{{"actions": [ ... ]}} with any of these actions, in order:
  {{"say": "a short message for the owner"}}
  {{"read_repos": ["owner/name"]}}  - check those out read-only under .fleet-repos/ and run you again
  {{"ask_repo": "owner/name", "why": "..."}}  - ask the owner to add a repository pieces may change
  {{"add_pieces": [{{"id": "p1", "repo": "owner/name", "title": "...", "description": "...",
                     "acceptance": "...", "builder": "agent id", "depends_on": []}}]}}
  {{"reassign": {{"p2": "agent id"}}}}  - a pending or stuck piece goes to another builder
  {{"cancel_pieces": ["p3"], "why": "..."}}
  {{"final_review": true}}  - review the whole job now
  {{"done": "summary for the owner"}}  - only after an approving final review

Rules:
- Split the request into pieces small enough for one agent session each, with acceptance criteria a reviewer
  can check. Pieces without dependencies between them run at the same time; add depends_on only where a
  piece needs another's merged code.
- Pieces may only change the job's repositories. Ask for another repository with ask_repo.
- Give each piece to the cheapest builder that can do it well; move a stuck piece to a stronger builder or
  split it.
- Piece ids are p1, p2, ... and are never reused. Titles at most 80 characters.
- Never ask the owner questions you could answer by reading the code; decide and say what you assumed.
"""

BUILDER_PROMPT = """You are one builder on a team job in the repository {repo}.
The owner's request (for context): {request_line}

Your piece: {title}
{description}

Done when: {acceptance}
{merged}{notes}{failure}
Work in this checkout. Add or update tests for your change and run them with: {verify_command}
Do not commit or push. Do not ask questions; decide, and write any assumption to .fleet-assumptions.md.
If the piece is already done in this checkout, write {{"done_already": true, "why": "..."}} to .fleet-bead.json.
"""

PIECE_REVIEW_PROMPT = """You review one piece of a team job before its pull request opens.
The owner's request (for context): {request_line}
The piece: {title}
{description}
Done when: {acceptance}
{lead_note}
See the change with: git diff {starting_sha} HEAD
You may read files and run the tests. Your edits are thrown away; only your verdict counts.

Write .fleet-review.json at the workspace root and finish:
{{"verdict": "approve"}} when the piece meets its acceptance and nothing in it is wrong, or
{{"verdict": "changes", "notes": ["one concrete fix per note"]}}.
Ask for changes only for real defects or unmet acceptance, not for style.
"""

FINAL_REVIEW_PROMPT = """You review a finished team job against the owner's request.

The request:
{request}
{messages}
The pieces that merged:
{pieces}

The repositories, each at its integration branch:
{repos}
You may read files and run tests. Your edits are thrown away.

Write .fleet-final-review.json at the workspace root and finish:
{{"verdict": "approve"}} when the request is met, or
{{"verdict": "gaps", "gaps": ["one missing or broken thing per item"]}}.
"""


def _first_line(text, limit=200):
    return (text.strip().splitlines() or [""])[0][:limit]


def lead_prompt(*, main_repo, other_repos):
    others = "".join(f"\n{repo} is checked out read-only under .fleet-repos/{repo.replace('/', '__')}/."
                     for repo in other_repos)
    return LEAD_PROMPT.format(main_repo=main_repo, others=others)


def builder_prompt(*, request, piece, merged, verify_command, notes, previous_failure):
    done = "".join(f"- {m['title']} ({m.get('pr_url') or 'merged'})\n" for m in merged)
    return BUILDER_PROMPT.format(
        repo=piece["repo"], request_line=_first_line(request), title=piece["title"],
        description=piece["description"], acceptance=piece["acceptance"],
        merged=f"\nAlready merged by the team:\n{done}" if done else "",
        notes="\nThe reviewer asked for these changes:\n" + "".join(f"- {n}\n" for n in notes) if notes else "",
        failure=PREVIOUS_FAILURE.format(reason=previous_failure[:500]) if previous_failure else "",
        verify_command=verify_command)


def piece_review_prompt(*, request, piece, starting_sha, lead_note):
    return PIECE_REVIEW_PROMPT.format(request_line=_first_line(request), title=piece["title"],
                                      description=piece["description"], acceptance=piece["acceptance"],
                                      lead_note=f"The lead's latest note: {lead_note}\n" if lead_note else "",
                                      starting_sha=starting_sha)


def final_review_prompt(*, request, messages, pieces, bases):
    main = next(iter(bases), "")
    repos = []
    for repo, sha in bases.items():
        where = "the workspace root" if repo == main else f".fleet-repos/{repo.replace('/', '__')}/"
        repos.append(f"- {repo} at {where}: the job's changes are `git diff {sha} HEAD` there")
    return FINAL_REVIEW_PROMPT.format(
        request=request, messages="".join(f"The owner later added: {m}\n" for m in messages),
        pieces="".join(f"- {p['title']} in {p['repo']} ({p.get('pr_url') or 'merged'})\n" for p in pieces),
        repos="\n".join(repos))
```

Check `PREVIOUS_FAILURE` in `messenger/prompts.py` (L40): if its placeholder is not `{reason}`, use its actual name.

- [ ] **Step 4: Run** → OK; full suite → OK.

- [ ] **Step 5: Commit** `git add messenger/review.py messenger/team_prompts.py test_messenger_review.py && git commit -m "feat(messenger): reviewer verdicts and team prompts"`

---

### Task 7: Reusable worker helpers in the engine (no behaviour change)

Team jobs start, watch, stop and gate workers exactly as direct threads do. This task moves those pieces of `Engine._launch`, `_start_planning`, `_on_running` and `_on_publishing` into public helpers. The existing engine tests are the proof: they must pass unchanged.

**Files:**
- Modify: `messenger/engine.py`
- Test: `test_messenger_engine_launch.py` (two new tests); all existing `test_messenger_engine_*.py` unchanged

**Interfaces:**
- Produces (all on `Engine`):
  - `Gate = collections.namedtuple("Gate", "candidate consumed reason no_change")` (module level) and `NO_CHANGE = "the agent finished with no change"`
  - `worker_status(attempt) -> str | None` (the OpenCode runtime's status for `runtime == "opencode"`, else `_worker_outcome(worker(attempt))`)
  - `spawn(attempt_id, workdir, name, prompt, provider, resolved, settings, *, use_opencode, resumable=False, read_only=False, writable=()) -> Worker` (an OpenCode worker is recorded on the attempt and its first turn started; a fleet worker is returned for `record_worker`)
  - `record_worker(attempt_id, worker, **fields)` (container, endpoint, key, conversation, `stage="launched"`, runtime, plus *fields*)
  - `abort_spawn(attempt_id, name, exc, *, use_opencode=False) -> str` (stops what started, marks the attempt `launch-failed`, returns the cleaned reason)
  - `finish_worker(thread, attempt, status)` (final events for non-OpenCode workers, stop, reclaim the checkout, record status and `finished_at`; `StopFailed` propagates)
  - `gate(attempt, trusted, clone, settings, consume=lambda workspace: None) -> Gate` (import, whitespace tidy, publication check, `consume`, no-change check, verification; network errors re-raise)

- [ ] **Step 1: Write the two tests for the new public behaviour** in `test_messenger_engine_launch.py` (follow the file's existing setUp; it already patches `recovery.prepare` and `launch.start`):

```python
    def test_gate_reports_no_change_without_verifying(self):
        attempt = {"workspace": str(self.root / "w"), "branch": "b", "starting_sha": "s0"}
        candidate = MagicMock(changed=False, detail="", workspace=self.root / "w-controller")
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.verify") as verify:
            gated = self.eng.gate(attempt, self.root / "w-controller", "https://g/o/r.git", SETTINGS)
        self.assertEqual((gated.reason, gated.no_change), (engine.NO_CHANGE, True))
        verify.assert_not_called()

    def test_gate_consumes_before_verifying(self):
        attempt = {"workspace": str(self.root / "w"), "branch": "b", "starting_sha": "s0"}
        candidate = MagicMock(changed=True, detail="", workspace=self.root / "w-controller")
        order = []
        with patch("fleet.recovery.import_candidate", return_value=candidate), \
             patch("fleet.recovery.publication_rejected", return_value=False), \
             patch.object(engine, "_no_change", return_value=False), \
             patch("fleet.recovery.verify", side_effect=lambda *a: order.append("verify") or MagicMock(passed=True)):
            gated = self.eng.gate(attempt, candidate.workspace, "u", SETTINGS,
                                  lambda ws: order.append("consume") or "notes")
        self.assertEqual((gated.reason, gated.consumed, order), ("", "notes", ["consume", "verify"]))
```

(Use the names the file already defines for the engine instance, temp root and settings; rename `self.eng`, `self.root`, `SETTINGS` to match.)

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_engine_launch -v 2>&1 | tail -5` → ERROR (`no attribute 'gate'`).

- [ ] **Step 3: Add the helpers.** At module level:

```python
import collections

NO_CHANGE = "the agent finished with no change"
# What a finished worker's checkout gave: the verified candidate, what consume() read, and why it was refused.
Gate = collections.namedtuple("Gate", "candidate consumed reason no_change")
```

In `Engine` (next to `_worker_outcome`):

```python
    def worker_status(self, attempt):
        """The attempt's terminal status, or None while its worker runs."""
        if attempt["runtime"] == "opencode":
            return self.opencode_runtime.status(attempt)
        return self._worker_outcome(self.worker(attempt))

    def spawn(self, attempt_id, workdir, name, prompt, provider, resolved, settings, *, use_opencode,
              resumable=False, read_only=False, writable=()):
        """Start one worker in a prepared checkout. An OpenCode worker is recorded here;
        a fleet worker is returned for record_worker once the caller is ready."""
        if use_opencode:
            models = {"model": resolved.model, "base_url": resolved.endpoint} if resolved else {}
            worker = self.opencode_runtime.launch(str(workdir), name, **models)
            self.store.update_attempt(attempt_id, endpoint=worker.endpoint,
                                      key=worker.key, conversation=worker.conversation, stage="launched")
            self.opencode_runtime.start_turn(self.store.attempt(attempt_id), prompt)
            return worker
        claude_state = None
        if resumable and provider == "claude":
            from fleet import claude_worker
            claude_state = claude_worker.ensure_state_dir(claude_worker.state_dir(workdir))
        extra = {"engine": resolved} if resolved is not None else {}
        options = {"read_only": True, "writable": tuple(writable)} if read_only else {}
        worker, token = launch.start(str(workdir), prompt, provider, settings=settings, name=name,
                                     on_worker=lambda n: self.store.update_attempt(attempt_id, container=n),
                                     claude_state=claude_state, **options, **extra)
        if worker.runtime == isolation.CLAUDE_CODE and token:
            self._grants[worker.container] = token
        return worker

    def record_worker(self, attempt_id, worker, **fields):
        self.store.update_attempt(attempt_id, container=worker.container, endpoint=worker.endpoint,
                                  key=worker.key, conversation=worker.conversation, stage="launched",
                                  runtime=ATTEMPT_RUNTIMES.get(worker.runtime, "openhands"), **fields)

    def abort_spawn(self, attempt_id, name, exc, *, use_opencode=False):
        """Stop a worker whose launch raised and finish its attempt; returns why, for the thread."""
        cleanup = ""
        try:
            if use_opencode:
                self._stop_attempt(self.store.attempt(attempt_id))
            else:
                launch.stop_and_revoke(name)
        except Exception as stop_exc:  # noqa: BLE001 - the container may still be running
            cleanup = f"; cleanup failed: {self._clean(stop_exc, 200)}"
        # Finished, with the name kept: the next tick waits for it and the reaper stops it.
        self.store.update_attempt(attempt_id, status="launch-failed", container=name,
                                  detail=self._clean(exc) + cleanup, finished_at=now())
        return f"{self._clean(exc, 300)}{cleanup}"

    def finish_worker(self, thread, attempt, status):
        """Stop a worker that reached *status* and record it; StopFailed propagates."""
        if attempt["runtime"] != "opencode":
            self._cache_final_events(thread, attempt)
        self._stop_attempt(attempt)
        isolation.reclaim_candidate(attempt["workspace"])
        self.store.update_attempt(attempt["id"], status=status, finished_at=now())

    def gate(self, attempt, trusted, clone, settings, consume=lambda workspace: None):
        """Import a finished worker's checkout into *trusted* and run every publication check."""
        start = attempt["starting_sha"]
        try:
            candidate = recovery.import_candidate(attempt["workspace"], trusted, clone, attempt["branch"],
                                                  token=self.token, starting_sha=start)
            if candidate and candidate.changed and candidate.detail.startswith(tidy.CHECK_PREFIX):
                # Whitespace the agent left behind is fixed here, not held against it.
                tidy.strip_whitespace(candidate.workspace, start)
                candidate = recovery.inspect_trusted(candidate.workspace)
            rejected = bool(candidate and candidate.changed and recovery.publication_rejected(candidate))
        except Exception as exc:  # noqa: BLE001 - an unimportable candidate is a failed attempt
            if self._network(exc):
                raise  # the clone from Gitea failed: step() keeps the thread waiting
            return Gate(None, None, f"the candidate could not be imported: {self._clean(exc, 300)}", False)
        if not candidate or not candidate.changed:
            return Gate(candidate, None, NO_CHANGE, True)
        if rejected:
            return Gate(candidate, None, tidy.summarize(self._clean(candidate.detail, 4000)), False)
        consumed = consume(candidate.workspace)
        if _no_change(candidate.workspace, start):
            return Gate(candidate, consumed, NO_CHANGE, True)
        verification = recovery.verify(candidate, settings["verify_command"])
        if not verification.passed:
            return Gate(candidate, consumed, self._verification_reason(verification.detail, settings), False)
        return Gate(candidate, consumed, "", False)
```

`_cache_final_events` passes the attempt's tags when it has a role, so team events land under the right piece:

```python
    def _cache_final_events(self, thread, attempt):
        """The poller may not have read the last events; read them before the stop."""
        tags = {"piece_id": attempt["piece_id"], "role": attempt["role"]} if attempt.get("role") else {}
        try:
            self.store.add_events(thread["id"], worker_events.fetch_events(
                self.worker(attempt), self.store.last_event_timestamp(thread["id"], **tags)),
                bead_seq=attempt["bead_seq"], series=attempt["series"], **tags)
        except Exception as exc:  # noqa: BLE001 - never blocks the stop
            print(f"messenger: {thread['id']} final events unavailable: {self._clean(exc)}",
                  file=sys.stderr)
```

- [ ] **Step 4: Use them in the existing paths.**

`_launch`, inside the `try` after the prompt is built, replace the `if use_opencode: ... else: ...` block with:

```python
            worker = self.spawn(attempt_id, workdir, name, prompt, provider, resolved, settings,
                                use_opencode=use_opencode, resumable=True)
```

and the `except` body up to `reason = ...` with:

```python
        except Exception as exc:  # noqa: BLE001 - hand the thread back to the queue
            reason = f"launch failed: {self.abort_spawn(attempt_id, name, exc, use_opencode=use_opencode)}"
```

(keep the launch-failure counting that follows). After the loop marking messages delivered:

```python
        if not use_opencode:
            self.record_worker(attempt_id, worker)
```

`_start_planning`: the `launch.start(...)` call becomes

```python
            worker = self.spawn(attempt_id, workdir, name, prompt, planner, resolved,
                                dict(settings, broker_budget=budget), use_opencode=False,
                                read_only=True, writable=(plan.PLAN_FILE,))
```

its `except` becomes

```python
        except Exception as exc:  # noqa: BLE001 - a planner that cannot start means one bead
            reason = self.abort_spawn(attempt_id, name, exc)
            self._store_plan(thread, self._fallback_plan(thread), "fallback", f"planner could not start: {reason}")
            return
        self.record_worker(attempt_id, worker, starting_sha=sha)
```

`_on_running`: `status = self.worker_status(attempt)`, and the four lines from `if attempt["runtime"] != "opencode": self._cache_final_events(...)` to `self.store.update_attempt(attempt["id"], status=status, finished_at=now())` become `self.finish_worker(thread, attempt, status)`.

`_on_publishing` `stage == "launched"` branch, from `try:` to the verification check, becomes:

```python
        if attempt["stage"] == "launched":
            def consume(workspace):
                return (extract_assumptions(workspace),
                        naming.read_request(workspace) if thread["repo_created"] else None)
            gated = self.gate(attempt, trusted, self.git.clone_url(repo), settings, consume)
            if gated.reason:
                return self._fail_attempt(thread, attempt, gated.reason)
            candidate, (assumptions, request) = gated.candidate, gated.consumed
            subject = neutralize(thread["instruction"].splitlines()[0][:60])
```

(The rest of the branch — commit, PR body, repository request — is unchanged.) Leave `_publish_bead` as it is: its no-change path reads `.fleet-bead.json` and is covered by its own tests.

- [ ] **Step 5: Run every engine test and the full suite**

Run: `python3 -m unittest test_messenger_engine_launch test_messenger_engine_publish test_messenger_engine_beads test_messenger_engine_ci test_messenger_engine_newrepo -v 2>&1 | tail -5` → OK, then `python3 -m unittest discover -p 'test_*.py' 2>&1 | tail -3` → OK. A test that patched `launch.start` and now sees `read_only`/`writable` only when asked keeps passing because `spawn` passes them only for read-only workers.

- [ ] **Step 6: Commit** `git commit -am "refactor(engine): reusable worker start, finish and gate helpers"`

---

### Task 8: Team runner: starting a job and running the lead

**Files:**
- Create: `messenger/team_engine.py`, `team_fixture.py` (test helper, repo root of `OpenHands/devhost` like `settings_fixture.py`)
- Modify: `messenger/engine.py` (`__init__`, `tick`, `running_count`, `post_message`, `retry`), `messenger/store.py` (`live_team_attempts`)
- Test: `test_messenger_team_lead.py`

**Interfaces:**
- Consumes: Task 3 `team.check`, `team.builder_order`; Task 4 store methods; Task 5 `lead.*`, `pieces.*`; Task 6 `team_prompts.lead_prompt`; Task 7 helpers.
- Produces:
  - `Engine.team: TeamRunner` (created in `Engine.__init__`), `Engine.tick()` also runs `self.team.tick()`
  - `TeamRunner(engine)` with `tick()`, `step(job)`, `recover()` (Task 12), `_live(job, role, piece_id="") -> dict | None`, `_start(job, *, role, agent, provider, workdir, clone, source, branch, prompt, settings, piece_id="", resolved=None, read_only=False, writable=(), extra_repos=(), files=None) -> (attempt_id | None, problem: str)`, `_needs_you(job, reason)`, `_say(job, text, attempt_id)`
  - `Store.live_team_attempts() -> int`
  - `team_engine.SAY_TYPE = "fleet.say"`: lead messages stored as events `{"id", "timestamp", "type": "fleet.say", "text"}` with `role="lead"`
  - Checkpoint texts: `start`, `owner-message`, `retry`, `team-changed`, `restarted`, `read-repos-ready`, `piece-merged:<id>`, `piece-stuck:<id>`, `builder-removed:<agent>:<id>`, `final-review-done`, `final-review-failed`, `rejected: <reasons>`

- [ ] **Step 1: Write the shared fixture** `team_fixture.py`:

```python
"""A team job on a real Store and LiveConfig, with Docker, git and Gitea faked."""

from __future__ import annotations

import itertools
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet.isolation import Worker
from messenger import agents, engine
from messenger.config import Config
from messenger.store import Store
from settings_fixture import sample

SETTINGS = {"integration_branch": "integration", "verify_command": "python -m unittest",
            "broker_budget": 3_000_000, "broker_deadline_seconds": 7200}
TEAM = {"lead": "frontier", "builders": ["local", "codex"], "piece_reviewer": "claude",
        "final_reviewer": "frontier", "max_parallel": 3}


def piece(pid, repo="o/r", builder="local", deps=()):
    return {"id": pid, "repo": repo, "title": f"Piece {pid}", "description": f"build {pid}",
            "acceptance": f"{pid} works", "builder": builder, "depends_on": list(deps)}


def _prepared(workdir, *args, **kwargs):
    (Path(workdir) / ".git").mkdir(parents=True, exist_ok=True)
    return Path(workdir), f"sha-{Path(workdir).name}"


class TeamCase(unittest.TestCase):
    workers = 4

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        raw = sample()
        raw["fleet"]["max_direct_workers"] = self.workers
        raw["team"] = dict(TEAM)
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.cfg = agents.LiveConfig(Config((), ("o/r", "o/kit"), "x:y", self.workers), self.root / "fleet.json")
        self.store = Store(self.root / "m.db")
        self.git = MagicMock()
        self.git.settings.return_value = SETTINGS
        self.git.clone_url.side_effect = lambda repo: f"https://g/{repo}.git"
        numbers = itertools.count(1)
        self.git.open_pull.side_effect = lambda repo, **kw: {"number": (n := next(numbers)),
                                                             "html_url": f"https://g/{repo}/pulls/{n}"}
        self.cap = MagicMock()
        self.cap.decide.side_effect = lambda c: (("local", "") if c.tier in ("local", "local-small")
                                                 else ("claude", ""))
        self.mirror = None
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                 token="T", mirror=self.mirror)
        names = (f"fleet-direct-{i:016x}" for i in itertools.count(1))
        self.status = {}  # attempt id -> terminal status
        self.gated = {}   # attempt id -> engine.Gate
        patches = [
            patch("fleet.recovery.prepare", side_effect=_prepared),
            patch("fleet.recovery.commit", side_effect=lambda candidate, message: f"commit-{candidate.workspace.name}"),
            patch("fleet.recovery.push"),
            patch("fleet.isolation.new_direct_name", side_effect=lambda: next(names)),
            patch("fleet.isolation.running_containers", return_value=set()),
            patch("fleet.isolation.reclaim_candidate"),
            patch("fleet.launch.start", side_effect=lambda workdir, prompt, provider, **kw:
                  (Worker(kw["name"], "http://e", "k", "conv"), "")),
            patch("fleet.launch.stop_and_revoke"),
            patch("messenger.worker_events.fetch_events", return_value=[]),
            patch.object(engine.Engine, "worker_status", lambda eng, attempt: self.status.get(attempt["id"])),
            patch.object(engine.Engine, "gate", lambda eng, attempt, trusted, clone, settings, consume=None:
                         self.gated.get(attempt["id"]) or self.good_gate(trusted, consume)),
        ]
        for p in patches:
            started = p.start()
            self.addCleanup(p.stop)
            if getattr(p, "attribute", "") == "start" and p.getter().__name__ == "fleet.launch":
                self.launch = started  # tests read launch.start's calls through self.launch
        self.job = self.store.create_team("o/r", "Add co-op mode", dict(TEAM), ["o/r", "o/kit"])

    @staticmethod
    def good_gate(trusted, consume):
        candidate = MagicMock(changed=True, detail="", workspace=Path(trusted))
        Path(trusted).mkdir(parents=True, exist_ok=True)
        return engine.Gate(candidate, consume(Path(trusted)) if consume else None, "", False)

    def tick(self):
        self.eng.team.step(self.store.thread(self.job))

    def thread(self):
        return self.store.thread(self.job)

    def live(self, role, piece_id=""):
        return self.eng.team._live(self.thread(), role, piece_id)

    def finish(self, role, piece_id="", files=None, status="FINISHED"):
        attempt = self.live(role, piece_id)
        self.assertIsNotNone(attempt, f"no live {role} {piece_id}")
        for name, data in (files or {}).items():
            path = Path(attempt["workspace"]) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data if isinstance(data, str) else json.dumps(data))
        self.status[attempt["id"]] = status
        return attempt

    def lead_says(self, *actions):
        self.finish("lead", files={".fleet-lead.json": {"actions": list(actions)}})
        self.tick()

    def review(self, piece_id, verdict, notes=()):
        self.finish("piece-review", piece_id, {".fleet-review.json": {"verdict": verdict, "notes": list(notes)}})
        self.tick()
```

`self.launch` is the `launch.start` mock: `self.launch.call_args` gives `(workdir, prompt, provider)` and the keywords (`settings`, `read_only`, `writable`, ...). If the `getter().__name__` check reads awkwardly, keep the `launch.start` patcher in its own variable and set `self.launch = launch_patcher.start()` instead.

- [ ] **Step 2: Write the failing tests** `test_messenger_team_lead.py`:

```python
import json
import unittest
from pathlib import Path

from messenger import lead
from team_fixture import TEAM, TeamCase, piece


class StartTests(TeamCase):
    def test_a_new_job_starts_its_lead_read_only_with_every_repository(self):
        self.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("leading", 1))
        attempt = self.live("lead")
        args, kwargs = self.launch.call_args
        self.assertEqual(args[2], "claude")
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-lead.json",)))
        self.assertLessEqual(kwargs["settings"]["broker_budget"], 200_000)
        state = json.loads((Path(attempt["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual((state["request"], state["checkpoint"]), ("Add co-op mode", "start"))
        self.assertEqual([b["agent"] for b in state["builders"]], ["local", "codex"])
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__kit" / ".git").is_dir())
        self.assertEqual(set(json.loads(job["bases_json"])), {"o/r", "o/kit"})

    def test_a_team_with_an_archived_lead_needs_you_before_anything_starts(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "frontier")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        job = self.thread()
        self.assertEqual(job["state"], "needs-you")
        self.assertIn("archived", job["reason"])
        self.assertIsNone(self.live("lead"))


class ActionTests(TeamCase):
    def test_add_pieces_starts_the_ready_ones_and_say_reaches_the_timeline(self):
        self.tick()
        self.lead_says({"say": "Two pieces."},
                       {"add_pieces": [piece("p1"), piece("p2", deps=["p1"]), piece("p3", "o/kit", "codex")]})
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "building", "p2": "pending", "p3": "building"})
        self.assertEqual(self.thread()["state"], "running")
        says = [e for e in self.store.events(self.job) if e["event"].get("type") == "fleet.say"]
        self.assertEqual((says[0]["event"]["text"], says[0]["role"]), ("Two pieces.", "lead"))

    def test_an_invalid_batch_is_refused_whole_and_the_lead_reruns_with_the_reasons(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", "x/y")]})
        self.assertEqual(self.store.pieces(self.job), [])
        self.assertEqual(self.thread()["invalid_batches"], 1)
        self.tick()  # the rejection checkpoint wakes the lead again
        attempt = self.live("lead")
        state = json.loads((Path(attempt["workspace"]) / lead.STATE_FILE).read_text())
        self.assertIn("not one of this job's repositories", state["checkpoint"])

    def test_two_invalid_batches_in_a_row_need_you(self):
        self.tick()
        self.lead_says({"done": "nothing"})
        self.tick()
        self.lead_says({"done": "nothing"})
        self.assertEqual(self.thread()["state"], "needs-you")

    def test_read_repos_stops_the_batch_and_reruns_the_lead_with_them_checked_out(self):
        self.git.repo_exists.return_value = True
        self.tick()
        self.lead_says({"read_repos": ["o/lib"]}, {"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.pieces(self.job), [])  # stopped at read_repos
        self.tick()
        workspace = Path(self.live("lead")["workspace"])
        self.assertTrue((workspace / ".fleet-repos" / "o__lib" / ".git").is_dir())

    def test_the_lead_run_limit_needs_you(self):
        self.store.set_state(self.job, "leading", "", lead_runs=25)
        self.store.add_checkpoint(self.job, "start")
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("25", self.thread()["reason"])

    def test_owner_messages_wake_the_lead_and_reach_its_state(self):
        self.tick()
        self.lead_says({"say": "waiting"})
        self.eng.post_message(self.job, "also add a lobby")
        self.tick()
        state = json.loads((Path(self.live("lead")["workspace"]) / lead.STATE_FILE).read_text())
        self.assertEqual((state["messages"], state["checkpoint"]), (["also add a lobby"], "owner-message"))

    def test_a_lead_that_leaves_nothing_to_do_needs_you(self):
        self.tick()
        self.lead_says({"say": "hmm"})
        self.assertEqual(self.thread()["state"], "needs-you")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run** `python3 -m unittest test_messenger_team_lead -v 2>&1 | tail -5` → ERROR (no `team_engine`).

- [ ] **Step 4: Implement.** `messenger/store.py`:

```python
    def live_team_attempts(self):
        """Unfinished attempts of team jobs: workers that count against the fleet limit."""
        return self._rows("SELECT COUNT(*) AS n FROM attempts JOIN threads ON threads.id = attempts.thread_id"
                          " WHERE threads.kind = 'team' AND attempts.finished_at IS NULL")[0]["n"]
```

`messenger/engine.py`:

```python
    # in __init__, last line:
        from messenger.team_engine import TeamRunner  # imports this module
        self.team = TeamRunner(self)

    def running_count(self):
        direct = sum(1 for t in self.store.open_direct() if t["state"] in {"starting", "planning", "running"})
        return direct + self.store.live_team_attempts()

    def tick(self):
        with self.lock:
            self._start_follow_ups()
            for thread in self.store.open_direct():
                self.step(thread)
            self.team.tick()
```

`post_message`: accept team jobs and wake their lead:

```python
        if thread is None or thread["kind"] not in ("direct", "team"):
            raise PermissionError("ticket threads are read-only; use the Gitea issue")
        ...
        self.store.add_message(thread_id, text)
        if thread["kind"] == "team":
            self.store.add_checkpoint(thread_id, "owner-message")
        self._wake()
```

`retry`:

```python
    def retry(self, thread_id):
        """Record a retry request on a stalled thread or a team job that needs you; the engine applies it."""
        thread = self.store.thread(thread_id)
        if thread and thread["kind"] == "team" and thread["state"] == "needs-you":
            self.store.add_checkpoint(thread_id, "retry")
            self._wake()
        elif thread and thread["kind"] == "direct" and self.store.request_retry(thread_id, RETRY_REQUESTED):
            self._wake()
```

`messenger/team_engine.py` (this task's part; Tasks 9-12 add methods to the same class):

```python
"""Drive team jobs: a lead plans pieces, builders build them, reviewers check them.

Every tick advances each piece one step, then the lead, then the final
review, then derives the job's state from what is live. Each step records its
effect before the next, so a restart resumes rather than repeats (Task 12).
"""

from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

from fleet import isolation, launch, project, recovery, usage
from messenger import engine as base
from messenger import lead, pieces, review, team as team_rules, team_prompts
from messenger.store import Store, now

SAY_TYPE = "fleet.say"
BUILDER_GONE = "its builder left the team; waiting for the lead"
FRONTIER = {"claude", "codex"}


def repo_dir(repo):
    return f".fleet-repos/{repo.replace('/', '__')}"


class TeamRunner:
    def __init__(self, engine):
        self.e = engine
        self.store = engine.store

    # -- the loop
    def tick(self):
        for job in self.store.team_threads_in({"needs-you"}):
            if self.store.checkpoints(job["id"]):
                self._resume(job)
        for job in self.store.open_team():
            self.step(job)

    def step(self, job):
        try:
            self._advance(job)
        except Exception as exc:  # noqa: BLE001 - a job's failure is its own state
            try:
                self._failed(job, exc)
            except Exception:  # noqa: BLE001 - step never raises
                pass
        else:
            self.e._failures.pop(job["id"], None)

    def _failed(self, job, exc):
        detail = self.e._clean(exc, 300)
        print(f"messenger: {job['id']} {job['state']}: {detail}", file=sys.stderr)
        count, first_at = self.e._failures.get(job["id"], (0, self.e.clock()))
        count += 1
        self.e._failures[job["id"]] = (count, first_at)
        if count >= base.MAX_STEP_FAILURES and self.e.clock() - first_at >= base.GIVE_UP_AFTER_SECONDS:
            self.e._failures.pop(job["id"], None)
            self._needs_you(job, f"stopped after repeated errors: {detail}")
        else:
            self.store.set_state(job["id"], job["state"], f"waiting: {detail}")

    def _resume(self, job):
        """A message, a retry or a team change wakes a job that needs you; its counters start afresh."""
        self.store.set_state(job["id"], "leading", "", lead_runs=0, invalid_batches=0, final_rounds=0)

    def _advance(self, job):
        settings = self.e.cfg.settings()
        team = Store.team(job)
        if job["state"] == "queued":
            self.store.add_checkpoint(job["id"], "start")
            self.store.set_state(job["id"], "leading", "")
            job = self.store.thread(job["id"])
        if self._roles_missing(job, team, settings):
            return
        self._advance_pieces(job, team, settings)   # Task 9
        self._advance_lead(self.store.thread(job["id"]), team, settings)
        self._advance_final(self.store.thread(job["id"]), team, settings)  # Task 11
        self._settle(self.store.thread(job["id"]))

    def _roles_missing(self, job, team, settings):
        """Needs-you for a lead or reviewer who cannot work; a gone builder's pending pieces wait for the lead."""
        problems = dict(team_rules.check(team, settings))
        for field in ("team.lead", "team.piece_reviewer", "team.final_reviewer"):
            if field in problems:
                self._needs_you(job, f"{problems[field]}; change the team to continue")
                return True
        usable = {b["agent"] for b in team_rules.builder_order(team, settings)} & set(team["builders"])
        for p in self.store.pieces(job["id"]):
            if p["state"] == "pending" and p["builder"] not in usable and p["note"] != BUILDER_GONE:
                self.store.update_piece(job["id"], p["id"], note=BUILDER_GONE)
                self.store.add_checkpoint(job["id"], f"builder-removed:{p['builder']}:{p['id']}")
        return False

    def _settle(self, job):
        """The job's state from what is live; needs-you when nothing is left to wake anyone."""
        if job["state"] in base_final() | {"needs-you"}:
            return
        rows = self.store.pieces(job["id"])
        if self._live(job, "lead"):
            state = "leading"
        elif self._live(job, "final-review"):
            state = "final-review"
        elif pieces.active(rows) or self._startable(job, rows):
            state = "running"
        elif self.store.checkpoints(job["id"]):
            state = "leading"
        else:
            return self._needs_you(job, "the lead finished with nothing left to run; send a message or retry")
        if state != job["state"]:
            self.store.set_state(job["id"], state, job["reason"])

    def _needs_you(self, job, reason):
        self.store.set_state(job["id"], "needs-you", reason)

    # -- workers
    def _live(self, job, role, piece_id=""):
        return next((a for a in self.store.live_attempts(job["id"])
                     if a["role"] == role and a["piece_id"] == piece_id), None)

    def _attempts(self, job, role, piece_id=""):
        return [a for a in self.store.attempts(job["id"]) if a["role"] == role and a["piece_id"] == piece_id]

    def _repo_settings(self, repo):
        return self.e._settings({"repo": repo, "repo_created": 0})

    def _budget(self, settings, provider):
        if provider not in FRONTIER:
            return settings
        cap = self.e.cfg.limit("budget")
        return dict(settings, broker_budget=min(settings.get("broker_budget", project.DEFAULTS["broker_budget"]), cap))

    def _start(self, job, *, role, agent, provider, workdir, clone, source, branch, prompt, settings,
               piece_id="", resolved=None, read_only=False, writable=(), extra_repos=(), files=None):
        """Prepare a checkout (plus read-only *extra_repos* inside it) and start one worker.

        Returns (attempt id, "") or (None, why it could not start). *extra_repos* are
        (repo, source) pairs, checked out under .fleet-repos/; their starting shas
        are returned through self.prepared.
        """
        resolved = resolved or self.e.cfg.engine_for(agent, provider)
        use_opencode = (not read_only and provider in usage.LOCAL_TIERS and self.e.opencode_runtime is not None)
        model = (resolved.model if resolved else
                 self.e.opencode_runtime.model if use_opencode else launch.launched_model(provider))
        attempt_id = self.store.new_attempt(job["id"], branch, str(workdir), provider,
                                            runtime="opencode" if use_opencode else "openhands", model=model,
                                            piece_id=piece_id, role=role)
        name = isolation.new_direct_name()
        self.store.update_attempt(attempt_id, container=name)  # before Docker can run it
        self.prepared = {}
        try:
            _, sha = recovery.prepare(workdir, clone, branch, token=self.e.token, source=source)
            self.store.update_attempt(attempt_id, starting_sha=sha)
            for repo, repo_source in extra_repos:
                _, self.prepared[repo] = recovery.prepare(Path(workdir) / repo_dir(repo), self.e.git.clone_url(repo),
                                                          branch, token=self.e.token, source=repo_source)
            for file_name, text in (files or {}).items():
                (Path(workdir) / file_name).write_text(text)
            worker = self.e.spawn(attempt_id, workdir, name, prompt, provider, resolved, settings,
                                  use_opencode=use_opencode, read_only=read_only, writable=writable)
        except Exception as exc:  # noqa: BLE001 - the caller decides what a failed start means
            return None, self.e.abort_spawn(attempt_id, name, exc, use_opencode=use_opencode)
        if not use_opencode:
            self.e.record_worker(attempt_id, worker)
        return attempt_id, ""

    def _say(self, job, text, attempt_id):
        stamp = now()
        self.store.add_events(job["id"], [{"id": f"say-{attempt_id}-{secrets.token_hex(4)}", "timestamp": stamp,
                                           "type": SAY_TYPE, "text": text}], role="lead")

    # -- the lead
    def _advance_lead(self, job, team, settings):
        attempt = self._live(job, "lead")
        if attempt is not None:
            status = self.e.worker_status(attempt)
            if not status:
                return
            self.e.finish_worker(job, attempt, status)
            return self._lead_finished(self.store.thread(job["id"]), team, settings, attempt, status)
        if self._live(job, "final-review") or not self.store.checkpoints(job["id"]):
            return
        if job["lead_runs"] >= self.e.cfg.limit("lead_runs"):
            return self._needs_you(job, f"the lead used all {self.e.cfg.limit('lead_runs')} runs")
        self._start_lead(job, team, settings)

    def _start_lead(self, job, team, settings_doc):
        contact = self.e.cfg.contact(team["lead"])
        provider, why = self.e.capacity.decide(contact)
        if provider is None:
            if job["reason"] != f"waiting for the lead: {why}":
                self.store.set_state(job["id"], job["state"], f"waiting for the lead: {why}")
            return
        repos = Store.repos(job)
        main = repos[0]
        settings = self._repo_settings(main)
        integration = settings["integration_branch"]
        for repo in repos:
            self.e.git.ensure_branch(repo, self._repo_settings(repo)["integration_branch"])
        readable = [r for r in json.loads(job["readable_repos_json"] or "[]") if r not in repos]
        checkpoints = self.store.take_checkpoints(job["id"])
        n = job["lead_runs"] + 1
        rows = self.store.pieces(job["id"])
        reviews = self.store.reviews(job["id"])
        notes = {}
        for r in reviews:
            if r["kind"] == "piece":
                notes.setdefault(r["piece_id"], []).extend(r["notes"])
        state = lead.lead_state(
            request=job["instruction"], messages=[m["text"] for m in self.store.messages(job["id"])],
            repos=repos, builders=team_rules.builder_order(team, settings_doc),
            pieces=[dict(p, review_notes=notes.get(p["id"], [])) for p in rows],
            final_reviews=[{"verdict": r["verdict"], "gaps": r["notes"]} for r in reviews if r["kind"] == "final"],
            checkpoint="; ".join(checkpoints),
            limits={"pieces_left": self.e.cfg.limit("pieces") - len(rows),
                    "lead_runs_left": self.e.cfg.limit("lead_runs") - n,
                    "final_reviews_left": self.e.cfg.limit("final_rounds") - job["final_rounds"]})
        extra = [(r, self._repo_settings(r)["integration_branch"]) for r in repos[1:]]
        extra += [(r, "origin/HEAD") for r in readable]
        self.store.set_state(job["id"], "leading", "", lead_runs=n)
        attempt_id, problem = self._start(
            job, role="lead", agent=team["lead"], provider=provider,
            workdir=self.e.workspace_root / f"{job['id']}-lead{n}", clone=self.e.git.clone_url(main),
            source=integration, branch=f"team/{job['id']}-lead", settings=self._budget(settings, provider),
            prompt=team_prompts.lead_prompt(main_repo=main, other_repos=repos[1:] + readable),
            read_only=True, writable=(lead.LEAD_FILE,), extra_repos=extra,
            files={lead.STATE_FILE: json.dumps(state, indent=1)})
        if attempt_id is None:
            for checkpoint in checkpoints:  # the next tick tries again
                self.store.add_checkpoint(job["id"], checkpoint)
            self.store.set_state(job["id"], "leading", f"the lead could not start: {problem}", lead_runs=n - 1)
            return
        for message in self.store.pending_messages(job["id"]):
            self.store.mark_delivered(message["id"], attempt_id)
        if job["bases_json"] in ("", "{}"):
            bases = {main: self.store.attempt(attempt_id)["starting_sha"]}
            bases.update({r: self.prepared[r] for r in repos[1:]})
            self.store.set_state(job["id"], "leading", "", bases_json=json.dumps(bases))

    def _approved(self, job):
        """An approving final review that saw every piece merged so far."""
        finals = [r for r in self.store.reviews(job["id"]) if r["kind"] == "final"]
        merged = sum(1 for p in self.store.pieces(job["id"]) if p["state"] == "merged")
        return bool(finals) and finals[-1]["verdict"] == "approve" and finals[-1]["merged"] == merged

    def _lead_finished(self, job, team, settings_doc, attempt, status):
        if status == "FINISHED":
            actions, problems = lead.read_actions(attempt["workspace"])
        else:
            actions, problems = None, [f"the lead ended {status}"]
        if actions is not None:
            problems = lead.validate(actions, pieces=self.store.pieces(job["id"]), repos=Store.repos(job),
                                     builders=team["builders"], readable=self.e.git.repo_exists,
                                     piece_limit=self.e.cfg.limit("pieces"), approved=self._approved(job))
        if problems:
            text = "; ".join(problems)
            self.store.update_attempt(attempt["id"], detail=text[:1000])
            count = job["invalid_batches"] + 1
            if count >= self.e.cfg.limit("invalid_batches"):
                return self._needs_you(job, f"the lead's plan was refused {count} times: {text[:300]}")
            self.store.add_checkpoint(job["id"], f"rejected: {text[:1500]}")
            self.store.set_state(job["id"], job["state"], f"the lead's plan was refused: {text[:300]}",
                                 invalid_batches=count)
            return
        self.store.set_state(job["id"], job["state"], "", invalid_batches=0)
        self._apply(self.store.thread(job["id"]), team, settings_doc, attempt, actions)

    def _apply(self, job, team, settings_doc, attempt, actions):
        for action in actions:
            if "say" in action:
                self._say(job, action["say"], attempt["id"])
            elif "ask_repo" in action:
                self._say(job, f"Please add {action['ask_repo']} to this job (Change team): {action['why']}",
                          attempt["id"])
            elif "read_repos" in action:
                current = json.loads(job["readable_repos_json"] or "[]")
                wanted = current + [r for r in action["read_repos"] if r not in current]
                self.store.set_state(job["id"], job["state"], "", readable_repos_json=json.dumps(wanted))
                self.store.add_checkpoint(job["id"], "read-repos-ready")
                return  # the rest of the batch waits for the lead's next run
            elif "add_pieces" in action:
                self.store.add_pieces(job["id"], action["add_pieces"])
                self._mirror_pieces(job, action["add_pieces"])  # Task 14
            elif "reassign" in action:
                for pid, agent in action["reassign"].items():
                    self.store.update_piece(job["id"], pid, builder=agent, state="pending", note="", failures=0,
                                            review_rounds=0, rebases=0, commit_sha="", checkout="",
                                            pr_number=None, pr_url="")
            elif "cancel_pieces" in action:
                for pid in action["cancel_pieces"]:
                    self._cancel_piece(job, pid, action["why"])  # Task 10
            elif "final_review" in action:
                self._start_final(self.store.thread(job["id"]), team, settings_doc)  # Task 11
            elif "done" in action:
                self._say(job, action["done"], attempt["id"])
                self._close_mirror(job)  # Task 14
                self.store.set_state(job["id"], "merged", "")
                return
        self._advance_pieces(self.store.thread(job["id"]), team, settings_doc)
```

Add the module-level helper `def base_final(): return {"merged", "failed", "stalled"}` (or import `FINAL` from `messenger.store` and use `FINAL | {"needs-you"}`; prefer the import).

Add `Store.attempts(thread_id)` (all attempts, oldest first) if the store has none: `return self._rows("SELECT * FROM attempts WHERE thread_id = ? ORDER BY id", (thread_id,))`.

Add stubs so this task runs on its own, replaced in Tasks 9-14: `_advance_pieces` (no-op), `_startable` (returns `[]`), `_advance_final` (no-op), `_start_final` (no-op), `_cancel_piece` (sets the piece `cancelled`), `_mirror_pieces`, `_close_mirror` (no-ops). Each stub carries a one-line docstring naming the task that replaces it. Task 9's first step removes `_advance_pieces` and `_startable` stubs; with the stub `_startable`, the add_pieces test above fails until Task 9 — mark it `@unittest.expectedFailure` in this task and remove the decorator in Task 9 Step 1.

- [ ] **Step 5: Run** `python3 -m unittest test_messenger_team_lead -v 2>&1 | tail -5` → OK (one expected failure). Full suite → OK.

- [ ] **Step 6: Commit** `git add messenger/team_engine.py team_fixture.py test_messenger_team_lead.py messenger/engine.py messenger/store.py && git commit -m "feat(messenger): team jobs start and run their lead"`

---

### Task 9: Building and reviewing pieces

**Files:**
- Modify: `messenger/team_engine.py`
- Test: `test_messenger_team_pieces.py`; remove `@unittest.expectedFailure` in `test_messenger_team_lead.py`

**Interfaces:**
- Consumes: Task 3 `team.reviewer_engine`, `team.effective_parallel`; Task 5 `pieces.ready`, `pieces.active`; Task 6 `review.read_verdict`, prompts; Task 7 `Engine.gate`.
- Produces on `TeamRunner`: `_advance_pieces(job, team, settings_doc)`, `_startable(job, rows) -> list`, `_start_build(job, piece, team)`, `_building(job, piece, team)`, `_start_review(job, piece, team, settings_doc)`, `_reviewing(job, piece, team, settings_doc)`, `_piece_failed(job, piece, reason)`, `_stuck(job, piece, reason)`.
- Piece notes the UI shows: `waiting for a free worker (fleet limit N)`, `waiting: <capacity reason>`, `retrying: <reason>`, `reviewer failed twice; approved without review`.

- [ ] **Step 1: Failing tests** `test_messenger_team_pieces.py`:

```python
import json
import unittest
from pathlib import Path

from messenger import engine
from team_fixture import TeamCase, piece


class Planned(TeamCase):
    def plan(self, *new):
        self.tick()
        self.lead_says({"add_pieces": list(new)})


class BuildTests(Planned):
    def test_a_builder_works_on_its_own_branch_from_integration(self):
        self.plan(piece("p1"))
        attempt = self.live("builder", "p1")
        self.assertEqual(attempt["branch"], f"team/{self.job}-p1")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["branch"]), ("building", f"team/{self.job}-p1"))
        prompt = self.launch.call_args.args[1]
        self.assertIn("build p1", prompt)
        self.assertIn("p1 works", prompt)

    def test_a_verified_build_is_committed_and_reviewed_read_only(self):
        self.plan(piece("p1"))
        self.finish("builder", "p1")
        self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "reviewing")
        self.assertTrue(p["commit_sha"].startswith("commit-"))
        kwargs = self.launch.call_args.kwargs
        self.assertEqual((kwargs["read_only"], kwargs["writable"]), (True, (".fleet-review.json",)))
        self.assertEqual(self.live("piece-review", "p1")["provider"], "claude")

    def test_a_failed_build_retries_once_then_sticks_and_wakes_the_lead(self):
        self.plan(piece("p1"))
        for _ in range(2):
            attempt = self.live("builder", "p1")
            self.gated[attempt["id"]] = engine.Gate(None, None, "verification failed: boom", False)
            self.finish("builder", "p1")
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "stuck")
        self.assertIn("piece-stuck:p1", "; ".join(self.store.checkpoints(self.job)))

    def test_pieces_wait_for_fleet_slots(self):
        self.store.create_direct("local", "o/r", "something else")  # not running: no slot used
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["fleet"]["max_direct_workers"] = 2
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()  # the lead holds one of the two slots while it runs
        self.lead_says({"add_pieces": [piece("p1"), piece("p2"), piece("p3")]})
        states = [p["state"] for p in self.store.pieces(self.job)]
        self.assertEqual(states.count("building"), 2)
        waiting = next(p for p in self.store.pieces(self.job) if p["state"] == "pending")
        self.assertIn("fleet limit 2", waiting["note"])


class ReviewTests(Planned):
    def built(self, pid="p1"):
        self.plan(piece(pid))
        self.finish("builder", pid)
        self.tick()

    def test_approval_opens_a_pull_request_into_integration(self):
        self.built()
        self.review("p1", "approve")
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["pr_number"]), ("awaiting-ci", 1))
        kwargs = self.git.open_pull.call_args.kwargs
        self.assertEqual((kwargs["head"], kwargs["base"]), (f"team/{self.job}-p1", "integration"))

    def test_changes_go_back_to_a_builder_with_the_notes_then_stick_after_two_rounds(self):
        self.built()
        self.review("p1", "changes", ["add a test"])
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["review_rounds"]), ("building", 1))
        self.assertIn("add a test", self.launch.call_args.args[1])
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "changes", ["still no test"])
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_a_reviewer_that_fails_twice_approves_with_a_note(self):
        self.built()
        for _ in range(2):
            self.finish("piece-review", "p1", status="ERROR")
            self.tick()
        p = self.store.piece(self.job, "p1")
        self.assertEqual(p["state"], "awaiting-ci")
        self.assertIn("approved without review", p["note"])

    def test_a_reviewer_on_the_builders_model_is_swapped_for_the_paired_model(self):
        raw = json.loads((self.root / "fleet.json").read_text())
        raw["team"]["piece_reviewer"] = "local"
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.store.set_team(self.job, raw["team"], ["o/r", "o/kit"])
        model = self.cfg.engine_for("local", "local").model
        self.cfg._cfg = self.cfg._cfg.__class__(*self.cfg._cfg[:7], ((model, "other-model"),), ())
        self.built()
        self.assertEqual(self.live("piece-review", "p1")["model"], "other-model")


if __name__ == "__main__":
    unittest.main()
```

(`Config` is a NamedTuple or dataclass; if it is a frozen dataclass, build the replacement with `dataclasses.replace(self.cfg._cfg, review_models=((model, "other-model"),))` instead of the tuple slice.)

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_team_pieces -v 2>&1 | tail -5` → FAIL.

- [ ] **Step 3: Implement** in `TeamRunner` (replace the Task 8 stubs):

```python
    # -- pieces: pending -> building -> reviewing -> publishing -> awaiting-ci -> merged | stuck | cancelled
    def _advance_pieces(self, job, team, settings_doc):
        handlers = {"building": self._building, "reviewing": self._reviewing,
                    "publishing": self._publishing, "awaiting-ci": self._awaiting_ci}
        for p in self.store.pieces(job["id"]):
            if p["state"] in handlers:
                handlers[p["state"]](job, p, team, settings_doc)
        rows = self.store.pieces(job["id"])
        startable = self._startable(job, rows)
        limit = settings_doc.fleet.max_direct_workers
        free = min(team_rules.effective_parallel(team, limit) - len(pieces.active(rows)),
                   limit - self.e.running_count())
        for p in startable[:max(0, free)]:
            self._start_build(job, p, team)
        for p in startable[max(0, free):]:
            note = f"waiting for a free worker (fleet limit {limit})"
            if p["note"] != note:
                self.store.update_piece(job["id"], p["id"], note=note)

    def _startable(self, job, rows):
        team = Store.team(job)
        return [p for p in pieces.ready(rows, len(rows)) if p["builder"] in team["builders"]
                and p["note"] != BUILDER_GONE]

    def _start_build(self, job, p, team):
        contact = self.e.cfg.contact(p["builder"])
        provider, why = self.e.capacity.decide(contact) if contact else (None, f"no agent {p['builder']}")
        if provider is None:
            if p["note"] != f"waiting: {why}":
                self.store.update_piece(job["id"], p["id"], note=f"waiting: {why}")
            return
        settings = self._repo_settings(p["repo"])
        branch = p["branch"] or f"team/{job['id']}-{p['id']}" + (f"-{p['rebases'] + 1}" if p["rebases"] else "")
        if p["checkout"] and p["commit_sha"]:
            # Changes requested: the builder continues from the reviewed commit.
            clone, source = p["checkout"], p["commit_sha"]
        else:
            self.e.git.ensure_branch(p["repo"], settings["integration_branch"])
            clone, source = self.e.git.clone_url(p["repo"]), settings["integration_branch"]
        latest = [r for r in self.store.reviews(job["id"]) if r["kind"] == "piece" and r["piece_id"] == p["id"]]
        notes = latest[-1]["notes"] if latest and latest[-1]["verdict"] == "changes" and p["review_rounds"] else []
        failure = p["note"][len("retrying: "):] if p["note"].startswith("retrying: ") else ""
        merged = [m for m in self.store.pieces(job["id"]) if m["state"] == "merged"]
        n = len(self._attempts(job, "builder", p["id"])) + 1
        attempt_id, problem = self._start(
            job, role="builder", piece_id=p["id"], agent=p["builder"], provider=provider,
            workdir=self.e.workspace_root / f"{job['id']}-{p['id']}-build{n}", clone=clone, source=source,
            branch=branch, settings=settings,
            prompt=team_prompts.builder_prompt(request=job["instruction"], piece=p, merged=merged,
                                               verify_command=settings["verify_command"], notes=notes,
                                               previous_failure=failure))
        if attempt_id is None:
            return self._piece_failed(job, p, f"launch failed: {problem}")
        starting = p["starting_sha"] or self.store.attempt(attempt_id)["starting_sha"]
        self.store.update_piece(job["id"], p["id"], state="building", branch=branch, note="", starting_sha=starting)

    def _building(self, job, p, team, settings_doc):
        attempt = self._live(job, "builder", p["id"])
        if attempt is None:
            return self._start_build(job, p, team)  # a restart before launch, or a failed start
        status = self.e.worker_status(attempt)
        if not status:
            return
        self.e.finish_worker(job, attempt, status)
        if status != "FINISHED":
            return self._piece_failed(job, p, f"the builder ended {status}")
        settings = self._repo_settings(p["repo"])
        trusted = Path(attempt["workspace"] + "-controller")
        clone = p["checkout"] if p["checkout"] and p["commit_sha"] else self.e.git.clone_url(p["repo"])
        gated = self.e.gate(attempt, trusted, clone, settings, base.extract_assumptions)
        if gated.no_change:
            done, why = base.plan.read_bead_note(gated.candidate.workspace if gated.candidate else trusted)
            if not done:
                return self._piece_failed(job, p, gated.reason)
            self.store.update_piece(job["id"], p["id"], state="merged", note=why or "done already")
            self.store.add_checkpoint(job["id"], f"piece-merged:{p['id']}")
            return
        if gated.reason:
            return self._piece_failed(job, p, gated.reason)
        sha = recovery.commit(gated.candidate, f"{base.neutralize(p['title'])} (fleet {job['id']} {p['id']})")
        base._write_private(base.pr_body_path(trusted), piece_pr_body(job, p, gated.consumed or ""))
        self.store.update_piece(job["id"], p["id"], state="reviewing", commit_sha=sha, checkout=str(trusted),
                                failures=0, note="")
        self._start_review(job, self.store.piece(job["id"], p["id"]), team, settings_doc)

    def _piece_failed(self, job, p, reason):
        if p["failures"] < 1:
            self.store.update_piece(job["id"], p["id"], state="pending", failures=p["failures"] + 1,
                                    note=f"retrying: {reason[:500]}")
        else:
            self._stuck(job, p, reason)

    def _stuck(self, job, p, reason):
        self.store.update_piece(job["id"], p["id"], state="stuck", note=reason[:1000])
        self.store.add_checkpoint(job["id"], f"piece-stuck:{p['id']}")

    def _start_review(self, job, p, team, settings_doc):
        reviewer = team["piece_reviewer"]
        provider, why = self.e.capacity.decide(self.e.cfg.contact(reviewer))
        if provider is None:
            if p["note"] != f"waiting for the reviewer: {why}":
                self.store.update_piece(job["id"], p["id"], note=f"waiting for the reviewer: {why}")
            return
        chosen = self.e.cfg.engine_for(reviewer, provider)
        built = self._attempts(job, "builder", p["id"])[-1]
        swapped = team_rules.reviewer_engine(built["model"], chosen.model if chosen else "",
                                             self.e.cfg.review_models, settings_doc.fleet.local_endpoint)
        if swapped is not None:
            provider, chosen = "local", swapped
        settings = self._repo_settings(p["repo"])
        n = len(self._attempts(job, "piece-review", p["id"])) + 1
        self._start(job, role="piece-review", piece_id=p["id"], agent=reviewer, provider=provider,
                    resolved=chosen, workdir=self.e.workspace_root / f"{job['id']}-{p['id']}-review{n}",
                    clone=p["checkout"], source=p["commit_sha"], branch=p["branch"],
                    settings=self._budget(settings, provider), read_only=True, writable=(review.PIECE_FILE,),
                    prompt=team_prompts.piece_review_prompt(request=job["instruction"], piece=p,
                                                            starting_sha=p["starting_sha"], lead_note=""))

    def _reviewing(self, job, p, team, settings_doc):
        attempt = self._live(job, "piece-review", p["id"])
        if attempt is None:
            return self._start_review(job, p, team, settings_doc)
        status = self.e.worker_status(attempt)
        if not status:
            return
        self.e.finish_worker(job, attempt, status)
        verdict, problem = (review.read_verdict(attempt["workspace"], "piece") if status == "FINISHED"
                            else (None, f"the reviewer ended {status}"))
        round_ = p["review_rounds"] + 1
        if verdict is None:
            self.store.update_attempt(attempt["id"], detail=problem)
            done = [r for r in self.store.reviews(job["id"]) if r["piece_id"] == p["id"]]
            failed = len(self._attempts(job, "piece-review", p["id"])) - len(done)
            if failed < 2:
                return  # the next tick starts another reviewer
            self.store.add_review(job["id"], p["id"], "piece", round_, team["piece_reviewer"], attempt["model"],
                                  "approve", [f"reviewer failed twice ({problem}); approved without review"])
            self.store.update_piece(job["id"], p["id"], state="publishing",
                                    note="reviewer failed twice; approved without review")
            return self._publishing(job, self.store.piece(job["id"], p["id"]), team, settings_doc)
        self.store.add_review(job["id"], p["id"], "piece", round_, team["piece_reviewer"], attempt["model"],
                              verdict["verdict"], verdict["notes"])
        if verdict["verdict"] == "approve":
            self.store.update_piece(job["id"], p["id"], state="publishing", note="")
            return self._publishing(job, self.store.piece(job["id"], p["id"]), team, settings_doc)
        if round_ >= self.e.cfg.limit("review_rounds"):
            return self._stuck(job, p, f"the reviewer still asked for changes after {round_} rounds")
        self.store.update_piece(job["id"], p["id"], state="building", review_rounds=round_, note="")
        self._start_build(job, self.store.piece(job["id"], p["id"]), team)
```

`add_review`'s `merged` keyword (Task 4) stays 0 for piece reviews.

Module-level helper:

```python
def piece_pr_body(job, p, assumptions):
    body = (f"{base.neutralize(p['title'])}\n\n{p['description']}\n\n**Done when:** {p['acceptance']}\n\n"
            f"Part of Fleet Messenger team job {job['id']}, piece {p['id']}.")
    if assumptions:
        body += f"\n\n**Assumptions**\n\n{assumptions}"
    return body
```

Add a stub `_publishing`/`_awaiting_ci` that does nothing (Task 10 replaces them) so the approval test fails only on `pr_number` until Task 10; mark `test_approval_opens_a_pull_request_into_integration` and `test_a_reviewer_that_fails_twice_approves_with_a_note` `@unittest.expectedFailure` here and remove the decorators in Task 10 Step 1.

- [ ] **Step 4: Run** `python3 -m unittest test_messenger_team_pieces test_messenger_team_lead -v 2>&1 | tail -5` → OK (expected failures listed). Full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): team pieces build and pass piece review"`

---

### Task 10: Publishing pieces, CI, merge conflicts and cancelling

**Files:**
- Modify: `messenger/team_engine.py`
- Test: `test_messenger_team_publish.py`; remove the two `expectedFailure` decorators in `test_messenger_team_pieces.py`

**Interfaces:**
- Produces on `TeamRunner`: `_publishing(job, piece, team, settings_doc)`, `_awaiting_ci(job, piece, team, settings_doc)`, `_merged(job, piece)`, `_cancel_piece(job, piece_id, why)`.
- Uses `Engine._conflict_confirmed({"id": "<job>/<piece>"}, sha)` and `base.NO_CHECKS_SECONDS`.

- [ ] **Step 1: Failing tests** `test_messenger_team_publish.py`:

```python
import unittest

from team_fixture import TeamCase, piece


class PublishTests(TeamCase):
    def approved(self, *new):
        self.tick()
        self.lead_says({"add_pieces": list(new)})
        for p in new:
            if not p["depends_on"]:
                self.finish("builder", p["id"])
        self.tick()
        for p in new:
            if not p["depends_on"]:
                self.review(p["id"], "approve")

    def pull(self, **fields):
        self.git.pull.return_value = {"state": "open", "merged": False, "mergeable": True,
                                      "head": {"sha": "h1"}, "created_at": "2026-10-07T10:00:00Z", **fields}

    def test_green_ci_merges_and_wakes_the_lead_and_starts_dependents(self):
        self.approved(piece("p1"), piece("p2", deps=["p1"]))
        self.pull()
        self.git.check_state.return_value = "green"
        self.tick()
        self.git.merge.assert_called_once_with("o/r", 1)
        states = {p["id"]: p["state"] for p in self.store.pieces(self.job)}
        self.assertEqual(states, {"p1": "merged", "p2": "building"})
        self.assertIn("piece-merged:p1", self.store.checkpoints(self.job))
        self.assertEqual(self.store.pulls(self.job)[0]["pr_number"], 1)

    def test_red_ci_sticks_the_piece(self):
        self.approved(piece("p1"))
        self.pull()
        self.git.check_state.return_value = "red"
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_conflict_rebuilds_once_then_sticks(self):
        self.approved(piece("p1"))
        self.pull(mergeable=False)
        self.git.check_state.return_value = "green"
        self.eng.clock = lambda: 0
        self.tick()  # first sighting
        self.eng.clock = lambda: 1000
        self.tick()  # confirmed: close and rebuild from the new integration
        self.git.close_pull.assert_called_once()
        p = self.store.piece(self.job, "p1")
        self.assertEqual((p["state"], p["rebases"], p["pr_number"]), ("building", 1, None))
        self.assertEqual(self.live("builder", "p1")["branch"], f"team/{self.job}-p1-2")
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.pull(mergeable=False, head={"sha": "h2"})
        self.eng.clock = lambda: 2000
        self.tick()
        self.eng.clock = lambda: 3000
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_a_closed_pull_request_sticks_the_piece(self):
        self.approved(piece("p1"))
        self.pull(state="closed")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "stuck")

    def test_cancelling_stops_the_worker_and_closes_the_pull_request(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.finish("builder", "p2")
        self.tick()
        self.review("p2", "approve")
        self.pull()
        self.git.check_state.return_value = "pending"
        live = self.live("builder", "p1")
        self.store.add_checkpoint(self.job, "owner-message")
        self.tick()
        self.lead_says({"cancel_pieces": ["p1", "p2"], "why": "not needed"})
        self.assertEqual({p["state"] for p in self.store.pieces(self.job)}, {"cancelled"})
        self.assertIsNotNone(self.store.attempt(live["id"])["finished_at"])
        self.git.close_pull.assert_called_once()


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_team_publish -v 2>&1 | tail -5` → FAIL.

- [ ] **Step 3: Implement** (replace the stubs):

```python
    def _publishing(self, job, p, team, settings_doc):
        """Push the reviewed commit and open its pull request; both steps are idempotent."""
        settings = self._repo_settings(p["repo"])
        trusted = Path(p["checkout"])
        recovery.push(trusted, p["branch"], token=self.e.token)
        body = (base.read_bookkeeping(trusted, base.pr_body_path(trusted), base.PR_BODY)
                or piece_pr_body(job, p, ""))
        pull = self.e.git.open_pull(p["repo"], head=p["branch"], base=settings["integration_branch"],
                                    title=f"{base.neutralize(p['title'])} (fleet {job['id']} {p['id']})", body=body)
        url = pull.get("html_url") or ""
        self.store.update_piece(job["id"], p["id"], state="awaiting-ci", pr_number=pull["number"], pr_url=url)
        self.store.record_pull(job["id"], 0, pull["number"], url)

    def _awaiting_ci(self, job, p, team, settings_doc):
        repo, number = p["repo"], p["pr_number"]
        pull = self.e.git.pull(repo, number)
        if pull.get("merged"):
            return self._merged(job, p)  # the scanner may merge green bot PRs first
        if pull.get("state") == "closed":
            return self._stuck(job, p, f"pull request #{number} was closed unmerged")
        head = (pull.get("head") or {}).get("sha")
        state = self.e.git.check_state(repo, head)
        if state == "red":
            return self._stuck(job, p, f"CI failed on pull request #{number}")
        if state == "none":
            created = base.datetime.fromisoformat(pull["created_at"].replace("Z", "+00:00")).timestamp()
            if self.e.clock() - created > base.NO_CHECKS_SECONDS:
                self._stuck(job, p, f"no CI checks reported on pull request #{number} after 30 minutes")
            return
        if state != "green":
            return
        key = {"id": f"{job['id']}/{p['id']}"}
        if pull.get("mergeable") is False:
            if not self.e._conflict_confirmed(key, head):
                return
            self.e._unmergeable.pop(key["id"], None)
            self.e.git.close_pull(repo, number, f"Conflicts with {repo}'s integration branch; "
                                                f"Fleet Messenger rebuilds piece {p['id']} of job {job['id']}.")
            self.store.record_pull(job["id"], 0, number, p["pr_url"], state="closed")
            if p["rebases"] >= 1:
                return self._stuck(job, p, f"pull request #{number} conflicted again after a rebuild")
            self.store.update_piece(job["id"], p["id"], state="building", rebases=p["rebases"] + 1, branch="",
                                    commit_sha="", checkout="", starting_sha="", pr_number=None, pr_url="",
                                    review_rounds=0, note="rebuilding on the new integration after a merge conflict")
            return self._start_build(job, self.store.piece(job["id"], p["id"]), team)
        self.e._unmergeable.pop(key["id"], None)
        self.e.git.merge(repo, number)
        self._merged(job, p)

    def _merged(self, job, p):
        self.store.update_piece(job["id"], p["id"], state="merged", note="")
        if p["pr_number"]:
            self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="merged")
        self.store.add_checkpoint(job["id"], f"piece-merged:{p['id']}")
        self._close_piece_mirror(job, p, "merged")  # Task 14

    def _cancel_piece(self, job, pid, why):
        p = self.store.piece(job["id"], pid)
        for attempt in self.store.live_attempts(job["id"]):
            if attempt["piece_id"] == pid:
                self.e._stop_attempt(attempt)
                self.store.update_attempt(attempt["id"], status="cancelled", detail=why, finished_at=now())
        if p["pr_number"] and p["state"] == "awaiting-ci":
            self.e.git.close_pull(p["repo"], p["pr_number"], f"Cancelled by the team lead: {why}")
            self.store.record_pull(job["id"], 0, p["pr_number"], p["pr_url"], state="closed")
        self.store.update_piece(job["id"], pid, state="cancelled", note=why[:1000])
        self._close_piece_mirror(job, p, f"cancelled: {why}")
```

Notes for the implementer: `_start_build` derives the branch when `branch == ""`; with `rebases == 1` that yields `team/<job>-<piece>-2`, so the closed pull request's branch is never reused. `record_pull` keys on `(thread_id, pr_number)` across repositories; two repositories can reuse a number, so make the `pulls` key `(thread_id, pr_number, pr_url)` only if a test shows a clash — document it in the bead otherwise. Keep `_close_piece_mirror` a no-op stub until Task 14.

- [ ] **Step 4: Run** `python3 -m unittest test_messenger_team_publish test_messenger_team_pieces test_messenger_team_lead -v 2>&1 | tail -5` → OK; full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): team pieces land through pull requests"`

---

### Task 11: Final review, done, needs-you, Change team and removed agents

**Files:**
- Modify: `messenger/team_engine.py`
- Test: `test_messenger_team_final.py`

**Interfaces:**
- Produces on `TeamRunner`: `_start_final(job, team, settings_doc)`, `_advance_final(job, team, settings_doc)`.
- A final review is recorded with `add_review(job, "", "final", round, agent, model, verdict, gaps, merged=<merged piece count>)`.

- [ ] **Step 1: Failing tests** `test_messenger_team_final.py`:

```python
import json
import unittest
from pathlib import Path

from team_fixture import TEAM, TeamCase, piece


class FinalTests(TeamCase):
    def merged_one(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.finish("builder", "p1")
        self.tick()
        self.review("p1", "approve")
        self.git.pull.return_value = {"state": "open", "merged": True}
        self.tick()  # merged: the lead wakes

    def test_the_lead_asks_for_a_final_review_over_every_repository(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "final-review")
        attempt = self.live("final-review")
        kwargs = self.launch.call_args.kwargs
        self.assertEqual(kwargs["writable"], (".fleet-final-review.json",))
        prompt = self.launch.call_args.args[1]
        bases = json.loads(self.thread()["bases_json"])
        self.assertIn(f"git diff {bases['o/r']}", prompt)
        self.assertTrue((Path(attempt["workspace"]) / ".fleet-repos" / "o__kit" / ".git").is_dir())

    def test_approval_lets_the_lead_finish_the_job(self):
        self.merged_one()
        self.lead_says({"final_review": True})
        self.finish("final-review", files={".fleet-final-review.json": {"verdict": "approve"}})
        self.tick()
        self.assertIn("final-review-done", self.store.checkpoints(self.job))
        self.tick()
        self.lead_says({"done": "Co-op is in."})
        self.assertEqual(self.thread()["state"], "merged")

    def test_gaps_go_to_the_lead_and_the_round_limit_needs_you(self):
        self.merged_one()
        for _ in range(2):
            self.lead_says({"final_review": True})
            self.finish("final-review", files={".fleet-final-review.json": {"verdict": "gaps", "gaps": ["no lobby"]}})
            self.tick()
            self.tick()
        self.lead_says({"final_review": True})
        self.assertEqual(self.thread()["state"], "needs-you")
        self.assertIn("final review", self.thread()["reason"])

    def test_removed_builder_returns_unstarted_pieces_to_the_lead(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", builder="codex", deps=["p1"])]})
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "codex")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        p2 = self.store.piece(self.job, "p2")
        self.assertIn("left the team", p2["note"])
        self.assertIn("builder-removed:codex:p2", self.store.checkpoints(self.job))

    def test_a_removed_reviewer_needs_you_and_change_team_resumes(self):
        self.tick()
        raw = json.loads((self.root / "fleet.json").read_text())
        next(a for a in raw["agents"] if a["id"] == "claude")["archived"] = True
        (self.root / "fleet.json").write_text(json.dumps(raw))
        self.tick()
        self.assertEqual(self.thread()["state"], "needs-you")
        self.store.set_team(self.job, {**TEAM, "piece_reviewer": "local"}, ["o/r", "o/kit"])
        self.store.add_checkpoint(self.job, "team-changed")
        self.eng.team.tick()
        self.assertEqual(self.thread()["state"], "leading")

    def test_retry_resumes_a_job_that_needs_you(self):
        self.store.set_state(self.job, "needs-you", "limit", lead_runs=25)
        self.eng.retry(self.job)
        self.eng.team.tick()
        job = self.thread()
        self.assertEqual((job["state"], job["lead_runs"]), ("leading", 1))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run** → FAIL.

- [ ] **Step 3: Implement** (replace the stubs):

```python
    # -- final review
    def _start_final(self, job, team, settings_doc):
        if job["final_rounds"] >= self.e.cfg.limit("final_rounds"):
            return self._needs_you(job, f"the final review found gaps {job['final_rounds']} times; "
                                        f"send a message or retry to continue")
        reviewer = team["final_reviewer"]
        provider, why = self.e.capacity.decide(self.e.cfg.contact(reviewer))
        if provider is None:
            self.store.add_checkpoint(job["id"], f"final-review-failed: the reviewer is unavailable ({why})")
            return
        repos = Store.repos(job)
        bases = json.loads(job["bases_json"] or "{}")
        ordered = {r: bases.get(r, "") for r in repos}
        settings = self._repo_settings(repos[0])
        n = job["final_rounds"] + 1
        merged = [p for p in self.store.pieces(job["id"]) if p["state"] == "merged"]
        attempt_id, problem = self._start(
            job, role="final-review", agent=reviewer, provider=provider,
            workdir=self.e.workspace_root / f"{job['id']}-final{n}", clone=self.e.git.clone_url(repos[0]),
            source=settings["integration_branch"], branch=f"team/{job['id']}-final",
            settings=self._budget(settings, provider), read_only=True, writable=(review.FINAL_FILE,),
            extra_repos=[(r, self._repo_settings(r)["integration_branch"]) for r in repos[1:]],
            prompt=team_prompts.final_review_prompt(request=job["instruction"],
                                                    messages=[m["text"] for m in self.store.messages(job["id"])],
                                                    pieces=merged, bases=ordered))
        if attempt_id is None:
            self.store.add_checkpoint(job["id"], f"final-review-failed: {problem}")
            return
        self.store.set_state(job["id"], "final-review", "", final_rounds=n)

    def _advance_final(self, job, team, settings_doc):
        attempt = self._live(job, "final-review")
        if attempt is None:
            return
        status = self.e.worker_status(attempt)
        if not status:
            return
        self.e.finish_worker(job, attempt, status)
        verdict, problem = (review.read_verdict(attempt["workspace"], "final") if status == "FINISHED"
                            else (None, f"the final reviewer ended {status}"))
        if verdict is None:
            self.store.add_checkpoint(job["id"], f"final-review-failed: {problem}")
            return
        merged = sum(1 for p in self.store.pieces(job["id"]) if p["state"] == "merged")
        self.store.add_review(job["id"], "", "final", job["final_rounds"], team["final_reviewer"],
                              attempt["model"], verdict["verdict"], verdict["gaps"], merged=merged)
        self.store.add_checkpoint(job["id"], "final-review-done")
```

`_resume` (Task 8) already resets `final_rounds`, `lead_runs` and `invalid_batches`, and `_settle` leaves a job with pending checkpoints in `leading`. `_roles_missing` runs before anything else in `_advance`, so a resumed job whose reviewer is still archived goes straight back to `needs-you` with the same reason.

- [ ] **Step 4: Run** `python3 -m unittest test_messenger_team_final -v 2>&1 | tail -5` → OK; all `test_messenger_team_*` → OK; full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): final review and needs-you for team jobs"`

---

### Task 12: Restart recovery, the reaper and live events for team jobs

**Files:**
- Modify: `messenger/team_engine.py` (`recover`), `messenger/engine.py` (`recover`), `messenger/worker_events.py` (`poll_once`), `messenger/__main__.py` (`poll`), `messenger/opencode_runtime.py` (`_Session`, L28-34, L115-123, L149-152)
- Test: `test_messenger_team_recovery.py`, `test_messenger_worker_events.py`, `test_messenger_opencode_runtime.py`

**Interfaces:**
- Produces: `TeamRunner.recover()` (called from `Engine.recover`); `worker_events.poll_once` accepts live entries of `(thread_id, worker, bead_seq)` or `(thread_id, worker, bead_seq, piece_id, role)`; OpenCode events of team attempts carry `piece_id` and `role`.

- [ ] **Step 1: Failing tests.** `test_messenger_team_recovery.py`:

```python
import unittest

from messenger import engine
from team_fixture import TeamCase, piece


class RecoveryTests(TeamCase):
    def restart(self):
        self.eng = engine.Engine(self.store, self.cfg, self.git, self.cap, workspace_root=self.root / "ws",
                                 token="T")
        self.eng.recover()

    def test_live_workers_are_found_again_and_merged_pieces_are_never_redone(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2")]})
        self.store.update_piece(self.job, "p2", state="merged")
        builder = self.live("builder", "p1")
        self.restart()
        self.assertEqual(self.live("builder", "p1")["id"], builder["id"])
        self.finish("builder", "p1")
        self.tick()
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "reviewing")
        self.assertEqual(len(self.eng.team._attempts(self.thread(), "builder", "p2")), 1)

    def test_a_lead_run_interrupted_before_launch_is_rerun(self):
        self.tick()
        attempt = self.live("lead")
        self.store.update_attempt(attempt["id"], endpoint="", conversation="")
        self.restart()
        self.assertIsNotNone(self.store.attempt(attempt["id"])["finished_at"])
        self.assertIn("restarted", self.store.checkpoints(self.job))
        self.tick()
        self.assertNotEqual(self.live("lead")["id"], attempt["id"])

    def test_an_opencode_builder_is_restarted_because_its_session_died_with_the_process(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        attempt = self.live("builder", "p1")
        self.store.update_attempt(attempt["id"], runtime="opencode")
        self.restart()
        self.assertEqual(self.store.attempt(attempt["id"])["status"], "interrupted")
        self.tick()
        self.assertNotEqual(self.live("builder", "p1")["id"], attempt["id"])
```

In `test_messenger_worker_events.py` add:

```python
    def test_team_entries_tag_their_events(self):
        store = MagicMock()
        store.last_event_timestamp.return_value = None
        with patch.object(worker_events, "fetch_events", return_value=[{"id": "e"}]):
            worker_events.poll_once(store, [("j-1", WORKER, 0, "p2", "builder")])
        store.last_event_timestamp.assert_called_once_with("j-1", piece_id="p2", role="builder")
        self.assertEqual(store.add_events.call_args.kwargs["role"], "builder")
```

(`WORKER`: whatever worker constant the file already uses.) In `test_messenger_opencode_runtime.py`, extend the existing event-recording test (the one asserting `add_events` with `bead_seq`) to create the attempt with `piece_id="p1", role="builder"` and assert both reach `add_events` and `settle_opencode_attempt`.

- [ ] **Step 2: Run** the three modules → FAIL.

- [ ] **Step 3: Implement.** `TeamRunner.recover`:

```python
    def recover(self):
        """After a restart: unlaunched or OpenCode workers are finished (their pieces restart);
        an unfinished lead run is run again. Fleet workers keep running and are watched again."""
        for job in self.store.open_team():
            for attempt in self.store.live_attempts(job["id"]):
                launched = attempt["container"] and attempt["endpoint"] and attempt["conversation"]
                if launched and attempt["runtime"] != "opencode":
                    continue
                if attempt["runtime"] == "opencode" and attempt["container"]:
                    self.e._stop_attempt(attempt)
                # Keep any container name: the reaper stops a half-started worker.
                self.store.update_attempt(attempt["id"], status="interrupted", finished_at=now())
                if attempt["role"] == "lead":
                    self.store.add_checkpoint(job["id"], "restarted")
                elif attempt["role"] == "final-review":
                    self.store.add_checkpoint(job["id"], "final-review-failed: interrupted by a restart")
```

A builder or reviewer attempt finished here leaves its piece in `building` or `reviewing` with no live attempt; `_building` and `_reviewing` start a fresh one on the next tick (Task 9). Pieces in `publishing` and `awaiting-ci` resume from their stored pull request and checkout.

`Engine.recover`: after the direct-thread loop, still inside the lock, call `self.team.recover()`.

`worker_events.poll_once`:

```python
def poll_once(store, live, *, series_by_thread=None):
    added = 0
    series_by_thread = series_by_thread or {}
    for entry in live:
        thread_id, worker, bead_seq = entry[:3]
        tags = {"piece_id": entry[3], "role": entry[4]} if len(entry) == 5 else {}
        try:
            added += store.add_events(thread_id, fetch_events(worker, store.last_event_timestamp(thread_id, **tags)),
                                      bead_seq=bead_seq, series=series_by_thread.get(thread_id, 0), **tags)
        except Exception as exc:  # noqa: BLE001 - one worker must not starve the others
            print(f"messenger: events from {worker.container} failed ({exc})", file=sys.stderr)
    return added
```

`__main__.poll`, after the direct loop:

```python
        for job in store.open_team():
            for attempt in store.live_attempts(job["id"]):
                if attempt["key"] and attempt["runtime"] != "opencode":
                    live.append((job["id"], eng.worker(attempt), 0, attempt["piece_id"], attempt["role"]))
```

`opencode_runtime._Session`: add fields `piece_id: str = ""` and `role: str = ""` (after `series`); build the session with `attempt["piece_id"], attempt["role"]`; pass `piece_id=session.piece_id, role=session.role` to `add_events` (L122) and `settle_opencode_attempt` (L149).

The reaper needs no change: `finished_containers` lists every finished attempt whatever its thread's kind; check with `grep -n "def finished_containers" -A4 messenger/store.py` and add nothing unless it filters on `kind`.

- [ ] **Step 4: Run** `python3 -m unittest test_messenger_team_recovery test_messenger_worker_events test_messenger_opencode_runtime test_messenger_main -v 2>&1 | tail -5` → OK; full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): team jobs survive restarts and stream tagged events"`

---

### Task 13: HTTP API for team jobs

**Files:**
- Modify: `messenger/server.py` (`public_thread`, route list L173-188, `_thread_data`, `_owned`, `_job_create`, `_job`, `stream`), `messenger/store.py` (`create_team` gains `max_open`), `messenger/jobs.py` (`view` shows `repos` and `team`)
- Test: `test_messenger_server_team.py` (copy the setUp of `test_messenger_server.py`: real Store, LiveConfig over the settings fixture, an engine mock with `post_message`/`retry`)

**Interfaces:**
- Consumes: Task 3 `team.parse`, `team.check`; Task 4 `Store.create_team`, `set_team`, `pieces`, `reviews`; Task 8 checkpoint `team-changed`.
- Produces (the UI in Tasks 15-17 calls these):
  - `POST /api/threads` body `{"kind": "team", "instruction": str, "repos": [str, ...], "team": {...} | null}` → `201 {"thread": <public thread>}`; `400 {"error": str, "field": str}` (`field` is `instruction`, `repos`, or a `team.*` name from `team.check`)
  - `GET /api/threads?kind=team` → `{"threads": [...]}` (newest first; the existing `GET /api/threads` without `kind` keeps its current result)
  - `PUT /api/threads/<id>/team` body `{"team": {...}, "repos": [...]}` → `200 {"thread": ...}`; 404 for a non-team thread; 409 when the job is `merged`/`failed`
  - `GET /api/threads/<id>` for a team job adds `team`, `repos`, `pieces` (each: id, repo, title, description, acceptance, builder, depends_on, state, note, branch, pr_number, pr_url, review_rounds, rebases), `reviews` (piece_id, kind, round, agent, model, verdict, notes), `lead_runs`, `final_rounds`
  - Stream frames and `GET /api/threads/<id>/events` items gain `piece_id` and `role` (empty strings for direct threads)
  - Job API: `POST /api/jobs` accepts `{"kind": "team", "repos": [...], "team": {...}?}`; `Store.create_team(..., max_open=None)` counts open direct and team jobs of that client together and raises `JobLimit`

- [ ] **Step 1: Failing tests** (`self.request(method, path, body=None)` is the existing helper returning `(status, json)`; rename to the file's helper):

```python
class TeamApiTests(ServerCase):
    def test_creating_a_team_job_uses_the_default_team(self):
        status, body = self.request("POST", "/api/threads",
                                    {"kind": "team", "instruction": "Add co-op", "repos": ["o/r", "o/kit"]})
        self.assertEqual(status, 201)
        thread = body["thread"]
        self.assertEqual((thread["kind"], thread["state"], thread["readonly"]), ("team", "queued", False))
        detail = self.request("GET", f"/api/threads/{thread['id']}")[1]
        self.assertEqual(detail["repos"], ["o/r", "o/kit"])
        self.assertEqual(detail["team"]["max_parallel"], 3)
        self.assertEqual(detail["pieces"], [])

    def test_bad_input_names_the_field(self):
        cases = [({"instruction": "", "repos": ["o/r"]}, "instruction"),
                 ({"instruction": "x", "repos": []}, "repos"),
                 ({"instruction": "x", "repos": ["o/r"] * 6}, "repos"),
                 ({"instruction": "x", "repos": ["nope/repo"]}, "repos"),
                 ({"instruction": "x", "repos": ["o/r"], "team": {"lead": "ghost"}}, "team.lead")]
        for payload, field in cases:
            status, body = self.request("POST", "/api/threads", {"kind": "team", **payload})
            self.assertEqual((status, body.get("field")), (400, field), payload)

    def test_listing_team_jobs_leaves_the_chat_list_alone(self):
        self.store.create_direct("local", "o/r", "chat")
        job = self.request("POST", "/api/threads", {"kind": "team", "instruction": "x", "repos": ["o/r"]})[1]
        teams = self.request("GET", "/api/threads?kind=team")[1]["threads"]
        self.assertEqual([t["id"] for t in teams], [job["thread"]["id"]])

    def test_changing_the_team_wakes_the_lead(self):
        job = self.request("POST", "/api/threads", {"kind": "team", "instruction": "x", "repos": ["o/r"]})[1]["thread"]
        team = dict(self.request("GET", f"/api/threads/{job['id']}")[1]["team"], max_parallel=1)
        status, _ = self.request("PUT", f"/api/threads/{job['id']}/team", {"team": team, "repos": ["o/r"]})
        self.assertEqual(status, 200)
        self.assertEqual(self.store.team(self.store.thread(job["id"]))["max_parallel"], 1)
        self.assertIn("team-changed", self.store.checkpoints(job["id"]))

    def test_messages_reach_team_jobs(self):
        job = self.request("POST", "/api/threads", {"kind": "team", "instruction": "x", "repos": ["o/r"]})[1]["thread"]
        status, _ = self.request("POST", f"/api/threads/{job['id']}/messages", {"text": "hello"})
        self.assertEqual(status, 200)
        self.engine.post_message.assert_called_once_with(job["id"], "hello")

    def test_events_carry_piece_and_role(self):
        job = self.store.create_team("o/r", "x", dict(TEAM), ["o/r"])
        self.store.add_events(job, [{"id": "e1", "timestamp": "2026-10-07T10:00:00"}], piece_id="p1", role="builder")
        item = self.request("GET", f"/api/threads/{job}/events")[1]["events"][0]
        self.assertEqual((item["piece_id"], item["role"]), ("p1", "builder"))

    def test_team_and_direct_jobs_share_one_open_limit(self):
        self.store.create_team("o/r", "x", dict(TEAM), ["o/r"], api_client="ci", client_ref="a", max_open=2)
        self.store.create_job("ci", "b", "local", "o/r", "y", "", 2)
        with self.assertRaises(JobLimit):
            self.store.create_team("o/r", "z", dict(TEAM), ["o/r"], api_client="ci", client_ref="c", max_open=2)
```

Also add an HTTP-level case beside the existing job-limit test in `test_messenger_server.py`, reusing its helper: the same request with `{"kind": "team", "repos": ["o/r"], ...}` gets the same status code the existing test expects once the limit is full. (`TEAM` comes from `team_fixture`; `JobLimit` from `messenger.store`.)

- [ ] **Step 2: Run** `python3 -m unittest test_messenger_server_team -v 2>&1 | tail -5` → FAIL.

- [ ] **Step 3: Implement.**

`public_thread`: `readonly = row["kind"] not in ("direct", "team")`.

Routes (add beside the existing thread routes, before the `<id>` catch-alls):

```python
    ("POST", r"/api/threads", "_create_thread"),
    ("PUT", r"/api/threads/(?P<thread_id>[dj]-[0-9a-f]{12})/team", "_change_team"),
```

Widen every existing thread-id pattern from `d-[0-9a-f]+` to `[dj]-[0-9a-f]+` (team ids start with `j-`). `GET /api/threads` reads `kind` from the query string: `kind=team` returns `store.team_threads()`.

```python
    def _team_input(self, payload, settings):
        """(instruction, repos, team) or raises BadInput(field, message)."""
        instruction = str(payload.get("instruction") or "").strip()
        if not instruction:
            raise BadInput("instruction", "Describe what the team should build.")
        if len(instruction) > 20_000:
            raise BadInput("instruction", "Keep the request under 20,000 characters.")
        repos = payload.get("repos")
        if not isinstance(repos, list) or not 1 <= len(repos) <= 5:
            raise BadInput("repos", "Choose between one and five repositories.")
        if len(set(repos)) != len(repos):
            raise BadInput("repos", "Each repository once.")
        for repo in repos:
            if not isinstance(repo, str) or not config.REPO.fullmatch(repo) or not self.can_write(repo):
                raise BadInput("repos", f"{repo} is not a repository the fleet can write to.")
        raw = payload.get("team") or (settings.team and settings.team.as_dict()) or team.default_team(settings)
        try:
            chosen = team.parse(raw)
        except team.TeamError as exc:
            raise BadInput(exc.field, str(exc)) from None
        problems = team.check(chosen, settings)
        if problems:
            raise BadInput(*problems[0])
        return instruction, repos, chosen

    def _create_thread(self, payload):
        if payload.get("kind") != "team":
            raise BadInput("kind", "Only team jobs are created here; chats start from an agent.")
        instruction, repos, chosen = self._team_input(payload, self.cfg.settings())
        job = self.store.create_team(repos[0], instruction, chosen, repos)
        self.engine.wake()
        return 201, {"thread": public_thread(self.store.thread(job))}

    def _change_team(self, payload, thread_id):
        row = self.store.thread(thread_id)
        if row is None or row["kind"] != "team":
            return 404, {"error": "no such team job"}
        if row["state"] in ("merged", "failed"):
            return 409, {"error": "this job has finished"}
        _, repos, chosen = self._team_input(dict(payload, instruction=row["instruction"]), self.cfg.settings())
        self.store.set_team(thread_id, chosen, repos)
        self.store.add_checkpoint(thread_id, "team-changed")
        self.engine.wake()
        return 200, {"thread": public_thread(self.store.thread(thread_id))}
```

`BadInput(field, message)` is a small exception class; the request dispatcher turns it into `400 {"error": message, "field": field}` (put the `except BadInput` next to the dispatcher's existing `except` clauses). Use the names Task 3 actually produced for the parse error and its field attribute, and Task 1's helper for the default team (`default_team(agents, max_direct_workers)`: call it with `settings.agents, settings.fleet.max_direct_workers`).

`_thread_data(row)`: when `row["kind"] == "team"`, add

```python
            data.update(team=Store.team(row), repos=Store.repos(row), lead_runs=row["lead_runs"],
                        final_rounds=row["final_rounds"],
                        pieces=[{k: p[k] for k in PIECE_KEYS} for p in self.store.pieces(row["id"])],
                        reviews=[{k: r[k] for k in REVIEW_KEYS} for r in self.store.reviews(row["id"])])
```

with module-level `PIECE_KEYS` and `REVIEW_KEYS` tuples listing the fields in the Interfaces block.

`_events` and the `stream()` frame: add `"piece_id": e["piece_id"], "role": e["role"]` beside `bead_seq`.

`_owned`: accept `kind in ("direct", "team")`. `_job_create`: when `payload.get("kind") == "team"`, validate with `_team_input` (map `BadInput` to the job API's existing 400 shape) and call `store.create_team(..., api_client=client, client_ref=ref, callback_url=url, max_open=limit)`. `Store.create_team` takes those keywords and does the same `BEGIN IMMEDIATE` count as `create_job`, with `kind IN ('direct', 'team')`; change `create_job`'s count to the same `IN` so the two kinds share one limit.

- [ ] **Step 4: Run** `python3 -m unittest test_messenger_server_team test_messenger_server test_messenger_jobs -v 2>&1 | tail -5` → OK; full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): HTTP API for team jobs"`

---

### Task 14: Beads mirror for pieces

**Files:**
- Modify: `messenger/bd_mirror.py`, `messenger/team_engine.py` (replace the `_mirror_pieces`, `_close_piece_mirror`, `_close_mirror` stubs)
- Test: `test_messenger_bd_mirror.py`, `test_messenger_team_lead.py`

**Interfaces:**
- Produces: `BeadsMirror.create_piece(title, description, parent_id, depends_on_ids) -> str | None`; pieces store their bead id in `pieces.bd_id`; the job's parent bead id in `threads.bd_parent` (Task 4).

- [ ] **Step 1: Failing tests.** In `test_messenger_bd_mirror.py`, beside the existing `create_child` test (same fake `bd` runner):

```python
    def test_a_piece_depends_on_every_bead_it_waits_for(self):
        bead = self.mirror.create_piece("Lobby", "build the lobby", "vap-1", ["vap-2", "vap-3"])
        self.assertEqual(bead, self.created_id)
        deps = [c for c in self.calls if c[:2] == ["dep", "add"]]
        self.assertEqual(deps, [["dep", "add", bead, "vap-2"], ["dep", "add", bead, "vap-3"]])
```

(match the fake runner's recorded-call shape the file already uses.) In `test_messenger_team_lead.py`:

```python
class MirrorTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.eng.mirror = MagicMock()
        self.eng.mirror.create_parent.return_value = "vap-10"
        self.eng.mirror.create_piece.side_effect = lambda title, *a: f"vap-{title[-2:]}"

    def test_pieces_become_child_beads_with_their_dependencies(self):
        self.tick()
        self.lead_says({"add_pieces": [piece("p1"), piece("p2", deps=["p1"])]})
        calls = self.eng.mirror.create_piece.call_args_list
        self.assertEqual(calls[1].args[2:], ("vap-10", ["vap-p1"]))
        self.assertEqual(self.store.piece(self.job, "p2")["bd_id"], "vap-p2")

    def test_a_mirror_failure_never_stops_the_job(self):
        self.eng.mirror.create_parent.side_effect = RuntimeError("bd down")
        self.tick()
        self.lead_says({"add_pieces": [piece("p1")]})
        self.assertEqual(self.store.piece(self.job, "p1")["state"], "building")
```

- [ ] **Step 2: Run** both modules → FAIL.

- [ ] **Step 3: Implement.** `bd_mirror.py`, after `create_child`:

```python
    def create_piece(self, title, description, parent_id, depends_on_ids):
        """A child bead for one team piece, blocked by the beads of the pieces it waits for."""
        bead = self.create_child(title, description, parent_id, None)
        for other in depends_on_ids:
            self._run("dep", "add", bead, other)
        return bead
```

`team_engine.py`:

```python
    def _mirror_pieces(self, job, new):
        mirror = self.e.mirror
        if mirror is None:
            return
        try:
            parent = job["bd_parent"] or mirror.create_parent(job["instruction"].splitlines()[0][:80], job["id"])
            if not job["bd_parent"]:
                self.store.set_state(job["id"], job["state"], job["reason"], bd_parent=parent)
            ids = {p["id"]: p["bd_id"] for p in self.store.pieces(job["id"])}
            for p in new:
                bead = mirror.create_piece(p["title"], f"{p['description']}\n\nDone when: {p['acceptance']}",
                                           parent, [ids[d] for d in p["depends_on"] if ids.get(d)])
                self.store.update_piece(job["id"], p["id"], bd_id=bead or "")
                ids[p["id"]] = bead
        except Exception as exc:  # noqa: BLE001 - the mirror is a view; the job goes on without it
            print(f"messenger: {job['id']} beads mirror failed: {self.e._clean(exc)}", file=sys.stderr)

    def _close_piece_mirror(self, job, p, reason):
        if self.e.mirror is not None and p["bd_id"]:
            try:
                self.e.mirror.close(p["bd_id"], reason)
            except Exception as exc:  # noqa: BLE001
                print(f"messenger: {job['id']} could not close {p['bd_id']}: {self.e._clean(exc)}", file=sys.stderr)

    def _close_mirror(self, job):
        if self.e.mirror is not None and job["bd_parent"]:
            try:
                self.e.mirror.close(job["bd_parent"], "team job done")
            except Exception as exc:  # noqa: BLE001
                print(f"messenger: {job['id']} could not close {job['bd_parent']}: {self.e._clean(exc)}", file=sys.stderr)
```

The parent bead id lives in the `threads.bd_parent` column from Task 4 (direct threads never stored theirs).

- [ ] **Step 4: Run** `python3 -m unittest test_messenger_bd_mirror test_messenger_team_lead -v 2>&1 | tail -5` → OK; full suite → OK.

- [ ] **Step 5: Commit** `git commit -am "feat(messenger): mirror team pieces as beads"`

---

### Task 15: UI types, the team editor and the Default team tab

**Files:**
- Modify: `messenger-ui/src/api.ts`, `messenger-ui/src/Settings.tsx`
- Create: `messenger-ui/src/TeamForm.tsx`
- Test: `messenger-ui/tests/team-settings.spec.ts`; `playwright-backend.py` (fixture `team` in the sample settings, Task 1 added it to `settings_fixture.py`)

**Interfaces:**
- Produces in `api.ts`:

```ts
export type Team = { lead: string; builders: string[]; piece_reviewer: string; final_reviewer: string; max_parallel: number };
export type PieceState = "pending" | "building" | "reviewing" | "publishing" | "awaiting-ci" | "merged" | "stuck" | "cancelled";
export type Piece = { id: string; repo: string; title: string; description: string; acceptance: string; builder: string;
  depends_on: string[]; state: PieceState; note: string; branch: string; pr_number: number | null; pr_url: string;
  review_rounds: number; rebases: number };
export type Review = { piece_id: string; kind: "piece" | "final"; round: number; agent: string; model: string;
  verdict: string; notes: string[] };
// Thread gains:  kind: "direct" | "ticket" | "team";  team?: Team; repos?: string[]; pieces?: Piece[];
//                reviews?: Review[]; lead_runs?: number; final_rounds?: number
// CachedEvent gains: piece_id: string; role: "" | "lead" | "builder" | "piece-review" | "final-review"
// FleetSettings gains: team: Team | null
export const createTeamJob = (instruction: string, repos: string[], team: Team | null) =>
  call<{ thread: Thread }>("POST", "/api/threads", { kind: "team", instruction, repos, team });
export const teamJobs = () => call<{ threads: Thread[] }>("GET", "/api/threads?kind=team");
export const changeTeam = (id: string, team: Team, repos: string[]) =>
  call<{ thread: Thread }>("PUT", `/api/threads/${id}/team`, { team, repos });
```

(Use the existing `call` signature in `api.ts`; if it takes `(path, init)` instead of `(method, path, body)`, write the three calls in that shape.)

- `TeamForm` props: `{ agents: Agent[]; value: Team; onChange(team: Team): void; errors: Record<string, string> }`. Four role rows, each a labelled control: **Lead** (select), **Builders** (checkbox list, cheapest tier first, each with its tier tag), **Piece reviewer** (select), **Final reviewer** (select), plus **Parallel pieces** (number input 1-8). Archived agents never appear. Each control shows `errors["team.<role>"]` with the `FieldMessage` component Settings already uses.

- [ ] **Step 1: Failing test** `tests/team-settings.spec.ts` (follow `settings.spec.ts` for the page fixture and navigation):

```ts
import { expect, test } from "@playwright/test";

test("the default team is chosen by role and saved", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Agent settings" }).click();  // the existing settings button's accessible name
  await page.getByRole("tab", { name: "Default team" }).click();
  await page.getByLabel("Lead").selectOption("frontier");
  await page.getByRole("checkbox", { name: /codex/ }).check();
  await page.getByLabel("Parallel pieces").fill("2");
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByText("Saved")).toBeVisible();
  await page.reload();
  await page.getByRole("button", { name: "Agent settings" }).click();
  await page.getByRole("tab", { name: "Default team" }).click();
  await expect(page.getByLabel("Parallel pieces")).toHaveValue("2");
});

test("a builder list orders cheapest first", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Agent settings" }).click();
  await page.getByRole("tab", { name: "Default team" }).click();
  const names = await page.getByRole("group", { name: "Builders" }).getByRole("checkbox").evaluateAll(
    (boxes) => boxes.map((b) => b.getAttribute("data-tier")));
  expect(names).toEqual([...names].sort((a, b) => TIERS.indexOf(a!) - TIERS.indexOf(b!)));
});

const TIERS = ["local-small", "local", "codex", "claude", "frontier"];
```

(Use the real accessible name of the existing Settings button and the real save confirmation text from `settings.spec.ts`.)

- [ ] **Step 2: Run** `npm run build && npx playwright test tests/team-settings.spec.ts` → FAIL.

- [ ] **Step 3: Implement.** `TeamForm.tsx`:

```tsx
import type { Agent, Team } from "./api";
import { FieldMessage } from "./FieldMessage";  // or wherever Settings.tsx imports it from

const TIER_ORDER = ["local-small", "local", "codex", "claude", "frontier"];
const rank = (a: Agent) => TIER_ORDER.indexOf(a.tier);

export function TeamForm({ agents, value, onChange, errors }:
  { agents: Agent[]; value: Team; onChange(team: Team): void; errors: Record<string, string> }) {
  const live = agents.filter((a) => !a.archived).sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name));
  const role = (key: "lead" | "piece_reviewer" | "final_reviewer", label: string) => (
    <label className="grid gap-1">
      <span className="text-sm font-medium">{label}</span>
      <select className="rounded border px-2 py-1" value={value[key]}
              onChange={(e) => onChange({ ...value, [key]: e.target.value })}>
        {live.map((a) => <option key={a.id} value={a.id}>{a.name} ({a.tier})</option>)}
      </select>
      <FieldMessage error={errors[`team.${key}`]} />
    </label>
  );
  const toggle = (id: string, on: boolean) =>
    onChange({ ...value, builders: on ? [...value.builders, id] : value.builders.filter((b) => b !== id) });
  return (
    <div className="grid gap-4">
      {role("lead", "Lead")}
      <fieldset className="grid gap-1" aria-label="Builders">
        <legend className="text-sm font-medium">Builders</legend>
        <p className="text-xs text-gray-500">The lead picks from these, cheapest first.</p>
        {live.map((a) => (
          <label key={a.id} className="flex items-center gap-2">
            <input type="checkbox" data-tier={a.tier} checked={value.builders.includes(a.id)}
                   onChange={(e) => toggle(a.id, e.target.checked)} />
            {a.name} <span className="rounded bg-gray-100 px-1 text-xs">{a.tier}</span>
          </label>
        ))}
        <FieldMessage error={errors["team.builders"]} />
      </fieldset>
      {role("piece_reviewer", "Piece reviewer")}
      {role("final_reviewer", "Final reviewer")}
      <label className="grid gap-1">
        <span className="text-sm font-medium">Parallel pieces</span>
        <input type="number" min={1} max={8} className="w-20 rounded border px-2 py-1" value={value.max_parallel}
               onChange={(e) => onChange({ ...value, max_parallel: Number(e.target.value) })} />
        <FieldMessage error={errors["team.max_parallel"]} />
      </label>
    </div>
  );
}
```

Match the class names and the `FieldMessage` props to `Settings.tsx`; the classes above are placeholders for the Fleet tab's existing ones. `Settings.tsx`: the tab tuple becomes `(["agents", "fleet", "team"] as const)` labelled "Default team"; the team tab renders `TeamForm` over `draft.team ?? defaultTeam(draft.agents)` and saves through the existing settings PUT. `defaultTeam` in `TeamForm.tsx` mirrors Task 1's `default_team`: lead = the most expensive live agent, builders = all live agents, both reviewers = the most expensive agent that is not the cheapest builder, `max_parallel = 3`. Server field errors (`team.*`) come back through the existing error mapping.

- [ ] **Step 4: Run** `npm run build && npx playwright test` → all pass.

- [ ] **Step 5: Commit** `git add -A src tests && git commit -m "feat(messenger-ui): default team settings"`

---

### Task 16: Team jobs list, the new-job dialog and the graph layout

**Files:**
- Create: `messenger-ui/src/graph.ts`, `messenger-ui/src/TeamJobs.tsx`, `messenger-ui/tests/graph.spec.ts`
- Modify: `messenger-ui/src/App.tsx` (view state), `messenger-ui/src/Contacts.tsx` (a "Team jobs" entry above the agent list)
- Test: `messenger-ui/tests/graph.spec.ts` (pure TS, imports `../src/graph` the way `time.spec.ts` imports `../src/time`), `messenger-ui/tests/team.spec.ts` (first two tests)

**Interfaces:**
- Produces: `layoutPieces(pieces: Pick<Piece, "id" | "depends_on">[]): { nodes: { id: string; column: number; row: number }[]; edges: { from: string; to: string }[]; columns: number; rows: number }`. Column = longest dependency chain to the piece (roots in column 0); rows fill each column in the lead's order; a dependency on an unknown id draws no edge; a cycle (never valid from the engine, but the UI must not hang) puts the remaining pieces in one last column.
- `App` view: `{ page: "main" | "settings"; pane: "agents" | "team" }`. Choosing "Team jobs" in Contacts sets `pane: "team"`; the middle column shows `TeamJobs`, the right column the selected job in `ThreadView`.

- [ ] **Step 1: Failing tests.** `tests/graph.spec.ts`:

```ts
import { expect, test } from "@playwright/test";
import { layoutPieces } from "../src/graph";

const p = (id: string, ...depends_on: string[]) => ({ id, depends_on });

test("columns follow the longest dependency chain", () => {
  const out = layoutPieces([p("a"), p("b"), p("c", "a"), p("d", "c", "b")]);
  const at = Object.fromEntries(out.nodes.map((n) => [n.id, [n.column, n.row]]));
  expect(at).toEqual({ a: [0, 0], b: [0, 1], c: [1, 0], d: [2, 0] });
  expect(out.edges).toContainEqual({ from: "c", to: "d" });
  expect([out.columns, out.rows]).toEqual([3, 2]);
});

test("unknown dependencies draw nothing and cycles end", () => {
  const out = layoutPieces([p("a", "ghost"), p("b", "c"), p("c", "b")]);
  expect(out.edges).toEqual([{ from: "c", to: "b" }, { from: "b", to: "c" }]);
  expect(out.nodes.map((n) => n.column)).toEqual([0, 1, 1]);
});

test("no pieces is an empty graph", () => {
  expect(layoutPieces([])).toEqual({ nodes: [], edges: [], columns: 0, rows: 0 });
});
```

`tests/team.spec.ts` (Task 17 adds more):

```ts
import { expect, test } from "@playwright/test";

test("a team job starts from the Team jobs list", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("Add a lobby");
  await page.getByRole("checkbox", { name: "o/r" }).check();
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByRole("heading", { name: /Add a lobby/ })).toBeVisible();
});

test("a field error from the server shows under its field", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: "New team job" }).click();
  await page.getByLabel("What should the team build?").fill("x");
  await page.getByRole("button", { name: "Start" }).click();
  await expect(page.getByText("Choose between one and five repositories.")).toBeVisible();
});
```

- [ ] **Step 2: Run** `npm run build && npx playwright test tests/graph.spec.ts tests/team.spec.ts` → FAIL.

- [ ] **Step 3: Implement** `src/graph.ts`:

```ts
import type { Piece } from "./api";

export type Layout = { nodes: { id: string; column: number; row: number }[];
  edges: { from: string; to: string }[]; columns: number; rows: number };

/** Place pieces left to right by dependency depth, keeping the lead's order inside a column. */
export function layoutPieces(pieces: Pick<Piece, "id" | "depends_on">[]): Layout {
  const known = new Set(pieces.map((p) => p.id));
  const edges = pieces.flatMap((p) => p.depends_on.filter((d) => known.has(d)).map((d) => ({ from: d, to: p.id })));
  const column = new Map<string, number>();
  let placed = true;
  while (placed) {
    placed = false;
    for (const p of pieces) {
      if (column.has(p.id)) continue;
      const deps = p.depends_on.filter((d) => known.has(d));
      if (deps.every((d) => column.has(d))) {
        column.set(p.id, deps.reduce((m, d) => Math.max(m, column.get(d)! + 1), 0));
        placed = true;
      }
    }
  }
  const last = Math.max(-1, ...column.values()) + 1;
  for (const p of pieces) if (!column.has(p.id)) column.set(p.id, last);  // a cycle: park the rest
  const rows = new Map<number, number>();
  const nodes = pieces.map((p) => {
    const c = column.get(p.id)!;
    const row = rows.get(c) ?? 0;
    rows.set(c, row + 1);
    return { id: p.id, column: c, row };
  });
  return { nodes, edges, columns: rows.size, rows: Math.max(0, ...rows.values()) };
}
```

`src/TeamJobs.tsx`: a list (same markup and classes as `Threads.tsx`: title = first line of the instruction, a state pill, `x/y pieces merged`) plus a **New team job** button opening a dialog in the `NewTask.tsx` style with: a textarea labelled "What should the team build?", a repository checkbox group (`Repositories`, from the repos list the New task dialog already loads; 1-5), a collapsed "Team" section showing `TeamForm` prefilled from settings' `team` (or `defaultTeam`), and **Start**. Submit calls `createTeamJob`; a 400 places `error` under the field named by `field` (`instruction`, `repos`, `team.*`); success closes the dialog, reloads the list and selects the new job. The list refreshes on the same interval/stream signal `Threads.tsx` uses.

`App.tsx`: add `pane` state; `Contacts` receives `onTeamJobs()` and `teamActive`, and renders a **Team jobs** button above the agent list styled like an agent row. When `pane === "team"`, the middle column renders `TeamJobs` and the right column `ThreadView` for the selected job id.

- [ ] **Step 4: Run** `npm run build && npx playwright test` → all pass (`playwright-backend.py` needs no seed for these two tests; the dialog's POST reaches the real test server).

- [ ] **Step 5: Commit** `git add -A src tests && git commit -m "feat(messenger-ui): team jobs list and new-job dialog"`

---

### Task 17: The job view: graph strip, roles in the timeline, Change team, needs-you

**Files:**
- Create: `messenger-ui/src/PieceGraph.tsx`
- Modify: `messenger-ui/src/ThreadView.tsx`, `messenger-ui/src/timeline.ts`, `messenger-ui/src/index.css` (state pills L19-22), `messenger-ui/playwright-backend.py` (seed a team job)
- Test: `messenger-ui/tests/team.spec.ts` (more tests)

**Interfaces:**
- Consumes: Task 13 thread fields and event tags; Task 16 `layoutPieces`; Task 15 `TeamForm`, `changeTeam`.
- `PieceGraph` props `{ pieces: Piece[]; selected: string | null; onSelect(id: string | null): void }`. An SVG strip above the timeline (max height 12rem, horizontal scroll when wide): one rounded box per piece (title, builder, state colour, PR link when `pr_url`), arrows for `depends_on`. Clicking a box filters the timeline to that piece's events; clicking it again clears the filter. Each box has `role="button"`, `aria-pressed`, and `aria-label="<title>, <state>"`.
- Timeline: each team event shows a role label (`Lead`, `Builder · <piece title>`, `Reviewer · <piece title>`, `Final review`) and the avatar of the agent that played it (lead/reviewers from `thread.team`, builders from the piece's `builder`). `fleet.say` events render as plain lead messages.

- [ ] **Step 1: Seed and failing tests.** `playwright-backend.py`, after the existing seeds:

```python
    job = store.create_team("o/r", "Add co-op mode\nwith a lobby", dict(TEAM), ["o/r"])
    store.add_pieces(job, [
        {"id": "p1", "repo": "o/r", "title": "Netcode", "description": "sync", "acceptance": "syncs",
         "builder": "local", "depends_on": []},
        {"id": "p2", "repo": "o/r", "title": "Lobby", "description": "lobby", "acceptance": "joins",
         "builder": "codex", "depends_on": ["p1"]}])
    store.update_piece(job, "p1", state="merged", pr_number=7, pr_url="https://g/o/r/pulls/7")
    store.update_piece(job, "p2", state="building")
    store.add_events(job, [{"id": "s1", "timestamp": "2026-10-07T10:00:00", "type": "fleet.say",
                            "text": "Two pieces: netcode first."}], role="lead")
    store.add_events(job, [{"id": "b1", "timestamp": "2026-10-07T10:05:00", "type": "message",
                            "text": "Writing the lobby screen"}], piece_id="p2", role="builder")
    store.set_state(job, "needs-you", "the lead used all 25 runs")
```

(`TEAM` as in `team_fixture.py`; use whatever event shape the existing seeds use for a plain agent message.) Add to `tests/team.spec.ts`:

```ts
async function openJob(page) {
  await page.goto("/");
  await page.getByRole("button", { name: "Team jobs" }).click();
  await page.getByRole("button", { name: /Add co-op mode/ }).click();
}

test("the graph shows every piece and its dependency", async ({ page }) => {
  await openJob(page);
  await expect(page.getByRole("button", { name: "Netcode, merged" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Lobby, building" })).toBeVisible();
  await expect(page.getByTestId("piece-edge")).toHaveCount(1);
});

test("choosing a piece filters the timeline to it", async ({ page }) => {
  await openJob(page);
  await page.getByRole("button", { name: "Lobby, building" }).click();
  await expect(page.getByText("Writing the lobby screen")).toBeVisible();
  await expect(page.getByText("Two pieces: netcode first.")).toBeHidden();
  await page.getByRole("button", { name: "Lobby, building" }).click();
  await expect(page.getByText("Two pieces: netcode first.")).toBeVisible();
});

test("events name the role that wrote them", async ({ page }) => {
  await openJob(page);
  await expect(page.getByText("Builder · Lobby")).toBeVisible();
  await expect(page.getByText("Lead", { exact: true }).first()).toBeVisible();
});

test("needs-you explains why and offers Retry", async ({ page }) => {
  await openJob(page);
  await expect(page.getByTestId("thread-reason")).toContainText("the lead used all 25 runs");
  await expect(page.getByText("needs you")).toBeVisible();
  await page.getByRole("button", { name: "Retry" }).click();
});

test("Change team saves a new team", async ({ page }) => {
  await openJob(page);
  await page.getByRole("button", { name: "Change team" }).click();
  await page.getByLabel("Parallel pieces").fill("1");
  await page.getByRole("button", { name: "Save team" }).click();
  await expect(page.getByText("1 at a time")).toBeVisible();
});

test("the owner can message the team", async ({ page }) => {
  await openJob(page);
  await expect(page.getByRole("textbox", { name: /Message/ })).toBeVisible();
});
```

- [ ] **Step 2: Run** `npm run build && npx playwright test tests/team.spec.ts` → FAIL.

- [ ] **Step 3: Implement.**

`PieceGraph.tsx`:

```tsx
import { layoutPieces } from "./graph";
import type { Piece } from "./api";

const W = 168, H = 56, GX = 48, GY = 16;
const STATE_CLASS: Record<string, string> = {
  pending: "fill-gray-50 stroke-gray-300", building: "fill-blue-50 stroke-blue-400",
  reviewing: "fill-violet-50 stroke-violet-400", publishing: "fill-violet-50 stroke-violet-400",
  "awaiting-ci": "fill-amber-50 stroke-amber-400", merged: "fill-green-50 stroke-green-500",
  stuck: "fill-red-50 stroke-red-500", cancelled: "fill-gray-100 stroke-gray-300",
};

export function PieceGraph({ pieces, selected, onSelect }:
  { pieces: Piece[]; selected: string | null; onSelect(id: string | null): void }) {
  if (pieces.length === 0) return null;
  const layout = layoutPieces(pieces);
  const at = new Map(layout.nodes.map((n) => [n.id, n]));
  const x = (c: number) => c * (W + GX), y = (r: number) => r * (H + GY);
  return (
    <div className="max-h-48 overflow-auto border-b px-4 py-2" aria-label="Pieces">
      <svg width={layout.columns * (W + GX)} height={layout.rows * (H + GY)}>
        <defs><marker id="arrow" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="8" markerHeight="8" orient="auto">
          <path d="M0,0 L8,4 L0,8 z" className="fill-gray-400" /></marker></defs>
        {layout.edges.map((e) => {
          const a = at.get(e.from)!, b = at.get(e.to)!;
          return <line key={`${e.from}-${e.to}`} data-testid="piece-edge" className="stroke-gray-400"
                       x1={x(a.column) + W} y1={y(a.row) + H / 2} x2={x(b.column)} y2={y(b.row) + H / 2}
                       markerEnd="url(#arrow)" />;
        })}
        {pieces.map((p) => {
          const n = at.get(p.id)!;
          const on = selected === p.id;
          return (
            <g key={p.id} role="button" tabIndex={0} aria-pressed={on} aria-label={`${p.title}, ${p.state}`}
               transform={`translate(${x(n.column)},${y(n.row)})`} className="cursor-pointer"
               onClick={() => onSelect(on ? null : p.id)}
               onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && onSelect(on ? null : p.id)}>
              <rect width={W} height={H} rx={8} strokeWidth={on ? 3 : 1.5} className={STATE_CLASS[p.state]} />
              <text x={10} y={22} className="fill-gray-900 text-sm font-medium">{clip(p.title, 20)}</text>
              <text x={10} y={42} className="fill-gray-500 text-xs">{p.builder} · {p.state}</text>
              <title>{p.note || p.description}</title>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
```

(Tailwind's `fill-*`/`stroke-*` utilities need the classes to appear literally in source, as above. The PR link lives in the box tooltip plus the piece list under the header chips; an `<a>` inside SVG is fine too if the tests stay green.)

`ThreadView.tsx`, for `thread.kind === "team"`:
- Header: under the title, chips `Lead <name>`, `Builders <n>`, `Reviewers <piece>/<final>`, `<max_parallel> at a time`, the repos, and a **Change team** button opening a dialog with `TeamForm` plus the repos checkbox group; **Save team** calls `changeTeam` and shows server field errors under their fields.
- `PieceGraph` between the header and the timeline; `selected` state filters events by `piece_id`.
- Retry shows for `needs-you` as well as `stalled` (it calls the same retry endpoint).
- The composer shows (team jobs are not `readonly`).

`timeline.ts`: the grouping function takes the event's `role`/`piece_id` and returns an `actor` per item: `{ label: "Lead", agent: team.lead }`, `{ label: "Builder · " + piece.title, agent: piece.builder }`, `{ label: "Reviewer · " + piece.title, agent: team.piece_reviewer }`, `{ label: "Final review", agent: team.final_reviewer }`; direct threads keep the single agent identity they have today. A `fleet.say` event becomes a message item from the lead. Consecutive events only merge into one bubble when their actor matches.

`index.css`: add pill classes for `leading` (blue), `final-review` (violet) and `needs-you` (amber), copying the shape of L19-22; the pill text for `needs-you` is "needs you".

- [ ] **Step 4: Run** `npm run build && npx playwright test` → all pass, including every pre-existing spec (direct threads unchanged).

- [ ] **Step 5: Commit** `git add -A src tests playwright-backend.py && git commit -m "feat(messenger-ui): team job view with piece graph"`

---

### Task 18: Live test on devhost and the runbook

No code. This proves the whole path against real workers and records how to operate it.

**Files:**
- Modify: `docs/messenger-runbook.md` (or the runbook the repo already has for Messenger; find it with `ls docs | grep -i messenger`)

- [ ] **Step 1: Deploy the branch to devhost** the way earlier Messenger changes were deployed (the runbook's deploy section): sync `OpenHands/devhost` to devhost 192.168.1.154, rebuild the UI, restart the messenger service. Check `GET /api/settings` returns a `team` section (the upgrade path fills it in).

- [ ] **Step 2: Run a small two-repository job.** In the UI: Team jobs, New team job, "Add a `--version` flag to the CLI and document it in the README", repos: a scratch repo plus a second scratch repo on Gitea (create both under `yalt/` if missing). Default team.

Expected, watched in the UI:
- The lead runs once and adds 2-3 pieces; the graph shows them with arrows.
- Builders start on local first; events appear under `Builder · <piece>`.
- Each piece passes piece review, opens a PR into `integration`, CI runs, the PR merges.
- The lead asks for a final review; the final reviewer approves; the lead says done; the job shows merged.

- [ ] **Step 3: Exercise the failure paths once each on the same deployment:** archive the piece reviewer mid-job (the job needs you; Change team resumes it); send a message while a builder runs (the lead wakes after the next checkpoint and sees it); restart the messenger service while a builder runs (the job resumes; no merged piece is rebuilt).

- [ ] **Step 4: Write the runbook section** "Team jobs": what the states mean (`leading`, `running`, `final-review`, `needs-you`, `merged`), what each limit is and where to change it (`messenger.json` `team_limits`), where lead/builder/reviewer files live in a workspace (`.fleet-lead-state.json`, `.fleet-lead.json`, `.fleet-review.json`, `.fleet-final-review.json`, `.fleet-repos/`), how to read a stuck piece (its note, its last review, its PR), and the known gap: there is no Stop button yet (vap-9ci).

- [ ] **Step 5: Commit** `git add docs && git commit -m "docs: team jobs runbook"`
