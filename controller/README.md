# Agent fleet controller

The fleet controller running on devhost (192.168.1.154): the scanner, Fleet
Vapula, the credential broker, the Gitea catalog and the worker image.
`deploy.sh` ships it to `~/agent-fleet/controller` on devhost, the same name as
this directory. The running instance, its commands and gotchas are in
[docs/runbook.md](../docs/runbook.md); the design is in
[docs/design.md](../docs/design.md).

## What is here

| Path | Role |
|---|---|
| `agent-fleet-scan.py` | Scanner: claims `agent` issues, launches and reconciles workers (user timer, every 15 min) |
| `agent-fleet-watchdog.py` | Watchdog: renews fleet claims on the beads server and reports scanner and ticket stalls to a Gitea ops issue (user timer, every 5 min) |
| `vapula/`, `vapula-ui/` | Vapula, the UI at devhost:8800; its job API is in `docs/job-api.md` |
| `fleet/launch.py` | The one launch contract the scanner and Vapula share |
| `fleet/opencode_worker.py`, `fleet/claude_worker.py` | OpenCode workers (local and codex tiers) and headless Claude Code workers (claude tier) |
| `fleet/isolation.py` | Hardened worker and networkless verifier containers |
| `fleet/server_stub.py` | Beads server stub writer, shared with `bin/beads-enroll`, `beads-doctor` and `beads-migrate` |
| `broker/` | Credential broker: holds the subscription logins, issues per-worker grants |
| `catalog/` | Read-only Gitea catalog for the search-first skill |
| `search/` | SearXNG behind an MCP server, for worker web search |
| `worker-image/Dockerfile` | `python:3.13-slim-trixie` + Node 22 + `opencode-ai` + `@anthropic-ai/claude-code` |
| `systemd/` | Host units and systemd drop-ins that `deploy.sh` installs |
| `scripts/` | Host scripts that `deploy.sh` installs: the Vapula and beads firewalls, the beads backup |
| `tests/` | The test suite, its fixtures and `conftest.py` |

## Testing and deploying

Tests run from this directory:

```bash
python3 -m unittest discover -q -s tests
python3 -m pytest tests -q -p no:cacheprovider -n auto
```

The parallel pytest command needs `pytest-xdist` from `ci-requirements.txt`.
CI (`.gitea/workflows/ci.yml`) runs the pytest suite here with four workers.
The Vapula UI builds with `npm ci && npm run build` in `vapula-ui/`.

Deploy only after review and tests: `bash controller/deploy.sh`. It ships the
git-tracked modules only, so commit first.

## History

This code began as the staging area for OpenHands Agent Canvas, deployed to
devhost on 2026-09-09, and lived under `OpenHands/devhost/` until 2026-10-13.
Canvas, its compose files and the agent-server integration were retired on
2026-10-04 (PRs #8, #9 and #19); the measurements and decisions from that era
are kept in the runbook and the design document, marked as history.
