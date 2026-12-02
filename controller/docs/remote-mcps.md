# Fleet remote MCPs

Writing workers can be given any number of optional authenticated remote MCP
servers. None are enabled until you configure them.

## Configuration

The scanner and Vapula units load `~/.config/agent-fleet/mcp.env` on the host
if it exists. Keep it mode 0600, owned by the service account, and outside any
worker checkout and Git.

Any variable named `FLEET_<NAME>_MCP_URL` (other than the built-in `SEARXNG`
and `TEAM` endpoints) registers a remote MCP server named `<name>` (lowercased,
`_` turned into `-`):

```ini
# Waygate unified MCP switchboard (beelze.*, forgejo.*, opmodel.* — replaces
# the legacy SSH tunnel to loopback Beelze) and optional local model bearer token
FLEET_WAYGATE_MCP_URL=http://192.168.50.212:8900/mcp
FLEET_WAYGATE_MCP_TOKEN=<Waygate virtual key>
FLEET_OPENCODE_API_KEY=<Waygate virtual key>

# Server with a single shared API token
FLEET_MEDIA_MCP_URL=http://media-host.example.net:8070/mcp
FLEET_MEDIA_MCP_TOKEN=<shared API key>

# Server with per-agent tokens (one identity per fleet agent)
FLEET_FETCH_MCP_URL=http://172.20.0.1:8793/mcp
FLEET_FETCH_LOCAL_TOKEN=<token for the agent "local">
FLEET_FETCH_CLAUDE_TOKEN=<token for the agent "claude">
FLEET_FETCH_CODEX_TOKEN=<token for the agent "codex">
FLEET_FETCH_FRONTIER_TOKEN=<token for the agent "frontier">
```

A server is added to a worker's MCP configuration only when its URL starts
with `http://` or `https://` and it has a token (`fleet/remote_mcp.py`).
Per-agent tokens are looked up as `FLEET_<NAME>_<AGENT ID>_TOKEN` (agent ID
upper-cased, `-` turned into `_`), falling back only to the shared
`FLEET_<NAME>_MCP_TOKEN` when present. An agent with neither never receives
another agent's token.

Restart `agent-fleet-scan.service` and `vapula.service` after changing
`mcp.env`. Workers started after that receive the new servers.

## Per-agent tokens

When a remote MCP server supports per-client scopes, attribution, or budgets,
give each fleet agent its own random token (`FLEET_<NAME>_<AGENT ID>_TOKEN`)
and omit `FLEET_<NAME>_MCP_TOKEN`. Separate tokens keep the fleet's usage
distinct from interactive clients and from each other.

## Optional SSH tunnel

If a remote MCP server runs on another machine and listens only on that
machine's loopback, the user unit `agent-fleet-mcp-tunnel.service` forwards it
to the workers over SSH. By default it binds `172.20.0.1:8793` (the gateway of
the `fleet-workers` Docker bridge) and forwards to `127.0.0.1:18081` on the
remote host, using `~/.ssh/fleet-mcp-tunnel` with strict host-key checking.

To enable it:

1. Set `FLEET_MCP_TUNNEL_HOST` in the install configuration to the SSH
   destination of the remote machine (and optionally `FLEET_MCP_TUNNEL_FORWARD`
   / `FLEET_MCP_TUNNEL_KEY`), then redeploy.
2. Check the `fleet-workers` bridge gateway (`docker network inspect fleet-workers`).
   If it differs from `172.20.0.1`, set `FLEET_MCP_TUNNEL_FORWARD` and the
   matching `FLEET_<NAME>_MCP_URL` accordingly.
3. Create the SSH key, install its public key on the remote machine (restrict
   it to forwarding to the target loopback port), and accept the host key once
   from the service account so `StrictHostKeyChecking=yes` passes.
4. `systemctl --user enable --now agent-fleet-mcp-tunnel.service`.

`deploy.sh` never enables the tunnel. With `FLEET_MCP_TUNNEL_HOST` empty it
stops and disables the unit; when the install configuration changes it
restarts a running one.

## Who gets them

Local and Codex agents run OpenCode; Claude agents run Claude Code; Antigravity
agents run `agy`. All writing workers receive the configured remote entries, as
does Vapula's own local OpenCode path. Read-only planner and reviewer workers
keep their restricted MCP set and get no remote servers. Strict Docker handoff
workers get no MCP access at all.
