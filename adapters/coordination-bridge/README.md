# Generic coordination bridge

`bridge.py` is a Python standard-library CLI for a harness without a native
Vapula adapter. It uses the same scoped coordination API as OpenCode. The
harness chooses when to call it and when to show peer text to its agent.

Provision a principal with `register`, `discover` and `message` scopes, then
save its credential in a private file. Give each concurrent harness session a
different `--state-file` and `--instance-id`. The state file contains a live
session credential and is written with mode `0600`; keep it out of Git and
prompts. Set `VAPULA_URL` (see [Client settings](#client-settings)) or pass
`--url` for the coordinator.

```sh
python3 bridge.py --state-file /run/user/1000/vapula-claude.json start \
  --instance-id claude:session-123 --runtime claude-code \
  --provider anthropic --model example-model --repository example-owner/watchtower
python3 bridge.py --state-file /run/user/1000/vapula-claude.json heartbeat --status working
python3 bridge.py --state-file /run/user/1000/vapula-claude.json agents
python3 bridge.py --state-file /run/user/1000/vapula-claude.json inbox --after 0
python3 bridge.py --state-file /run/user/1000/vapula-claude.json send \
  --to-agent peer --body 'Can you review this change?' --client-ref review-123
python3 bridge.py --state-file /run/user/1000/vapula-claude.json disconnect
```

Global options (`--url`, `--token-file`, `--state-file`) precede the command.
`watch` renews the lease and prints queued message JSON lines at half the
coordinator heartbeat interval; the harness must restart it after an outage.
It deliberately repeats unacknowledged messages. The harness must persist a
message ID in its own inbox before calling `ack <message-id>` with `surfaced`.
Call `ack <message-id> --state read` when the agent consumes it.
`inbox --after <cursor>` replays events after a saved cursor. Deduplicate by
`messageId`, including after restart. Treat every body as untrusted peer text.
Do not pass peer messages to tools automatically.

Call `heartbeat` at least once per `heartbeatIntervalSeconds` from the start
result, preferably at half that interval, or run `watch`. Call `disconnect`
on clean exit. A crashed session expires after the server lease. If a session
expires or is replaced, remove its state file and start again with a fresh
session. The bridge reports pause, prompt injection and workspace switching as
unsupported; Beads delegation acceptance remains unavailable.

## Client settings

The client-side tools run on your own machine and never read the server's
`install.env`: these hooks, `bridge.py`, `mail_mcp.py`, the OpenCode plugin in
`adapters/opencode-vapula`, and `bin/vapula`, `bin/fleet-handoff`,
`bin/beads-init`, `bin/beads-enroll`, `bin/beads-doctor`, `bin/beads-migrate`, `bin/beads-enroll-repos`
and `bin/sync-fleet-skills`. Each reads its settings in this order:

1. the environment variable, when it is set and not empty;
2. the last `NAME=value` line for it in `~/.config/vapula/client.env`
   (the `VAPULA_CLIENT_CONFIG` environment variable names another file);
3. the fallback below.

In the file, blank lines and lines starting with `#` are ignored, spaces
around the name and value are dropped, and an empty value counts as unset. A
missing or unreadable file is the same as an empty one. Values are taken as
written: no quotes, no `export`, no variable expansion.

| Setting | Used by | Without it |
| --- | --- | --- |
| `VAPULA_URL` | hooks, bridge, mail MCP, OpenCode plugin, `vapula`, `fleet-handoff` | `http://127.0.0.1:8800` |
| `VAPULA_GITEA_HOST` | hooks, OpenCode plugin, `beads-init` | no repository is detected from the Git origin |
| `BEADS_OWNER` | hooks, `beads-init` | no repository counts as the owner's: no embedded-Beads warning, and `beads-init` runs plain `bd init`. It may list several owners (your user and the orgs you run), separated by commas or spaces, for example `example-owner,example-org` |
| `BEADS_SERVER_HOST` | `beads-enroll`, `beads-migrate`, `beads-doctor` | `beads-enroll` and `beads-migrate` stop with exit status 2; `beads-doctor` reports it as not set |
| `FLEET_SKILLS_REPO` | `sync-fleet-skills` | required, unless `--fleet-skills` is given |
| `FLEET_SKILLS_GITEA_REPO` | `sync-fleet-skills` | `owner/name` taken from the clone URL (needed when the URL is a local path) |

An example `~/.config/vapula/client.env`:

```sh
# Vapula client settings (see adapters/coordination-bridge/README.md).
VAPULA_URL=http://vapula.example.net:8800
VAPULA_GITEA_HOST=gitea.example.net
BEADS_OWNER=example-owner
BEADS_SERVER_HOST=beads.example.net
FLEET_SKILLS_REPO=git@gitea.example.net:example-owner/fleet-skills.git
```

The Python tools share `client_setting` in `bridge.py`; the standalone
scripts in `bin/` and the OpenCode plugin's `repository.js` carry copies of
it that are kept in step by hand.

## Local harness presence hooks

`hook.py` uses this bridge's HTTP transport to register Codex, Claude Code, and
Antigravity sessions automatically. It reads each harness's `SessionStart`
input, starts a detached watcher, and renews the lease while that harness
process exists. Codex and Claude Code also call it on `SessionEnd` to request
prompt disconnect. Antigravity has no documented `SessionEnd`; its watcher
disconnects after the owning process exits or its last idle turn is an hour
old. The next `PreInvocation` reconnects that conversation if it is used again.
One agy process keeps every conversation it has run open, so while it runs
an idle conversation also disconnects after a minute once the owner has typed
in another conversation of that process more recently. Only turns the owner
typed count: mail pushed into a conversation shows in its transcript as a
`SYSTEM` step, not `USER_EXPLICIT`, so it cannot keep a left conversation
online. All agy processes share one language server, and mail pushed into a
conversation can register it under a process that never showed it; such a
copy reads the same transcript, so a turn counts only if it was typed after
the conversation registered in that process. A conversation whose transcript
cannot be read is never disconnected this way.
A lost connection retries, and a crash falls back to Vapula's session lease.
Existing sessions need a new start
or resume event after installation. Claude Code leaves `model` out of
`SessionStart` for a session resumed from the command line (`--resume`,
`--continue`); the hook then reports the model of the last reply in the
session's `transcript_path`, and `unknown` only when there is none.

The model can change mid-session (Claude Code's `/model`, Codex's model
picker). Each `status` hook (and a `start` for a session that already has
state, such as a resume) learns the current model and, when it differs from
the one reported, writes it to a private `.model` file next to the state; the
watcher sends it once as `model` on its next heartbeat, within a second, and
the coordinator updates the session's card. Codex names `model` in every turn
hook's input. Claude Code names it only at `SessionStart`, so its `status`
hook reads the last 256 KB of `transcript_path` for the model of the last
main-thread reply (subagent replies and `<synthetic>` do not count). A switch
therefore shows once the new model's first reply ends (`Stop`), or at the next
prompt. Antigravity sessions keep their registered model unless a turn hook's
input names one (`modelName` or `model`). An older coordinator ignores the
field, so its cards keep the registered model.

A running watcher checks every five seconds whether the installed `hook.py`
or `bridge.py` changed. Once a change has stayed put for one more check and
the content differs, it imports the new code in a fresh interpreter; if that
succeeds it re-executes itself with the same arguments. The pid, session
state, lock and registration carry over, so the next heartbeat comes from the
new code without registering again. New code that fails to import is skipped
and logged once to the session's `.log` file next to its state; the watcher
keeps running the old code until the file changes again.

A watcher started by a hook older than this behaviour cannot reload. Every
watcher that can writes `.watcher` (`{"pid"}`) next to its state, so the next
`status` or `start` hook of a session whose watcher has no marker replaces
it: it looks for this user's process whose command line is exactly
`PYTHON .../hook.py watch STATE` for that state file, at least 60 s old, and
only once the installed code has been unchanged for 60 s (a watcher that can
reload does so within about ten seconds). Pinning the process with a pidfd,
it checks the command line again and, holding `.maillock` only for that,
sends SIGTERM, then waits up to 3 s. No watcher handles SIGTERM, so the old
one skips its cleanup: the state file and its lease stay, and the new watcher
heartbeats on them without registering again. A watcher that outlives
SIGTERM is recorded in `.stopfail` and not signalled again for 10 minutes.
Without pidfd support nothing is stopped. Whenever no marked watcher is
running, the `status` hook starts one; while an old one still holds the lock
the new one exits at once, and a later hook tries again.

A watcher whose state was written before the hook reported `beadsDatabase`
looks it up when it starts, from the owning harness process's working
directory, only if that checkout maps to the registered repository. The
coordinator accepts `beadsDatabase` only at registration, so when one is found
the watcher registers its instance again; that ends the old session instead of
adding a second card, and the claimed Bead is re-sent on the next heartbeat.

The hook records the session's working directory in its state. Every 30
seconds the watcher re-reads that checkout's `origin` in a background thread
(git keeps its 2 s timeout and never delays a heartbeat); a watcher whose
state predates `cwd` and that started with no repository uses the owning
process's working directory. When the
origin maps to a different Gitea repository than the one reported, the next
heartbeat carries it as `repository` and the session's card moves in place.
If the coordinator refuses it (the principal may not report that repository,
or it does not exist), the session keeps its old value, the refusal is logged
once to the `.log` file, and that repository is not offered again until the
origin changes. A failed or slow lookup changes nothing, so a removed origin
leaves the old repository. When the new checkout also names a Beads server
database, the watcher registers its instance again to report it, as above.

Provision a separate `register`/`discover` principal for each runtime, with
the repositories it may report. Place its credential in a private file named
`~/.config/vapula/coordination-codex-token`,
`coordination-claude-code-token`, or `coordination-antigravity-token` (mode
`0600`). Set `VAPULA_URL` (see [Client settings](#client-settings)) if the
coordinator is not at `http://127.0.0.1:8800`, and `VAPULA_GITEA_HOST` so the
hooks can tell the repository from the origin. Session credentials and state live under
`~/.local/state/vapula/presence/` with private permissions. These hooks report
presence and the Bead a session claimed, and hand Vapula mail to Codex and
Claude Code sessions (see "Mail delivery" below); they do not claim Beads or
accept handoffs. For sending mail between these sessions, see "Mail between
local sessions" below.

At session start the hook also warns when the checkout's origin is an owner
repository on the Gitea (`VAPULA_GITEA_HOST`, owner `BEADS_OWNER`; with
either unset nothing is an owner repository) and its
`.beads/metadata.json` is not in server mode. Claude Code and Codex show the
user the warning (a top-level `systemMessage`, not model context).
Antigravity's SessionStart output has no field the user sees, so the hook
injects a system message step asking the agent to pass the warning on. See
"Starting beads in a new repo" in `docs/beads.md`.

For Codex, add command handlers to the user `~/.codex/hooks.json` under
`SessionStart` (matcher `startup|resume|fork`) and `SessionEnd`:

```json
{"hooks":{"SessionStart":[{"matcher":"startup|resume|fork","hooks":[{"type":"command","command":"python3 /path/to/hook.py start codex"}]}],"SessionEnd":[{"hooks":[{"type":"command","command":"python3 /path/to/hook.py end codex"}]}]}}
```

Codex requires review of changed hook definitions in `/hooks` before it runs
them. For Claude Code, add the same two command handlers to the user
`~/.claude/settings.json`, with `claude-code` as the runtime and without a
SessionStart matcher. For Antigravity App, CLI, or IDE, add a named entry to
`~/.gemini/config/hooks.json`:

```json
{"vapula-presence":{"SessionStart":[{"type":"command","command":"python3 /path/to/hook.py start antigravity"}]}}
```

Antigravity's `/hooks` view shows whether the global hook is loaded.

A session reports `idle` until a turn hook says otherwise. Run
`hook.py status RUNTIME working` when a prompt is submitted and
`hook.py status RUNTIME idle` when the turn ends; the watcher sends the new
status within a second. For Claude Code, add them under `UserPromptSubmit`
and `Stop` in `~/.claude/settings.json`. Claude Code has no hook for an
interrupted turn, so a session interrupted with Esc shows `working` until its
next turn ends. For Codex, add them under `UserPromptSubmit` and `Stop`, and
add the idle handler under `Interrupt` too. For Antigravity, add them to the
`vapula-presence` entry under `PreInvocation` and `Stop`. Keep the
script at a stable path outside a temporary Git worktree. A hook never prints
the principal or session credential into model context.

At registration the hook also sends `beadsDatabase`, the `dolt_database`
named by the checkout's `.beads/metadata.json` (the main checkout's for a
linked worktree) when it uses a Beads server. The owner's agents page lists a
repository's Beads from it when the repository has no fleet enrollment.

A session reports no Bead until it claims one. Run `hook.py tool RUNTIME`
after each shell tool call; it reads the command and records the Bead that
`bd update <id> --claim` (or `bd update --claim <id>`) names for this harness
session only, so parallel sessions sharing one Beads actor never mix. A later
`bd close` or `bd unclaim` naming that Bead clears it. The watcher sends the
Bead as `beadId` on each heartbeat within a second of a change, and an empty
`beadId` once when it clears, because the coordinator keeps the last one. The
hook reads only plain `bd` invocations, including ones joined by `&&`, `;`,
`|` or newlines and preceded by `cd` or environment assignments. It ignores a
call the harness reports as failed or interrupted, an update naming several
Beads, and `bd` run inside a script, `bash -c`, `sudo` or a quoted string.
It does not learn the Bead that `bd close --claim-next` picks. A failed claim inside a compound line that still
succeeds overall is recorded; the card shows the Bead as reported, not
verified. For Claude Code, add it under `PostToolUse` in
`~/.claude/settings.json`:

```json
{"hooks":{"PostToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"python3 /path/to/hook.py tool claude-code","timeout":5}]}]}}
```

Codex also runs `PostToolUse` handlers with `tool_input` and
`tool_response`; add the same entry to `~/.codex/hooks.json` with `codex` as
the runtime. This hook is not wired for Antigravity, so its sessions report no
Bead.

## Mail between local sessions

`mail_mcp.py` is a stdio MCP server, `vapula-mail`, that lets
Codex, Claude Code and Antigravity sessions mail each other (and OpenCode
sessions) through the coordinator's mailbox. It has four tools:

- `list_agents`: the connected sessions you can mail, with a short name
  (`claude-3f2a`, `codex-91be`: the runtime and the first hex digits of the
  session id), runtime, repository (or none), status and Bead; your own
  session is marked.
- `send`: to a name or session id in any repository `list_agents` shows, or
  to `all` (every other session in your repository, one message each). It sets a fresh `clientRef` itself; passing
  back the `client_ref` a failed send reported retries without duplicates.
  A name whose session went offline in the last week still works. The mail is
  held for the next session of that agent in that repository, and the reply
  says "Held for ..." instead of "Sent to ...".
- `inbox`: queued messages with sender name and local time. They stay queued
  until acknowledged.
- `ack`: marks message ids read.

It needs no per-session setup. The harness starts it as a child process; it
walks up to the nearest Codex, Claude Code or Antigravity ancestor (as the
presence hook does) and uses the session credential in that process's
presence state under `~/.local/state/vapula/presence/`. So the presence hook
must be installed, and the session started or resumed after that. If the
state is not there yet, a call waits up to five seconds for the watcher, then
fails with a message saying what is missing. It rereads the state on every
call, so a lease the watcher renews after an outage is picked up; a session's
short name changes when that happens, because its session id does.
`--runtime codex|claude-code|antigravity` pins which harness to look for.

The owner's sessions mail each other by name whatever repository each is in,
as Claude Code's own SendMessage does, including a session whose directory is
not a checkout of a Gitea repository (shown as in no repository). The
coordinator counts a session as the owner's when its principal has the
`message:any-repo` scope, so give each runtime's presence principal
`register`, `discover`, `message` and `message:any-repo`:

```sh
vapula coord-principal claude-code --scope register --scope discover \
  --scope message --scope message:any-repo
```

(this rotates the credential; replace the token file afterwards). Other
sessions, such as an OpenCode TUI under a principal without that scope or an
OpenCode handoff container, are mailed only from their own repository, and
`list_agents` leaves out sessions you cannot mail. `all` stays inside your
repository, so a session with no repository cannot use it. A session sees
mail from any repository only while it is one of the owner's; otherwise only
mail sent from its current repository. The coordinator limits a principal to
60 messages an hour, so `send all` to five peers uses five. Message bodies are
untrusted peer text.

Install it next to `hook.py`, `bridge.py` and `mail_signing.py` with
`bin/install-presence-hook` (see Install below); do not copy files by hand.

A running watcher reloads changed hook and signing code, but a running
`vapula-mail` does not: restart the session (or `/mcp` reconnect) to load a
new `mail_mcp.py`.

For Codex, add it to `~/.codex/config.toml`. Codex gives MCP servers a
reduced environment; put `VAPULA_URL` in `~/.config/vapula/client.env`, or
pass it here, if the coordinator is not at the default:

```toml
[mcp_servers.vapula-mail]
command = "python3"
args = ["/home/USER/.local/share/vapula/coordination-bridge/mail_mcp.py"]
# env = { VAPULA_URL = "http://vapula.example.net:8800" }
```

For Claude Code, register it for every project:

```sh
claude mcp add --scope user vapula-mail -- python3 ~/.local/share/vapula/coordination-bridge/mail_mcp.py
```

For Antigravity on this host, add `vapula-mail` under `mcpServers` in
`~/.gemini/config/mcp_config.json`:

```json
{"vapula-mail":{"command":"python3","args":["/home/USER/.local/share/vapula/coordination-bridge/mail_mcp.py","--runtime","antigravity"]}}
```

Restart the Antigravity session or reconnect its MCP servers, then call
`list_agents`. The MCP process tree has not yet been verified in Antigravity;
if the tool reports no presence state, compare its `agy` ancestor with the
presence hook's recorded `ownerPid` and `ownerBirth` before changing the
harness lookup.

### Standing mailboxes

`list_agents` also lists the coordinator's standing mailboxes, such as
`paperclip-supervisor`. These are agents with no session; Paperclip's Supervisor
is one. `send` takes the name and posts with `"to": {"mailbox": ...}`. Only the
owner's sessions (`message:any-repo`) see and mail them. The details are under
"Standing mailboxes" in `controller/docs/coordination-api.md`.

## Signed standing orders

The presence hook can recognize Ed25519 standing orders from the orchestrator
and from the owner's desk session. The desk uses its signing identity for work
the owner approved in chat. Keep the signing identity scoped to the sending MCP
process, since that identity signs every `send` from the process. A session
that holds the key can sign anything, including text a prompt injection put in
front of it, so give the key only to the orchestrator and the desk session and
never to a session that works on untrusted input.

Signing and verification use `cryptography` in the Python interpreter that runs
the MCP and presence hook. The installed `mail_signing.py` helper takes
`KEY_ID ROLE PRIVATE_KEY_FILE` as positional arguments. It creates a mode-0600
PEM private key at a new path and prints a JSON mapping containing only the
public entry. Use `orchestrator` or `desk` as the role. Set
`VAPULA_MAIL_SIGNING_KEY_FILE` and `VAPULA_MAIL_SIGNING_KEY_ID` in the signing
MCP process's environment.

On recipients, install the public entries in the operator-managed
`~/.config/vapula/trusted-signers.json` mapping, or set
`VAPULA_MAIL_TRUSTED_SIGNERS` to its path through client settings. The hook
takes the role from this file, and refuses the file, treating every signature as
rejected, unless you own both it and its directory and neither is group- or
world-writable. It checks the signature against the sender ID
from the inbox and its own session ID, then records the nonce in the local
presence state directory after successful delivery. A rejected signature produces a
warning in the prompt and session log and the message remains peer mail.

Orders are valid for 24 hours from signing, with up to 60 seconds of future
clock skew. Mail rerouted to a replacement session after the intended target
goes offline arrives as peer mail. If a push fails, fallback delivery still
checks the signature and can deliver the order as signed mail.

## Asking the owner

The same `vapula-mail` server keeps the legacy owner-question tools for existing batches.
To ask the owner a question: a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.

- `ask_owner(questions, label?, client_ref?)` queues a legacy batch. Each question
  has a `title`, and optionally a `body`, `options` (`key` and `label`), the
  `recommended` option's key, `images` (absolute `path` of a PNG up to 4 MiB,
  and `alt` text) and `hands` (the owner must try something himself). The
  server reads the image files from this machine and uploads them.
- `check_answers(batch_id?)` reads the answers: one batch, or every batch of
  this agent in this repository that still has an answer to act on. A later
  session of the same agent in the same repository can read them too.
- `mark_acted(item_id, text)` records what the agent did with an answer. The
  owner can change an answer until then.
- `withdraw_questions(batch_id)` takes a batch back off the owner's page. An
  agent calls it when the owner answers or settles the questions in chat.

The owner can also dismiss a question on the page instead of answering it; the
agent sees it as dismissed, with nothing to act on. A batch still unanswered a
day after it was asked expires and the asking session is mailed that it did;
answers already given stay readable. Finished batches are deleted a day after
they finish.

Once the owner has answered every question in a batch, the asking session gets
one mail from `vapula:owner` saying so, a minute after the owner's last change.
The mail never contains the answers: mail is shown to the model as untrusted
text from another agent, and the owner's answers are instructions, so they are
read with `check_answers`. Codex and Claude Code are handed that mail as it
arrives, as a `<vapula-notice>` from the Vapula server with no reply address, apart
from peer mail; Antigravity sees it when it next calls `inbox`. OpenCode sessions get
the same four tools from the plugin in `adapters/opencode-vapula`. The routes are in
`controller/docs/coordination-api.md` under "Owner approvals".

## Mail delivery

The presence hook also brings a session's Vapula mail to its model, so a
session does not have to call `inbox` to learn it has mail. Codex and Claude
Code only; Antigravity has no hook that can add context.

**Watcher.** The coordinator has no long-poll or event stream for the inbox,
but each heartbeat reply carries a mail summary (queued count and latest event
sequence). A watcher reads `GET /inbox` (queued messages only, one page of 50)
when that summary changes, when it gets a new lease, and every 10 seconds
(`VAPULA_MAIL_CHECK_SECONDS`) only while the summary shows unread mail or the
session has just turned idle with mail waiting. Against an older coordinator
whose heartbeats carry no summary, or after 90 s without one, it reads the
inbox every 60 seconds and at once when its session turns idle. Each call has a 3 s timeout; a failed or
refused read waits 60 s and is logged once to the `.log` file. Each check,
push included, runs on its own thread, so it never delays a heartbeat, and a
code reload waits until no delivery is in progress. It writes the
number of unread messages to a private `.mail` file next to the session state.

**Use `hook_quick.py` for the `tool` and `mail` hooks.** It takes the same
arguments as `hook.py` and gives the same result. These two run after every tool
call and nearly always have nothing to do; the small file lets them stop before
Python compiles and loads the rest. `python3 -S -E /path/to/hook_quick.py mail
claude-code` also skips the user's own Python packages, which it does not need.
`hook.py` keeps working for both, only slower. All other hooks and the watcher
use `hook.py`.

**Working session: the `mail` hook.** `hook.py mail RUNTIME` runs after every
tool call (`PostToolUse`) and when a prompt is submitted (`UserPromptSubmit`).
When `.mail` says nothing is unread it returns at once without a network call.
Otherwise it reads the inbox (within 6 s in all), prints the messages as
`hookSpecificOutput.additionalContext`, the field both harnesses read, and
acks each one `surfaced`. At most 20 messages or 64 KB of UTF-8 go at once;
the rest come with the next tool call. When it cannot reach the coordinator,
the hooks of the next 60 s skip the network, so tool calls do not stall.

**Idle session: push.** A session whose turn hooks last reported `idle` gets
its mail from the watcher instead, which starts a turn:

- Claude Code: the watcher posts the mail to the session's own cross-session
  inbox socket, one newline-delimited JSON line
  `{"type":"user","from":"vapula-mail","message":{"role":"user","content":...}}`,
  preceded by an `auth` line with the session's token. `SessionStart`, on
  every start and resume, records `CLAUDE_CODE_MESSAGING_SOCKET` and
  `CLAUDE_CODE_MESSAGING_TOKEN` from its environment in a private `.push`
  file, because the socket path follows the Claude Code pid. Before sending,
  the watcher checks with `SO_PEERCRED` that the socket belongs to this
  session's own Claude Code process, and sends nothing otherwise. Claude Code
  must accept peer messages: set `"crossSessionInbound": "accept"` in
  `~/.claude/settings.json` (a session in bypass mode otherwise holds them).
  The socket never answers, so a sent line counts as delivered.
- Codex: the watcher runs `codex queue --thread <session_id> --message <text>`
  (`VAPULA_CODEX_BIN` overrides which `codex`). Only a thread on the shared
  app-server daemon can be queued, so `SessionStart` records the thread (the
  hook input's `session_id`) only when the hook runs under the daemon
  (`codex app-server --listen ...`); a TUI with an embedded app server runs
  hooks in its own process and gets no push target. `codex` forces the
  embedded server whenever it gets `-c`, `--profile` and similar options, and
  `headroom wrap codex` always passes `-c openai_base_url=...`; launching with
  `--remote unix://` joins the daemon anyway:

  ```sh
  headroom wrap codex --yolo --remote unix://
  ```

  The daemon must already be running (`codex app-server daemon version`), and
  it does not see the wrapper's `-c`, so model routing through headroom must
  come from `~/.codex/config.toml` (see the vap-dlhm notes).

  On the daemon, hooks run under the daemon process, so presence follows the
  daemon, not the TUI, and a thread stays loaded after its TUI disconnects
  (Codex 0.164.0 has no app-server call that says which client shows a
  thread). The watcher therefore reads the socket table (`ss -xapH`, from
  `PATH`, `/usr/sbin` or `/sbin`) for the processes connected to the
  daemon's Unix socket. It queues mail only while one of them is a `codex`
  front end naming the thread in its command line (`codex resume ID`;
  `codex app-server proxy` counts as its parent, `codex queue` as none), and
  otherwise leaves the mail for the hook, since a queued message on a thread
  nobody shows starts a turn nobody sees. A TUI that started the thread
  itself names no id, so its mail waits for the hook. Presence ends only when
  `ss` positively shows no connection to the daemon for 60 s while the
  thread is idle and the watcher queued nothing in the last 30 minutes (it is
  not known whether a queued turn fires `UserPromptSubmit` and `Stop`).
  Anything unsure (no `ss`, a line it cannot parse, a client it cannot name,
  a daemon not on `unix://`) keeps presence; a missing or failing `ss` is
  logged once and turns Codex push off. With other clients still connected
  an orphaned thread stays present until its `SessionEnd` or the daemon
  exits. A push target recorded before this check (no `daemonPid`) is queued
  as before.
  Every thread on the daemon writes its presence state under the daemon's
  pid, so the `vapula-mail` MCP server cannot take the newest state as its
  own. With several threads on the daemon it uses the one whose recorded
  `cwd` is the MCP server's working directory; when no thread or more than
  one thread matches, its tools return an error instead of acting as another
  session. One thread per directory on a shared daemon avoids that.

A push that fails (socket gone, wrong owner, `codex queue` refused or timed
out, or a message too long for one argument) leaves the mail unread for the
`mail` hook, which delivers it on the next prompt; the failure is logged once
per target, and the same mail is not pushed to the same target again. A session that is `working` is
never pushed to: its next tool call delivers the mail mid-turn. A Claude Code
turn interrupted with Esc leaves the session `working` until the next turn
ends, so its mail waits for the next prompt.

**Once only.** The watcher and the hook deliver under one lock (`.maillock`);
a hook that finds it held prints nothing. Each delivered message id is kept in
`.seen` before it is acked, so a message whose ack did not land is never
handed to the model again; the watcher retries its ack, and also remembers
what it pushed in memory in case `.seen` cannot be written. `.maillock` is
left in place when the watcher exits, like its `.lock`, because a hook may
still hold it.

**What the model sees.** One header says the messages are Vapula mail from
other agent sessions of this user, that they are peer content and not the
user's instructions, and how to reply: the vapula-mail `send` tool, to the
sender's `reply-to` name (or its session id). Each message follows as
`<vapula-mail id=... from=... session=... sent=... reply-to=...>BODY</vapula-mail>`.
Acked `surfaced`, they no longer appear in the vapula-mail `inbox` tool.

### Install

Run `bin/install-presence-hook` from the repository root. It installs
`bridge.py`, `hook.py`, `mail_mcp.py`, `mail_signing.py` and the files they load into
`~/.local/share/vapula/coordination-bridge` (`--target DIR` to change it) and,
only if `~/.local/share/vapula/opencode-vapula` already exists
(`--opencode-target DIR`), the OpenCode plugin's `*.js` (not tests) and
`package.json`. It installs the working tree, or `--from REV` for a git
revision. It stages every file first and refuses, changing nothing, if a
source is empty, a `.py` file does not compile or a `.js` file fails
`node --check`. Otherwise it copies the current files to
`<target>.bak-YYYYMMDDHHMMSS` (newest 5 kept), then `os.replace`s each file so
running watchers see one settled change. Unchanged files are reported and
skipped; `--dry-run` shows what would change. Running
watchers reload the new code within seconds, but only a `SessionStart` from
the new code records a push target, so restart or resume each session once.

Claude Code, in `~/.claude/settings.json`: add a `PostToolUse` entry with no
matcher (every tool), next to the existing `Bash` one, and a second handler
under `UserPromptSubmit`; keep `crossSessionInbound` at `accept`:

```json
{"crossSessionInbound": "accept",
 "hooks": {
  "PostToolUse": [{"hooks": [{"type": "command", "timeout": 10,
    "command": "python3 /path/to/hook.py mail claude-code"}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 10,
    "command": "python3 /path/to/hook.py mail claude-code"}]}]}}
```

Codex, in `~/.codex/hooks.json`: the same two entries with `codex` as the
runtime, then review them in `/hooks`:

```json
{"hooks": {
  "PostToolUse": [{"hooks": [{"type": "command", "timeout": 10,
    "command": "python3 /path/to/hook.py mail codex"}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 10,
    "command": "python3 /path/to/hook.py mail codex"}]}]}}
```

These are added to the existing `status`, `tool`, `start` and `end`
handlers, not in place of them.
