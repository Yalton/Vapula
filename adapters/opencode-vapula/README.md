# OpenCode presence adapter

This local plugin connects OpenCode v2's full terminal UI to Vapula's coordination presence API. It registers each visible interactive session, renews its lease at half the coordinator's requested heartbeat interval, and disconnects on a clean UI exit. OpenCode `mini` did not load CLI plugins in the tested v2.0.32 build, so use the full `opencode` interface for this adapter.

1. Provision a repository-scoped coordination principal as described in [the coordination API](../../controller/docs/coordination-api.md).
2. Save the printed credential in `~/.config/vapula/coordination-token` with file permissions `0600`.
3. Add this package directory to OpenCode v2's `plugins` array in `opencode.json(c)`, using an absolute path or a path relative to that config file:

   ```json
   {"plugins":["/path/to/Vapula/adapters/opencode-vapula"]}
   ```

The adapter uses `VAPULA_URL` for the coordinator base URL (default `http://192.168.1.154:8800`). `VAPULA_COORD_TOKEN_FILE` changes the credential path. It maps a Git `origin` remote on `VAPULA_GITEA_HOST` (default `gitea.example`) to `owner/name`; `VAPULA_COORD_REPO` explicitly overrides repository detection. Keep credentials out of prompts and shell history.

The plugin reports OpenCode's version, model and activity status as adapter metadata. The current Bead is not inferred, claimed or verified by this adapter. Its capability flags accurately report that pause, prompt injection and workspace switching are unavailable in this first slice.
