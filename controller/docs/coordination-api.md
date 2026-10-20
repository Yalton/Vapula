# Coordination presence API (first slice)

Coordination is disabled by default. The owner provisions a separate coordination principal in `~/.config/vapula/config.json` with `python3 -m vapula.coordtoken laptop --repo 'yalt/*' --enable`. The default scopes are `register` and `discover`; to replace them, list every desired scope, for example `--scope register --scope discover`. The command prints the credential once, stores only its SHA-256 hash and requires a Vapula restart. Running it again rotates that principal's credential; `--revoke` removes it. Existing job API clients and team worker tokens get no coordination rights.

The coordinator runs on Vapula's existing main port. A client bearer token with `register` scope calls `POST /api/v1/coordination/sessions` with JSON:

```json
{"schemaVersion":1,"instanceId":"opencode-session-123","runtime":"opencode","repository":"yalt/watchtower","model":{"provider":"gemini","id":"example-model"},"capabilities":{"supportsSafePause":false}}
```

`instanceId` identifies one harness session under the principal. Two different IDs may be live at once. Registering again with the same ID retires its previous Vapula session and returns a new `sessionId`, `generation` and `sessionToken`. The controller resolves `repository` against Gitea after checking the principal's repository scope; this first slice accepts Gitea `owner/name` or no repository. Model and capabilities are self-reported metadata. The returned session token is distinct from the principal credential and must stay outside model prompts and logs.

The adapter sends `POST /api/v1/coordination/sessions/{sessionId}/heartbeat` with the session token every `heartbeatIntervalSeconds`, optionally updating `status` (`idle`, `working`, `blocked`, `awaiting_reply`), `repository`, and `beadId`. Current Bead is a presence hint, not a Beads ownership claim. `DELETE /api/v1/coordination/sessions/{sessionId}` removes it on clean exit. Expired or replaced sessions cannot renew. A crash leaves a row until `leaseSeconds` has elapsed.

`GET /api/v1/coordination/agents` requires a live session token whose principal has `discover` scope. It returns live sessions only in repositories that both the caller and target principal may use. The owner's cookie-authenticated `GET /api/coordination/agents` returns the full live roster. Both return public session metadata without credential hashes or local paths. The owner UI shows this roster on the Connected agents page. The [OpenCode adapter](../../adapters/opencode-vapula/README.md) registers ordinary full-TUI sessions.

This first slice provides presence and discovery only. Mail, Beads handoff, managed-help admission and other harness adapters are tracked under `vap-c07t` and have their own acceptance gates.
