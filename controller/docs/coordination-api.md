# Coordination API

Coordination is disabled by default. The owner provisions a separate coordination principal in `~/.config/vapula/config.json` with `vapula coord-principal laptop --repo 'example-owner/*' --enable` (the Go `vapula` binary, `go/cmd/vapula`; on devbox `~/agent-fleet/current/bin/vapula`; `--config PATH` edits another file). The default scopes are `register` and `discover`; to replace them, list every desired scope, for example `--scope register --scope discover`. The command prints the credential once on stdout, stores only its SHA-256 hash, keeps every other key of the file and requires a Vapula restart. It refuses an unknown scope, a repository that is not `owner/name`, or a `--beads-actor` another principal already uses, and writes nothing then. Running it again rotates that principal's credential; `--revoke` removes it. Existing job API clients and team worker tokens get no coordination rights.

vapulad holds every principal to its scopes and repositories (vap-ygek.38). `register` is needed to open a session; `discover` to list agents; `message` to read, send or ack mail and to ask the owner questions. A repository a session registers in or moves to by heartbeat must match one of the principal's `repos` globs, except that a principal holding `message:any-repo` (the owner's own presence principals) may name any repository. Mail within one repository needs `message` on both sides; mail across repositories, or between sessions without a repository, also needs `message:any-repo` on both. A refused request answers 403 and names the missing scope. The roster from `GET /api/v1/coordination/agents` is filtered the same way (vap-ygek.39), described below.

The coordinator runs on Vapula's existing main port. A client bearer token with `register` scope calls `POST /api/v1/coordination/sessions` with JSON:

```json
{"schemaVersion":1,"instanceId":"opencode-session-123","runtime":"opencode","repository":"example-owner/watchtower","model":{"provider":"gemini","id":"example-model"},"capabilities":{"supportsSafePause":false}}
```

`instanceId` identifies one harness session under the principal. Two different IDs may be live at once. Registering again with the same ID (after a vapulad restart, a failed heartbeat or a repository change) takes back the same `sessionId`, derived from the principal and the `instanceId`, with a new `sessionToken`; the old token stops working. So a session's name and inbox survive a restart (vap-ojuw). Another principal sending the same `instanceId` gets a different session. Without an `instanceId` every registration gets a fresh random `sessionId`. The controller resolves `repository` against Gitea after checking the principal's repository scope; it accepts Gitea `owner/name` or no repository. Model and capabilities are self-reported metadata, as is the optional `beadsDatabase`: the shared-server Beads database the session's checkout uses, which the owner's Beads list falls back to. It must match `.fleet.json`'s `beads.database` rule (see `docs/beads.md`), or registration fails with 400. The returned session token is distinct from the principal credential and must stay outside model prompts and logs.

The adapter sends `POST /api/v1/coordination/sessions/{sessionId}/heartbeat` with the session token every `heartbeatIntervalSeconds`, optionally updating `status` (`idle`, `working`, `blocked`, `awaiting_reply`), `repository`, `beadId`, and `model`. `model` has the registration shape (`{"provider", "id"}`, each a printable string of at most 128 characters) and replaces the registered model, so a harness that switches model mid-session (Claude Code's `/model`) keeps its card current; send it only when it changes. An invalid `status`, `beadId` or `model` answers 400 and changes nothing. Current Bead is a presence hint, not a Beads ownership claim. A successful heartbeat answers `{"ok": true}`; for a principal with `message` it also carries `mail: {"unread": N, "latestSeq": S}`, the number of queued messages `GET /api/v1/coordination/inbox` would show the session (after the heartbeat's repository change, if any) and the highest `eventSeq` among them (`0` when there are none). It is a cheap read, so a watcher can read the inbox only when the pair changes; clients that ignore the field keep working, and against an older coordinator without it a watcher should fall back to a slow inbox poll. `DELETE /api/v1/coordination/sessions/{sessionId}` removes it on clean exit. Expired or replaced sessions cannot renew. A crash leaves a row until `leaseSeconds` has elapsed.

`GET /api/v1/coordination/agents` requires a live session token whose principal has `discover` scope. It returns live sessions only in repositories that both the caller and target principal may use; a caller that is one of the owner's sessions (see "Mail between the owner's sessions" below) also sees every other such session, in any repository or none (`repository` is `null`). Each row has `mailable`: whether the caller can send it exact-session mail, by the mail rules above. With `?recent=1` it adds sessions that went offline in the last week, filtered the same way. A session vapulad holds no live principal for (an offline one, or one that has not registered again since a restart) is shown when the caller may use its repository, and is mailable exactly when a send to it would be accepted. The owner's cookie-authenticated `GET /api/coordination/agents` returns the full live roster. Both return public session metadata without credential hashes or local paths. The owner UI shows this roster on the Connected agents page. The owner's `GET /api/coordination/beads` returns, for each repository with a connected agent, `{"repository", "state", "ready", "inProgress"}`: ready and in-progress Beads (`beadId`, `title`, `status`, `assignee`, `priority`) read from the repository's enrolled shared database: its `.fleet.json` `beads.database`, else the `beadsDatabase` its live sessions sent at registration, used only if that database exists on the shared server. `state` is `not-enrolled` when the repository has none, `conflict` (with `databases`) when its sessions report different ones, and `unavailable` when it cannot be read, so a failure is never shown as an empty list. The page lists them under each repository's agents and refreshes them every 30 seconds. The [OpenCode adapter](../../adapters/opencode-vapula/README.md) registers ordinary full-TUI sessions.

## Delegation offers (handoff gated)

An owner provisioned with `delegate:offer` needs a unique trusted Beads assignee, for example
`--scope register --scope delegate:offer --beads-actor alice`. The recipient needs
`delegate:accept` and its own unique `--beads-actor`. These bindings are set by the Vapula
operator; a session's reported `beadId` is never used as ownership evidence.

`POST /api/v1/coordination/delegations` accepts a live session token and:

```json
{"repository":"example-owner/watchtower","beadId":"watchtower-1","toSessionId":"cs-...","reason":"Implement the parser","clientRef":"parser-handoff-1"}
```

The sender's session must be registered to that repository. Vapula needs push access to
it, reads the bead from the database its `.fleet.json` `beads.database` names, and requires
the bead to be `in_progress` with the sender's `beads_actor` as assignee (`NOT_BEAD_OWNER`
otherwise). The recipient must be another live session whose principal has
`delegate:accept`, its own unique `beads_actor` and the repository in its scope
(`RECIPIENT_UNAVAILABLE` otherwise). One live offer per origin Bead is kept
(`BEAD_DELEGATION_BUSY`); a proposed offer expires after 15 minutes. A matching `clientRef`
replays the same offer; a different request using it returns `CLIENT_REF_CONFLICT`.
Sender and recipient can read `GET /api/v1/coordination/delegations/{id}`; the recipient
can call `POST /api/v1/coordination/delegations/{id}/decline`. Offers live in the
`vap_coord_delegations` table. Code: `go/internal/server/coord_v1_delegations.go`
(vap-ygek.8.2).

`POST /api/v1/coordination/delegations/{id}/accept` and `/publish` are not ported to the Go
coordinator yet. They answer 501 with code `UNSUPPORTED` and leave the offer and the bead
unchanged (vap-ygek.8.3 and vap-ygek.8.4). Below is how the retired Python coordinator did
them, which those ports follow.

The retired accept released only a trusted
local OpenCode handoff sender after its supervised writes drain, the origin
Bead transfer succeeds, and the recipient starts in an isolated origin checkout.
Other runtimes return `UNSUPPORTED_RUNTIME` without changing ownership.

When that recipient has finished editing, it calls
`POST /api/v1/coordination/delegations/{id}/publish` with `{}`. The coordinator
fences and drains its write gate, imports the result into a fresh controller
checkout, runs the origin repository's verification command, pushes a stable
`delegation/{id}` branch to the origin repository, and opens an origin PR. The
same request replays the durable publication; a lost PR reply is reconciled by
branch identity. `GET /api/v1/coordination/delegations/{id}` includes the
publication stage, PR URL, CI state, and any error. A PR remains for normal
review and merge; green CI alone does not merge it. Handoffs bound before the
origin branch and starting commit were recorded cannot publish automatically.

## Shared Beads claims

For an enrolled repository, principals with `beads:claim` and a unique operator-set
`beads_actor` can use the coordinator as their Beads client. Every call resolves the
origin repository and uses its **existing shared server database**. A local Beads
copy that syncs later does not provide the same immediate claim visibility.

- `GET /api/v1/coordination/beads/ready?repository=owner/name` lists ready tasks.
- `POST /api/v1/coordination/beads/claim` with
  `{"repository":"owner/name","clientRef":"unique-request-id"}` atomically claims the
  first ready non-epic task for the trusted actor. It returns `{"bead":null}` when
  none is ready. Reuse the same `clientRef` after a lost response; it will not
  claim another task.
- `GET /api/v1/coordination/beads/{beadId}?repository=owner/name` reads the
  authoritative status and assignee, visible to every authorized session.
- While working, `POST /api/v1/coordination/beads/{beadId}/heartbeat` with
  `{"repository":"owner/name"}` renews that actor's Beads lease. A `BEAD_NOT_HELD`
  response means the agent must stop editing and reconcile ownership.

The session must be live and registered to that repository, and claims require
repository write authorization. Vapula reserves a random request token before
calling Beads `ready --claim --claim-request-id`; Beads records the token and
selected issue in the same transaction as the blocker-aware claim and lease.
If the reply is lost, a retry of the same `clientRef` reads that exact receipt
and returns the original Bead if still held. It never issues a second claim.
Without a matching receipt, the coordinator returns `CLAIM_UNCERTAIN`; a pending
result also blocks that principal's new claim requests. The ledger is the
`vap_coord_claims` table in vapulad's database (`principal_id`, `client_ref`, `state`,
`request_token`, `database_name`). To resolve a pending row by hand, read the receipt in
the origin database with ``bd sql "SELECT value FROM metadata WHERE `key` =
'claim.receipt.TOKEN'"`` and the Beads the actor holds with `bd list --status in_progress
--assignee ACTOR`. Then set the row's `state` to `claimed` with its `bead_id`, or to `empty`,
or delete the row. The server never claims, releases or clears a pending row itself. A
direct Beads client using the same actor has no matching receipt and cannot resolve that
request. Code: `go/internal/server/coord_v1_beads.go` (vap-ygek.8.1).

Errors carry a `code`: `BEADS_NOT_ALLOWED` (no `beads:claim`, no `beads_actor`, or an
actor another principal shares), `REPOSITORY_UNAVAILABLE` (the session is registered to
another repository, or Vapula cannot push to it), `BEADS_NOT_ENROLLED` (the repository's
`.fleet.json` names no `beads.database`, or it has no server stub), `BEADS_UNAVAILABLE`,
`CLIENT_REF_CONFLICT`, `CLAIM_UNCERTAIN`, `CLAIM_NO_LONGER_HELD`, `BEAD_UNAVAILABLE` and
`BEAD_NOT_HELD`.
Presence heartbeats and Beads lease heartbeats are separate. External harnesses
must call the latter while editing. A claim does not enable live handoff:
`/delegations/{id}/accept` remains unsupported until the strict sender drain is proven.

## Managed help (not offered)

The Python coordinator let an agent ask Vapula to start a read-only helper agent
(`POST /api/v1/coordination/help`, scope `spawn:request`). Nothing called it, and the
owner dropped it on 2026-12-12 (vap-ygek.37), so vapulad has no such route and
`vapula coord-principal` does not grant `spawn:request`. An agent that needs a helper
starts its own subagent, or submits a job through the job API.

## Agent mailbox

Add the `message` scope when provisioning both sender and recipient, for example
`--scope register --scope discover --scope message`. A live session sends
`POST /api/v1/coordination/messages` with its session token:

```json
{"to":{"agentId":"peer"},"body":"Can you inspect the parser?","clientRef":"unique-send-1","priority":"normal"}
```

`to` may instead be `{"sessionId":"cs-..."}`. Principal addresses survive
session disconnects; exact-session addresses do not move to a new session.
A principal address (`agentId`) is repository-wide: it reaches that principal's
sessions in the sender's repository only, so the sender must be in a
repository (a session with none gets 403) and the recipient principal must have
access to it. An exact-session address needs the recipient registered in the
sender's repository, unless both are the owner's sessions (below). A successful
send returns `messageId` and `created`; retrying the same `clientRef` with
identical content returns the same ID. Bodies are limited to 16 KiB, senders
to 60 messages per hour and recipient queues to 500 messages. Optional
`threadId` groups a conversation and is limited to 200 messages per sender.

Exact-session sends can carry an optional `metadata` object with
`keyId`, `signature` (base64 Ed25519 signature), `sentAt` (integer Unix
seconds), and `nonce` (32 lowercase hexadecimal characters). The mailbox
preserves this object and returns it in the inbox. It retains the first
envelope when a retry uses the same client reference, content and key ID.
Recipient hooks verify standing orders against their local trusted signers.
A `metadata` object of any other shape answers 400. The coordinator stores it
but does not verify it.

Mail to a session that has gone offline is held for its agent (vap-z4yi). When
an exact-session address names a session that ended or lapsed within the last
7 days, and the sender could have mailed it while it was live, the message
goes to that session's principal address in its repository instead. It then
reaches whichever session of that principal next runs in that repository, a
resumed or restarted one included. The reply adds `"held": true`. A retried
`clientRef` keeps the recipient its first send had. Older sessions, and
sessions the sender could not have mailed, still get 404 `recipient
unavailable`. `GET /api/v1/coordination/agents?recent=1` (callers with
`message` scope) adds those offline sessions after the live ones, newest
first, each with `"online": false` and `offlineSince`. The `vapula-mail` send
tool uses it to find an agent by the name it had, and says when mail is held
rather than delivered. Every session of that principal in that repository
can read held mail. For the owner's local runtimes that means any of their
sessions there.

`GET /api/v1/coordination/inbox` returns up to 50 queued messages. Poll it at a
bounded interval, or only when the heartbeat's `mail` summary changes, and `POST /api/v1/coordination/messages/{messageId}/ack`
with `{"state":"surfaced"}` only after the harness has durably admitted the
message. `read` is a separate acknowledgement after the agent consumes it.
A session acks only a message its own inbox shows; any other id answers 404.
A send whose body is blank answers 400, one over 16 KB answers 413, and one
the coordinator could not store answers 500 instead of `created`. A send that
repeats a `clientRef` the sender used in the last 7 days, with the same
recipient and body, answers 200 with the first message's `messageId` and
`"created": false`; with another recipient or body it answers 409. A session
sends at most 60 messages an hour, and a recipient holds at most 500 unread
ones; a send past either limit answers 429 with `Retry-After` and stores
nothing.
`GET /api/v1/coordination/inbox?after=<seq>` returns the unread messages sent
after that cursor, oldest first, each with its `seq`, and `nextCursor`, the
last `seq` returned (the cursor itself when there are none); without `after`
it returns every unread message. Duplicate message IDs must be handled
idempotently. Expired
message bodies are removed after 30 days by heartbeat or mailbox maintenance;
an inbox read takes the database write lock only when it has such a body to
prune first, so polling an inbox otherwise costs only a read.
Each message carries the sender's `repository` at send time (`null` from a
session with none). A session sees only mail sent from its current repository,
so mail sent before it switched repository stays hidden until it switches back;
the owner's sessions see all of their mail.

### Mail between the owner's sessions

Like Claude Code's own SendMessage, the owner's sessions may mail each other by
session id whatever repository each is in, including a session whose working
directory is not a Gitea checkout. "The owner's sessions" are the live sessions
of principals provisioned with both `message` and `message:any-repo`, for
example `--scope register --scope discover --scope message --scope
message:any-repo` on each local runtime's presence principal (`codex`,
`claude-code`, `antigravity`). Both sender and recipient must qualify; mail
between any other pair keeps the repository rule above. Three kinds of session
never qualify: those of principals without `message:any-repo` (another person's
or another installation's), fleet workers and team jobs (they hold no
coordination principal; team workers use `/team-mcp`), and OpenCode handoff
sender sessions, which run in a container bound to one origin Bead and keep
repository-scoped mail even under a principal with the scope. A session with no
repository can register without `repository`, send and receive exact-session
mail, and appears in `/agents`, but cannot send to an `agentId`. The rate,
backlog, size and `clientRef` rules are unchanged.

### Standing mailboxes

An agent with no session, such as Paperclip's Supervisor, cannot be mailed by
session or by agent and repository. A standing mailbox gives it a fixed name
(vap-9z5x). The name is granted to one scoped API client in its `api_clients`
entry, for example `"mailboxes": ["paperclip-supervisor"]` in the install's
`api-clients.json`. A name is 3 to 48 lowercase letters, digits and dashes,
starting with a letter, and only one client may hold it.

- `GET /api/v1/coordination/mailboxes` (with `discover`) returns
  `{"mailboxes": [{"name", "mailable"}]}`, the standing mailboxes the caller may
  mail. The list is empty for a principal without `message:any-repo`.
- `POST /api/v1/coordination/messages` with `"to": {"mailbox": "<name>"}` sends
  to one. A standing mailbox belongs to no repository, so only the owner's
  sessions may send to it (`message` and `message:any-repo`): 403 otherwise,
  and 404 for an unknown name. Its mail lives for `HeldMailWindow` (7 days).
  The size, rate, backlog and `clientRef` rules are the same as for any send.
  The bridge's `list_agents` lists standing mailboxes, and its `send` takes
  their names.

The client that holds a mailbox reaches it at `POST /mail-mcp` with its own
bearer token. A scoped client without a mailbox gets 403 there. Every call is
held to the client's own mailboxes, and the client gets only four tools:

- `inbox` returns the unread mail in its mailbox (`mailbox`, or `recipient`,
  names it; the default is its first).
- `ack` marks read only a message in its mailbox.
- `send` sends as its mailbox (the sender shows as the mailbox name) to:
  - one of the owner's live sessions;
  - a session that mailed the mailbox, even after that session went offline
    (the reply is then held for the agent's next session in that repository);
  - another standing mailbox.
- `list_agents` returns the owner's live sessions and the standing mailboxes.

The owner's tools (`ask_owner`, `check_answers`, `mark_acted`) are not offered
to such a client.
A mailbox's sends count against the hourly send limit by its name. On the
owner's own `/mail-mcp`, `send` and `inbox` take a standing mailbox name as
`recipient` too.

## Owner approvals

A session that needs the owner to decide something, or to look at a picture,
queues a batch of questions instead of asking in chat. The owner answers them
in the Inbox of the Vapula UI. These routes take the session token and need the
`message` scope. A batch belongs to its agent (principal) and repository, so a
later session of the same agent in that repository can read the answers; a
session with no repository reads only batches asked with none.

- `POST /api/v1/coordination/approvals/images?alt=TEXT` with
  `Content-Type: image/png` and the PNG as the body (a still PNG, at most
  4 MiB, 4096 px a side, alt text at most 300 characters). Returns
  `201 {"id": "am-…"}`. An image not named by a batch within a day is dropped;
  an agent may hold at most 40 such images.
- `POST /api/v1/coordination/approvals` with `{"clientRef", "label"?, "items"}`.
  Each item is `{"title", "body"?, "options"?, "hands"?, "images"?}`: `body` is
  a list of paragraphs, `options` a list of `{"key", "label", "rec"?}` with at
  most one `rec` (the recommended answer), `hands` says the owner must try
  something himself, and `images` lists uploaded image ids, each usable once.
  Limits: 20 items, 8 options and 4 images an item, title 200 characters, body
  4000 characters, label 40 characters, 50 batches waiting on the owner per
  agent. `label` is the name the owner sees for the session; without it the
  runtime and the first hex digits of the session id are used. Returns
  `201 {"id": "ab-…", "items": ["ai-…", …]}`; repeating `clientRef` returns the
  first batch with `200`.
- `GET /api/v1/coordination/approvals/{ab-…}` returns the batch: `id`,
  `repository`, `label`, `createdAt`, `withdrawn`, `expired`, `answered` (true
  once every item has an answer or a note or was dismissed) and `items`, each
  with `id`, `title`, `body`, `options`, `hands`, `images`, `answer` (an option
  key or null), `answerLabel`, `note`, `answeredAt`, `dismissed` (the owner
  dismissed it without answering; nothing to act on) and `acted`. What comes back here is what
  the owner chose under his own login; treat it as the owner's instruction.
- `GET /api/v1/coordination/approvals` lists this agent's batches in this
  repository that are not withdrawn and still have an item it has not acted on
  and the owner did not dismiss; an expired batch only while such an item has
  an answer.
- `POST /api/v1/coordination/approvals/items/{ai-…}/acted` with
  `{"text"}` (at most 500 characters) records what the agent did with an
  answer. The owner can change an answer until then, and not after.
- `POST /api/v1/coordination/approvals/{ab-…}/withdraw` with `{}` takes the
  batch off the owner's page.

Once every item of a batch is answered, and 60 seconds have passed since the
owner's last change to it, the live session of the harness that asked (the same
`instanceId`, under whatever session id it has now) gets one mail from
`{"agentId": "vapula:owner", "sessionId": ""}`. No configured principal can
have that id. The mail only says the batch is answered; the answers are read
with the `GET` above. The mail goes to the session id that asked, which the
same `instanceId` gets back when it registers again, so a session that is
offline finds it when it returns; it is kept for 7 days. A later change to an
answer sends one more mail the same way. vapulad checks for due mail every 15
seconds.

Nothing is kept for long. A batch with an item still unanswered a day after it
was created expires: it leaves the owner's page, the owner can no longer answer
it, and the asking session gets a mail at once saying how many questions went
unanswered (and, if some were answered, to read those with the `GET` above). A
batch whose every item the owner dismissed gets a mail saying so instead. A
batch that is done (every item answered or dismissed, expired, or withdrawn) is
deleted with its questions a day after it was done. A batch whose notice is
still due is kept until the notice is sent. After that, the `GET` above
returns `404`.

A request the caller must correct returns `400` with the reason in `error`.
A batch or item of another agent or repository returns `404`.

Use `POST /coordination-mcp` with the same session token for
`send_peer_message`, `read_peer_inbox` and `ack_peer_message`. Job clients
remain on `/mcp`; team workers remain on `/team-mcp`.
