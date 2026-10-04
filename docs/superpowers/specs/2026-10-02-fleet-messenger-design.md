# Fleet Messenger — design

Date: 2026-10-02 (amended the same day after reading the scanner)
Status: approved in conversation; amendments awaiting review

## Purpose

Replace the OpenHands Canvas product with a small, messaging-style app for the
agent fleet. Each agent is a contact. The user sends a contact a repository and
an instruction, and the agent starts at once and works unattended until its
change is merged into the repository's `integration` branch. Ticket-picking
agents keep working from labeled Gitea issues on the scanner's 15-minute
rhythm, and their work is visible in the same app.

The fleet exists for unattended, long-running work. Agents must ask the user as
few questions as possible. Steering is something the user may do, never
something an agent waits on.

## Decisions

- **Keep the engine, drop the app.** Workers keep running
  `openhands-agent-server` headless inside the existing isolated containers. The
  Canvas UI, its automations, and the shared-Canvas worker backend are removed.
- **Threads, Slack style.** A contact has many threads. Each thread is one unit
  of work, and several threads can run at once.
- **Replies.** Direct-task threads accept messages while running and after they
  finish. Ticket threads are read-only; the Gitea issue is their source of truth.
- **Autonomy.** Agents never stop to ask. On ambiguity they choose the most
  reasonable option and record it as an assumption.
- **Direct tasks have no Gitea issue and no timer.** The messenger owns their
  whole lifecycle and drives it by events: it launches the worker immediately,
  finalizes the moment the worker finishes, and merges the moment CI is green.
  The thread and the pull request are the record.
- **Tickets are unchanged.** The scanner keeps owning ticket work on its timer.
  Each unit of work has exactly one owner: the scanner never touches direct
  work, and the messenger never touches tickets beyond reading them.
- **Providers.** `Claude` and `Codex` are separate contacts pinned to one
  provider. `Frontier` is an umbrella that picks whichever subscription has
  room. A pinned task waits when its provider is over the gate; it never
  switches provider or tier, and direct tasks never escalate.
- **Output.** Direct tasks end in a pull request from `direct/<thread>` into the
  repository's `integration` branch, verified and published through the same
  controller code as tickets. The scanner's single integration-to-default review
  pull request is unchanged.
- **Reuse.** The thread view uses event renderers lifted from
  `OpenHands/OpenHands` (`src/components/conversation-events/chat/`, MIT,
  pinned at commit `a8c8fb377761fc7c562f19db1d9da75bba413cb9`). The MIT notice
  is kept with the copied code.

## Architecture

### Removed

- The Canvas container and its compose service, including the "Agent fleet
  scan" automation (resolves `lads-jug`).
- `fleet/native_canvas.py`, `fleet/canvas_mirror.py`, `fleet/view.py`,
  `fleet/view_events.py`, `fleet-view.service`, the scanner's Canvas helpers
  (`canvas()`, `canvas_key()`, conversation cleanup), and the
  `FLEET_WORKER_BACKEND=canvas` path. The event polling in `view.py`
  (`fetch_events`) moves into the messenger before the file is deleted.
- The `feat/fleet-canvas-view` branch is abandoned.

### Unchanged

- Isolated worker containers (`fleet/isolation.py`), the credential broker,
  the isolated verifier, trusted import, publication, and Beads.
- The scanner (`agent-fleet-scan.py`) on its systemd timer, for tickets.
- `fleet/view_registry.py`, the controller-only registry the scanner writes
  for every worker it launches. The messenger reads it to find ticket threads.

### Changed in the scanner

- The worker launch and stop code (`agent_settings`, `start_isolated`,
  `stop_and_revoke`) moves into a module, `fleet/launch.py`, so the scanner and
  the messenger share one launch contract. Behavior is unchanged.
- The orphan reaper ignores containers named `fleet-direct-*`; the messenger
  reaps its own.

### New: `fleet-messenger`

One user-level systemd service on devhost, running as the same user as the
scanner.

**Backend.** Python standard library only, matching the controller. It lives in
the controller source tree so it imports `isolation`, `launch`, `recovery`,
`broker_client`, `usage`, and `view_registry` directly. It has four parts:

- **Store:** SQLite at `~/.local/state/fleet-messenger/messenger.db` holding
  direct-task threads, their attempts, the user's messages, and a cache of
  every worker event the messenger has seen.
- **Engine:** a loop that advances every direct thread through its states.
- **Poller:** a loop that reads new events from every live worker, ticket or
  direct, into the event cache.
- **HTTP server:** the JSON API, a server-sent-events stream, the login, and the
  built frontend.

Direct tasks are not stored in Beads. Beads uses embedded Dolt, and a second
process writing it while the scanner runs contends with the scanner. Keeping
direct state in the messenger's own store means the two processes never share
a writable database.

**Frontend.** React and Vite. Three panes: contacts, the selected contact's
threads, and the selected thread. The thread view renders agent-server events
with the lifted OpenHands components. Their dependencies on OpenHands internals
(i18n, stores, the markdown renderer, `types/agent-server`) are copied or
replaced with small shims. Desktop layout only.

## Components and data

### Contacts

Hand-edited `~/.config/agent-fleet/messenger.json`, which also holds the
repository allowlist and the password hash:

```json
{
  "contacts": [
    {"id": "local",    "name": "Local",    "tier": "local",    "provider": null,     "modes": ["tickets", "direct"]},
    {"id": "claude",   "name": "Claude",   "tier": "frontier", "provider": "claude", "modes": ["direct"]},
    {"id": "codex",    "name": "Codex",    "tier": "frontier", "provider": "codex",  "modes": ["direct"]},
    {"id": "frontier", "name": "Frontier", "tier": "frontier", "provider": null,     "modes": ["tickets", "direct"]}
  ],
  "repos": ["yalt/agent-integration-lab", "yalt/Allstotle"],
  "password_scrypt": "<salt-hex>:<hash-hex>",
  "max_direct_workers": 2
}
```

A ticket thread appears under every contact that has `tickets` mode and the
ticket's public tier (`local` or `frontier`); the scanner's registry does not
record which provider served a frontier ticket, so pinned contacts carry
direct work only. The backend rejects a config with duplicate ids, unknown tiers or providers, or
unknown modes.

### Threads

- **Ticket thread:** one per entry in the scanner's view registry (one worker
  attempt). Read-only.
- **Direct thread:** a row in the messenger store with contact, repository,
  instruction, state, attempts, and pull request. Each attempt records its
  worker handle, which stays in the backend.

### Direct-thread states

`queued` → `starting` → `running` → `publishing` → `awaiting-ci` → `merged`.
Failure states are `stalled` (the attempt failed and the retry budget is spent,
or CI failed) and `failed` (the request itself is invalid, for example the
repository disappeared).

### Event cache

The poller reads `GET /api/conversations/{id}/events/search` from each live
worker with paging and `timestamp__gte`, the way `view.py` does today, and
stores each event once, keyed by thread and event id. A finished thread is
served from the cache, so history survives the container without relying on
files inside the candidate checkout.

### API

All routes require the session cookie except `POST /login`.

| Method and path | Behavior |
|---|---|
| `POST /login` | Body `{password}`. Sets the session cookie. |
| `GET /api/contacts` | List contacts. |
| `GET /api/contacts/{id}/threads` | The contact's direct and ticket threads, newest first. |
| `POST /api/contacts/{id}/threads` | Body `{repo, instruction}`. Rejected unless the contact has `direct` mode and the repo is allowlisted. Creates a `queued` thread and wakes the engine. |
| `GET /api/threads/{id}` | Thread summary: state, reason, PR link, attempts. |
| `GET /api/threads/{id}/events` | Cached events, oldest first; `?after=<cursor>` for more. |
| `GET /api/threads/{id}/stream` | Server-sent events: new worker events and state changes. |
| `POST /api/threads/{id}/messages` | Direct threads only; ticket threads return 403. While running, forwards the message to the worker's `POST /api/conversations/{id}/events` with `run: true`. After `merged` or `stalled`, starts a follow-up attempt. |
| `POST /api/threads/{id}/retry` | Retry a `stalled` direct thread. |

### Repository allowlist

Direct tasks run only on repositories in the allowlist that the bot account can
write to. A mistyped name is rejected before anything is created.

### Autonomy in the worker prompt

Direct-task prompts tell the agent never to ask questions. On ambiguity it picks
the most reasonable option and appends a line to `.fleet-assumptions.md` at the
repository root (named like the existing `.fleet-discoveries.json`, so it
never collides with a tracked project file). The controller moves that content
into the pull request body and deletes the file before verifying and committing.

### Direct-task lifecycle

1. The user picks a contact and sends a repository and an instruction.
2. The engine applies the capacity gate (provider usage and
   `max_direct_workers`). If there is room, it prepares a controller checkout of
   `integration` on branch `direct/<thread>` and launches an isolated worker
   named `fleet-direct-<id>` through `fleet/launch.py`, with a broker grant for
   frontier providers. Otherwise the thread stays `queued` with the reason.
3. The poller streams the worker's events into the thread. The user's messages
   go to the worker.
4. When the worker reaches a terminal status, the engine stops it, revokes its
   grant, imports the candidate into a trusted checkout, runs the isolated
   verifier, commits, pushes `direct/<thread>`, and opens a pull request into
   `integration` with the assumptions in its body.
5. The engine polls the pull request's commit status. When it is green it
   merges the pull request; when it is red, conflicting, or still reports no
   checks after 30 minutes, the thread becomes `stalled`.
6. A follow-up message on a `merged` thread starts a new attempt from the
   current `integration` on branch `direct/<thread>-<n>`, with the original
   instruction and all later messages in the prompt.

## Error handling

Failures are recorded in the thread. Nothing waits on the user except the final
review.

- **Worker failure.** An attempt that ends with an error, no change, or a
  failed verification is retried once automatically with the same contact. A
  second failure makes the thread `stalled` with the reason. A message sent to a
  stalled thread starts a new attempt, as does the retry button.
- **Capacity.** A thread waiting on capacity stays `queued` and shows why, for
  example "Claude 5h window at 92%". There is no fallback to another provider
  or tier.
- **Restart.** On start, the engine resumes every non-final thread from its
  recorded state. A thread in `starting` with no recorded worker goes back to
  `queued`; a recorded worker that is no longer running is finalized like a
  finished one, so a candidate is never discarded.
- **Orphans.** On start and every minute, the messenger stops `fleet-direct-*`
  containers that no live attempt owns and revokes their grants.
- **Merge race.** The scanner merges any green bot pull request into
  `integration`, so it may merge a direct pull request first. The engine treats
  an already-merged pull request as `merged`.
- **Messenger down.** Tickets do not depend on it. Direct threads pause and
  resume on restart. The independent watchdog (`lads-0ck`) stays separate.

## Security

- Single-user login: a scrypt password hash in the config file and a random
  session cookie (`HttpOnly`, `SameSite=Strict`), served on the LAN only.
- Event text is not redacted for the logged-in owner. Worker keys, endpoints,
  and broker tokens never leave the backend.
- Messages are capped at 8,000 characters and recorded in the thread.

## Testing

- **Backend unit tests** (`unittest`, with fakes for Docker, Gitea, the broker,
  and worker HTTP): config validation, the allowlist, every state transition,
  restart recovery, orphan reaping, the 403 on ticket-thread replies, the merge
  race, assumption extraction into the pull request body, event cache paging
  and de-duplication, and login.
- **Scanner tests:** the launch extraction keeps current behavior, and the
  reaper ignores `fleet-direct-*`.
- **Frontend:** the lifted renderers keep their upstream tests where they still
  apply. One Playwright check covers login, contact, thread, and live events.
- **Live end-to-end on devhost:** one direct task on Local and one on Claude
  against `agent-integration-lab`, each merged into `integration` without
  waiting for a scan, plus one ticket thread shown read-only.

## Rollout

1. Build and deploy the messenger alongside Canvas, leaving Canvas untouched.
2. Prove the live end-to-end checks.
3. With the user's approval, remove Canvas: the compose service, its
   automations, and the dead code listed above.

## Out of scope

Each gets its own spec later:

- GitHub as a second forge.
- "Keep working" mode, where an agent keeps producing work on a repository.
- Collaboration pipelines: Local implements and a frontier agent reviews in a
  token-saving way; a frontier agent writes tests that Local makes pass.
- CI repair for direct tasks beyond the retry above.
- Editing contacts in the UI.
- Mobile layout.

## Effect on open beads

- `lads-mcj` (Canvas visibility): superseded by this design.
- `lads-6va` (conversation state in the candidate checkout): no longer needed
  for history, which comes from the event cache. It stays open as a hygiene item.
- `lads-4wy` (permanent stalls): the Canvas-mirror part is dropped; stall
  handling stays.
- `lads-jug` (old Canvas automation): resolved at Canvas removal.
- `lads-0ck` (watchdog): unchanged.
