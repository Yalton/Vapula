# Generic coordination bridge

`bridge.py` is a Python standard-library CLI for a harness without a native
Vapula adapter. It uses the same scoped coordination API as OpenCode. The
harness chooses when to call it and when to show peer text to its agent.

Provision a principal with `register`, `discover` and `message` scopes, then
save its credential in a private file. Give each concurrent harness session a
different `--state-file` and `--instance-id`. The state file contains a live
session credential and is written with mode `0600`; keep it out of Git and
prompts. Set `VAPULA_URL` or pass `--url` for the coordinator.

```sh
python3 bridge.py --state-file /run/user/1000/vapula-claude.json start \
  --instance-id claude:session-123 --runtime claude-code \
  --provider anthropic --model example-model --repository yalt/watchtower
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
