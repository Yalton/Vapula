# OpenCode coordination adapter

This local plugin connects OpenCode v2's full terminal UI to Vapula's coordination presence API. It registers root sessions visited in this TUI, renews their leases at half the coordinator's requested heartbeat interval, and disconnects on a clean UI exit. OpenCode `mini` did not load CLI plugins in the tested v2.0.32 build, so use the full `opencode` interface for this adapter.

1. Provision a repository-scoped coordination principal as described in [the coordination API](../../controller/docs/coordination-api.md).
2. Save the printed credential in `~/.config/vapula/coordination-token` with file permissions `0600`.
3. Add this package directory to OpenCode v2's `plugins` array in `opencode.json(c)`, using an absolute path or a path relative to that config file:

   ```json
   {"plugins":["/path/to/Vapula/adapters/opencode-vapula"]}
   ```

The adapter uses `VAPULA_URL` for the coordinator base URL (default `http://192.168.1.154:8800`). `VAPULA_COORD_TOKEN_FILE` changes the credential path. It maps a Git `origin` remote on `VAPULA_GITEA_HOST` (default `gitea.example`) to `owner/name`; `VAPULA_COORD_REPO` explicitly overrides repository detection. Keep credentials out of prompts and shell history.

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

The plugin reports OpenCode's version, model and activity status as adapter metadata. The current Bead is not inferred, claimed or verified by this adapter. Pause and workspace switching are unavailable; queued synthetic input is the supported message delivery path.

## Strict sender handoff pilot

The ordinary TUI setup above provides presence and messaging. A sender that
will hand off a claimed Bead must run inside the strict Docker boundary. The
host creates one `HandoffRunner` ledger outside the project, registers the
claimed origin Bead and workspace, and starts `vapula.handoff_broker` with a
private token file and Unix socket directory. `handoff_opencode.start_sender`
launches OpenCode with `/workspace` mounted read-only, checks the server plugin,
creates its session, and durably binds that session to the gate. It refuses an
already-bound or fenced gate. The host retains the returned worker and session
ID; stopping and restarting OpenCode requires a fresh gate and session.

The plugin replaces OpenCode's native shell and edit tools with `vapula_shell`.
Every command from that tool goes through the broker and durable runner, whose
writer container alone mounts the project writable. Direct `/api/shell` calls
and tools that try to write from the OpenCode container fail at the read-only
mount, including before plugin activation. The broker has no endpoint for
creating gates, binding sessions, or transferring Beads. Its token is scoped to
the host-selected gate; only the host can call `bind-session` and `checkpoint`.

For the local v2.0.32 pilot, build the strict image from the installed binary:

```sh
mkdir -p /tmp/vapula-opencode-image
cp "$(command -v opencode)" /tmp/vapula-opencode-image/opencode
docker build -f adapters/opencode-vapula/strict-image.Dockerfile \
  -t vapula-opencode-handoff:v2.0.32 /tmp/vapula-opencode-image
```

Use `python:3.13-slim` as the writer image for the local pilot, and keep the
broker socket directory and ledger outside the writable project. This path is
not wired to the delegation acceptance endpoint yet. That endpoint stays
unsupported until the parent checkpoint and transfer milestone is complete.
