# Agent fleet controller (formerly OpenHands Agent Canvas)

This directory started as the staging area for OpenHands Agent Canvas, deployed
to devhost on 2026-09-09. **Canvas, its compose files and the agent-server
integration were retired on 2026-10-04** (PRs #8, #9 and #19). What lives here
now is the fleet controller in [devhost/](devhost/), deployed to devhost with
`devhost/deploy.sh`. The running instance, its commands and gotchas are in
[devhost-agents-runbook.md](../devhost-agents-runbook.md); the design is in
[agent-fleet-design.md](../agent-fleet-design.md).

## What is here

| Path | Role |
|---|---|
| `devhost/agent-fleet-scan.py` | Scanner: claims `agent` issues, launches and reconciles workers (user timer, every 15 min) |
| `devhost/messenger/`, `devhost/messenger-ui/` | Fleet Messenger, the UI at devhost:8800 |
| `devhost/fleet/launch.py` | The one launch contract the scanner and Messenger share |
| `devhost/fleet/opencode_worker.py`, `devhost/fleet/claude_worker.py` | OpenCode workers (local and codex tiers) and headless Claude Code workers (claude tier) |
| `devhost/fleet/isolation.py` | Hardened worker and networkless verifier containers |
| `devhost/broker/` | Credential broker: holds the subscription logins, issues per-worker grants |
| `devhost/worker-image/Dockerfile` | `python:3.13-slim-trixie` + Node 22 + `opencode-ai` + `@anthropic-ai/claude-code` |

Tests run from `devhost/`: `python3 -m unittest discover -p 'test_*.py'`.

## History: OpenHands Agent Canvas

Everything below describes the retired Canvas setup. It is kept for context;
none of its commands apply any more, and the `compose.yaml` and `projects/`
directory it mentions no longer exist.

### What it is

A developer control center that starts agent conversations and automates
recurring work. It runs the open source OpenHands agent out of the box, but can
drive any third-party agent that speaks Agent-Client Protocol (ACP) — including
Claude Code, Codex and Gemini. Agents run against "agent backends": locally, in
Docker, on a VM, or on their commercial cloud.

Verified against the GitHub API on 2026-09-09:

| | |
|---|---|
| Repo | <https://github.com/OpenHands/OpenHands> |
| License | MIT |
| Stars / forks | 87,126 / 11,423 |
| Language | TypeScript |
| Created | 2024-03-13 |
| Latest release | v1.17.0, 2026-09-09 |
| Activity | 100+ commits in the last 90 days |

This is the project formerly known as OpenDevin. It has repositioned — the repo
is now the Canvas control center, not the SWE-bench agent it was originally
known for.

### What was staged

`ghcr.io/openhands/agent-canvas:1.17.0` behind a `compose.yaml` using the
sandboxed Docker option, opened at `http://localhost:8000/canvas`, with only
`~/.openhands` and a `PROJECTS_PATH` directory mounted.

### Security note

The upstream README documents three install options. Two of them — the npm
global install (`npm install -g @openhands/agent-canvas`) and the from-source
`npm run dev` — run the agent server directly on the host, and the README warns
twice, in its own words, that "the agent will have full access to your
filesystem!"

This directory deliberately uses the third option, the Docker sandbox, which
sees only the mounted paths. If you later move to a host install or expose it
beyond localhost, read `docs/SELF_HOSTING.md` upstream first; it covers the
hardening that the quickstart skips.

### Architecture, and which repo owns what

Agent Canvas is the frontend of a four-repository system. The agent itself and
the server API are not in the repo linked above.

| Repository | Owns |
|---|---|
| `OpenHands/OpenHands` | Agent Canvas frontend, backend selection, local-stack orchestration |
| `OpenHands/software-agent-sdk` | Python SDK, Agent Server, the agents, tools, workspaces, canonical server API |
| `OpenHands/typescript-client` | Browser TypeScript client for the Agent Server API |
| `OpenHands/automation` | Automation definitions, scheduling, webhooks, run history, dispatch |

An Agent Server is a REST API running multiple agents on one host/port. Canvas
connects to several and switches between them. The Automation Server is the
piece that runs agents on a schedule or in response to webhooks, with Slack,
GitHub, Linear and Notion integrations.

### Answered, and still open

Two of the earlier open questions are settled. It runs on **devhost**
(192.168.1.154), not here and not serviceStore — always-on, and next to nothing
valuable. The first backend is the **bundled OpenHands agent** driving
`qwen3-coder:30b` on mlbox through the Headroom proxy, which costs nothing per
token. Claude Code over ACP remains a later option.

Still open:

- Whether the Automation Server overlaps enough with the existing Paimon watch
  ingress work to be worth adopting, or duplicates it.
- Which real project to mount first, and what authentication belongs in front of
  the UI before that happens.

### Two things upstream does not tell you

Both cost time on the devhost deployment and apply to any Linux Docker install:

- The container runs as uid 10001. Host directories owned by your own user make
  the agent server abort at startup with `sqlite3.OperationalError: unable to
  open database file`, buried under a long SQLAlchemy traceback. `chown` the
  mounted paths to 10001.
- Canvas ignores `LLM_*` and `OPENAI_*` environment variables. Model
  configuration lives in its own settings store under `~/.openhands`, set
  through the UI or a PATCH to `/api/settings`.

## Links

- Docs: <https://docs.openhands.dev>
- Self-hosting: <https://github.com/OpenHands/OpenHands/blob/main/docs/SELF_HOSTING.md>
