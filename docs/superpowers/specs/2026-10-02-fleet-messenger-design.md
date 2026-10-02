# Fleet Messenger — design

Date: 2026-10-02
Status: approved in conversation, awaiting written-spec review

## Purpose

Replace the OpenHands Canvas product with a small, messaging-style app for the
agent fleet. Each agent tier is a contact. The user sends a contact a repository
and an instruction, and the agent works on it unattended until it opens a pull
request. Ticket-picking agents keep working from labeled Gitea issues, and their
work is visible in the same app.

The fleet exists for unattended, long-running work. Agents must ask the user as
few questions as possible. Steering is something the user may do, never
something an agent waits on.

## Decisions

- **Keep the engine, drop the app.** Workers keep running
  `openhands-agent-server` headless inside the existing isolated containers. The
  Canvas UI, its automations, and the shared-Canvas worker backend are removed.
- **Threads, Slack style.** A contact has many threads. Each thread is one
  worker attempt, and several threads can run at once.
- **Replies.** Direct-task threads accept messages while running and after they
  finish. Ticket threads are read-only; the Gitea issue is their source of truth.
- **Autonomy.** Agents never stop to ask. On ambiguity they choose the most
  reasonable option and record it as an assumption.
- **Output.** Direct tasks end in a PR into the repository's `integration`
  branch, through the same verify and publish path as tickets. The existing
  auto-merge into `integration` and the single integration-to-default review PR
  apply unchanged.
- **One scheduler.** The scanner dispatches direct tasks. The messenger never
  starts workers itself.
- **Reuse.** The thread view uses event renderers lifted from
  `OpenHands/OpenHands` (`src/components/conversation-events/chat/`, MIT). The
  MIT notice is kept with the copied code.

## Architecture

### Removed

- The Canvas container and its compose service, including the "Agent fleet
  scan" automation (resolves `lads-jug`).
- `fleet/native_canvas.py`, `fleet/canvas_mirror.py`, `fleet/view.py`,
  `fleet/view_events.py`, `fleet-view.service`, the scanner's Canvas helpers
  (`canvas()`, `canvas_key()`, conversation cleanup), and the
  `FLEET_WORKER_BACKEND=canvas` path.
- The `feat/fleet-canvas-view` branch is abandoned. `fleet/view_registry.py` is
  kept only if the messenger backend uses it.

### Unchanged

- Isolated worker containers (`fleet/isolation.py`), the credential broker,
  the isolated verifier, trusted import, publication, and Beads.
- The scanner (`agent-fleet-scan.py`) on its systemd timer as the only scheduler.

### New: `fleet-messenger`

One user-level systemd service on devhost.

**Backend.** Python, in the controller source tree so it imports `isolation`,
`broker_client`, and `beads` directly. It owns contacts, the thread index, the
worker proxy, and login.

**Frontend.** React and Vite. Three panes: contacts, the selected contact's
threads, and the selected thread. The thread view renders agent-server events
with the lifted OpenHands components. Their dependencies on OpenHands internals
(i18n, stores, the markdown renderer, `types/agent-server`) are copied or
replaced with small shims. Desktop layout only.

## Components and data

### Contacts

Hand-edited `~/.config/agent-fleet/contacts.json`:

```json
[
  {"id": "local",    "name": "Local",    "tier": "local",    "modes": ["tickets", "direct"]},
  {"id": "claude",   "name": "Claude",   "tier": "claude",   "modes": ["tickets", "direct"]},
  {"id": "codex",    "name": "Codex",    "tier": "codex",    "modes": ["tickets", "direct"]},
  {"id": "frontier", "name": "Frontier", "tier": "frontier", "modes": ["tickets"]}
]
```

Tickets keep routing by their `tier:` label. A contact lists the threads whose
tier matches its own. The backend rejects a config with duplicate ids, unknown
tiers, or unknown modes.

### Threads

Beads is the record; there is no second database.

- **Ticket thread:** the existing fleet Bead with its worker and conversation
  metadata.
- **Direct-task thread:** a new Bead type in the fleet database carrying
  contact, repository, instruction, state, worker metadata, and PR link.
- The messenger keeps a read-only index cache under
  `~/.local/state/fleet-messenger/`, rebuilt from Beads at any time.

### Conversation history

Before a worker is cleaned up, the controller copies its conversation state
into controller-owned storage, so a finished thread's history survives the
container. This also resolves `lads-6va` (conversation state inside the
candidate checkout).

### API

| Method and path | Behavior |
|---|---|
| `GET /contacts` | List contacts. |
| `GET /contacts/{id}/threads` | List the contact's threads, newest first. |
| `POST /contacts/{id}/threads` | Body `{repo, instruction}`. Rejected if the contact lacks `direct` mode or the repo is not allowed. Writes a direct-task Bead, then runs `systemctl --user start agent-fleet-scan.service`. |
| `GET /threads/{id}/events` | Event history, plus a websocket for live events, proxied from the worker. Falls back to stored history when the worker is gone. |
| `POST /threads/{id}/messages` | Direct-task threads only; ticket threads return 403. |
| `POST /threads/{id}/retry` | Explicitly retry a stalled direct task within its retry budget. |

### Repository allowlist

Direct tasks run only on repositories that the bot account can write to and
that are listed in the messenger config. A mistyped URL is rejected rather
than sent to an agent.

### Autonomy in the worker prompt

Direct-task prompts tell the agent never to ask questions. On ambiguity it
picks the most reasonable option and appends a line to `ASSUMPTIONS.md` at the
repository root. The controller moves that content into the PR body and
excludes the file from the published commit.

### Direct-task lifecycle

1. The user picks a contact and sends a repository and an instruction.
2. The messenger writes a direct-task Bead and starts a scan.
3. The scanner claims it, applies the capacity gate, and launches an isolated
   worker through the broker, exactly as for a ticket.
4. The user's replies go through the proxy into the running conversation.
5. On finish, the controller verifies, imports, pushes a branch, and opens a PR
   into `integration` with the assumptions in its body.

## Error handling

Failures are recorded in the thread and in Beads. Nothing waits on the user
except the final review.

- **Worker failure.** `MaxIterationsReached`, an error, or a stall shows as a
  stalled banner with the reason. The scanner's retry and quiescence rules
  apply; after the bounded retries the work is marked `agent-stuck`. A message
  sent to a stalled thread does not restart it; retry is explicit.
- **Capacity.** When the frontier gate is closed, a direct task waits as queued,
  and the thread shows why (for example, "Claude 5h window at 92%"). There is no
  automatic fallback from a frontier contact to Local.
- **Proxy.** The proxy forwards only to the endpoint recorded in Beads for that
  thread; the browser never names an endpoint. If the worker is gone, the
  websocket closes and the thread shows stored history.
- **Messenger down.** The fleet does not depend on it. Scanning, workers, and
  publication continue. The independent watchdog (`lads-0ck`) stays separate.

## Security

- Single-user login: a hashed password and a session cookie, served on the LAN
  only.
- Event text is not redacted for the logged-in owner. Worker keys, endpoints,
  and broker tokens never leave the backend.
- Steering messages are size-capped and recorded in the thread.

## Testing

- **Backend unit tests** (`unittest`, with fakes for Docker, Beads, and HTTP):
  contact config validation, the repository allowlist, the 403 on ticket-thread
  replies, proxy endpoint lookup from Beads only, assumption extraction into the
  PR body, and history fallback.
- **Scanner tests:** dispatch of direct-task Beads, including the capacity gate
  and retry budget.
- **Frontend:** the lifted renderers keep their upstream tests where they still
  apply. One Playwright check covers login, contact, thread, and live events.
- **Live end-to-end on devhost:** one direct task on Local and one on Claude
  against `agent-integration-lab`, each ending in a merged PR into
  `integration`, plus one ticket thread shown read-only.

## Rollout

1. Build and deploy the messenger alongside Canvas, leaving Canvas untouched.
2. Prove the live end-to-end checks.
3. With the user's approval, remove Canvas: the compose service, its
   automations, and the dead code listed above.

## Out of scope

Each gets its own spec later:

- GitHub as a second forge.
- "Keep working" mode, where an agent keeps producing PRs on a repository.
- Collaboration pipelines: Local implements and a frontier agent reviews in a
  token-saving way; a frontier agent writes tests that Local makes pass.
- Editing contacts in the UI.
- Mobile layout.

## Effect on open beads

- `lads-mcj` (Canvas visibility): superseded by this design.
- `lads-6va` (conversation state in the candidate checkout): resolved here.
- `lads-4wy` (permanent stalls): the Canvas-mirror part is dropped; stall
  handling stays.
- `lads-jug` (old Canvas automation): resolved at Canvas removal.
- `lads-0ck` (watchdog): unchanged.
