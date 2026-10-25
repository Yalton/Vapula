# Fleet settings design

Date: 2026-10-05
Status: approved in conversation, awaiting written-spec review

## Purpose

Vapula has no runtime configuration. Agent personas (Forge, Clio, Vector, Nova),
their portraits, models and fleet limits are hard-coded in the UI, read from
environment variables, or fixed in `messenger.json` at startup. The owner wants
to configure the fleet from the Messenger UI: rename agents, change their
pictures, choose models (especially the Local agent's Ollama model), add new
agents, and tune a few fleet limits.

Success for v1:

- The owner can rename an agent, change its handle and upload a picture, and
  the sidebar, thread list and thread view show the change without a restart.
- The owner can choose the model each agent uses; new runs use it, running
  ones keep the model they started with.
- The owner can add a second agent on an existing engine (for example a local
  agent on `qwen3-coder:30b`) and archive agents.
- Settings apply everywhere agents run: Messenger direct tasks, job-API jobs
  and scanner tickets (one source of truth).
- Three fleet settings are editable: direct-worker limit, usage threshold,
  local model endpoint.

Out of scope for v1, designed so they can be added later: new engine or
provider types, budgets and timeouts, per-agent prompts or personality, the
project allowlist, an `agent:<handle>` ticket label.

## Current state (master 85d9742)

- Personas: `messenger-ui/src/AgentIdentity.tsx` maps contact ids
  `local|claude|codex|frontier` to name, handle and `/avatars/*.webp`.
- Contacts: `messenger.json` `contacts` (`Contact(id, name, tier, provider,
  modes)` in `messenger/config.py`), read once at startup.
- Models: local `FLEET_OPENCODE_MODEL` (default `nemotron-lightning:128k`) and
  `FLEET_OPENCODE_BASE_URL` (Headroom `http://172.17.0.1:8787/v1`) in
  `fleet/opencode_worker.py` and `messenger/opencode_runtime.py`; Claude
  `FLEET_CLAUDE_MODEL` (default `opus`) in `fleet/claude_worker.py`; Codex
  `CODEX_MODEL = "gpt-5.6-terra"` in `fleet/launch.py`.
- Limits: `max_direct_workers` in `messenger.json`; usage threshold
  `FLEET_USAGE_THRESHOLD` (default 70) in `fleet/usage.py`.
- The scanner (`agent-fleet-scan.py`, systemd timer) is a separate process from
  Messenger and picks a tier from ticket labels.

## Design

### Settings file

One JSON file, `~/.config/agent-fleet/fleet-settings.json` (path overridable
with `FLEET_SETTINGS`), owned by a new shared module `fleet/settings.py` that
both Messenger and the scanner import.

```json
{
  "version": 7,
  "agents": [
    {"id": "local", "name": "Forge", "handle": "forge", "avatar": "local-3f9a1c.webp",
     "engine": {"runtime": "opencode", "provider": "local", "model": "nemotron-lightning:128k"},
     "modes": ["direct", "tickets"], "archived": false},
    {"id": "claude", "name": "Clio", "handle": "clio", "avatar": "claude-8b21e0.webp",
     "engine": {"runtime": "claude-code", "provider": "claude", "model": "opus"},
     "modes": ["direct"], "archived": false},
    {"id": "codex", "name": "Vector", "handle": "vector", "avatar": "codex-0c7d42.webp",
     "engine": {"runtime": "opencode", "provider": "codex", "model": "gpt-5.6-terra"},
     "modes": ["direct"], "archived": false},
    {"id": "frontier", "name": "Nova", "handle": "nova", "avatar": "frontier-51aa09.webp",
     "engine": {"runtime": "auto", "provider": "frontier",
                "models": {"claude": "opus", "codex": "gpt-5.6-terra"}},
     "modes": ["direct", "tickets"], "archived": false}
  ],
  "fleet": {"max_direct_workers": 2, "usage_threshold": 70,
            "local_endpoint": "http://172.17.0.1:8787/v1"}
}
```

Rules, enforced by `fleet/settings.py` validation on every load and save:

- `id`: `[a-z][a-z0-9-]{0,31}`, unique, immutable. Existing ids
  `local|claude|codex|frontier` are kept because threads, attempts, job-API
  scopes and UI URLs reference them. A new agent's id is derived from its
  handle at creation (suffixed `-2`, `-3` on collision) and never changes after.
- `name`: 1-40 printable characters. `handle`: `[a-z0-9_]{1,24}`, unique among
  non-archived agents.
- `avatar`: a file name inside the avatars directory, or empty for the
  initial-letter fallback.
- Engine combinations allowed in v1:
  - `opencode` + `local`, with `model` (any non-empty string up to 200 chars).
  - `opencode` + `codex`, with `model`.
  - `claude-code` + `claude`, with `model`.
  - `auto` + `frontier`, with `models.claude` and `models.codex`; the existing
    usage-based provider choice picks claude (Claude Code) or codex (OpenCode).
  Anything else is rejected. New engine types are added by extending this one
  table.
- `modes`: subset of `direct`, `tickets`. At most one non-archived agent with
  `tickets` per provider (`local`, `claude`, `codex`, `frontier`), so a ticket
  tier always maps to exactly one agent.
- `archived`: archived agents are hidden from the agent list, refuse new direct
  tasks and job-API jobs, and keep their threads. Hard delete is allowed only
  for an agent with no threads (Messenger checks its store before removing).
- `fleet.max_direct_workers`: integer 1-16. `fleet.usage_threshold`: integer
  1-100. `fleet.local_endpoint`: http(s) URL.
- `fleet.bot_grant_skip` (optional, added later): list of `owner/repo` names
  the scanner never grants the bot write access on. When absent the default
  is `yalt/Vapula`, `yalt/3D_Models`. See docs/runbook.md, "Bot access on the
  owner's new repositories".
- No secrets in this file. The owner password and API clients stay in
  `messenger.json`; credentials stay with the broker.

### `fleet/settings.py`

- `load(path=None) -> Settings`: read, validate, return an immutable value. If
  the file is missing, migrate (below), write it, and return it.
- `current() -> Settings`: cached `load()` that re-reads only when the file's
  mtime or size changes. If a re-read fails validation, log the error and keep
  serving the last good value; if there is no last good value, raise.
- `save(new, expected_version) -> Settings`: validate, refuse with
  `SettingsConflict` when the file's version is not `expected_version`, bump
  `version`, write to a temp file in the same directory with mode 0644, fsync,
  `os.replace`. A process-local lock plus the version check cover the only
  writer (Messenger); the scanner never writes.
- `agent(id)`, `ticket_agent(provider)`, `engine_for(agent, provider=None)`
  helpers used by Messenger and the scanner.

First-run migration builds the file from `messenger.json` contacts plus the
current hard-coded personas (Forge/Clio/Vector/Nova, handles, portraits) and
the current env/default models, and copies the four bundled portraits from the
UI build into the avatars directory. Behaviour after migration is identical to
today. `messenger.json` `contacts` and `max_direct_workers` are ignored once
the settings file exists (left in place; documented as superseded).

### Runtime use

- `fleet/launch.py`: `start()` takes the resolved engine (runtime, provider,
  model, endpoint) instead of deriving the model from env or constants.
  `opencode_worker`, `messenger/opencode_runtime` and `claude_worker` get the
  model and endpoint passed in; the env variables remain only as fallbacks for
  tests and are removed from the systemd units. `CODEX_MODEL` becomes the
  migration default only.
- Each attempt records the model it launched with (new attempt column,
  surfaced in the thread view's attempt details), so a settings change never
  alters a running job.
- Messenger reads `settings.current()` on every engine tick and request.
  `max_direct_workers` and the usage threshold take effect on the next tick.
- Scanner: reads `settings.current()` at the start of each run. A ticket's tier
  label maps to `ticket_agent(provider)`; if no agent takes tickets for that
  provider, the ticket is left unclaimed with a logged reason.
- `fleet/usage.py` threshold comes from settings (env fallback for tests).

### HTTP API (Messenger)

All settings routes are owner-only: cookie session plus the existing CSRF and
JSON content-type checks. Job-API bearer tokens never reach them.

- `GET /api/settings` → `{settings, version}`.
- `PUT /api/settings` with `{settings, version}` → 200 with the saved settings,
  400 with `{error, field}` on validation failure, 409 when the version is
  stale. The server, not the client, assigns ids to new agents.
- `DELETE /api/agents/{id}` → 204 if the agent has no threads, 409 otherwise
  (archive instead).
- `GET /api/models` → model names from `{local_endpoint}/models` (OpenAI
  format via Headroom), 5 s timeout, cached 60 s; on failure an empty list and
  an error string so the UI falls back to free text.
- `POST /api/agents/{id}/avatar` with `{image: "<base64>"}` → 200
  `{avatar}`. The browser crops square and encodes 256x256 WebP before upload,
  so the server needs no image library. The server accepts only WebP or PNG,
  checked by magic bytes and by parsing the image header for dimensions
  (at most 1024x1024), at most 512 KB decoded; stores it as
  `<id>-<sha256 prefix>.webp|png` in `~/agent-fleet/avatars/` (mode 0644) and
  updates the agent's `avatar` through `save()`. Old files are removed when no
  agent references them.
- `GET /avatars/<file>` serves from the avatars directory (strict file-name
  match, no path traversal), `Cache-Control: public, max-age=31536000,
  immutable`; the hash in the name busts caches.
- `GET /api/contacts` is derived from settings: non-archived agents with name,
  handle, avatar URL, modes and an engine summary string.

### UI (messenger-ui)

- A gear button at the bottom of the agents sidebar opens `/settings` with two
  tabs.
- Agents tab: a card per agent (avatar, name, @handle, engine summary such as
  "OpenCode · local · qwen3-coder:30b"); archived agents in a collapsed group.
  Selecting a card opens an edit panel: avatar upload with a square crop
  preview, name, handle, engine (runtime/provider select restricted to valid
  pairs), model (local: dropdown from `/api/models` plus free text; claude and
  codex: free text with current value), modes checkboxes, Save, Archive (and
  Delete when allowed). "Add agent" opens the panel prefilled with
  `opencode` + `local` and the current local model.
- Fleet tab: direct-worker limit, usage threshold %, local endpoint.
- Save sends the full settings with the version. A 409 shows a "settings
  changed elsewhere; reload and reapply" banner; a 400 shows the error next to
  its field. On success the contact list refreshes so the sidebar, thread
  list and thread view update immediately.
- `AgentIdentity.tsx` stops hard-coding personas and renders from the contact
  data; the bundled portraits remain only as the migration source.
- Existing visual style; single-column layout at phone width.

### Error handling

- Invalid settings file (for example a bad hand edit): logged; Messenger and the
  scanner keep the last good settings; Messenger shows an alert. At startup with
  no good settings, both refuse to start with the validation error.
- Avatar upload failures return 400 with the reason; the previous avatar stays.
- `/api/models` failure never blocks saving.
- A save that would leave a ticket tier with two agents, or archive the last
  agent with `direct`, is rejected with a field error.

## Testing

- `fleet/settings.py` unit tests: validation of every field and forbidden
  engine combination, one-ticket-agent-per-provider rule, migration from a
  sample `messenger.json`, version conflict, atomic write (temp file replaced),
  mtime-based reload, last-good fallback on a broken file.
- Launch and scanner tests: model and endpoint come from the agent; the
  attempt records its model; a later settings change does not affect it; a
  ticket tier maps to the right agent; an archived agent is refused; a tier with
  no ticket agent leaves the ticket unclaimed.
- Messenger API tests: settings routes reject bearer tokens and missing CSRF;
  409 on stale version; 400 with field; avatar checks (type, size, dimensions,
  magic bytes, path traversal on `/avatars/`); delete refused when threads
  exist; `/api/contacts` reflects settings.
- Playwright: rename an agent and see the sidebar update; upload an avatar;
  add a second local agent and start a task with it; archive an agent; trigger
  the conflict banner.
- Live on devhost after deploy: migration produces settings equivalent to
  today's; rename Forge and set its model to `qwen3-coder:30b`; a small local
  direct task runs and its attempt shows that model; a scanner run succeeds.
