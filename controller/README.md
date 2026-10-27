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
| `scripts/` | Host scripts that `deploy.sh` installs or runs: the Vapula and beads firewalls, the beads backup, the fleet Beads seed |
| `tests/` | The test suite, its fixtures and `conftest.py` |

## Testing and deploying

Tests run from this directory:

```bash
python3 -m unittest discover -q -s tests
python3 -m pytest tests -q -p no:cacheprovider -n auto
```

The parallel pytest command needs `pytest-xdist` from `ci-requirements.txt`.
CI (`.gitea/workflows/ci.yml`) runs the pytest suite here with eight workers.
The Vapula UI builds with `npm ci && npm run build` in `vapula-ui/`.

For an API-to-worker check, run the real local-worker test on a host whose Docker
daemon can mount the test's temporary workspace. Set `FLEET_TEST_OPENCODE_IMAGE`
to a built worker image, `FLEET_TEST_OLLAMA_URL` to an accessible local
OpenAI-compatible model endpoint, and `FLEET_TEST_OLLAMA_MODEL` to its model ID;
then run
`python3 -m pytest tests/test_vapula_opencode_runtime.py::OpenCodeRuntimeTests::test_api_quota_checkpoint_restarts_with_real_local_worker -q -p no:cacheprovider`
from this directory. The test submits through Vapula's HTTP handler, launches
an actual OpenCode worker, checks the changed `calc.py`, and checks the
persisted attempt and thread state. It reports a skip when the image or model
endpoint is unset. The regular CI job runs in a container without Docker access,
so it cannot count a skipped run as live-worker proof.

Deploy only after review and tests: `bash controller/deploy.sh`. It ships the
git-tracked modules only, so commit first. It refuses a host whose deploy stamp
(`~/agent-fleet/controller/DEPLOYED.json`) names a commit this checkout lacks,
or a host that has a controller but no stamp. A host nothing has been deployed
to takes `bash controller/deploy.sh --first-install`, which creates the
directories and an empty fleet Beads database (`scripts/fleet-beads-seed.sh`)
as the deploying account.

The host, Gitea, model endpoint, beads server address, Docker bridge address
and optional services come from one install configuration: copy
`install.env.example` to `install.env` here (git ignores it), or point
`FLEET_INSTALL_CONFIG` at a copy. A key set in the deploying shell overrides
the file. `fleet/install_config.py` validates it before anything on the host
changes, `deploy.sh` ships the rendered values to
`~/.config/agent-fleet/install.env`, and every unit loads that file over its
own defaults. On the host, the deploy then checks that the Docker bridge
address is docker0's, and that the beads address belongs to the host. Keys
left out keep devhost's values; `--first-install` requires the file.

After the first deploy, create Vapula's configuration and the Gitea token
files on the host, then start it:

```bash
ssh -t HOST 'cd ~/agent-fleet/controller && python3 -m vapula.bootstrap --start'
```

It prompts for the fleet bot's Gitea token (checked against `GITEA_URL`) and
the owner password, or reads them from `--bot-token-file` and
`--password-file`. Files that already exist are kept; `vapula.passwd` changes
the password later. A first install leaves the scanner and watchdog timers off
until the bot token exists, so a new host never claims issues or posts to the
ops repository before this step; `--start` turns them on with Vapula.

## Browser access

For a new install, set `VAPULA_EXPOSURE=local` and leave
`VAPULA_PUBLIC_ORIGIN=` empty to use the UI on `http://127.0.0.1:8800`
through a local browser or SSH tunnel. Vapula binds loopback in this mode.

For access from other machines, set `VAPULA_EXPOSURE=proxy` and
`VAPULA_PUBLIC_ORIGIN=https://vapula.example.net` in `install.env`, with a
hostname and certificate you control. Run a TLS reverse proxy **on the same
host** and forward only to `127.0.0.1:8800`. For example, a Caddy site block is:

```caddyfile
vapula.example.net {
    reverse_proxy 127.0.0.1:8800 {
        header_up Host {host}
        header_up X-Forwarded-Proto https
    }
}
```

Vapula accepts browser requests in this profile only when `Host` matches
`VAPULA_PUBLIC_ORIGIN` and `X-Forwarded-Proto` is `https`; state-changing
requests with an `Origin` header must name that exact HTTPS origin. Login
cookies have `HttpOnly`, `SameSite=Strict`, and `Secure`. The proxy must
overwrite the forwarded protocol header, and the backend must stay on
loopback so only local processes can send that header. Configure the proxy to
reject unknown hostnames. The bearer-token job API has its own authentication
and is not restricted by the browser origin check.

`legacy-lan` keeps the existing devhost HTTP listener on all interfaces while
it is migrated. It cannot be selected for a first install. Existing installs
should move to `proxy` before exposing the UI outside their trusted LAN.

## History

This code began as the staging area for OpenHands Agent Canvas, deployed to
devhost on 2026-09-09, and lived under `OpenHands/devhost/` until 2026-10-13.
Canvas, its compose files and the agent-server integration were retired on
2026-10-04 (PRs #8, #9 and #19); the measurements and decisions from that era
are kept in the runbook and the design document, marked as history.
