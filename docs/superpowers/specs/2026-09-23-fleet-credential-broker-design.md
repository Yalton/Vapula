# Fleet credential broker

Status: approved design, probe complete, not yet implemented
Date: 2026-09-23
Extends: [2026-09-20-frontier-tiers-usage-gate-design.md](2026-09-20-frontier-tiers-usage-gate-design.md)

## Why

Fleet workers now run in disposable, hardened containers that hold no
credentials. The Claude and Codex tiers previously ran as ACP agents inside
Canvas with the vendors' OAuth homes mounted, which gave any worker a reusable,
long-lived subscription credential. The isolation work therefore made
`isolated_worker_payload()` refuse `tier:claude`, `tier:codex`, and
`tier:frontier` until a credential broker exists. This spec is that broker.

## Guarantees

A compromised or misbehaving worker:

1. Never holds a reusable credential. It receives a random per-worker token
   that only the broker recognizes and that dies when the worker stops. The
   real OAuth token never enters the container.
2. Cannot spend beyond its attempt. Each worker has a token budget and a
   wall-clock deadline, may call only its provider's allowed endpoints and
   models, and has its usage recorded on its bead.

## Decisions

- **The broker owns the logins.** The operator logs in once per provider into
  a broker-only store. Only the broker reads or refreshes those credentials.
  The Canvas-owned `~/agent-fleet/claude-home` and `codex-home` are retired
  for fleet use.
- **The cap is a per-attempt token budget** (input plus output tokens reported
  by the vendor) with a wall-clock backstop. Defaults: 3,000,000 tokens and
  2 hours per attempt for both providers, overridable per project in
  `.fleet.json` as `broker_budget` (tokens) and `broker_deadline_seconds`.
  Other limits: request bodies up to 4 MiB, at most 4 concurrent requests per
  worker.
- **The broker is a standalone host service in front of Headroom.** Traffic
  flows worker → broker → Headroom → vendor. Rejected alternatives: a
  per-worker credential sidecar (copies the real token into every sidecar and
  reintroduces refresh races) and patching Headroom (a third-party tool we
  upgrade with `uv`).

## Components

### `fleet-broker` service

Location: `OpenHands/devhost/broker/`. Stdlib Python, systemd user unit
`fleet-broker.service` on devhost.

- **Worker listener:** HTTP bound to the docker0 bridge address, like
  Headroom. Reachable from containers, not from the LAN.
- **Admin socket:** `~/agent-fleet/broker/admin.sock`, mode 0600, owner
  `yalt`. Used only by the controller; not mounted into any container.
- **Credential store:** `~/agent-fleet/broker/credentials/claude/.credentials.json`
  and `~/agent-fleet/broker/credentials/codex/auth.json`, files 0600,
  directories 0700. These are the vendors' own file formats, so the existing
  `fleet/subscription.py` refresh and usage code reads them unchanged.
- **Grants:** held in memory only. A broker restart revokes every grant.
- **Usage records:** `~/agent-fleet/broker/usage/<worker>.json`, updated after
  each response so usage survives revoke and broker crashes.

### Admin API

JSON lines over the admin socket.

| Call | Request | Response |
|------|---------|----------|
| `register` | `worker, tier, provider, token_budget, deadline` | `token` (32 random bytes, returned once) |
| `revoke` | `worker` | `input_tokens, output_tokens, requests, denied` |
| `status` | — | per provider: credential present, fresh, or `needs-login`; window usage |

`revoke` is idempotent. For an unknown worker it returns the saved usage
record, or empty usage if there is none.

### Worker proxy

For a request carrying `Authorization: Bearer <worker token>`, the broker
checks that the token is known, the deadline has not passed, the budget has
room, the method and path (ignoring the query string) are on the provider
allow-list (Claude: `POST /v1/messages`, `POST /v1/messages/count_tokens`;
Codex: `POST /v1/responses`), the requested model is allowed for the provider
(Claude: `claude-opus-*`, `claude-sonnet-*`, `claude-haiku-*`; Codex: `gpt-5*`), the body is under the size limit, and
the worker is under its concurrency limit. It then replaces the auth header
with the provider's real OAuth header (Claude: `Authorization: Bearer` plus
`oauth-2025-04-20` appended to `anthropic-beta`; Codex: `Authorization: Bearer`
plus `ChatGPT-Account-Id`), sends the request to Headroom unchanged in path, and streams the response back unchanged while counting
tokens from the JSON or SSE usage fields.

Refusals:

| Reason | Status |
|--------|--------|
| Unknown or revoked token | 401 |
| Deadline passed | 401 |
| Budget exhausted | 429 |
| Path, model, size, or concurrency not allowed | 403 |
| Provider needs login | 503 |

Every refusal increments the worker's `denied` count. The body names the
reason.

### Controller changes

- New `fleet/broker_client.py` wraps the admin socket.
- `isolated_worker_payload()` accepts frontier tiers. For them the controller
  calls `register` and gives the worker only:
  - Claude: `ANTHROPIC_BASE_URL=http://<docker0>:<port>`,
    `ANTHROPIC_AUTH_TOKEN=<worker token>`.
  - Codex: `OPENAI_BASE_URL=http://<docker0>:<port>/v1`, and `OPENAI_API_KEY`
    and `CODEX_API_KEY` set to the worker token. Codex ignores
    `OPENAI_BASE_URL` on its own; the OpenHands SDK turns it into a custom
    `CODEX_CONFIG` model provider for `codex-acp`.
  - The Codex tier runs `gpt-5.6-terra`. ChatGPT-plan accounts reject
    `gpt-5.2-codex`.
- Every path that stops a worker calls `revoke` and records the result on the
  bead as `broker_usage`.
- The subscription usage poller reads window usage from broker `status`
  instead of the OAuth homes.

### Worker image

A derived worker image preinstalls `@agentclientprotocol/claude-agent-acp`
0.81.1 and `@agentclientprotocol/codex-acp` 1.13.1. The base image fetches them
with `npx` at conversation start, which cannot work in the worker: its home is
a `noexec` tmpfs. The image is built on devhost from a Dockerfile in the repo
and referenced by image ID.

### Login

`broker login claude|codex` runs the vendor CLI's OAuth login in a throwaway
home, moves the resulting credential into the broker store, and deletes the
throwaway home.

## Lifecycle

The same flow serves normal, CI-repair, and retained-repair workers.

1. The controller resolves the tier as today (`frontier` picks Claude or Codex
   from the usage gate).
2. Choose the worker's container name, then `register` it with the default or
   `.fleet.json` budget and deadline. The grant is keyed by the container name,
   which is persisted as `worker_container` with the rest of the worker
   metadata after launch, exactly as today.
4. `isolation.start_worker` launches the container with only the environment
   above. No home, file, or other secret is mounted.
5. Persist worker metadata as today. The worker token is never written to the
   bead or printed; revoke works by worker name.
6. While running, a cap refusal makes the CLI fail and the conversation end in
   error. The existing terminal-status path picks it up on the next scan.
7. Finalize: `stop_worker`, then `revoke`, then record `broker_usage`, then
   import, verify, and publish as today. A candidate is judged on its verified
   files, not on whether it hit a cap.

### Crash replay

- `revoke` is called on every path that stops a worker. It is idempotent.
- A controller crash between `register` and persisting worker metadata leaves
  a grant nobody holds; its deadline expires it. A failed launch revokes
  immediately.
- A broker restart drops all grants, so no token outlives its worker.

## Refresh and failure handling

### Refresh

- Refresh shortly before access-token expiry, or on the first upstream 401.
- A per-provider lock makes refresh single-flight. Concurrent requests wait
  for the in-flight refresh.
- Write new tokens atomically: temp file, fsync, rename, mode 0600. Discard the
  old refresh token only after the new file is durable.
- A failed refresh marks the provider `needs-login`. There is no fallback
  credential.

### Provider needs login

- `status` reports it. The usage gate treats that provider as having no
  capacity, so frontier work routes to the other provider or waits.
- `register` for that provider is refused.
- The scan prints one line per run, for example
  `broker: claude needs login (run: broker login claude)`.
- Running workers on that provider receive 503 and end through the error path.

### Broker unavailable

- A missing or unresponsive admin socket means zero capacity for every
  frontier tier. The scan says so. Local tiers are unaffected.
- No frontier worker launches without a successful `register`.
- A failed `revoke` is logged, not retried: a down broker holds no grants, and
  the usage record stays on disk.

### Upstream errors

- 5xx responses and timeouts from Headroom or the vendor pass through and do
  not count against the budget.
- The budget is checked when a request is admitted; a request already in
  flight completes and is charged in full.
- Usage is counted from vendor-reported usage fields (Claude input includes
  cache creation and cache reads). A stream that ends
  before its usage event is counted at the input tokens seen plus the
  request's `max_tokens` (`max_output_tokens` for Codex, 32,000 when absent), so truncating a stream cannot evade the budget.

### Logging

Per request: worker, provider, path, status, token counts, duration. Never
bodies, headers, or tokens. Output goes to the journal.

## Testing

### Step 0: feasibility probe (done 2026-09-23)

Result: both providers work through an auth-swapping proxy and Headroom.
Claude Code with a placeholder `ANTHROPIC_AUTH_TOKEN` completed a prompt on
`claude-opus-5-5` (200 on `/v1/messages?beta=true`). Codex completed a prompt on
`gpt-5.6-terra` through Headroom's `/v1/responses` with a custom model provider.
The details above reflect what the probe found. The original probe plan:

On devhost, with a 30-line pass-through that swaps the auth header:

- Claude: `claude-code` with `ANTHROPIC_BASE_URL` at the probe and a
  placeholder `ANTHROPIC_AUTH_TOKEN`; the probe injects the OAuth bearer and
  OAuth header. One prompt must complete on the subscription.
- Codex: in ChatGPT-login mode, establish the base URL and endpoint it calls
  (possibly `chatgpt.com/backend-api/codex`), whether a base-URL override is
  honored, and which auth header upstream requires.
- Headroom: confirm it forwards the swapped `Authorization` and OAuth headers
  unchanged.

Results are reported before implementation. If Codex cannot be proxied this
way, the broker ships Claude-only and Codex becomes separate tracked work; the
design is not bent to fit it.

### Unit tests (stdlib `unittest`)

- Grants: register and revoke, unknown token, deadline expiry, budget
  exhaustion mid-stream, path allow-list, model allow-list, concurrency limit,
  idempotent revoke returning saved usage.
- Usage counting: JSON and SSE responses, truncated stream, 5xx not counted.
- Refresh: single-flight under concurrency, atomic write, failure leading to
  `needs-login`, old refresh token surviving a crash mid-write.
- Leaks: the worker token never appears in bead metadata or scan output; the
  real OAuth token never appears in worker-visible responses or logs.
- Controller: frontier launch fails closed when the broker is down;
  `needs-login` providers are excluded from capacity; `revoke` runs on every
  stop path.

### Host integration test

A fake upstream stands in for Headroom and the vendor. A real worker container
reaches the broker over docker0. The test proves the container cannot see the
credential store, cannot reach the admin socket, and gets 401 after revoke.

## Rollout

1. Build and pin the derived worker image.
2. Deploy `fleet-broker.service`, run `python3 -m broker.login claude` and
   `python3 -m broker.login codex`, check `status`.
3. Deploy the controller with frontier tiers enabled; run a `--max-spawn 0`
   scan and confirm capacity reporting.
4. Run one controlled `tier:claude` E2E issue in `yalt/agent-integration-lab`;
   confirm `broker_usage` on the bead.
5. Run a deliberately low-budget issue; confirm the cap ends the attempt and
   the retry path handles it.
6. Focused security review, then retire fleet use of the Canvas
   `claude-home` and `codex-home`.
