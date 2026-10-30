# Fleet remote MCPs

Writing workers can be given two optional remote MCP servers: an MLBox media
server and a Beelze web-fetch server. Both are off until you configure them.

## Configuration

The scanner and Vapula units load `~/.config/agent-fleet/mcp.env` on the host
if it exists. Keep it mode 0600, owned by the service account, and outside any
worker checkout and Git. It holds:

```ini
FLEET_MLBOX_MCP_URL=http://mlbox.example.net:8070/mcp
FLEET_MLBOX_MCP_TOKEN=<the MLBox MCP API key>
FLEET_BEELZE_MCP_URL=http://172.20.0.1:8793/mcp
FLEET_BEELZE_LOCAL_TOKEN=<token for the agent "local">
FLEET_BEELZE_CLAUDE_TOKEN=<token for the agent "claude">
FLEET_BEELZE_CODEX_TOKEN=<token for the agent "codex">
FLEET_BEELZE_FRONTIER_TOKEN=<token for the agent "frontier">
```

A server is added to a worker's MCP configuration only when its URL starts
with `http://` or `https://` and it has a token (`fleet/remote_mcp.py`). The
Beelze token is looked up per agent: `FLEET_BEELZE_<AGENT ID>_TOKEN`, with the
agent ID upper-cased and `-` turned into `_`. An agent with no token of its own
gets no Beelze server; it never falls back to another agent's token.

Restart `agent-fleet-scan.service` and `vapula.service` after changing
`mcp.env`. Workers started after that receive the new servers.

## Beelze tokens

Give each fleet agent its own random token, distinct from any token your
workstation clients use, and register the same values with your Beelze
deployment. Beelze applies its own scopes, policy, attribution and budgets per
token, so separate tokens keep the fleet's use separate from yours and from
each other. The frontier agent has its own identity whichever provider serves
a given turn.

## Beelze tunnel

If Beelze runs on another machine and listens only on that machine's loopback,
the user unit `agent-fleet-beelze-tunnel.service` forwards it to the workers
over SSH. It binds `172.20.0.1:8793`, the gateway of the `fleet-workers` Docker
bridge, and forwards to port 18081 on the remote loopback, using the key
`~/.ssh/fleet-beelze-tunnel` with strict host-key checking.

To enable it:

1. Set `FLEET_BEELZE_TUNNEL_HOST` in the install configuration to the SSH
   destination of the Beelze machine and redeploy.
2. Check the `fleet-workers` bridge gateway is `172.20.0.1`
   (`docker network inspect fleet-workers`). If it differs, change both the
   unit's bind address and `FLEET_BEELZE_MCP_URL`.
3. Create the key, install its public key on the Beelze machine (restrict it
   to forwarding to `127.0.0.1:18081`), and accept the host key once from the
   service account so `StrictHostKeyChecking=yes` passes.
4. `systemctl --user enable --now agent-fleet-beelze-tunnel.service`.

`deploy.sh` never enables the tunnel. With `FLEET_BEELZE_TUNNEL_HOST` empty it
stops and disables the unit; when the install configuration changes it
restarts a running one.

## Who gets them

Local and Codex agents run OpenCode; Claude agents run Claude Code. Both get
the same remote entries, and so does Vapula's own local OpenCode path.
Read-only planner and reviewer workers keep their restricted MCP set and get
neither server. Strict Docker handoff workers get no MCP access at all.

MLBox takes a single API key, so it cannot tell fleet agents apart; Beelze
can.
