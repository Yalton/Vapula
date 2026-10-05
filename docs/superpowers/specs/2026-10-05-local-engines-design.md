# Two Local Engines — Design

Date: 2026-10-05
Builds on: `2026-10-05-fleet-settings-design.md` (merged to local master d27cbdb)

## Goal

A new llama.cpp inference server (`http://192.168.1.174:8080/v1`, model
`qwen3.6-35b-a3b`) takes all but the simplest software tasks. Nemotron on
mlbox (via Headroom, `http://172.17.0.1:8787/v1`) stays for the simplest
ones. Both are local engines that agents can pick, and the scanner gains a
tier for the small one.

## Decisions (from brainstorming)

- Two fixed local providers, not a list of named endpoints.
- "Simple" is opt-in: tickets go to the small engine only when labelled
  `tier:local-small` (by the owner, or by a repo's `.fleet.json` default).
  The default tier stays `local`, which now means the new server.
- Today's local agents (Forge and the local ticket agent) move to the new
  server on `qwen3.6-35b-a3b`. A new ticket agent on the small engine is added.

## 1. Settings and migration (`fleet/settings.py`)

- `PROVIDERS` gains `local-small`. `ENGINES` gains `(opencode, local-small)`.
- `fleet` gains `local_small_endpoint` (same validation as `local_endpoint`,
  required by `validate`, part of `FLEET_KEYS`).
- `engine_for(agent, provider)` returns `fleet.local_endpoint` for provider
  `local`, `fleet.local_small_endpoint` for `local-small`, and `""` otherwise.
  Both local providers use the same OpenCode `fleet` provider path in the
  workers, with today's hard-coded limits (131072 context, 16384 output).
  Every place that treats provider `local` specially (passing `base_url`,
  model lists, capacity) treats `local-small` the same way.
- Defaults:
  - `DEFAULT_ENDPOINT` = `http://192.168.1.174:8080/v1`, env override
    `FLEET_OPENCODE_BASE_URL` (unchanged name).
  - `DEFAULT_SMALL_ENDPOINT` = `http://172.17.0.1:8787/v1`, env override
    `FLEET_OPENCODE_SMALL_BASE_URL`.
  - `DEFAULT_LOCAL_MODEL` = `qwen3.6-35b-a3b`, env override
    `FLEET_OPENCODE_MODEL` (unchanged name).
  - `DEFAULT_SMALL_MODEL` = `nemotron-lightning:128k`, env override
    `FLEET_OPENCODE_SMALL_MODEL`.
  - Worker-side env defaults (`opencode_worker.BASE_URL`,
    `opencode_runtime.base_url`, `MODEL`) follow the new `local` defaults.
- One ticket agent per provider, as today. `local-small` gets its own.
- First migration (no settings file, built from `messenger.json`): engines as
  above; Forge and the local ticket agent on `local` with the local default
  model; plus a ticket agent "Pip" (handle `pip`, provider `local-small`,
  small default model, modes `["tickets"]`, no avatar).
- Upgrade of an existing settings file: when a loaded, otherwise valid file
  has no `fleet.local_small_endpoint`:
  - `local_small_endpoint` := the file's old `local_endpoint`;
    `local_endpoint` := the default endpoint.
  - Each `local` agent whose model is the old default
    (`nemotron-lightning:128k`) switches to the local default model. Agents
    on any other model keep it.
  - Pip is added unless an active agent already holds `local-small` tickets.
    If the handle `pip` is taken, use handle `pip_2`, `pip_3`, and so on (handles allow no hyphen), with ids `pip-2`, `pip-3`.
  - The upgraded file is written back (version + 1, atomic, `.last-good`
    refreshed) when `load(create=True)`; with `create=False` (the scanner)
    the upgrade happens in memory only, matching how migration behaves.
  - It runs once: an upgraded file has the field.
- Headroom key: unchanged ("8787" substring check). mlbox keeps the key, the
  new server gets none.
- No per-server worker limit, matching today's local. The global direct-worker
  limit and the scanner's 2-per-cycle spawn cap still apply.

## 2. Scanner and dispatch

- `fleet/project.py`: valid tiers `{local-small, local, frontier}`; default
  ladder `["local-small", "local", "frontier"]`; default tier `local`.
  A `.fleet.json` ladder that lists only `local` and `frontier` still
  validates. A `.fleet.json` may set `"tier": "local-small"`.
- `TIER_LABELS` adds `tier:local-small`; `ensure_tier_labels` creates it.
  Sync keeps a declared `tier:*`. Legacy `tier:local-coder` still maps to `local`.
- Escalation: two failed attempts on `local-small` move the ticket to `local`
  with a Gitea comment; two more to `frontier`; failing at the top marks it
  stuck. The attempts key is `attempts_local_small`.
- `TICKET_PROVIDERS` maps `local-small` to provider `local-small`;
  `ticket_engine("local-small")` resolves Pip's engine (small endpoint and
  model). `tiers_without_agent` includes `tier:local-small`, so those tickets
  stay unclaimed while no active agent holds `local-small` tickets.
- `usage.LOCAL_TIERS` gains `local-small` (never excluded for frontier usage).
- Messenger `capacity.decide` treats a `local-small` contact like `local`.
- Tickets already labelled `tier:local` stay on `local` and run on the new
  server after deploy.
- Out of scope: the planner labelling simple beads `tier:local-small`
  (follow-up bead).

## 3. UI, docs and testing

- Settings, Agents tab: engine picker gains "OpenCode · local (small)"; the UI
  engine-list copy matches `settings.py`. Switching to the small engine fills
  in an existing `local-small` agent's model, otherwise
  `nemotron-lightning:128k` (switching to `local` uses an existing `local`
  agent's model, otherwise `qwen3.6-35b-a3b`). The model dropdown lists models
  from that agent's own server.
- `GET /api/models?provider=local|local-small`: default `local`; any other
  value is a 400. Cached per endpoint as today.
- Settings, Fleet tab: "Local endpoint" and "Small local endpoint", each with
  field errors (`fleet.local_endpoint`, `fleet.local_small_endpoint`).
- The ticket-tier hint names local (small), local and frontier.
- Docs: `docs/job-api.md`, `devhost-agents-runbook.md`,
  `agent-fleet-design.md` and the `.fleet.json` docs name the three tiers and
  the `tier:local-small` opt-in.
- Tests:
  - `test_fleet_settings`: new field and provider validation; `engine_for`
    endpoints per provider; first migration (Forge on qwen, Pip on small);
    upgrade (endpoints move, old-default models switch, custom models stay,
    Pip added, handle clash, runs once, `create=False` writes nothing).
  - `test_agent_fleet_scan`: three-tier ladder; escalation local-small to local
    to frontier; `tier:local-small` unclaimed without Pip;
    `ticket_engine("local-small")` uses the small endpoint; an old two-tier
    `.fleet.json` ladder validates.
  - Messenger: `/api/models?provider=` for both and a bad value; capacity with
    a `local-small` contact; a direct task on a `local-small` agent launches
    with the small endpoint.
  - Playwright: pick the small engine and see the Nemotron model; the Fleet
    tab shows both endpoint fields.
- Live check after deploy: Forge runs a small direct task on qwen at the new
  server; a scan claims a test ticket labelled `tier:local-small` on Pip.

## Success criteria

- A fresh devhost deploy gives Forge and the local ticket agent on
  `qwen3.6-35b-a3b` at the new server, and Pip on Nemotron at mlbox.
- Unlabelled tickets run on the new server; `tier:local-small` tickets run on
  Nemotron and escalate to the new server, then frontier.
- An existing settings file upgrades once, keeping custom models.
- All backend and Playwright tests pass.
