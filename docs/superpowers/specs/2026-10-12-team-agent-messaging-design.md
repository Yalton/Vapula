# Fleet Messenger: messaging between the agents of one team job — design

Date: 2026-10-12
Status: owner's answers to the open questions folded in (2026-10-12); awaiting final review
Bead: `vap-ggvs.3` (epic `vap-ggvs`)
Builds on: `docs/superpowers/specs/2026-10-07-fleet-team-jobs-design.md`,
`OpenHands/devhost/docs/job-api.md` (the job API and its MCP server)

## Purpose

In a team job the lead, the builders and the reviewers cannot talk to each
other. Everything goes through the controller:

- the lead acts only through the `.fleet-lead.json` actions that
  `messenger/team_engine.py` (`TeamRunner._apply`) validates and applies;
- a builder sees a reviewer's notes only when the controller puts them in its
  next prompt (`messenger/team_prompts.py`, `builder_prompt`);
- `send_message` in `messenger/worker_events.py` carries the owner's messages
  to a worker, and nothing else.

So two builders whose pieces share an interface cannot agree on it, a builder
cannot ask the lead what an ambiguous acceptance line means, and the lead cannot
warn a running builder that the plan changed. The 2026-10-07 spec left "live
agent-to-agent conversation" out of scope.

The owner decided on 2026-10-12 that agents may message each other, **but only
within one team job**: its lead, its builders and its reviewers. Nothing here
lets a worker reach another job, a direct chat, or the fleet at large.

## Decisions

- **Workers send and read messages through MCP tools Messenger serves.** A new
  worker-facing endpoint, `/team-mcp`, on its own Messenger listener at
  `172.17.0.1:8801`, offers `send_to_agent`, `read_inbox` and `list_team`.
  Workers are blocked from Messenger's main port 8800. Both runtimes already load remote MCP servers
  (OpenCode's `searxng` entry), and MCP is the only tool path the read-only
  roles have: they have no shell, so a REST endpoint and `curl` would not reach
  them.
- **The lead keeps its file protocol.** The lead is a one-turn, read-only run
  started at each checkpoint, so it gets its inbox in `.fleet-lead-state.json`
  and sends with a new `message` action. It needs no MCP server.
- **Each worker gets its own token, minted at spawn.** The token names one
  attempt, so one role and piece of one job. Messenger derives the sender and
  the job from the token, never from tool arguments, and the token stops
  working when the attempt finishes.
- **Addresses are roles and pieces, not agents or containers:** `lead`, `p3`
  (the builder of piece p3), `reviewer:p3`, `final-reviewer`, and, for the lead
  only, `builders`. An address resolves to whichever attempt holds that role
  when the message is delivered.
- **The inbox is the delivery guarantee; pushing is a bonus, and never an
  interrupt.** Every message is stored first. A running OpenCode worker is
  sent an `urgent` message from the lead or the owner between its steps, without stopping
  the current one; everything else waits until the recipient calls
  `read_inbox` or starts its next run. Headless Claude Code takes no input
  mid-turn, so for Claude workers the inbox is the only path. Claude Code and
  OpenRig both refuse to interrupt a running agent for a message; so do we.
- **A message wakes the lead only when it is urgent**, and urgent wakes have
  their own small budget that resets when a piece merges, like `lead_runs`.
  Other messages ride along with the lead's next checkpoint.
- **Every message is shown in the owner's thread**, labelled sender → recipient,
  in the order Messenger stored it.
- **Builders cannot message reviewers.** A reviewer's verdict must rest on the
  code and the acceptance criteria, not on the builder lobbying it. A builder
  with a clarifying question asks the lead, who may relay it; a builder explains
  its choices through `.fleet-assumptions.md`, as today.
- **The owner can message one agent** from the thread, through the owner's
  existing authenticated thread routes, never through the worker endpoint.

## Research

What the other systems do, and what this design takes from each. Only sourced
behaviour is described; where a source could not be found the text says so.

### OpenRig

The OpenRig meant here is `mvschwarz/openrig`
(<https://github.com/mvschwarz/openrig>), the tool the team-jobs spec drew on:
Claude Code, Codex and Pi agents run as a team in tmux, managed by a daemon
with SQLite, a CLI and a stdio MCP server. Other projects of that name are
unrelated (`EliasOenal/OpenRig`, a sandboxed multi-user agent runtime;
`squarebit-studios/openrig`, a Maya rigging library).

- **Transport: typing into the terminal.** "OpenRig delivers messages by
  typing them into each agent's terminal and pressing Enter"
  (<https://openrig.dev/whats-new/v0-6-5-typed-pasted-text-submitted-tmux-s.md>);
  there is "no separate channel between agents"
  (<https://openrig.dev/docs/messaging.md>). The code pastes the text, waits
  200 ms and sends Enter, with no retry
  (`packages/daemon/src/domain/session-transport.ts`).
- **Addressing: seats.** An address is `seat@rig`, a stable role whose occupant
  can change; sends can fan out to several seats, a pod or the rig, and each
  message carries a From/To envelope so the receiver can answer
  (<https://github.com/mvschwarz/openrig>, messaging docs above). A write is
  bound to the exact occupant resolved when it began and refused if the
  occupant changed (`packages/daemon/src/domain/seat-delivery-guard.ts`).
- **Delivery: never interrupt.** Readiness is read from the pane; "busy is
  advisory, not a block", the text queues in the agent's input, and an agent
  waiting at a prompt is refused so a send "can never answer another agent's
  prompt". No Escape or Ctrl-C is sent (session-transport.ts, messaging docs).
- **Persistence: only for work.** `rig send` "creates no row, no owner and no
  audit entry"; durable work goes through a queue, and `rig chatroom` is the
  durable, database-backed channel with a blocking `wait`
  (<https://openrig.dev/docs/messaging.md>).
- **Waking:** "Agents can't wake themselves", so the daemon keeps timers and
  types a reminder into the terminal (<https://openrig.dev/features/wake-timers.md>).
- **Limits:** none documented for loops or rates
  (<https://openrig.dev/llms.txt>); a third-party review notes a suggested
  delegation depth limit "is not yet implemented"
  (<https://dev.to/mech_app_ai/openrig-multi-agent-harness-architecture-for-persistent-terminal-coordination-38f3>).

Taken: stable role addresses resolved to the current occupant at delivery;
never interrupting a busy agent; a durable channel for anything that matters;
an external supervisor (here, checkpoints) to wake an idle agent. Not taken:
terminal injection (our workers are headless) and the lack of loop limits.

### Claude Code

Claude Code has three related mechanisms, all documented:

- **Agent teams** (experimental, `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`;
  <https://code.claude.com/docs/en/agent-teams>). Each agent's mailbox is a
  JSON file, `~/.claude/teams/{team-name}/inboxes/{agent-name}.json`; the team
  roster is `config.json` beside it. Teammates are addressed by name, with no
  broadcast ("send one message per recipient"). Messages are delivered
  automatically; a teammate that stops sends the lead an idle notification
  with its final answer, and messaging a stopped teammate resumes it with the
  message as its next prompt. A message from another agent is never treated as
  the user's consent. Teams need an interactive session: with `-p` or the Agent
  SDK no teammates are spawned, so fleet workers, which run headless, cannot
  use this feature.
- **Cross-session messaging**
  (<https://code.claude.com/docs/en/cross-session-messaging>). Each session
  has a Unix domain socket (`CLAUDE_CODE_MESSAGING_SOCKET`) and token
  (`CLAUDE_CODE_MESSAGING_TOKEN`), limited to the OS user. "The receiving Claude
  reads the message between tool calls during an active turn, so a running tool
  is never interrupted. When the receiving session is idle, Claude Code starts a
  new turn with the message." Sessions are addressed by name. Inbound messages
  can be accepted, held (at most 100) or refused. Loops are bounded by
  rate-limiting repeated messages per sender, dropping identical repeats within
  a short window and queueing at most 50 accepted messages: "A message loop
  between two sessions therefore stops on its own." A session in a container
  and one on the host cannot reach each other. No durable inbox is documented
  for this path.
- **`SendMessage` and `ListAgents`**
  (<https://code.claude.com/docs/en/tools-reference>,
  <https://code.claude.com/docs/en/sub-agents#resume-subagents>). `SendMessage`
  reaches a teammate, a subagent by name or id (resuming a finished one), or
  another session; `ListAgents` lists reachable targets. A send to a name that
  has passed to a newer agent is refused rather than delivered to the wrong one.

Taken: deliver between steps and never interrupt a tool; start the next run
with waiting messages; per-sender rate limits, dropping identical repeats, and
caps on queue and size; messages from agents are information, never consent;
refuse rather than misdeliver when an address's occupant is uncertain. The
inbox-file idea becomes a table, because Messenger already owns a durable
store and the owner's view of it.

### Other designs

- **A2A** (<https://a2a-protocol.org/latest/specification/>) separates Tasks
  (with server-assigned ids and states such as `INPUT_REQUIRED`) from Messages,
  pushes updates by webhook with a per-subscription token, and says servers
  "MUST NOT reveal the existence of resources the client is not authorized to
  access". Taken: a cross-job lookup answers "no such address", never
  "forbidden". Not taken: A2A's agent cards and task model, which suit agents of
  different owners across a network, not role workers in one job.
- **OpenCode** subagents (<https://opencode.ai/v2/docs/tools/>): the `subagent`
  tool starts a child session, can run it in the background and notify the
  parent when it finishes, and continues a child by its session id, with
  nesting depth 1 by default. That is parent–child delegation inside one
  worker, not messaging between workers, and is tracked separately in
  `vap-ggvs.2`. A community pull request proposes a per-agent `task_budget`
  against delegation loops (<https://github.com/anomalyco/opencode/pull/7756>,
  not merged documentation); the per-attempt message budget here is the same
  idea.

## Today

The facts this design relies on, from the code at `04acca8`:

- **Team workers are one turn each.** `TeamRunner._start` calls
  `Engine.spawn(..., resumable=False)`; a builder asked for changes is a fresh
  worker on the same branch. The lead and every reviewer start read-only
  (`read_only=True`, writing only their result file).
- **Read-only workers get no MCP servers.** `fleet/claude_worker.py` adds
  `--mcp-config` only when `not read_only` (dontAsk would deny the tools), and
  `fleet/opencode_worker.py` `_limited()` drops the whole `mcp` section for a
  read-only worker because permission rules do not cover MCP tools and Serena's
  can edit. Read-only OpenCode also denies `bash`, `webfetch` and the
  `searxng_*` tools; read-only Claude Code has only `Read`, `Glob`, `Grep`
  (and `Write` for the result file).
- **Three places build a worker's MCP configuration:**
  `claude_worker.launch_args` (`FLEET_MCP_CONFIG`, passed in the environment),
  `opencode_worker.config` (frontier OpenCode, via `fleet/launch.py`), and
  `OpenCodeRuntime._config` → `opencode_config.local_model_config` (local
  writing workers, run by Messenger's own OpenCode runtime).
- **Steering exists for OpenCode only.** `OpenCodeRuntime.steer` marks the
  owner's message delivered, queues it on the session and calls
  `harness.stop_execution`, which interrupts the current step; `_work` then
  runs the queued message as the next prompt. A frontier OpenCode worker is
  steered with `opencode_worker.send_prompt` (`prompt_async`), which OpenCode
  takes after the current step. A Claude Code worker raises "cannot take a
  message mid-turn" and the direct-chat engine resumes the session later; team
  workers have no session to resume.
- **Owner messages to a team job are lead input, not steering.**
  `Store.add_team_message` stores the message and appends the `owner-message`
  checkpoint in one transaction; the next lead run reads every message in
  `.fleet-lead-state.json` and they are marked delivered to that run.
- **The lead is woken by checkpoints.** `Store.add_checkpoint` appends to
  `threads.checkpoints_json`; `_advance_lead` starts a lead run when there are
  checkpoints and no lead or final review is live, and `_start_lead` takes them
  into the state file's `checkpoint`. `lead_runs` counts runs since the last
  merge, limit 25.
- **Messenger already serves MCP.** `messenger/mcp.py` is a hand-written,
  stateless Streamable HTTP server at `POST /mcp` on Messenger's port 8800,
  authenticated with job-API bearer tokens; `wait_for_job` long-polls with
  `Store.wait`, which wakes on each committed write, holding only the request's
  own thread. Messenger binds `0.0.0.0:8800`.
- **Workers reach host services on the Docker bridge address.** Workers run on
  the `fleet-workers` bridge with inter-container traffic disabled
  (`deploy.sh` refuses to deploy otherwise), and reach the broker at
  `172.17.0.1:8790`, SearXNG's MCP server at `172.17.0.1:8791/mcp` and the
  catalog at `172.17.0.1:8792`.

## Transport

### Recommended: worker-facing MCP tools on Messenger

A second MCP endpoint in `messenger/mcp.py`, `POST /team-mcp`, served by its
own `ThreadingHTTPServer` in the Messenger process, bound to
`FLEET_TEAM_MCP_HOST:FLEET_TEAM_MCP_PORT` (default `172.17.0.1:8801`). That
listener serves `/team-mcp` and nothing else: every other path is 404, so a
worker that reaches it cannot reach the UI, the owner's routes or the job API.
It shares the process, and so the `Store` and its `wait`, with the main
listener. It reuses the transport code (`handle`,
`_request`, JSON-RPC errors, protocol versions) with its own tool list,
instructions and authentication. A separate path, not new tools on `/mcp`,
because the two have different callers and tokens: a job-API token must never
open the team tools, and a worker token must never submit or stop jobs.

### Keeping workers off port 8800

Messenger's main listener binds `0.0.0.0:8800`, and today only the beads ports
are dropped for traffic arriving from Docker bridges, so a worker can reach the
owner's UI, thread routes and job API, where it meets only their
authentication. With this design workers are blocked from 8800:

- A new idempotent script, `messenger-firewall.sh`, installed as
  `/usr/local/sbin/messenger-firewall` like `beads-firewall.sh`, inserts an
  `iptables` `INPUT` rule dropping TCP to port 8800 arriving on the
  `fleet-workers` bridge interface (looked up from `docker network inspect`:
  `br-` and the first 12 characters of the network id). As with the beads rule,
  a worker reaches the host's own address through the bridge, so the traffic is
  `INPUT`, not `FORWARD`.
- Only the worker bridge is blocked, not every `br-+`, in case a reverse proxy
  or another container on a Docker bridge needs the UI; the port bead checks
  what on devhost reaches 8800 before settling the interface list.
- `deploy.sh` installs and runs the script beside `beads-firewall`, after it
  creates `fleet-workers`, and `fleet-messenger.service` runs it in
  `ExecStartPre` (through `sudo -n`, as `beads-dolt.service` does) so a reboot
  cannot reopen the port. `deploy.sh` also checks from a throwaway container on
  `fleet-workers` that 8800 is refused and 8801 answers.
- `fleet-messenger.service` sets `FLEET_TEAM_MCP_HOST` and
  `FLEET_TEAM_MCP_PORT`, and the worker-side URL `FLEET_TEAM_MCP_URL`
  (`http://172.17.0.1:8801/team-mcp`).

### Worker configuration

Workers reach the endpoint at `FLEET_TEAM_MCP_URL`. Each worker's MCP
configuration gains one remote entry, named `team`:

- Claude Code (`FLEET_MCP_CONFIG`): `{"type": "http", "url": "...",
  "headers": {"Authorization": "Bearer <token>"}}`.
- OpenCode (`mcp` section): `{"type": "remote", "url": "...", "oauth": false,
  "enabled": true, "headers": {"Authorization": "Bearer <token>"}}`.

The token travels in the environment variable that already carries the
configuration (`FLEET_MCP_CONFIG`, `OPENCODE_CONFIG_CONTENT`), never on the
docker command line, as `isolation.env_args` requires for grants.

The read-only roles need the entry too, so the read-only paths change:

- Claude Code: a read-only worker gets `--mcp-config` with only the `team`
  entry, and `--allowedTools` gains `mcp__team__send_to_agent`,
  `mcp__team__read_inbox` and `mcp__team__list_team`. Whether `--tools`
  (which lists built-in tools) also hides MCP tools must be checked against the
  pinned Claude Code version before relying on it.
- OpenCode: `_limited()` keeps the `team` entry while dropping the others, and
  `read_only_permission()` allows `team_*` (OpenCode names MCP tools
  `<server>_<tool>`). The team tools cannot touch files, so the reason for
  dropping MCP from read-only workers does not apply to them.

A job that is not a team job, and a direct chat, get no `team` entry.

### Tools

`send_to_agent(to, text, urgent=false)`
: Store a message for `to` (see Addressing). Returns the message id, how it
  will be delivered (`steered`, `inbox`, `next-run`), and the sender's
  remaining message budget. Refusals (unknown address, not allowed, over a
  limit, job finished) are `isError` results with the reason.

`read_inbox(wait_seconds=0)`
: Messages for this worker's address not yet read by this attempt, oldest
  first, at most 20 or 16 KB, each with `id`, `from`, `text`, `urgent`, `at`;
  plus `more` when some were held back. With `wait_seconds` (at most 300) it
  long-polls like `wait_for_job` until a message arrives, so a builder that
  asked the lead a question can wait for the answer. Reading marks the
  messages delivered to this attempt.

`list_team()`
: The job's members as addresses: the lead (agent name, idle or running), each
  piece (`id`, title, repository, builder agent, state, whether a worker is
  live), the piece reviewer and the final reviewer. Enough to address
  someone; no prompts, notes or diffs.

Every result from these tools carries `unread`, the count of messages waiting,
so a worker that uses any tool learns it has mail.

### Alternatives considered

| Option | For | Against |
|--------|-----|---------|
| **MCP tools on Messenger** (chosen) | Works in both runtimes and for read-only roles; one durable store; Messenger already has the transport and the long poll | Changes three config builders and the read-only rules; needs a second listener and a firewall rule to keep workers off the main port |
| Files in the checkout: `.fleet-outbox.json` read when a run ends, `.fleet-inbox.json` written before it starts | No network, no tokens; how the lead already works | Messages move only at turn boundaries; a one-turn builder could only send when it has finished, too late to coordinate. Kept for the lead only |
| A REST endpoint called with `curl`, like the catalog | Simplest server side | Read-only roles have no shell; tool discovery and schemas would live in prompts |
| A stdio MCP server in the worker image that forwards to Messenger | The token could stay out of the MCP config | One more process and image change per runtime for no gain: the config is already in the worker's own environment |
| Worker-to-worker connections | No central hop | `fleet-workers` disables inter-container traffic by design; no persistence, no owner view, no single place to enforce limits |
| Terminal injection (`tmux send-keys`), as OpenRig does | Reaches an interactive agent mid-session | Fleet workers are headless; there is no terminal to type into |

## Addressing

An address names a role in the job, never an agent id or a container:

| Address | Means |
|---------|-------|
| `lead` | the job's lead |
| `p3` | the builder of piece p3 |
| `reviewer:p3` | the piece reviewer of piece p3 |
| `final-reviewer` | the final reviewer |
| `builders` | every builder of an unfinished piece (lead only) |

- Piece ids are the job's (`lead.PIECE_ID`, never reused), so an address stays
  meaningful across attempts: after a reassign or a review round the new builder
  of p3 reads p3's mail.
- Addresses resolve when the message is delivered, not when it is sent. A
  message to `p5` sent before p5 starts is read by p5's first builder.
- A message to a merged or cancelled piece is refused; one to a `stuck` piece is
  kept for the piece's next builder, if the lead reassigns it.
- Who may send to whom:

  | From \ To | lead | own piece's builder | other builders | reviewers |
  |-----------|------|---------------------|----------------|-----------|
  | lead | — | yes | yes, and `builders` | yes |
  | builder | yes | — | yes | **no** |
  | piece reviewer | yes | no (its notes already go there) | no | no |
  | final reviewer | yes | no | no | no |

  Reviewers send only to the lead: their verdict files remain the one channel
  from a reviewer to a builder, so a review round still means one structured
  set of notes. A builder's question about a review goes to the lead, which may
  relay it with a `message` action.
- The owner may message any address except `lead` (the owner's message box
  already reaches the lead); see Owner messages to one agent.

## Delivery

A message is always stored first, in one transaction with its owner-visible
event (see Visibility). Then:

1. **Recipient not running** (a piece not started yet, a builder between
   attempts, the lead between runs, a reviewer not started): the message waits.
   The next worker for that address gets its unread messages in its prompt,
   under "Messages from your team", and they are marked delivered to that
   attempt. The lead gets them in `.fleet-lead-state.json` (see The lead).
2. **Recipient running, message not urgent:** it waits in the inbox. The
   recipient sees `unread` on its next team tool result and reads it with
   `read_inbox`. The prompts tell builders to check their inbox when they start,
   before they finish, and when they are blocked.
3. **Recipient running an OpenCode turn, message urgent and from the lead or the owner:**
   Messenger pushes it into the session between steps, wrapped ("A message from
   your team lead: …", or "from the owner"). For frontier OpenCode that is
   `opencode_worker.send_prompt`, whose `prompt_async` OpenCode takes after the
   current step. For local workers on Messenger's `OpenCodeRuntime` it is a new
   non-interrupting variant of `steer`: today's `steer` calls
   `harness.stop_execution`, which is right for the owner but would abort a
   builder's edit for a teammate's note. How to queue a prompt on a runtime
   session without stopping it, and without confusing the harness's turn
   settlement, is left to its bead. If the push is refused (the turn already
   ended) the message stays in the inbox for the next run. Only the lead and the owner may
   push, so builders cannot drive each other's turns.
4. **Recipient running Claude Code, urgent:** as case 2. Headless Claude Code
   takes no input mid-turn (`worker_events.send_message`), and team workers keep
   no session to resume. Pull only: the owner decided against a `PostToolUse`
   hook that would push messages into a running Claude Code worker.

A message is delivered once per attempt: steering, a prompt or `read_inbox`
each record `delivered_attempt`. A later attempt for the same address also gets
the last five messages already delivered to earlier attempts, marked as
earlier, so a rebuilt piece keeps the conversation it had.

A builder can finish while a message to it is still unread (it never called
`read_inbox`, and no push reached it). Nothing is hidden from the piece's
reviewer: its prompt lists those messages under "Messages sent to the builder
but not answered" (`Store.unread_messages`), without marking them delivered, so
a rebuild still gets them in its own prompt. A pushed message that OpenCode
took but never answered (the turn settled first) is unread again; a push that
failed or whose outcome is uncertain is noted in the attempt's timeline.

### Waking the lead

The lead is not a process that waits; it is started at checkpoints. So:

- A message to `lead` is added to the next lead run's state whatever happens.
- An **urgent** message to `lead` also appends the checkpoint
  `agent-message:<sender>`, in the same transaction, which starts a lead run on
  the next tick if no lead or final review is live. Checkpoints that arrive
  during a lead run coalesce into the next one, as today.
- Urgent wakes have a budget, `agent_wakes` (default 4), counted per job and
  reset when a piece merges. When it is spent, urgent messages to the lead are
  still stored but wake nothing, and the sender's result says so. Each run they
  cause also counts against `lead_runs`. Local builders may wake a frontier
  lead within this budget; there is no separate allowance by tier.
- A builder waiting for an answer calls `read_inbox(wait_seconds=…)`. The lead's
  reply, sent with the `message` action, lands in that inbox when the lead's
  batch is applied and ends the wait.

## Owner messages to one agent

The owner can write to one agent of the job, for example to steer one builder,
without going through the lead.

- **Route:** `POST /api/threads/<id>/agent-messages` with `{"to", "text",
  "urgent"}`, on the main listener, behind the same owner authentication as the
  other thread routes (`messenger/server.py`). The job API and the worker
  endpoint do not offer it.
- **Sender** is recorded as `owner`. Addresses are as in Addressing, except
  `lead`; `builders` is allowed. Text up to the message size limit.
- **Delivery** follows the lead's rules: stored first; an urgent owner message
  is pushed between steps into a running OpenCode worker (case 3), and
  otherwise waits for `read_inbox` or the next run. The prompts present it as
  the owner's message, which, unlike a teammate's, may change the piece's
  direction within the job's request.
- **Limits:** owner messages do not count against agents' budgets or the pair
  counter, and never wake the lead. They count against the per-job total.
- **UI:** the job conversation's message box gains a "To" picker (Lead, which is
  today's behaviour and the default; each unfinished piece's builder; the
  reviewers; All builders), plus an Urgent toggle when the recipient is not
  Lead; each piece node's menu has "Message builder". The message shows in the
  timeline as "You → Clio · p2".

## Store

New table, created by the existing schema (`CREATE TABLE IF NOT EXISTS`):

```sql
CREATE TABLE IF NOT EXISTS agent_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
  from_role TEXT NOT NULL, from_piece TEXT NOT NULL DEFAULT '', from_attempt INTEGER NOT NULL,
  to_role TEXT NOT NULL, to_piece TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL, urgent INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, delivered_attempt INTEGER, delivered_at TEXT, delivered_by TEXT);
CREATE INDEX IF NOT EXISTS agent_messages_to ON agent_messages (thread_id, to_role, to_piece, id);
```

`attempts` gains `team_token_hash TEXT NOT NULL DEFAULT ''` (through
`MIGRATIONS`' column additions).

- **Ordering:** `id` orders all of a job's messages; an inbox is read in `id`
  order, so each recipient sees each sender's messages in the order sent. There
  is no ordering promise between a message and the controller's own actions
  beyond what the timeline shows.
- **Atomicity:** `Store.add_agent_message` runs in one `BEGIN IMMEDIATE`
  transaction: `_check_open_team` (the Stop fence), the limit counts, the row,
  the timeline event, and the `agent-message` checkpoint when urgent. A message
  either exists with its event, or not at all.
- **Restart:** messages and tokens are in SQLite, so a Messenger restart loses
  nothing. Claude Code workers keep running across a restart
  (`TeamRunner.recover`), and their tokens keep working because the hash is
  stored. OpenCode workers are finished on restart and their pieces restart;
  the new attempt gets its unread messages, and the last five read ones, in its
  prompt. An OpenCode steer that was accepted but not confirmed follows the
  existing `delivery_uncertain` rule.
- **Retention (owner's decision):** messages live as long as the thread,
  including after the job finishes, and go only when the thread is deleted (the store's delete path removes the job's rows with the rest).

## Visibility

- Each stored message adds a timeline event `fleet.agent-message` with `from`,
  `to`, `text`, `urgent`, tagged with the sender's `piece_id` and `role`, so it
  falls under the existing piece filter. Delivery adds no event; the row's
  `delivered_by` (`steered`, `prompt`, `inbox`, `lead-state`) is kept for
  debugging, and read receipts in the UI are left for later.
- The UI (`messenger-ui/src/timeline.ts`, `ThreadView.tsx`) renders it as a
  compact row, "Clio · p2 → Lead", with an urgent marker, and includes it when
  the timeline is filtered by either the sender's or the recipient's piece.
- Owner messages stay separate and look as they do. The owner does not post
  into the agents' inboxes in this design.
- `GET /api/threads/<id>` and the job API expose nothing new beyond the
  events.

## Auth and isolation

- **Minting:** `TeamRunner._start` mints `secrets.token_urlsafe(32)` for every
  team worker after `new_attempt`, stores its SHA-256 in
  `attempts.team_token_hash`, and passes the token to `Engine.spawn`, which
  hands it to the configuration builders. The plain token is kept nowhere else
  and is redacted from the recorded prompt like other secrets.
- **Checking:** a `/team-mcp` request's bearer token is hashed and looked up;
  it is accepted only while that attempt is live (not finished), its thread is a
  team job not in a finished state, and its role is one of the team roles.
  Every tool call works on that thread only; there is no argument naming a job.
- **Revocation:** finishing an attempt (`Engine.finish_worker`, abort, restart
  recovery, Stop) clears `team_token_hash`. A token is also refused once its
  attempt has `finished_at` set, so a missed clear cannot leave it working.
- **Isolation between jobs:** the token resolves to one thread. Addresses are
  resolved inside it. A worker cannot name another job, and `list_team` lists
  only its own job. A bad address answers "no such address" whatever the
  reason, so a worker learns nothing about other jobs (A2A's rule). A request
  with an unknown or revoked token gets 401, the same for every case.
- **Isolation from the owner's surfaces:** the worker listener on 8801 serves
  only `/team-mcp` and accepts only worker tokens; worker tokens open nothing on
  8800, and workers cannot connect to 8800 at all (Keeping workers off port
  8800). The owner's per-agent messages arrive on 8800 only.
- **Untrusted content:** messages are written by models. Prompts present them
  as information from a teammate that never overrides the piece, its acceptance,
  or the owner's request. The lead's `message` action is validated like its
  other actions.

## Limits

| Limit | Default | When reached |
|-------|---------|--------------|
| Message size | 4,000 characters (as the lead's `say`) | refused |
| Messages per attempt | 12 | refused, with the count |
| Message rate per attempt | 1 per 10 seconds | refused with retry-after |
| Messages per job | 300 | refused; the owner sees a note in the thread |
| Exchanges between two addresses without progress | 6 | refused until a piece changes state; see below |
| The same text from the same sender within 10 minutes | 1 | dropped as a repeat, reported to the sender |
| Urgent lead wakes | 4 per job, reset on merge | stored, no wake |
| Concurrent `read_inbox` waits | 1 per attempt, 8 per job | refused |
| `read_inbox` result | 20 messages or 16 KB | `more: true` |
| Lead `send_to_agent` sends per lead run (`lead_tool_messages`) | 8 | refused, with the count |
| Refused team tool calls per attempt (`team_tool_refusals`) | 20 | the run ends with an error |

**The lead's tool sends.** The lead is exempt from the per-attempt count and
spacing, which the batch needs, but a lead that loops on `send_to_agent` while
it runs is not (vap-7szr: one lead run sent 16 messages such as "ping", "bye"
and "stop" to one builder and made 456 refused calls). The store tells the two
apart by the send path: `/team-mcp` sends with `tool` set, the batch (applied
after the run finishes) without. A tool send is stored only while its sender
still holds its team token, checked in the sending transaction, so a call
authorized before the run finished but stored after is refused as a finished
sender rather than slipping past the cap. Each tool send stores its first
message id on its rows (`agent_messages.tool_send`); the cap counts distinct
ids, so a `builders` broadcast is one send and identical texts in one second
each count. The batch's `message` actions keep the rules above.

**Refused team tool calls.** A turn that keeps calling the team tools after
they refuse it is stuck, even when its calls differ, so the repeated-tool check
(eight identical calls and results) never fires. As the attempt's `tool_call`
events are stored, `Store.add_events` records each team tool call
(`send_to_agent`, `read_inbox`, `list_team`; OpenCode `team_<tool>`, Claude Code
`mcp__team__<tool>`) in `team_tool_calls`, joined to its result by call ID in
either order, so `TeamRunner._worker_status` reads one indexed count per tick.
Only the endpoint's own refusal counts: a result carrying the JSON
`TeamServer.call` returns for a refused call (`{"error": ..., "unread": n}`),
as text, a dict or content parts, whatever status the runtime gave it, in the
event's `output` or, for OpenCode, its `error`: OpenCode gives a failed call no
output and its result text in `state.error`, which the harness keeps (bounded)
on the event. A
transport error, the endpoint's 401 (which has no `unread`) or a runtime's own
error text does not, so MCP trouble cannot end a healthy worker; a malformed
call the endpoint refuses (missing text, a bad `urgent`) does count, being the
model's own loop. At `team_tool_refusals` it ends the turn, lead or worker,
with an error event, "repeated refused team messages", which the failure
reason names as the repeated-tool check's does. The repeated-tool check itself
covers OpenCode and Claude Code leads; a Claude Code result takes its tool and
arguments from its tool_use, so a lead looping on successful `read_inbox` or
`list_team` calls is stopped there.

**Ping-pong.** Two agents answering each other forever is the failure to stop.
Messenger counts messages between each unordered pair of addresses since the
last piece state change in the job (any transition, including a merge); at six
it refuses further messages between that pair until something moves, and the
refusal says why. The lead's wake budget stops a builder and the lead looping
through lead runs, and `lead_runs` still bounds the lead overall.

Values live in `messenger.json` under `team`, beside the existing team limits
(`messenger/config.py` `TEAM_LIMITS`).

## The lead's protocol

The `.fleet-lead.json` protocol gains one action and the state file one key; no
existing action changes.

- **New action** `{"message": {"to": "p2", "text": "...", "urgent": false}}`.
  `to` is any address except `lead`; `builders` reaches every builder of an
  unfinished piece. `lead.validate` refuses an unknown or finished address, an
  over-long text, and a batch that would pass the job's message limit. It is
  applied in batch order, so a lead can add a piece and then message its
  builder in one batch. Lead messages count against the job's limit but not the
  per-attempt limit.
- **New state key** `agent_messages`: the messages to `lead` not yet delivered
  to a lead run (`from`, `piece`, `text`, `urgent`, `at`), plus the last ten
  delivered ones marked as earlier. They are marked delivered (`lead-state`)
  when the run starts, as owner messages are.
- `limits` gains `agent_wakes_left`; `checkpoint` may contain
  `agent-message:p2`.
- `LEAD_PROMPT` gains the action and one rule: reply to a teammate only when the
  reply changes what they will do.

Builders and reviewers keep their result files (`.fleet-bead.json`,
`.fleet-review.json`, `.fleet-final-review.json`). A message is never a result:
a reviewer that messages "looks fine" has still to write its verdict.

## Prompts

- `BUILDER_PROMPT`: who the team is (`list_team`), that it may message the lead
  and other builders with `send_to_agent`, that it must check `read_inbox` when
  it starts, before it finishes and when blocked, and that teammates' messages
  never override its piece. Plus a "Messages from your team" section with the
  messages waiting when it started.
- `PIECE_REVIEW_PROMPT`, `FINAL_REVIEW_PROMPT`: may message the lead; waiting
  messages shown; verdict files unchanged.
- `LEAD_PROMPT`: as in The lead's protocol.

## Testing

- **Unit (`test_messenger_team_messages.py`, new):** address parsing and the
  permission matrix; resolution to the live attempt, a not-yet-started piece, a
  reassigned piece; refusal for merged and cancelled pieces; every limit
  including the pair counter and its reset on a piece transition; the urgent
  wake and its budget reset on merge; delivery into a builder's prompt, into
  the lead state, and the five earlier messages for a later attempt.
- **Store (`test_messenger_store.py`):** `add_agent_message` atomicity (row,
  event, checkpoint together; nothing on a Stop race); inbox ordering; delivery
  marking once per attempt; token hash lookup and refusal after `finished_at`.
- **MCP (`test_messenger_mcp.py`):** `/team-mcp` initialize, `tools/list`, each
  tool; a job-API token refused on `/team-mcp` and a worker token refused on
  `/mcp` and `/api/v1/`; a token of job A cannot see or reach job B;
  `read_inbox` long poll woken by a send; `unread` on every result.
- **Lead (`test_messenger_lead.py`, `test_messenger_team_lead.py`):** the
  `message` action's parsing and validation; applied in batch order;
  `agent_messages` and `agent_wakes_left` in the state.
- **Configs (`test_claude_worker.py`, `test_opencode_config.py`,
  `test_opencode_worker.py`):** the `team` entry with its header for writing and
  read-only workers; read-only Claude `--allowedTools` lists the three tools;
  read-only OpenCode keeps only `team` and allows `team_*`; no entry without a
  token.
- **Steering (`test_messenger_opencode_runtime.py`,
  `test_messenger_team_messages.py`):** an urgent lead message steers a live
  OpenCode builder; a builder's urgent message to another builder does not; a
  refused steer leaves the message in the inbox.
- **Recovery (`test_messenger_team_recovery.py`):** a restart keeps messages and
  Claude workers' tokens; a restarted OpenCode piece gets its messages in the
  new prompt.
- **Owner route (`test_messenger_server_team.py`):** `POST
  /api/threads/<id>/agent-messages` needs the owner's authentication, refuses
  `lead`, stores sender `owner`, and neither touches agents' budgets nor wakes
  the lead.
- **Listener and firewall (`test_messenger_main.py`, `test_deploy.py`):** the
  8801 listener answers `/team-mcp` and 404s everything else; deploy installs
  and runs `messenger-firewall`, and the unit runs it before start.
- **UI (Playwright, `messenger-ui/tests/team.spec.ts`):** the message row with
  sender, recipient and urgent marker; the piece filter shows messages to and
  from the piece; the "To" picker and "Message builder" post to the owner
  route.
- **Live (devhost):** on `yalt/agent-integration-lab`, a two-piece job where p2
  depends on an interface p1 defines: the p2 builder asks the lead, the lead
  answers in one wake, both pieces merge, and the thread shows the exchange. One
  run with a Claude Code builder and one with a local OpenCode builder. From a
  worker container, 8800 is refused and 8801 answers.

## Decisions (owner, 2026-10-12)

The owner's answers to the draft's open questions, folded into the sections
above:

1. **Builders to reviewers: no.** A builder with a clarifying question asks the
   lead, and the lead can relay it (Addressing).
2. **The lead's `builders` broadcast stays** (Addressing).
3. **The owner may post into one agent's inbox**, from the thread UI through the
   owner's authenticated thread routes, not the worker endpoint (Owner messages
   to one agent).
4. **Four urgent wakes per merge**, and local builders may wake a frontier lead
   within that budget (Waking the lead).
5. **No Claude Code push hook:** pull only for now (Delivery, case 4).
6. **A separate listener:** `/team-mcp` on its own listener at
   `172.17.0.1:8801`, configurable, and workers blocked from 8800 (Transport).
7. **Retention:** messages are kept for the life of the thread (Store).

## Out of scope

- Messaging across jobs, with direct-chat workers, or with agents on other
  machines (the job API's `/mcp` stays the only outside surface).
- Long-running agents that keep a session between pieces.
- Pushing messages into a running Claude Code worker (decision 5).

## Implementation beads

Filed under epic `vap-ggvs`. `vap-ggvs.5` depends on this design bead
(`vap-ggvs.3`), so the messaging chain is not ready until the design is
approved. `vap-ggvs.15`, the listener and firewall, stands alone and needs no
approval. `size:l` marks a bead that changes an interface or data format others
depend on, or holds a design choice.

1. `vap-ggvs.15` (`size:l`) — the worker listener on `172.17.0.1:8801`
   (configurable, serving nothing yet), the `messenger-firewall` rule keeping
   workers off 8800, and the `deploy.sh` and unit changes
   (`messenger/__main__.py`, `messenger/server.py`, new
   `messenger-firewall.sh`, `deploy.sh`, `fleet-messenger.service`).
   Independent.
2. `vap-ggvs.5` (`size:l`) — `agent_messages` table, `attempts.team_token_hash`,
   the Store methods and the new limits (`messenger/store.py`,
   `messenger/config.py`).
3. `vap-ggvs.6` — addressing, the permission matrix and the limit checks in a
   new `messenger/team_messages.py`. After 2.
4. `vap-ggvs.7` (`size:l`) — mint, pass and revoke the per-worker token
   (`team_engine.py`, `engine.py`, `fleet/launch.py`, `opencode_runtime.py`).
   After 2.
5. `vap-ggvs.8` (`size:l`) — the `team` MCP entry in the Claude Code and
   OpenCode configs, read-only workers included (`fleet/claude_worker.py`,
   `fleet/opencode_worker.py`, `fleet/opencode_config.py`,
   `messenger/opencode_runtime.py`). After 4.
6. `vap-ggvs.9` — the `/team-mcp` endpoint and its three tools on the worker
   listener (`messenger/mcp.py`, `messenger/server.py`). After 1, 2 and 3.
7. `vap-ggvs.10` (`size:l`) — the lead's `message` action, `agent_messages` and
   `agent_wakes_left` in its state, the wake budget's reset on merge
   (`messenger/lead.py`, `team_engine.py`, `team_prompts.py`). After 2 and 3.
8. `vap-ggvs.11` — waiting messages and tool instructions in builder and
   reviewer prompts (`team_prompts.py`, `team_engine.py`). After 2 and 6.
9. `vap-ggvs.16` — the owner's route to message one agent
   (`messenger/server.py`). After 2 and 3.
10. `vap-ggvs.12` (`size:l`) — non-interrupting push of the lead's and the
    owner's urgent messages into running OpenCode workers
    (`opencode_runtime.py`, `fleet/opencode_worker.py`,
    `fleet/opencode_harness.py`). After 7 and 9.
11. `vap-ggvs.13` — agent messages in the job timeline, and the "To" picker and
    "Message builder" for the owner (`messenger-ui`). After 2 and 9.
12. `vap-ggvs.14` (`size:l`) — the live test on devhost with a Claude Code and a
    local OpenCode builder. After all of the above.
