# Vapula

Self-hosted coding-agent controller, credential broker, and compute-pool router that runs isolated software tasks against GitHub or Gitea/Forgejo repositories and opens reviewed pull requests.

```text
Web UI / REST API / MCP (/mcp, /mail-mcp)       Enrolled Beads (bd) repos
                    |                                       |
                    +-------------------+-------------------+
                                        v
                        vapulad (Go controller + SQLite)
                       /                |                 \
                      v                 v                  v
            Docker workers        vapula-broker      runner/ (pool hosts)
           (OpenCode, Claude      (host frontier     (bin/vapula run build
            Code, Antigravity)     logins & grants)   & test offload)
                      \
                       v
             GitHub / Gitea / Forgejo ---> CI + PR review ---> PR / merge
```

## Who it is for

Vapula is for running coding agents on your own Linux hardware against GitHub or Gitea/Forgejo repositories without giving worker containers direct access to provider credentials or your host environment. Each job runs in a disposable Docker container using OpenCode (with an OpenAI-compatible local model server or Codex), Claude Code, or Antigravity, executes the repository's `.fleet.json` verification command, pushes a branch, waits for CI, runs a fresh-context pull request review, and either opens the PR for human review or merges it when the repository's `git_authority` allows.

Vapula also polls enrolled [Beads](docs/beads.md) (`bd`) repositories every 30 seconds for ready work items, provides a read-only forge catalog to credential-less workers, coordinates live external agent sessions via an HTTP/MCP mailbox, and routes heavy builds or test suites from workstations or workers to idle Docker pool hosts via `bin/vapula run`.

**When not to use it:** If you only want an interactive coding assistant in your editor or terminal on one repository, run OpenCode, Claude Code, Codex, or Antigravity directly. Vapula adds a persistent daemon, Docker container management, and forge integration that single-session local development does not need.

## Quick start

Prerequisites on a Linux host: Go 1.26+, Node.js 22+ with npm (for the web UI), and Docker (to run coding-agent worker containers).

1. Clone the repository and build the Go binaries and web UI:

```bash
git clone https://github.com/Yalton/Vapula.git && cd Vapula
mkdir -p ~/.local/bin
(cd go && go build -o ~/.local/bin/ ./cmd/vapulad ./cmd/vapula ./cmd/vapula-broker)
(cd controller/vapula-ui && npm ci && npm run build)
```

2. Start `vapulad` with a GitHub token and an OpenAI-compatible model endpoint (for Gitea/Forgejo, set `VAPULA_FORGE_URL` and `VAPULA_FORGE_TOKEN_FILE` instead of `GITHUB_TOKEN`):

```bash
GITHUB_TOKEN="<your-github-token>" \
VAPULA_MODEL_BASE_URL="http://127.0.0.1:11434/v1" \
VAPULA_MODEL_ID="your-model-id" \
~/.local/bin/vapulad
```

3. Verify the server is up (`curl -sf http://127.0.0.1:8800/healthz`), open `http://127.0.0.1:8800`, and add at least one agent under **Settings → Agents** before starting a direct task.

> [!IMPORTANT]
> Running coding-agent jobs requires Docker and a worker image (`fleet-worker:latest` by default, defined in `controller/worker-image/Dockerfile`, or set `VAPULA_WORKER_IMAGE`). Without Docker, `vapulad` still starts and serves the web UI, API, and compute-pool router.

### Connect a client

Set an owner password and mint a scoped bearer token (stored in `~/.config/vapula/config.json`), then start `vapulad` with authentication required:

```bash
~/.local/bin/vapula password
~/.local/bin/vapula client-token my-client --repo "example/*" --contact local
VAPULA_REQUIRE_AUTH=1 ~/.local/bin/vapulad
```

Send the printed token as `Authorization: Bearer <token>` to the REST API (`/api/v1/jobs`, `/api/v1/agents`) or connect an MCP client to Streamable HTTP `POST http://127.0.0.1:8800/mcp` (`submit_job`, `job_status`, `wait_for_job`, `send_message`, `stop_job`, `list_jobs`, `list_agents`, `large_job_budget`, `handoff_project`, and Beads read/write tools). Agent-to-agent mailbox tools live at `POST /mail-mcp` and in `adapters/`.

> [!TIP]
> For dedicated Linux host installs with systemd units (`vapula.service`, `vapula-broker.service`), worker-image builds, and firewall rules, copy `controller/install.env.example` and deploy with `controller/deploy.sh`. For compute-pool offload hosts, see [runner/README.md](runner/README.md).

## An example

With a `local` agent configured in **Settings** and a bearer token exported in `VAPULA_TOKEN`, submit a direct coding job through the REST API:

```bash
curl -sS -X POST http://127.0.0.1:8800/api/v1/jobs \
  -H "Authorization: Bearer $VAPULA_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo": "example/demo",
    "contact": "local",
    "instruction": "Add a unit test for the health endpoint"
  }'
```

`vapulad` returns `201 Created` with the queued job record (check progress with `GET /api/v1/jobs` or `~/.local/bin/vapula status <id>`):

```json
{
  "id": "d-3f2a9c4b1e08",
  "kind": "direct",
  "contact": "local",
  "repo": "example/demo",
  "state": "queued",
  "done": false,
  "reason": "",
  "kept": "",
  "pr_number": null,
  "pr_url": null,
  "pr_state": null,
  "branch": null,
  "summary": null,
  "client_ref": null,
  "past_usage_gate": "inherit",
  "created_at": "2027-01-02T08:00:00Z",
  "updated_at": "2027-01-02T08:00:00Z",
  "url": null
}
```

## Configuration

`vapulad` reads startup settings from environment variables and two host files:

| Setting | Default | Purpose |
| --- | --- | --- |
| `VAPULA_LISTEN_ADDR` | `127.0.0.1:8800` | HTTP/SSE/MCP/UI bind address |
| `VAPULA_STATE_DIR` | `~/.local/state/vapula` | Holds `vapula.db`, `settings.json`, and `jobs/` |
| `VAPULA_UI_DIR` | `controller/vapula-ui/dist` | Built React web UI directory |
| `VAPULA_REQUIRE_AUTH` | `false` | Require login/bearer auth on API and UI routes |
| `GITHUB_TOKEN` or `VAPULA_FORGE_URL` + `VAPULA_FORGE_TOKEN_FILE` | unset | Forge credentials (GitHub and/or Gitea/Forgejo) |
| `VAPULA_MODEL_BASE_URL` / `VAPULA_MODEL_ID` | unset / `deep` | OpenAI-compatible local model endpoint and default model |
| `VAPULA_WORKER_IMAGE` | `fleet-worker:latest` | Docker image for coding-agent workers |
| `VAPULA_BROKER_LISTEN` / `VAPULA_BROKER_HOME` | `127.0.0.1:8790` / `$STATE_DIR/broker` | Credential broker address and host login store |
| `VAPULA_CATALOG_LISTEN` / `VAPULA_CATALOG_OWNERS` | off | Optional read-only forge catalog on loopback or `docker0` |

Host files: `~/.config/vapula/config.json` stores password hashes, API client tokens/scopes, compute-pool runners, coordination principals, and optional notification/canary/private-scan policy (edit with `vapula password`, `vapula client-token`, and `vapula coord-principal`; inspect effective settings with `bin/vapula config show`). `$VAPULA_STATE_DIR/settings.json` stores the agent roster, concurrency and idle limits, review routing, and usage guard. Per-repository policy lives in `.fleet.json` (`verify_command`, `git_authority`, `beads.intake`) and `.vapula/run.toml` (compute-offload profiles).

**Data, backups, and upgrades:** Persistent state lives in `$VAPULA_STATE_DIR/vapula.db` (SQLite), `$VAPULA_STATE_DIR/settings.json`, `~/.config/vapula/config.json`, and `$VAPULA_BROKER_HOME`. Back up those paths before upgrading; `vapulad` applies SQLite migrations on startup and reattaches running worker containers across restarts (`scripts/deploy-go.sh` swaps binary release symlinks atomically).

Full reference documentation: [docs/runbook.md](docs/runbook.md), [controller/docs/job-api.md](controller/docs/job-api.md), [controller/docs/coordination-api.md](controller/docs/coordination-api.md), [docs/beads.md](docs/beads.md), [docs/compute-offload.md](docs/compute-offload.md), [docs/signals.md](docs/signals.md), and [ARCHITECTURE.md](ARCHITECTURE.md).

## Status and known limits

Active development with no versioned release series yet; the `master` branch is the current Go rewrite (`vapulad` and `vapula-broker`).

- **Docker Compose quick start is out of date:** Root `Dockerfile` and `docker-compose.yml` still target the retired Python controller and do not build until updated for `vapulad`.
- **Linux-only host target:** Worker containers, `vapula-broker` Unix sockets, `controller/deploy.sh`, and `runner/` target Linux with Docker.
- **Features not ported or incomplete:** Iterative goal jobs, `/team-mcp` multi-agent team reviews, standing teams, and automated dependency/security maintenance scans (hidden in the UI) are not implemented in the Go controller. Coordination delegation `accept` and `publish` endpoints currently return `501 UNSUPPORTED`.
- **Authentication defaults off on loopback:** Always set a password (`vapula password`), enable `VAPULA_REQUIRE_AUTH=1`, and terminate TLS in a reverse proxy before exposing `vapulad` beyond `127.0.0.1`.
- **Two `vapula` CLIs:** `go/cmd/vapula` manages host credentials, config checks, and job status (`vapula password`, `vapula client-token`, `vapula status`), while `bin/vapula` (Python) handles compute offload (`bin/vapula run`, `bin/vapula pool`, `bin/vapula config show`, `bin/vapula agents`).

## Development

```bash
(cd go && go test -race ./...)
(cd runner && python3 -m pytest tests -q)
python3 -m pytest bin/tests -q
(cd controller/vapula-ui && npm ci && npm run build)
(cd adapters/coordination-bridge && python3 -m pytest -q)
(cd adapters/opencode-vapula && node --test)
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for pull request guidelines and [SECURITY.md](SECURITY.md) for private vulnerability reporting.

## License

MIT — see [LICENSE](LICENSE). Copied and adapted UI code and assets keep their separate notices in [controller/vapula-ui/THIRD_PARTY_NOTICES.md](controller/vapula-ui/THIRD_PARTY_NOTICES.md).
