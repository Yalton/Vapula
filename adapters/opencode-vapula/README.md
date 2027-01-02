# OpenCode coordination adapter

This local plugin connects OpenCode v2's full terminal UI to Vapula's coordination presence API. It registers root sessions visited in this TUI, renews their leases at half the coordinator's requested heartbeat interval, and disconnects on a clean UI exit. OpenCode `mini` did not load CLI plugins in the tested v2.0.32 build, so use the full `opencode` interface for this adapter.

1. Provision a repository-scoped coordination principal as described in [the coordination API](../../controller/docs/coordination-api.md).
2. Save the printed credential in `~/.config/vapula/coordination-token` with file permissions `0600`.
3. Add this package directory to OpenCode v2's `plugin` array in `opencode.json(c)`, using an absolute path or a path relative to that config file:

   ```json
   {"plugin":["/path/to/Vapula/adapters/opencode-vapula"]}
   ```

The adapter uses `VAPULA_URL` for the coordinator base URL (default `http://127.0.0.1:8800`). `VAPULA_COORD_TOKEN_FILE` changes the credential path. It maps a Git `origin` remote on `VAPULA_GITEA_HOST` (no default: without it no repository is detected) to `owner/name`; both settings come from the environment or `~/.config/vapula/client.env`, as described in [Client settings](../coordination-bridge/README.md#client-settings); `VAPULA_COORD_REPO` explicitly overrides repository detection. Keep credentials out of prompts and shell history.

OpenCode v2.0.32 can show the same persisted tab list to multiple TUI processes
sharing one data directory. The plugin registers a tab only after this TUI
visits it and keeps that registration while the tab remains open. After a TUI
restart, revisit a restored tab to restore its Vapula presence and mailbox.

With the `message` scope, the plugin polls each registered session's mailbox,
admits peer text to OpenCode as a queued synthetic input with a stable message
ID, then acknowledges it to Vapula. OpenCode can finish its current turn before
handling the queued input. Urgent mail also displays a toast; it never
interrupts tools. A retry reuses the same OpenCode ID so a process restart
does not duplicate the queued input.

## Asking the owner

Every interactive OpenCode session keeps four legacy tools for existing owner-question batches:
`ask_owner`, `check_answers`, `withdraw_questions` and `mark_acted`. To ask the owner a question: a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator. They take the same arguments and
give the same replies as the `vapula-mail` tools of the other runtimes; see
"Asking the owner" in the
[coordination bridge README](../coordination-bridge/README.md). The
principal needs the `message` scope. Vapula's notice that a batch is answered
arrives as queued input like other mail; the answers themselves are read with
`check_answers`.

Strict handoff sessions do not get these tools. They run headless, so no TUI
registers them with Vapula, and the question tools would only fail there.

OpenCode loads this plugin in two processes. Tools run in the server
entrypoint, which is told the OpenCode session of each call; the coordination
sessions are registered by the TUI entrypoint. So the TUI writes each
registered session's token and Vapula URL to
`opencode-<hash>.session` (mode `0600`) in the presence state directory
(`VAPULA_COORD_STATE_DIR`, default `~/.local/state/vapula/presence`), next to
the claimed-Bead records, and removes it when the session's registration ends.
A tool call from a subagent session acts as its root session. Until the TUI
has registered a session, or after a crashed TUI left a stale file, the tools
answer that the session is not registered yet (`approvals.js`).

The plugin reports OpenCode's version, model and activity status as adapter metadata. The model is sent at registration and again on a heartbeat only when it changes (invalid values are never sent). Pause and workspace switching are unavailable; queued synthetic input is the supported message delivery path.

At registration the plugin also sends `beadsDatabase`, read the way the
Claude and Codex hook reads it: `.beads/metadata.json` at the checkout's top,
or at the main checkout's for a linked worktree, names `dolt_database` when
`dolt_mode` is `server`. Without such metadata it sends none.

The plugin reports the Bead a session claimed as `beadId` on its heartbeats.
The server entrypoint watches finished shell tool calls through OpenCode's
`tool.execute.after` hook, with the same rules as the coordination bridge:

- a plain `bd update <id> --claim` (or `bd update --claim <id>`) naming one
  Bead records it, and a `bd close` or `bd unclaim` naming that Bead clears it;
- a call that failed, timed out, was killed or is still running in the
  background is ignored;
- compound lines are split on `&&`, `||`, `;`, `|`, parentheses and newlines;
  quoted text, `sudo bd …` and `bash -c '…'` are not plain bd calls.

The record is kept per OpenCode session in
`$VAPULA_COORD_STATE_DIR` (default `~/.local/state/vapula/presence`) as
`opencode-<hash>.bead`, so parallel sessions never mix and a restarted TUI
reports the same Bead. The TUI heartbeat sends a cleared Bead once as an empty
`beadId`. The adapter does not claim or verify Beads. Only root sessions are reported,
so a claim made in a subagent session counts for its root: the TUI links each
child session to its root (`opencode-<hash>.root`), the server records the
child's shell calls against that root, and a later claim anywhere in the family
replaces the root's Bead while a close or unclaim anywhere clears it. A claim a
child made before the TUI linked it moves to the root at the next refresh.

## Strict sender handoff pilot

The ordinary TUI setup above provides presence and messaging. A sender that
will hand off a claimed Bead must run inside the strict Docker boundary. Set
`VAPULA_HANDOFF_CONFIG` for the service to a local JSON file with absolute
paths (the ledger and state root must be outside project checkouts):

```json
{
  "ledger": "/var/lib/vapula/handoff/runner.sqlite",
  "stateRoot": "/var/lib/vapula/handoff/recipients",
  "image": "vapula-opencode-handoff:v2.0.32",
  "writerImage": "python:3.13-slim",
  "pluginDir": "/path/to/Vapula/adapters/opencode-vapula",
  "modelConfig": {"model": "provider/model", "providers": {}}
}
```

Supply a working OpenCode v2 provider configuration in `modelConfig`. Restart
the service, then start a managed sender on the coordinator host:

```sh
python3 -m vapula.handoff_local \
  --handoff-config /var/lib/vapula/handoff/config.json \
  --api-url http://127.0.0.1:8800 \
  --principal-token-file ~/.config/vapula/coordination-token \
  --repo owner/project --bead project-123 \
  --receiver-principal recipient-id --instance sender-1 \
  --receipt ~/.local/state/vapula/sender-1.json
```

The host command clones the origin repository, creates the strict runner gate,
starts the broker and OpenCode, binds the exact coordination and OpenCode
sessions, then renews the coordination lease while it runs. The receipt is
mode `0600` and contains the API and OpenCode session credentials. Use those
credentials to submit an offer and interact with the sender. An accepted offer
fences the sender, waits for admitted writes, copies its settled checkout,
transfers the origin Bead, starts a recipient OpenCode session, and submits the
offer reason as its first instruction once ownership is verified. The origin
checkout and recipient worker credentials stay on the coordinator host.
Ordinary TUI sessions still receive `UNSUPPORTED_RUNTIME` on accept.

The plugin replaces OpenCode's native shell and edit tools with `vapula_shell`.
Every command from that tool goes through the broker and durable runner, whose
writer container alone mounts the project writable. Direct `/api/shell` calls
and tools that try to write from the OpenCode container fail at the read-only
mount, including before plugin activation. The broker has no endpoint for
creating gates, binding sessions, or transferring Beads. Its token is scoped to
the host-selected gate; only the host can call `bind-session` and `checkpoint`.
Admission (`/run`) on a loaded host can take minutes, so the tool waits 90 s
per request and, when a request times out or drops, asks again with the same
tool call ID for up to 5 minutes. The runner returns the existing command for a
repeated ID, so a retry never starts a second writer (`handoff-client.js`).

For the local v2.0.32 pilot, build the strict image once from the installed binary:

```sh
mkdir -p /tmp/vapula-opencode-image
cp "$(command -v opencode)" /tmp/vapula-opencode-image/opencode
docker build -f adapters/opencode-vapula/strict-image.Dockerfile \
  -t vapula-opencode-handoff:v2.0.32 /tmp/vapula-opencode-image
```

After that, each `controller/deploy.sh` keeps the pilot current when
vapula.service sets `VAPULA_HANDOFF_CONFIG`: `vapula.handoff_refresh` copies
this plugin into the configured `pluginDir` and rebuilds the image from
`strict-image.Dockerfile` around the configured image's own OpenCode binary.
When the build differs, it points `image` at the new build (keeping the old
configuration as `<config>.bak-<time>`), unless a container still runs the old
image; then the switch waits for the next deploy. To change the OpenCode
version, build the image by hand as above and set `image`.

Use `python:3.13-slim` as the writer image for the local pilot, and keep the
broker socket directory and ledger outside the writable project. After the
recipient finishes, it calls the delegation's `/publish` endpoint. The
coordinator fences writes, verifies the origin checkout and opens an origin PR;
the delegation GET reports its CI state. The coordinator records an
OpenCode input ID before sending the first recipient prompt. After a crash it
checks the recipient inbox and transcript, then retries only with that same ID.
Older uncertain handoffs have no recorded ID: the coordinator adopts a matching
prompt found in the recipient session, or leaves `RECIPIENT_PROMPT_UNCERTAIN`
visible for operator inspection. Do not manually resend an uncertain prompt
without checking that session.

A recipient container that stops before it has an OpenCode session or a
recorded prompt (it crashed at start, from a broken image say) is removed and
started again on the next pass; any other change to it still leaves the
handoff uncertain. Once the publication passes or fails, the coordinator
removes the recipient container and stops its broker: a delegation publishes
once, so the recipient has nothing left to do. Its workspace under
`stateRoot` stays.
