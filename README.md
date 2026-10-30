# Vapula

Vapula is a self-hosted system for assigning software work to coding agents
and watching it through review. It combines a messaging-style web app, a
scheduled repository fleet, and a job API. A task can go to one named agent
or to a team with a lead, builders, and reviewers. The controller handles
scheduling, isolated execution, verification, and pull requests; the agents
do the coding.

The reference controller and web app run on devhost. Its local agents use a
model server on llmhost; frontier agents use Claude or ChatGPT subscriptions
through a credential broker. A new installation can use its own Gitea and
model services. Vapula started as an OpenHands experiment, but OpenHands Agent
Canvas and its agent server were retired in October 2026.

## Install from a clone

The [controller installation guide](controller/README.md#install-from-a-public-clone)
starts with a clean Debian 12 amd64 host, your own Gitea (1.20 or newer), and
an OpenAI-compatible model server that worker containers can reach. You also
need Docker, `uv`, Beads `bd` 1.3 or newer on the host, Node.js 22.12 or newer
on the machine you deploy from, and passwordless `sudo` for the host account;
the guide lists each one and the exact sudo commands. It then covers the
network, `install.env`, first deploy, setting up the Gitea bot with
`python3 -m vapula.bootstrap`, a local job and scanner smoke test, upgrades,
backups, and troubleshooting. Choose a loopback-only UI or an HTTPS reverse
proxy; the existing devhost LAN profile is for upgrades only. Frontier
subscriptions and the shared Beads server are optional and described
separately.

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
| [docs/runbook.md](docs/runbook.md) | Running services, deployment, and operational commands; it also preserves older experiment notes. |
| [docs/design.md](docs/design.md) | Fleet scheduling and trust boundaries. |
| [docs/beads.md](docs/beads.md) | Beads enrollment, shared queue, agent and team handoff. Its earlier evaluation is historical. |
| [bin/](bin/) | Workstation commands, including Beads enrollment and fleet handoff. |

The controller began as an OpenHands deployment. Historical model and context
experiments remain in [the runbook](docs/runbook.md); they describe measurements, not today's
agent roster or system architecture.

## License and community

Vapula is available under the [MIT License](LICENSE). See
[CONTRIBUTING.md](CONTRIBUTING.md) for changes and
[SECURITY.md](SECURITY.md) for private vulnerability reports. Copied and
adapted UI code and assets keep their separate
[third-party notices](controller/vapula-ui/THIRD_PARTY_NOTICES.md).
The four bundled agent portraits in `controller/vapula-ui/public/avatars/`
are included under the project license with the owner's confirmed permission.
