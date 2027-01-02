# Vapula

Vapula is a self-hosted system for assigning software work to coding agents,
coordinating live sessions, maintaining repositories, and offloading heavy
builds and tests. It combines a messaging-style web app, a scheduled repository
fleet, a multi-agent team orchestrator, a compute-pool runner, an agent
coordination hub, and an HTTP/MCP job API.

The controller and web app run on one Linux host (via Docker Compose or
bare-metal systemd) alongside **GitHub** or your own **Gitea / Forgejo**
instance. Local agents use an OpenAI-compatible model server you provide;
frontier agents use Claude, OpenAI Codex, Antigravity, or custom CLI-spawnable
providers through a credential broker or provider registry.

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

## Features

### Direct tasks & goal jobs
- **Direct tasks:** Pick an agent, a writable GitHub or Gitea repository, and an
  instruction. Each task becomes a thread where you can follow live progress,
  send follow-ups, or stop it. Workers run in disposable Docker containers; when
  a change passes verification, the controller records the branch and pull
  request in the thread.
- **Goal jobs:** Run an iterative loop on one branch until a `stop_command`
  passes or a `metric_command` hits a target (`min`/`max`). Supports `keep: all`
  or `keep: best`, iteration/time/token caps, and automatic stuck detection.

### Projects & multi-agent teams
- **Team jobs:** For larger work, a lead breaks the instruction into pieces,
  builders implement them, piece reviewers check each piece, and a final
  reviewer checks the combined integration branch. Team members message each
  other via `/team-mcp` (`send_to_agent`, `read_inbox`, `list_team`), and the
  owner can steer individual members. Teams support multiple repositories,
  ordered epics, and named standing teams that retain a bounded summary of
  earlier successful runs. The final pull request to the default branch is left
  for a human to review and merge.
- **Unified Projects view:** Track both team jobs and shared-Beads project runs
  in one place — including live epic dependency graphs, PR/CI status, owner-wait
  indicators, and per-project weekly usage budgets with daily pacing.

### Maintained repositories (opt-in security & upkeep)
- **Dedicated UI & PR-gated enrollment:** The **Maintained repos** view lets you
  enroll, inspect, or remove repositories. Maintenance policy lives in a
  protected default-branch `.fleet.json`; the UI proposes enrollment or removal
  as a pull request so the owner reviews and merges the change before anything
  activates.
- **Security advisory scanning:** For enrolled **Go** and **Python**
  repositories (with a protected default branch and Actions workflows), the
  scanner periodically checks OSV, GitHub advisories, and `govulncheck`
  reachability on a configurable `daily` or `weekly` schedule.
- **Periodic upkeep scanning:** On a configurable `weekly` or `monthly`
  schedule, deterministic producers check for end-of-support / EOL dependencies,
  abandoned packages, missing lockfiles, and host-breakage / live-check
  scenarios.
- **Bounded, reviewable intake:** New issues are deduplicated and capped by
  `max_new_issues`. Upkeep workers open PRs with explanations and regression
  checks; findings that require human judgment are filed with the
  `maintenance-decision` label and never auto-dispatched.

### Inbox & owner approvals
- **One triage queue:** The **Inbox** surfaces threads waiting on your reply,
  stalled runs (dismissible, with automatic 7-day expiry), and batched
  questions/approvals queued by running or connected agent sessions via
  `ask_owner`.
- **Blocked jobs go to who can act first:** a job blocked for a missing token,
  host or repository goes to an agent as a bead, and one another program sent
  through the job API goes back to that program; only approvals and stops no
  one else can take reach the Inbox ([docs/signals.md](docs/signals.md)).

### Connected agents & coordination
- **Live session roster:** The **Connected agents** view displays active
  workstation and remote coding sessions (OpenCode, Claude Code, Antigravity,
  etc.) reporting heartbeats through the
  [Coordination API](controller/docs/coordination-api.md), along with each
  repository's ready and in-progress Beads.
- **Agent mailbox & handoffs:** The `adapters/coordination-bridge` MCP server
  and `adapters/opencode-vapula` plugin provide Ed25519-signed agent-to-agent
  mail, owner approval prompts, presence hooks, and gated Bead delegation
  handoffs between sessions.

### Compute offload & pool runner
- **Offload heavy commands:** Run full test suites, builds, or multi-core jobs
  on idle Docker-capable pool hosts from your workstation or fleet workers with
  `bin/vapula run --wait 1800 -- <command>`.
- **Per-repo configuration & warm pools:** Repositories declare images,
  requirements, memory limits, environment variables, and timeouts in
  `.vapula/run.toml`. The [compute-pool runner](runner/README.md) manages warm
  container slots, shared caches, core allocation, and cleanup.

### Agents, credential broker & safety
- **Flexible agent roster:** Configure named agents in Settings with their own
  engine, model, and allowed modes (`direct`, `tickets`, or both). Supports
  OpenCode (local OpenAI-compatible servers or Codex), Claude Code, Antigravity
  (auto-detected via `agy models`), a pluggable CLI-spawnable frontier provider
  registry, and automatic frontier routing with optional local fallback.
- **Credential broker & usage gating:** Frontier subscription logins stay on the
  host inside the credential broker — never inside worker containers. The broker
  meters usage, enforces usage gates, answers whether background work may start,
  and injects a one-time 85% token-budget wrap-up warning before hard limits.
- **Verification & quality controls:** Disposable container isolation,
  fresh-context **publication review** (with risk ratings on PRs), optional
  Sysbox **live-check** sandboxing, a read-only **module catalog** so
  credential-less workers can search reusable repos, remote MCP forwarding, and
  automated review-theme mining and track-record tracking.

## How work enters Vapula

| Entry point | What it does |
| --- | --- |
| Web app | Start direct, goal, or team jobs; monitor Projects, Maintained repos, Inbox, and Connected agents; steer runs and manage fleet settings. |
| [Job API & MCP](controller/docs/job-api.md) | Submit, follow, message, and stop jobs with a bearer token. The Streamable HTTP MCP endpoint is `POST /mcp` (`submit_job`, `job_status`, `send_message`, `stop_job`, `list_jobs`, `handoff_project`); the vapula-mail tools are at `POST /mail-mcp`. |
| Repository scanner | Polls trusted issues marked `agent` and enrolled maintenance repos, projects work into the Beads queue, claims ready work, and launches isolated workers. |
| [Shared Beads](docs/beads.md) (optional) | For explicitly enrolled repositories, the scanner claims ready Beads directly; labels can route work to a named agent or standing team. Without the shared server, the scanner keeps its own local queue. |
| [Coordination API](controller/docs/coordination-api.md) | Registers external/workstation agent sessions, relays agent-to-agent mail and owner questions, and coordinates gated Bead delegation. |
| [Compute offload](docs/compute-offload.md) | `bin/vapula run` ships a repository snapshot to an idle pool runner and streams container output back. |

There is also a separate, worker-only `POST /team-mcp` endpoint that gives
running team members `send_to_agent`, `read_inbox`, and `list_team` tools inside
their job. It is distinct from the client-facing `/mcp` job API.

## Repository guide

| Path | Purpose |
| --- | --- |
| [controller/](controller/) | Fleet scanner, Vapula server and web UI, team engine, repository maintenance, worker harnesses, credential broker, module catalog, evals, systemd units, and tests. |
| [runner/](runner/) | Compute-pool runner daemon (`vapula_runner`), warm container pools, runner images, and host installer ([runner/README.md](runner/README.md)). |
| [adapters/](adapters/) | Workstation and harness integrations: `coordination-bridge` (mailbox MCP & hooks) and `opencode-vapula` (OpenCode plugin). |
| [bin/](bin/) | Workstation CLIs: `vapula` (compute offload), `beads-enroll` / `beads-init` / `beads-doctor` / `beads-migrate` / `beads-enroll-repos`, `fleet-handoff`, `install-presence-hook`, and `sync-fleet-skills`. |
| [architecture/](architecture/) | LikeC4 architecture maps for the controller, fleet scanner, runner, adapters, and web UI. |
| [controller/docs/job-api.md](controller/docs/job-api.md) | The jobs MCP (`POST /mcp`), its bearer tokens, and the compute pool routes. |
| [controller/docs/coordination-api.md](controller/docs/coordination-api.md) | Live session registration, heartbeats, mailbox, owner approvals, and delegation handoffs. |
| [controller/docs/remote-mcps.md](controller/docs/remote-mcps.md) | Configuring remote MCP servers for fleet workers. |
| [docs/runbook.md](docs/runbook.md) | Operating an install: running services, routine commands, tokens, holds, team jobs, compute pool, and Sysbox live checks. |
| [docs/design.md](docs/design.md) | Fleet scheduling, publication review, track record, goal jobs, and trust boundaries. |
| [docs/beads.md](docs/beads.md) | Beads queue and repository memory, shared server, enrollment, and agent/team handoff. |
| [docs/compute-offload.md](docs/compute-offload.md) | Compute-pool architecture, `vapula run`, `.vapula/run.toml`, and trust model. |

## License and community

Vapula is available under the [MIT License](LICENSE). See
[CONTRIBUTING.md](CONTRIBUTING.md) for changes and
[SECURITY.md](SECURITY.md) for private vulnerability reports. Copied and
adapted code and assets keep their separate
[third-party notices](controller/vapula-ui/THIRD_PARTY_NOTICES.md).
The four bundled agent portraits in `controller/vapula-ui/public/avatars/`
are included under the project license with the owner's confirmed permission.
