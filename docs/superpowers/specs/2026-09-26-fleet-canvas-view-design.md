# Fleet view in Canvas

Status: approved design, spike complete, not yet implemented
Date: 2026-09-26
Bead: `lads-mcj`
Extends: [2026-09-23-fleet-credential-broker-design.md](2026-09-23-fleet-credential-broker-design.md)

## Why

The user expects to watch fleet agents work in the OpenHands Canvas UI. Since
the isolation work (2026-09-21/22), each worker is a standalone
`openhands-agent-server` container started by the host controller. Its
conversation is not a Canvas conversation, so Canvas shows nothing. This loss
of visibility was never called out when the isolation direction was agreed.

## Decisions

- **Watch only.** Canvas shows what workers do; nothing in Canvas can pause,
  message, or otherwise drive a worker. Canvas is reachable LAN-wide without
  authentication, and workers hold broker tokens, so steering from Canvas would
  weaken the isolation boundary.
- **A Canvas extension page, not mirrored conversations.** Canvas loads its
  conversation catalog only at startup, encrypts conversation metadata with its
  own key, and lets any listed conversation be messaged, which would start an
  agent inside Canvas against `/projects`. A dedicated "Fleet" page avoids all
  three.
- **Canvas never holds a worker key or reaches a worker port.** A host-side
  service reads workers and writes sanitized files that Canvas can read.

## Spike result (2026-09-26)

A throwaway extension `fleet-spike` was installed on devhost Canvas 1.17.0
(agent server 1.46.0) through `POST /api/canvas-extensions/install` and enabled
through `PATCH /api/canvas-extensions/installed/<name>`. It appeared in the
Canvas sidebar, rendered at `/canvas/extensions/fleet-spike/fleet-spike`, and
read a JSON file through `host.agentServer.request()` against
`/api/file/download?path=...`. The spike was uninstalled afterwards.

Extension contract used by the spike:

- Package root holds `canvas-extension.json` (`schema_version`, `name`,
  `display_name`, `version`, `entrypoint`, `contributes.pages[]` with `id`,
  `title`, `path`) and the entrypoint bundle.
- The bundle is an ES module exporting `activate(host)`; it calls
  `host.registerPage(id, ({ container, path }) => cleanup)`.
- `host.agentServer.request({ method, path, body, headers })` issues
  root-relative requests to Canvas's own agent server with the browser's
  session.
- A fresh install lands disabled; enabling is a separate call.

## Architecture

```
scanner (host) ──writes──> ~/agent-fleet/view/registry.json   (0600, controller-only)
                                   │
fleet-view.service (host) ──reads──┘
        │  every ~3 s: GET worker /api/conversations/<id>/events (with worker key)
        └──writes──> ~/openhands/projects/.fleet-view/        (0755 dir)
                        index.json
                        workers/<container>.json
                                   │
Canvas (/projects/.fleet-view) ──/api/file/download──> Fleet extension page (browser)
```

### Registry (controller-only)

`~/agent-fleet/view/registry.json`, mode 0600, owned by the controller user.
One entry per worker attempt, keyed by container name:

- `container`, `endpoint`, `key`, `conversation`
- `repo`, `issue`, `title`, `tier`, `bead`, `attempt` (normal, ci, repair)
- `broker_token` (for redaction only; empty for local tiers)
- `started_at`, `stopped_at`, `broker_usage` (from revoke)

The scanner writes an entry from `start_isolated()`, the one function every
launch path (normal, CI repair, retained-candidate repair) goes through and
the only place that sees the broker token; each caller passes the issue
facts. It updates the entry in `stop_and_revoke()`. Writes are atomic (temp file, then rename). A registry
failure logs one warning line and never fails or blocks a scan. The registry
avoids reading Beads from `fleet-view`, because embedded Dolt access contends
with the scanner.

### `fleet-view` service

A host user unit, `fleet-view.service`, running a small Python module
(`fleet/view.py`, entry `python3 -m fleet.view`) from the controller source
directory. Each cycle (about 3 seconds):

1. Read the registry.
2. For each running worker, fetch events newer than the last seen one from
   the worker API using its key.
3. Convert events to steps (below), apply redaction and caps, and atomically
   write `workers/<container>.json`.
4. Atomically write `index.json`.
5. Drop finished attempts older than 24 hours from the view directory and the
   registry.

View files never contain keys, endpoints, or broker tokens.

### View files

`index.json`:

- `generated_at`
- `workers[]`: `container`, `repo`, `issue`, `title`, `tier`, `attempt`,
  `status` (`running`, `finished`, `error`, `stopped`), `started_at`,
  `last_activity`, `tokens` (total from broker usage, or null while running)

`workers/<container>.json`:

- `container`, `hidden_steps` (count dropped from the front)
- `steps[]`: `time`, `type`, `summary` (one line), `detail` (optional text)

Caps: at most 500 steps per worker file; each `detail` at most 4 KB (command
output keeps its last 4 KB, file content keeps its first 4 KB).

### Event-to-step mapping

Verified against real events from `yalt/Allstotle#1` (local tier) and
`yalt/Allstotle#7` (Claude tier, ACP).

| Event | `type` | Summary | Detail |
|---|---|---|---|
| `MessageEvent`, source `user` | `task` | `Task: issue #N` | full prompt |
| `ActionEvent` `TerminalAction`, or `ACPToolCallEvent` `tool_kind: execute` | `command` | `$ <command>` | output from the matching observation or completed ACP event, last 4 KB |
| `ActionEvent` `FileEditorAction`, or `ACPToolCallEvent` `tool_kind: edit` / `read` | `file` | `<command> <path>` (for example `edit src/x.py`) | diff or content, first 4 KB |
| Agent `thought` / `reasoning_content`, agent `MessageEvent` | `message` | first line | full text |
| `ActionEvent` `TaskTrackerAction` | `plan` | `plan: <done>/<total>, <current>` | task list |
| `ConversationErrorEvent` | `error` | `<code>: <detail first line>` | full detail |
| `ActionEvent` `FinishAction` | `finish` | first line of the final message | full message |

Dropped: `SystemPromptEvent`, `ConversationStateUpdateEvent`, and ACP
`pending` events (the later `completed` event with the same `tool_call_id`
replaces them). Actions are paired with their observations by
`tool_call_id`. An event that fails to parse becomes one `error` step
`unreadable event` rather than breaking the stream.

### Redaction

Canvas is LAN-open without authentication, so before writing any view file
`fleet-view` replaces every occurrence of the worker's broker token and
session key with `[redacted]` in every summary and detail. It also redacts
the value of any `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`OPENAI_API_KEY`, `CODEX_API_KEY`, `OH_SESSION_API_KEYS_*`, and
`SESSION_API_KEY` assignments
it finds in text, so an agent printing its environment does not expose them.

### Canvas extension `fleet`

Kept in the repo at `OpenHands/devhost/canvas-extension/fleet/`
(`canvas-extension.json`, `index.js`). One page, id `fleet`, title "Fleet",
path `/fleet`.

- Worker list: issue and title, repo, tier, status, age, last activity,
  tokens (`—` while running). Newest first.
- Selecting a row shows that worker's step stream: time, icon per `type`,
  summary; expanding a step shows `detail`. The stream follows new steps
  unless the user has scrolled up. `hidden_steps` shows as "N earlier steps
  hidden" at the top.
- Polls `index.json` and the selected worker file every 3 seconds through
  `host.agentServer.request()` against
  `/api/file/download?path=/projects/.fleet-view/...`.
- Renders all worker-derived text with `textContent` only; never as HTML.
- If `index.json.generated_at` is more than 15 seconds old, shows an amber
  "view data N s old" banner.
- The page has no controls that write anything.

## Failure handling

- Worker API unreachable or container gone: keep the last written worker
  file, mark the row `stopped`, and stop polling that worker.
- New conversation for the same container (restart): follow the conversation
  ID in the registry.
- `fleet-view` down: the page shows the stale banner; the fleet is unaffected.
- Registry unreadable or corrupt: `fleet-view` logs it and keeps the last
  written view; the scanner overwrites the registry on its next write.
- Malformed or oversized event: one placeholder step; the rest of the stream
  continues.

## Accepted risk

Canvas conversations can write under `/projects`, so a Canvas conversation
could forge files in `.fleet-view`. The page is display-only and holds no
authority, so a forged file can only mislead the viewer. Accepted.

## Deploy

`deploy.sh` gains two steps, following the existing broker pattern:

1. Copy `fleet-view.service` to the user unit directory, `daemon-reload`, and
   `enable --now`, then restart it. `fleet-view` holds no state that a
   restart loses (it refetches every live worker's events), so unlike the
   broker it needs no changed-files guard.
2. `docker cp` the extension package to a temporary directory inside the
   Canvas container (the controller user cannot write `~/.openhands`, which
   is owned by the Canvas UID), install it with `force=true` and enable it
   through the Canvas API using the Canvas session key, then remove the
   temporary copy. Runs on every deploy so the page matches the repo.

`deploy.sh` also creates `~/openhands/projects/.fleet-view` (0755) and
`~/agent-fleet/view` (0700).

## Out of scope

- Steering workers from Canvas (pause, message).
- Live broker token use for running workers: the broker reports usage only on
  revoke. Tracked as `lads-wcp`.
- Mirroring into Canvas's conversation list.
- Removing the old Canvas "Agent fleet scan" automation (`lads-jug`).

## Testing

- `test_fleet_view.py` (unittest, like the other `test_fleet_*.py`):
  event-to-step mapping using fixtures copied from the real #1 and #7 events;
  action/observation pairing; ACP pending/completed merging; redaction of
  broker token, session key, and environment assignments, including inside
  command output; caps and `hidden_steps`; unreachable worker; atomic writes;
  24-hour cleanup.
- Scanner tests: a registry entry is written on each of the three launch
  paths and updated by `stop_and_revoke()`; a registry write failure does not
  fail the scan.
- `test_deploy.py`: the service and extension install steps are present and
  guarded.
- Live check after deploy: Playwright opens the Fleet page (with the
  `openhands-onboarded` local-storage flag set), confirms a live worker is
  listed, confirms its stream grows, and confirms no worker key or broker
  token string appears in the page text.
