# Vapula

Vapula is a self-hosted system for assigning software work to coding agents
and watching it through review. It combines a messaging-style web app, a
scheduled repository fleet, and a job API. A task can go to one named agent
or to a team with a lead, builders, and reviewers. The controller handles
scheduling, isolated execution, verification, and pull requests; the agents
do the coding.

The controller and web app run on one Linux host next to your own Gitea.
Local agents use an OpenAI-compatible model server you provide; frontier
agents use Claude, ChatGPT, Antigravity, or custom CLI subscriptions through
a credential broker or CLI provider registry.

## Screenshots

| Agent workspace & conversations | Team job task map |
| --- | --- |
| ![Agent conversations](docs/screenshots/agent-chat.png) | ![Team job task map](docs/screenshots/team-job.png) |

| Inbox (waiting & stalled items) | Fleet & agent settings |
| --- | --- |
| ![Inbox](docs/screenshots/inbox.png) | ![Fleet settings](docs/screenshots/settings.png) |

## Quick start (Docker Compose — 3 steps, no `sudo`)

All you need is Docker with Compose v2. No passwordless `sudo`, no Debian-only
prerequisites, and no host Node/Python/Beads setup required.

1. **Clone and create `.env`**:
   ```bash
   git clone <this-repo-url> Vapula && cd Vapula
   cp .env.example .env
   ```
2. **Edit `.env`** with your UI password (`VAPULA_PASSWORD`), model server URL
   (`FLEET_OPENCODE_BASE_URL`), and **either** a GitHub token or Gitea credentials:
   - **GitHub:** set `GITHUB_TOKEN=<your-personal-or-fine-grained-token>` (no Gitea needed).
   - **Existing Gitea:** set `GITEA_URL` and `GITEA_TOKEN`.
   - **Optional bundled Gitea:** start the optional Gitea service and run the setup script:
     ```bash
     docker compose --profile gitea up -d gitea
     ./scripts/setup-gitea.sh
     ```
3. **Start Vapula**:
   ```bash
   docker compose up -d
   ```
   Open **http://localhost:8800** and sign in with `VAPULA_PASSWORD`.

> **Advanced (bare-metal Debian 12 + systemd):** For dedicated multi-host or
> systemd-managed deployments with `deploy.sh`, see the
> [controller installation guide](controller/README.md#install-from-a-public-clone).

## A typical task

In the Vapula UI, choose an agent, a writable Gitea repository, and an
instruction. The task becomes a thread where you can follow the agent's work,
send a follow-up, or stop it. The worker runs in a disposable container with
a checkout of that repository. When it produces a change, the controller
checks it and records its branch and pull request in the thread. The same
flow is available through the HTTP job API and MCP server.

For larger work, create a **team job**. A lead breaks the instruction into
pieces, builders work on them, piece reviewers check the changes, and a final
reviewer checks the combined result. Team members can message each other
within their job; the owner can address a specific member from the thread.
Teams can work across several repositories and can use ordered epics. A named
standing team reuses its roster and receives a bounded summary of earlier
successful jobs.

## How work enters Vapula

| Entry point | What it does |
| --- | --- |
| Web app | Start direct or team jobs, view agent conversations and team progress, steer jobs, and manage agents and fleet settings. |
| [Job API and MCP](controller/docs/job-api.md) | Let another service or coding assistant submit, follow, message, and stop jobs with a scoped client token. The Streamable HTTP MCP endpoint is `POST /mcp` on Vapula's port; it exposes tools such as `submit_job`, `job_status`, `wait_for_job`, and `list_agents`. |
| Repository scanner | Finds trusted Gitea issues marked `agent`, projects them into the fleet's Beads queue, claims ready work, and launches ticket workers. |
| Shared Beads (optional) | For repositories explicitly enrolled with the Beads server, the scanner can also claim ready beads directly. Labels can hand work to a named agent or standing team. Enrollment is per repository; Vapula does not enroll every repository automatically. |

The shared Beads server is optional; without it the scanner keeps its own
local queue. When installed, it lets an enrolled repository's work be seen
from a workstation and by the fleet. A team can receive loose beads as well as an
epic whose children have dependencies; it does not require every task to fit
one rigid team plan.

There is also a separate, worker-only `POST /team-mcp` endpoint. It gives a
running team member `send_to_agent`, `read_inbox`, and `list_team` tools for
messages inside that job. It is distinct from the client-facing `/mcp` job API.

## Agents, teams, and the fleet

Agents are named contacts with their own engine, model, and allowed modes
(`direct` tasks, `tickets`, or both). The Settings page controls agents, the
default team roster, worker limits, and the local model endpoint. Supported
engines include OpenCode with a local or Codex model, Claude Code with a Claude
model, and an automatic frontier choice with an optional local fallback.

The scanner is the deterministic scheduler: it discovers, claims, launches,
reconciles, and retries work. Beads supplies a durable, dependency-aware queue
and shared task state for enrolled repositories. Gitea remains the place for
human-facing issues, code, CI, and pull requests. Team pieces merge into an
integration branch after their checks and reviews; the resulting pull request
to the repository's default branch is left for a human to review and merge.

Repository maintenance is opt-in. For enrolled forks, the fleet can discover
dependency and security advisories and schedule bounded upkeep work. Its
policy lives in the repository's `.fleet.json`; the UI proposes enrollment or
disabling through a pull request so the owner can review the change.

Workers use disposable containers and share a launch contract. The credential
broker keeps subscription logins off workers. Vapula stores conversations and
team progress for inspection and recovery after a controller restart.

## Repository guide

| Path | Purpose |
| --- | --- |
| [controller/](controller/) | Scanner, Vapula server and UI, team engine, workers, broker, deployment units, and tests. |
| [controller/docs/job-api.md](controller/docs/job-api.md) | HTTP and MCP job API, tokens, team jobs, and client setup. |
| [docs/runbook.md](docs/runbook.md) | Operating an install: running services, routine commands, tokens, holds, and team jobs. |
| [docs/design.md](docs/design.md) | Fleet scheduling and trust boundaries. |
| [docs/beads.md](docs/beads.md) | Beads queue and memory, the shared server, enrollment, and agent and team handoff. |
| [bin/](bin/) | Workstation commands, including Beads enrollment and fleet handoff. |

## License and community

Vapula is available under the [MIT License](LICENSE). See
[CONTRIBUTING.md](CONTRIBUTING.md) for changes and
[SECURITY.md](SECURITY.md) for private vulnerability reports. Copied and
adapted code and assets keep their separate
[third-party notices](controller/vapula-ui/THIRD_PARTY_NOTICES.md).
The four bundled agent portraits in `controller/vapula-ui/public/avatars/`
are included under the project license with the owner's confirmed permission.
