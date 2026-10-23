# Fleet remote MCPs

The scanner and Vapula load `~/.config/agent-fleet/mcp.env` on devhost. Keep it
mode 0600, owned by the service user, and outside the worker checkout and Git.
The file needs:

```ini
FLEET_MLBOX_MCP_URL=http://192.168.1.210:8070/mcp
FLEET_MLBOX_MCP_TOKEN=<the MLBox MCP API key>
FLEET_BEELZE_MCP_URL=http://172.20.0.1:8793/mcp
FLEET_BEELZE_LOCAL_TOKEN=<vapula-local token>
FLEET_BEELZE_CLAUDE_TOKEN=<vapula-claude token>
FLEET_BEELZE_CODEX_TOKEN=<vapula-codex token>
FLEET_BEELZE_FRONTIER_TOKEN=<vapula-frontier token>
```

The Beelze tokens must be distinct from workstation client tokens. Generate
four independent random values and set the matching `BEELZE_VAPULA_*_TOKEN`
variables in Ancilla-Suite's ancillabox `.env`. The Beelze MCP sidecar forwards
the caller's token to the existing Beelze API, which applies scopes, policy,
attribution and budgets. The sidecar listens only on ancillabox loopback.

On devhost, verify the `fleet-workers` Docker bridge gateway is `172.20.0.1`
and establish SSH host-key trust for `192.168.1.212` before enabling
`agent-fleet-beelze-tunnel.service`. The tunnel binds that bridge gateway and
forwards to ancillabox loopback port 18081. Change both the service bind and
MCP URL if the bridge gateway differs. Restart `agent-fleet-scan.service` and
`vapula.service` after updating `mcp.env`; new workers receive the credentials.
The tunnel uses `~/.ssh/fleet-beelze-tunnel`, whose public key on ancillabox
should be limited to forwarding to `127.0.0.1:18081`.

Normal local and Codex agents use OpenCode; Claude agents use Claude Code.
Vapula's service-owned local OpenCode path uses the same registrations. The
frontier agent gets its own Beelze identity regardless of the provider selected
for that turn. Read-only planner/reviewer workers retain their restricted MCP
set and do not receive these remote servers. Strict Docker handoff workers also
do not receive MCP access. MLBox currently has one API key, so its server does
not distinguish fleet agents; Beelze does.
