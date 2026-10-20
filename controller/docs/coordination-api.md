# Coordination API

Coordination is disabled by default. The owner provisions a separate coordination principal in `~/.config/vapula/config.json` with `python3 -m vapula.coordtoken laptop --repo 'yalt/*' --enable`. The default scopes are `register` and `discover`; to replace them, list every desired scope, for example `--scope register --scope discover`. The command prints the credential once, stores only its SHA-256 hash and requires a Vapula restart. Running it again rotates that principal's credential; `--revoke` removes it. Existing job API clients and team worker tokens get no coordination rights.

The coordinator runs on Vapula's existing main port. The [pilot runbook](coordination-pilot.md) covers enrollment, recovery, revocation and read-only metrics. A client bearer token with `register` scope calls `POST /api/v1/coordination/sessions` with JSON:

```json
{"schemaVersion":1,"instanceId":"opencode-session-123","runtime":"opencode","repository":"yalt/watchtower","model":{"provider":"gemini","id":"example-model"},"capabilities":{"supportsSafePause":false}}
```

`instanceId` identifies one harness session under the principal. Two different IDs may be live at once. Registering again with the same ID retires its previous Vapula session and returns a new `sessionId`, `generation` and `sessionToken`. The controller resolves `repository` against Gitea after checking the principal's repository scope; this first slice accepts Gitea `owner/name` or no repository. Model and capabilities are self-reported metadata. The returned session token is distinct from the principal credential and must stay outside model prompts and logs.

The adapter sends `POST /api/v1/coordination/sessions/{sessionId}/heartbeat` with the session token every `heartbeatIntervalSeconds`, optionally updating `status` (`idle`, `working`, `blocked`, `awaiting_reply`), `repository`, and `beadId`. Current Bead is a presence hint, not a Beads ownership claim. `DELETE /api/v1/coordination/sessions/{sessionId}` removes it on clean exit. Expired or replaced sessions cannot renew. A crash leaves a row until `leaseSeconds` has elapsed.

`GET /api/v1/coordination/agents` requires a live session token whose principal has `discover` scope. It returns live sessions only in repositories that both the caller and target principal may use. The owner's cookie-authenticated `GET /api/coordination/agents` returns the full live roster. Both return public session metadata without credential hashes or local paths. The owner UI shows this roster on the Connected agents page. The [OpenCode adapter](../../adapters/opencode-vapula/README.md) registers ordinary full-TUI sessions.

Beads handoff and other harness adapters are tracked under `vap-c07t` and have their own acceptance gates.

## Delegation offers (handoff gated)

An owner provisioned with `delegate:offer` needs a unique trusted Beads assignee, for example
`--scope register --scope delegate:offer --beads-actor alice`. The recipient needs
`delegate:accept` and its own unique `--beads-actor`. These bindings are set by the Vapula
operator; a session's reported `beadId` is never used as ownership evidence.

`POST /api/v1/coordination/delegations` accepts a live session token and:

```json
{"repository":"yalt/watchtower","beadId":"watchtower-1","toSessionId":"cs-...","reason":"Implement the parser","clientRef":"parser-handoff-1"}
```

Vapula resolves the origin repository, requires its existing Beads server database, and
checks the sender's authoritative Beads assignee. One active offer per origin Bead is
persisted for 15 minutes. A matching `clientRef` replays the same offer; a different
request using it returns `CLIENT_REF_CONFLICT`. Sender and recipient can read
`GET /api/v1/coordination/delegations/{id}`; the recipient can call
`POST /api/v1/coordination/delegations/{id}/decline`.

`POST /api/v1/coordination/delegations/{id}/accept` currently returns
`UNSUPPORTED_RUNTIME` and does not change Beads ownership. The handoff gate remains closed
until the sender pause and origin workspace execution path are verified.

## Managed help

A principal granted `spawn:request` must also have an explicit contact allowlist. Provision it with
`--scope register --scope discover --scope spawn:request --contact local` (repeat `--contact` for
additional managed contacts). The principal's repository scope and the selected contact's direct
mode also apply. A live session registered to a writable repository sends:

```json
{"contact":"local","kind":"question","task":"Where is the parser used?","clientRef":"parser-question-1"}
```

to `POST /api/v1/coordination/help`. `kind` is `question` (default) or `review`. The response
contains `reservationId`, `created`, and the normal job projection. The same principal and
`clientRef` are idempotent for identical content; different content returns
`CLIENT_REF_CONFLICT`. Poll `GET /api/v1/coordination/help/{job-id}` for the job state and
`answer`. This route is scoped to the submitting principal and repository. The helper gets a
read-only task prompt; its answer returns in the job result without a branch push or pull request.
The worker is launched with read-only tool permissions, and the requesting agent retains any
Bead assignment.

Admission checks the broker or local model's `/slots` response before creating a job. A busy or
unhealthy provider, unauthorized repository, or exhausted worker limit returns a structured
`code` with no queued job. The accepted request reserves capacity for two minutes while queued;
if it cannot start in that time, the job fails and its reservation is released. Reservations also
release when the worker finishes or fails.

## Agent mailbox

Add the `message` scope when provisioning both sender and recipient, for example
`--scope register --scope discover --scope message`. A live session bound to a
repository sends `POST /api/v1/coordination/messages` with its session token:

```json
{"to":{"agentId":"peer"},"body":"Can you inspect the parser?","clientRef":"unique-send-1","priority":"normal"}
```

`to` may instead be `{"sessionId":"cs-..."}`. Principal addresses survive
session disconnects; exact-session addresses do not move to a new session.
Both sides must have access to the same canonical repository. A successful
send returns `messageId` and `created`; retrying the same `clientRef` with
identical content returns the same ID. Bodies are limited to 16 KiB, senders
to 60 messages per hour and recipient queues to 500 messages. Optional
`threadId` groups a conversation and is limited to 200 messages per sender.

`GET /api/v1/coordination/inbox` returns up to 50 queued messages. Poll it at a
bounded interval and `POST /api/v1/coordination/messages/{messageId}/ack`
with `{"state":"surfaced"}` only after the harness has durably admitted the
message. `read` is a separate acknowledgement after the agent consumes it.
`GET /api/v1/coordination/inbox?after=0` replays events in order and returns
`nextCursor`; duplicate event IDs must be handled idempotently. Expired
message bodies are removed after 30 days by heartbeat or mailbox maintenance.
Use `POST /coordination-mcp` with the same session token for
`send_peer_message`, `read_peer_inbox` and `ack_peer_message`. Job clients
remain on `/mcp`; team workers remain on `/team-mcp`.
