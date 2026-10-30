# Agent fleet controller

This directory contains the scanner, Vapula UI/API, credential broker, worker
image, and their deployment scripts. `deploy.sh` ships them to
`~/agent-fleet/controller` on the configured host. The existing devhost
installation and its operational history are in
[docs/runbook.md](../docs/runbook.md); the design is in
[docs/design.md](../docs/design.md).

## What is here

| Path | Role |
|---|---|
| `agent-fleet-scan.py` | Scanner: claims `agent` issues, launches and reconciles workers (user timer, every 15 min) |
| `agent-fleet-watchdog.py` | Watchdog: renews fleet claims on the beads server and reports scanner and ticket stalls to a Gitea ops issue (user timer, every 5 min) |
| `vapula/`, `vapula-ui/` | Vapula UI and API on port 8800; its job API is in `docs/job-api.md` |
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

## Install from a public clone

This path targets a **dedicated Debian 12 amd64 host** with systemd and Docker.
That combination has been exercised on a clean host. The deploy script uses
`apt` and an amd64 Sysbox package for live-check sandboxes; other operating
systems and architectures are not established install targets. Use a separate
Gitea repository for the first job. The host runs the UI, scanner, broker,
worker containers, and a local Beads queue. The model server and Gitea may run
elsewhere.

### 1. Prepare the accounts, network, and tools

- On the **deploying machine**, install Git, SSH, Python 3, Node.js **22.12 or
  newer** with npm, tar, and `sha256sum`. Clone this repository and use a clean, committed checkout;
  `deploy.sh` refuses uncommitted controller changes and ships only tracked
  files. The deploying account must be able to SSH into the host without an
  interactive prompt.
- On the **host**, install Docker with the Compose v2 plugin, Python 3, Git,
  curl, jq, `uv`, and Beads `bd` **1.3.0 or newer** at `~/.local/bin/bd`.
  The host account must run Docker, systemd user units, and the deploy's `sudo`
  commands without an interactive password. Arrange `sudo -n` for the
  installed `vapula-firewall` and `beads-firewall` commands at service start;
  review `deploy.sh` and your sudo policy before granting it access. Enable
  systemd lingering for that account so user units start after reboot. Keep
  space for the worker image and at least 5 GiB free under Docker's data root
  for Sysbox installation and live checks.
- Make the host's `docker0` IPv4 address available to the host's broker,
  catalog, search MCP, and worker listener. The installer creates an isolated
  `fleet-workers` bridge and verifies that its containers cannot reach the UI
  port. Permit outbound access to Gitea, the model endpoint, the public
  Eyesol8 source and container/package registries. Do not expose ports 8790,
  8791, 8792, or 8801 to the LAN. In the `local` profile, UI port 8800 binds
  loopback; for remote browser access use the [HTTPS proxy profile](#browser-access).
- In Gitea, create a dedicated bot account with a token that has the scopes
  `read:user`, `write:issue`, `write:repository` and `write:organization`, and
  give it write access only to a **scratch repository** and the operations
  repository for the watchdog (`FLEET_OPS_REPO`); `write:organization` lets
  Vapula create repositories in its organization. Bootstrap can do this for
  you with a site administrator's token; see step 3.
  Set up a local model endpoint that speaks the OpenAI-compatible `/v1` API
  and is reachable from worker containers. The bot token is checked during
  bootstrap; it does not go in `install.env` or worker containers.

The basic installation needs neither Headroom nor a subscription login.
Sysbox is needed for live-check sandboxes; `deploy.sh` installs its pinned
package when possible and reports if it had to skip it. A skipped install does
not prove the live-check path is ready. Shared Beads **server** enrollment is
optional; the scanner still needs the local `bd` CLI and its seeded queue.
Clone the published repository URL into a directory named `vapula`, then run
the following deploy-machine commands from that clone; the host commands are
marked separately below.

### 2. Choose an access profile and fill the install configuration

Copy [install.env.example](install.env.example) to
`~/.config/agent-fleet/deploy.env` on the deploying machine (mode 0600 is
fine; it holds no secrets). `deploy.sh` reads the first of these that applies:

1. the file `FLEET_INSTALL_CONFIG` names, when it is set (every key must then be present);
2. `controller/install.env` in the checkout being deployed, when it exists (ignored by Git);
3. `~/.config/agent-fleet/deploy.env`, the operator's own file, which every
   clone and fresh worktree finds without a copy.

`python3 -m fleet.install_config path` (from `controller/`) prints the file it
would use. `FLEET_HOST`, `FLEET_EYESOL8_REPO` and `FLEET_SKILLS_REPO` set in the
deploying shell override that file; no other variable does.

Nothing in the code describes a particular installation. The keys marked
**required** in the example (host, Gitea URL, owner names, operations
repository, Beads backup URL, model URL and model ID, Beads server address)
have no default: `deploy.sh` refuses to run, naming each missing key and the
file it read. `BEADS_SERVER_HOST` should be this host's LAN address even if the
optional server is not enabled yet. The backup Git URL currently needs a valid
value or local absolute path even without a server; the backup timer starts
only if the server is installed. The other keys have neutral defaults: the
Docker bridge `172.17.0.1`, `local` exposure, the public Eyesol8 source, and
empty (off) skills, search, broker upstream and Beelze tunnel. For
`--first-install`, keep every line of the example, empty or not.

| Profile | Configuration | Browser URL |
| --- | --- | --- |
| Local smoke or SSH tunnel | `VAPULA_EXPOSURE=local`, `VAPULA_PUBLIC_ORIGIN=` | `http://127.0.0.1:8800` on the host, or forwarded through SSH |
| Remote browser | `VAPULA_EXPOSURE=proxy`, `VAPULA_PUBLIC_ORIGIN=https://your-hostname` | That HTTPS origin, through a same-host TLS proxy |

The `legacy-lan` profile preserves older installations and is rejected on a
first install. Never use it as a new public profile. Config values are plain
`KEY=VALUE` with no quotes, whitespace, shell syntax, or secrets. Validate the
file on the deploying machine before touching the host:

```bash
cd controller
python3 -m fleet.install_config render ~/.config/agent-fleet/deploy.env --required --first-install
cd ..
```

The output is the non-secret environment the host units will read. Check its
addresses and `VAPULA_HOST` (`127.0.0.1` in both new profiles). The deploy
checks that `FLEET_DOCKER_HOST_IP` is actually `docker0` on the host before it
replaces the live configuration.

### 3. Deploy and bootstrap

From the clone's root on the deploying machine, with SSH and noninteractive
sudo working on the host:

```bash
bash controller/deploy.sh --first-install
```

The first deploy seeds an empty fleet Beads queue, builds and smoke-tests the
worker image, installs units and firewall rules, and leaves Vapula and the
scanner/watchdog timers off until credentials exist. It exits nonzero on a
failed required step. On the host, run bootstrap as the deploying account. If the Gitea bot
account does not exist yet, create it first:

```bash
cd ~/agent-fleet/controller
python3 -m vapula.bootstrap bot --bot fleet-bot --repo OWNER/SCRATCH \
    --admin-token-file ~/gitea-admin-token
python3 -m vapula.bootstrap --repo OWNER/SCRATCH --start
```

`bootstrap bot` needs a site administrator's token (scopes `write:admin`,
`write:repository`, `read:user`) in a file only you can read (mode 0600). It
creates the bot user with a random password that is never shown or stored,
makes the bot's token with exactly the scopes above, writes it to
`~/.config/agent-fleet/gitea-token` (mode 0600), and gives the bot Write on
each `--repo` and on `FLEET_OPS_REPO`. Running it again changes nothing. It
will not overwrite a token file that holds another token unless you pass
`--replace`; for a bot account that already exists it needs
`--reset-password`, because Gitea makes a token only with the user's
password. Without an administrator token it prints the same steps for the
Gitea web pages, with your URLs filled in, and exits nonzero. Delete the
administrator token file afterwards. For repositories you create later, the
scanner can add the bot itself when an owner token is present (see "Creating
the owner token" in `docs/runbook.md`).

Bootstrap prompts for the bot token and an owner password of at least eight
characters. In automation, pass `--bot-token-file` and `--password-file`
pointing to private files; do not put secret values on command lines. A new
bot token is checked first: bootstrap probes Gitea for each scope above
without changing anything, and checks that every `--repo` and
`FLEET_OPS_REPO` exist and that the bot can push to them. It names each
missing scope or repository and the Gitea page that fixes it, and exits
nonzero before writing or starting anything. With `--vapula-token-file`, the
bot token does not need `write:organization`. It
creates `~/.config/vapula/config.json`, the two Gitea token files, and state
directories without replacing existing files, enables Vapula and the
scanner/watchdog timers, and waits for the UI to answer. Use `--repo` for each
repository that should appear in the first owner UI. **Before `--start`,**
limit the bot's Gitea access to the scratch and operations repositories: the
scanner may claim any ready `agent` issue the bot can see once its timer runs.
If you need to inspect the UI before enabling fleet intake, run bootstrap
without `--start`, then start only `vapula.service`; enable the two timers
later when the bot's repository access is ready.

### 4. Prove one local job and scanner intake

On the host, `systemctl --user status vapula fleet-broker` should show both
services active, and `systemctl --user list-timers` should show the scanner
and watchdog when enabled. Open the URL for the chosen profile and sign in.
The Settings page should show a local OpenCode contact initially seeded with
the endpoint and model from `install.env`. After bootstrap, change the endpoint
on its Fleet tab and the model on its Agents tab for new jobs. The host also
needs network access to that endpoint from `fleet-workers`. Change the install
settings on the Other configuration tab and redeploy when the service defaults
need to change too.

Prepare a small scratch Gitea repository that the bot can write. Give it a
passing test, a `.gitignore` for generated files, and a working CI check.
If it uses an `integration` branch, start it at the same commit as the default
branch. A repository with zero discovered tests may fail controller
verification before a PR is opened. In the UI, give the local contact this
representative task against the scratch repository:

> Add `smoke.txt` at the repository root containing `Vapula smoke OK` followed
> by a newline. Run the existing tests. Keep the change to that file.

The expected path is a new thread, a real worker container, a passing test
result, and a branch and PR link in the thread. Inspect the PR diff for just
`smoke.txt`, and wait for the scratch repository's CI status. The clean-host
smoke previously proved this path with a repository that already had one
passing test; without CI the controller can open the PR but leaves it
`awaiting-ci`.

For scanner intake, create a separate scratch issue marked `agent` **by a
trusted labeler** after the repository defines that label. The bot always
qualifies; for a personal repository, its owner does too. An organization
repository has no default human labeler, so list another login under
`fleet.trusted_labelers` or that repository under
`fleet.repo_trusted_labelers` in the host's
`~/.config/agent-fleet/fleet-settings.json` before that person applies the
label. The next scan timer
pass should claim it, launch a worker, and report its result in the scan
journal and issue/PR. The timer runs every 15 minutes; on the host, an
operator can start `agent-fleet-scan.service` once to test immediately. Check
`journalctl --user -u agent-fleet-scan.service -n 100 --no-pager` and the
issue timeline. Do not use a production issue for this smoke.

### Where to change settings after bootstrap

The Settings page edits agent identities, engines and models, the default team,
the direct worker limit, usage threshold, local endpoint and scanner trust rules. Vapula validates
these changes and saves them in
`~/.config/agent-fleet/fleet-settings.json`; later worker launches and capacity
decisions use them without a restart, including within an existing team job.
Already launched worker attempts keep their launch configuration. The Other
configuration tab also edits host and owner settings, and reports when a deploy
or restart is still needed.

| Setting | Source of truth after bootstrap | Apply step |
| --- | --- | --- |
| Agents, models, default team, direct worker limit, usage threshold, local endpoint | Settings page → `fleet-settings.json` | Save in UI; later worker launches and capacity decisions use the new values. |
| Scanner `trusted_labelers`, `repo_trusted_labelers`, `bot_grant_skip` | Settings page → `fleet-settings.json` under `fleet` | Save in the Other configuration tab; the next scanner run reads the new rules. `bot_grant_skip` lists the `owner/name` repositories the scan never grants the bot write access on; it defaults to none. |
| Deploy destination (`FLEET_HOST`) | `~/.config/agent-fleet/deploy.env` (or `controller/install.env`, or `FLEET_INSTALL_CONFIG`) on the deploying machine | Choose the target when running `controller/deploy.sh`; the running host cannot change its own deploy destination. |
| Gitea URL, catalog/ops repositories, broker upstream, model service defaults, search, Beads host/backup, skills, Eyesol8, Beelze, Docker bridge and browser exposure/origin | Settings page → `~/.config/agent-fleet/install.env.pending` on the host after the first UI save | Save in Other configuration, then run the guarded `controller/deploy.sh` and verify affected services. A marker makes later deploys read the UI-managed host values, so an older deploy-machine file cannot silently replace them. |
| Repository list, new-repository owner, API client policy, coordination, team job limits, MCP origins and `public_url` | Settings page → `~/.config/vapula/config.json` on the host | Save in Other configuration, then restart `vapula.service`; the page shows pending restart until that happens. |
| Owner password | Settings page → `password_scrypt` in `config.json` | Rotate under Credentials, then restart `vapula.service`. |
| Job API and coordination tokens, callback signing secrets | Settings page → entries in `config.json`; new values are shown once | Create or rotate under Credentials, then restart `vapula.service`. |
| Fleet scanner and watchdog Gitea token | Settings page → `~/.config/agent-fleet/gitea-token` (private file) | Rotate under Credentials, then restart affected services. |
| Vapula Gitea token | Settings page → `~/.config/vapula/gitea-token` (private file) | Rotate under Credentials, then restart `vapula.service`. Bootstrap may use a separate token; rotate each identity independently. |

`contacts` and `max_direct_workers` in `config.json` are bootstrap inputs only;
once `fleet-settings.json` exists, use the UI. `FLEET_OPENCODE_BASE_URL` and
`FLEET_OPENCODE_MODEL` seed the first fleet settings file; later host edits do
not replace UI-saved agent settings. Credential controls require the HTTPS proxy
profile or loopback-only browser mode; the existing LAN HTTP profile refuses
secret changes. Tokens are never put in `install.env` or returned by a settings
read. A save of host values changes the file before the guarded deploy applies
it, and a save of owner policy changes `config.json` before restart; inspect
the pending status on the page rather than assuming it is live.

### Client tools

The tools that run on a user's own machine (the presence hooks, `bridge.py`,
the mail MCP server, the OpenCode plugin, `bin/vapula`, `bin/fleet-handoff`,
the `bin/beads-*` scripts and `bin/sync-fleet-skills`) never read
`install.env`. Give them the Vapula URL, Gitea host, owner and Beads server
host in their environment or in `~/.config/vapula/client.env`; see
[Client settings](../adapters/coordination-bridge/README.md#client-settings)
for the keys and an example file. Without them they fall back to
`http://127.0.0.1:8800` and detect no owner repository.

### Optional services and profiles

| Capability | Basic install | How to add it and verify |
| --- | --- | --- |
| HTTPS browser access | Local profile binds loopback | Set the proxy profile and follow [Browser access](#browser-access); verify a login cookie has `Secure` and the direct backend is unreachable from the LAN. |
| Frontier Claude/Codex via Headroom | Not needed for local jobs | Configure the broker upstream and provider login on the host; [runbook](../docs/runbook.md#agent-backends) covers the existing deployment. Verify a frontier job through the broker before using it for real work. |
| Worker web search | Off when `FLEET_SEARXNG_URL=` | Point it at a reachable SearXNG service; deploy starts the search MCP and writes `search.env` only after it responds. Verify `search: up` in deploy output. |
| GUI tools | Eyesol8 is included in the worker image | Use a job that needs display tools; the image smoke proves Eyesol8 imports, while an actual display task proves the external GUI path. |
| Shared repository Beads | Scanner's local queue only | Install the separate Dolt server and credentials, then enroll selected repositories as in [docs/beads.md](../docs/beads.md). Check the server unit and an enrolled test bead. |
| Shared fleet skills and Beelze tunnel | Off when their config values are empty | Configure a skills Git repository or follow [remote MCP setup](docs/remote-mcps.md); confirm the checkout or tunnel unit before relying on them. |

### Upgrade, backup, and restore

Keep the install configuration under operator control and use a clean checkout
of the new revision for each upgrade. From its root, run
`bash controller/deploy.sh` without `--first-install`. The deploy stamp
prevents an older checkout from replacing code the host already runs. It
preserves paused scanner/watchdog timers and can defer a broker or Vapula
restart while workers still hold sessions; a `deploy PARTIAL` result is not a
fully active upgrade. Follow the printed pending-restart instruction only
after the live workers settle, then confirm `DEPLOYED.json` reports the new
active commit and the user units are healthy. Do not use `--force` to skip a
stamp mismatch without comparing the running host's files with the checkout.

Back up before upgrade and regularly thereafter. Stop the scanner/watchdog
timers first, wait for an active scan and worker jobs to settle, then stop
Vapula and make
an off-host, access-controlled copy of `~/.config/vapula/`,
`~/.config/agent-fleet/`, `~/.local/state/vapula/`,
`~/.local/state/agent-fleet/`, `~/agent-fleet/beads/`, and
`~/agent-fleet/avatars/`. These hold tokens, owner settings, SQLite state,
queue state, and avatars; copy the SQLite files only while their service is
stopped. For example, on the host after confirming no worker or scan is active:

```bash
systemctl --user stop agent-fleet-scan.timer agent-fleet-watchdog.timer
# After the current scan and worker jobs have settled:
systemctl --user stop vapula.service
(
  umask 077
  archive="$HOME/vapula-backup-$(date +%Y%m%d-%H%M%S).tar.gz"
  tar -C "$HOME" -czf "$archive" .config/vapula .config/agent-fleet \
    .local/state/vapula .local/state/agent-fleet agent-fleet/beads agent-fleet/avatars
  printf 'Saved %s\n' "$archive"
)
```

Copy the archive off-host and protect it as a secret; it contains credentials.
Restart only the units that were active before the copy. A separately enabled
shared Dolt server needs its own [nightly backup and restore](../docs/beads.md#step-7-owner-backups);
its repository databases are outside this basic archive.

For restore, use the same host account and install configuration on a clean
supported host. Deploy the intended revision first, stop its user units,
restore the archived directories with the original ownership and private
permissions while those units are stopped:

```bash
tar -C "$HOME" -xzf PATH/TO/vapula-backup.tar.gz
```

If the host addresses or model service changed, update the restored
`~/.config/agent-fleet/install.env.pending` when present, or the restored
`~/.config/agent-fleet/install.env` when the `install-ui-managed` marker exists.
Keep the services stopped, validate the edited file with the install
configuration checker, then redeploy. On a clean restore without the marker, edit the
install file on the deploying machine. Start Vapula before re-enabling the timers;
check the owner login, prior threads, bot access and one scratch job before
resuming normal intake. Do not assume a snapshot taken while workers were
active can reattach their containers or checkouts; settle those jobs first.

### Troubleshooting

| Symptom | Check |
| --- | --- |
| Deploy refuses `install.env` | Every key in [the example](install.env.example) is required for first install. Run the config render command above; fix host addresses and leave optional values explicitly empty. |
| Missing host tool, `bd`, or sudo | Install the named tool before retrying. `~/.local/bin/bd --version` must be 1.3+; the host's user services need noninteractive sudo for their firewall scripts. |
| UI does not start or only works locally | Check `journalctl --user -u vapula.service -n 100 --no-pager`, `VAPULA_EXPOSURE`, `VAPULA_PUBLIC_ORIGIN`, and the [proxy headers](#browser-access). A proxy profile must bind loopback. |
| Worker cannot use the model | Test the exact `FLEET_OPENCODE_BASE_URL` and model ID from the host and from `fleet-workers`; check the worker/container and Vapula journals. |
| Job makes no PR or stays `awaiting-ci` | Check bot write access, test discovery, the scratch repo's integration branch, and its CI runner/status. Inspect the thread and `journalctl --user -u vapula.service`. |
| Scanner does not pick up an issue | Confirm the timer is enabled, the repo defines `agent`, a trusted user applied it, the bot can read it, and the scan journal names no hold. |
| Deploy reports Sysbox skipped or a partial restart | For Sysbox, check Docker-root free space and the pinned download; live checks are not proven until `docker info` lists `sysbox-runc`. For a partial restart, wait for workers to settle and use the deploy's printed recovery step. |

## Testing and deployment reference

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

The [installation sequence above](#install-from-a-public-clone) covers first
deploy and credential bootstrap. Only `FLEET_HOST`, `FLEET_EYESOL8_REPO`, and
`FLEET_SKILLS_REPO` may override the install file from the deploying shell;
other values must be edited in that file. For repeatable deploys, keep the
rendered configuration and the Git revision alongside the backup record.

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
