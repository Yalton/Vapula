# Headroom + Serena for Codex and Claude Code

Portable setup notes for a local Headroom compression proxy and Serena semantic
code-navigation MCP server. Installed and verified on 2026-09-09.

## What is installed

- Headroom `0.37.0`, installed as a self-contained uv tool at
  `~/.local/bin/headroom`.
- Headroom's `headroom_retrieve` MCP server, registered with both Codex and
  Claude Code. It expands locally cached source content when the proxy has
  compressed it.
- Serena, registered with both clients as an MCP server. It is launched on
  demand through `uvx --from serena-agent`; the package is cached locally on
  first use.

The persisted registrations are user-scoped: `~/.codex/config.toml` for Codex
and `~/.claude.json` for Claude Code. A running proxy is session-scoped:
`headroom wrap` starts it on loopback (`127.0.0.1:8787`) and it stops when the
wrapped agent exits. Headroom telemetry is disabled by default.

## What each component does

Headroom is an HTTP proxy that compresses repetitive tool results, logs, JSON,
and suitable context before it reaches the model. Originals stay local and are
recoverable through its MCP tool. It is useful for long, tool-heavy sessions;
short chat and dense prose usually see little benefit.

Serena is separate from Headroom's compression engine. It offers IDE-like
symbol outlines, definitions, references, and symbol-aware edits through MCP.
It auto-selects the Git project containing the agent's current working
directory and indexes it locally. It is most helpful for complex codebases,
cross-file changes, and refactors. It does not itself produce Headroom's token
savings, though efficient semantic retrieval can reduce broad file reads.

## Install on another machine

Prerequisites: `uv`, Python 3.13, and the Codex and/or Claude Code CLI.

```sh
# The CLI is in the PyPI package, not the npm SDK package.
uv tool install --python 3.13 "headroom-ai[all]"

# Run once per client. It registers Headroom and Serena, starts the local
# proxy, then launches the selected agent.
headroom wrap codex --code-memory serena
headroom wrap claude --code-memory serena
```

Restart an already-running client after its initial registration. The explicit
`--code-memory serena` is currently the default, but makes the desired setup
clear. It registers Serena with the following effective commands:

```sh
# Codex
uvx --from serena-agent serena start-mcp-server \
  --project-from-cwd --context codex --open-web-dashboard False

# Claude Code
uvx --from serena-agent serena start-mcp-server \
  --project-from-cwd --context claude-code --open-web-dashboard False
```

## Normal use

```sh
cd /path/to/project
headroom wrap codex
# or
headroom wrap claude
```

Use `--code-memory none` to start an individual session without Serena.
For Claude Code's 1M context option, use `headroom wrap claude --1m`.

## Verify

```sh
# Expected entries: headroom and serena.
codex mcp list
claude mcp list

# Run in another terminal while a wrapped agent session is active.
headroom doctor
```

`headroom doctor` correctly warns that no proxy is running after the wrapped
agent exits. That is normal because the proxy is not a permanent service.

## Known behavior and trade-offs

- Serena executes locally via `uvx` and can access the project opened by the
  agent. It is a global MCP registration, not a per-project one.
- Its first activation in a repository creates `.serena/project.yml` with a
  generated default language-server configuration. Review and tailor that file
  before committing it; otherwise it can remain untracked local metadata.
- A wrapped Claude Code session cannot use Remote Control (`/rc`) because
  Claude Code disables it when `ANTHROPIC_BASE_URL` is custom. Run plain
  `claude` for sessions that need Remote Control.
- Headroom's default coding profile favors provider cache stability; actual
  savings should be measured with `headroom savings` after real sessions.

## Undo / remove

```sh
# Remove Headroom's durable registrations for each client.
headroom unwrap codex
headroom unwrap claude

# Remove the Headroom CLI itself when it is no longer needed.
uv tool uninstall headroom-ai
```

Confirm removal with `codex mcp list` and `claude mcp list`. `uvx` may retain a
cached Serena environment after unregistering it, but it is inactive.

## Also deployed: compression proxy on devhost

Separate from the laptop `wrap` setup above. Since 2026-09-09 Headroom also runs
as a long-lived proxy on devhost (192.168.1.154), between the fleet's local-tier
workers (OpenHands Agent Canvas until its retirement on 2026-10-04) and the
ollama models on mlbox. Same version, different shape: a systemd
user unit rather than a session-scoped `wrap`, and an OpenAI-compatible upstream
rather than Anthropic.

Full detail, routine commands and gotchas are in
[devhost-agents-runbook.md](../devhost-agents-runbook.md). The files installed
there have repo copies in [devhost/](devhost/).

**Compression is now disabled there**, and the reason is worth reading before
enabling `token` mode in front of any coding agent.

Measured with an A/B on the same Gitea issue, same model, same prompt, the only
variable being compression:

| | Compression on | Compression off |
|---|---|---|
| Docstring prose in the edited file | rewritten, articles stripped | intact |
| Tests the issue required | none written | all four written, 5 pass |
| Prompt tokens consumed | 581,649 | 199,421 |

Token mode rewrote prose inside file content the agent had already read. The
model wrote the mangled text back to disk, then spent its remaining turns trying
to repair damage it could not see. Compression consumed **2.9x more tokens than
passthrough** — a per-request saving, paid back many times over in retry loops.

The lesson is about the metric: percent saved per request says nothing useful.
Tokens per completed task is the number that matters, and it got much worse.

`--lossless`, `--protect-tool-results` and `--mode cache` are the untested
alternatives; in `token` mode only the most recent ~30% of read results are
protected by default, which is the hole this fell through.

Three things learned there that apply anywhere Headroom fronts a local model:

- Upstreams on private addresses are rejected as SSRF unless listed in
  `HEADROOM_ALLOWED_BASE_URLS`. Without it every request fails closed.
- `OPENAI_TARGET_API_URL` sets the upstream. A `/v1` suffix is handled correctly
  and is not doubled.
- `headroom doctor` probes 127.0.0.1 with no host override, so it reports a
  proxy bound to any other address as down.

`headroom wrap openhands` exists but wraps the OpenHands **CLI**, not the Agent
Canvas container, so it was not the route used.

## Sources

- Headroom: <https://github.com/headroomlabs-ai/headroom>
- Headroom proxy and wrapper docs: <https://docs.headroomlabs.ai/docs/proxy>
- Serena: <https://github.com/oraios/serena>
