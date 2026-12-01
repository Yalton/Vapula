# Agent fleet controller

This directory contains the scanner, Vapula UI/API, credential broker, worker
image, and their deployment scripts. `deploy.sh` ships them to
`~/agent-fleet/controller` on the configured host. Day-to-day operation is in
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
elsewhere, or on the same host (see [the model server](#the-local-model-server)).

Three Python versions are involved, and each is fixed by something else:

| Where | Python | Why |
| --- | --- | --- |
| Host services (Vapula, scanner, broker, bootstrap) | the host's `/usr/bin/python3`: 3.11 on Debian 12 | `deploy.sh` builds the services' venv from `/usr/bin/python3`; the code parses and runs on 3.11 |
| The test suite in CI | 3.12 | the CI runner image (Ubuntu 24.04), see `.gitea/workflows/ci.yml` |
| Worker and verifier containers | 3.13 | `worker-image/Dockerfile` (`python:3.13-slim-trixie`); built by the deploy, independent of the host |

The deploying machine needs Python 3.11 or newer for `deploy.sh`'s
configuration checks.

### 1. Prepare the accounts, network, and tools

The **deploying machine** is the one you run `deploy.sh` from; the **host**
is the Debian machine Vapula runs on. They may be the same machine.

#### The deploying machine

Install Git, SSH, Python 3.11 or newer, Node.js **22.12 or newer** with npm,
tar, and `sha256sum`. Node is needed here, not on the host: `deploy.sh` builds
the UI with `npm ci && npm run build` in `vapula-ui/` and ships only the built
files. Clone this repository and use a clean, committed checkout; `deploy.sh`
refuses uncommitted controller changes and ships only tracked files. The
deploying account must be able to SSH into the host as the fleet account
without a prompt (a key, and the host key already accepted).

#### The host

Create one ordinary account to run the fleet (the examples say `fleet`); every
service runs as that account's systemd user units. As root, or with `sudo`:

```bash
apt-get install -y git curl jq python3 iproute2 iptables
# Docker Engine and the Compose v2 plugin, from Docker's own Debian packages:
# https://docs.docker.com/engine/install/debian/
usermod -aG docker fleet          # the fleet account runs docker without sudo
loginctl enable-linger fleet      # user units start at boot, without a login
```

Log the fleet account out and back in after `usermod` so the group applies.
`iptables` is what `vapula-firewall` uses to keep workers off the UI port.
Then install two tools that Debian does not package:

- **uv** ([docs.astral.sh/uv](https://docs.astral.sh/uv/)) builds the
  services' venv. Install it as the fleet account with uv's installer, which
  puts it in `~/.local/bin`:

  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

  `deploy.sh` uses the `uv` on the non-interactive SSH `PATH` if there is one,
  and otherwise `~/.local/bin/uv` (that `PATH` on Debian does not include
  `~/.local/bin`), so no copy to the system path is needed.
- **Beads `bd` 1.3.0 or newer** ([github.com/gastownhall/beads](https://github.com/gastownhall/beads))
  holds the scanner's work queue. `deploy.sh` runs it by the exact path
  `~/.local/bin/bd` and stops if it is missing or older than 1.3.0. Install a
  release binary there, or use the project's install script
  (`scripts/install.sh` in that repository; read it before piping it to a
  shell), and copy or link the result to `~/.local/bin/bd`. Check with
  `~/.local/bin/bd --version`. `bd` sends anonymous usage metrics until you
  run `bd metrics off`.

Keep space for the worker image and at least 5 GiB free under Docker's data
root (`/var/lib/docker`). **Sysbox** (the runtime live checks use for their
nested Docker sandboxes) is installed by the deploy, not by you:
`scripts/sysbox-install.sh` downloads the pinned `sysbox-ce` 0.7.1 package
from the nestybox/sysbox GitHub releases, checks its SHA-256, and installs it
with `apt-get`. Before that, it writes Docker's current `docker0` address and
default address pools into `/etc/docker/daemon.json` so the package cannot
move `docker0`. It skips the install, with a warning, when the disk is short
or the download fails; Vapula and ordinary jobs still work without it.

#### Sudo on the host

The fleet account needs `sudo` without a password, in three places: the deploy
(over SSH, with no terminal), the `vapula` and `beads-dolt` units, which run a
firewall script with `sudo -n` before they start, and the scanner and Vapula,
which run `sudo chown -h -R -P` to take back checkouts that worker containers
(UID 10001) wrote. Everything else the deploy does, in the controller
directory, `~/.config` and `~/.local`, it does as the fleet account. Every
command run as root, by the path `sudo` resolves on Debian 12:

| Command | Run by |
| --- | --- |
| `/usr/local/sbin/vapula-firewall` | `deploy.sh`; `vapula.service` before each start |
| `/usr/local/sbin/beads-firewall` | `deploy.sh` and `beads-dolt.service`, only with a shared Beads server |
| `/usr/bin/chown` | `fleet/isolation.py`, `fleet/recovery.py`; `deploy.sh`, once, when `~/agent-fleet/controller` holds files the account does not own |
| `/usr/bin/install` | `deploy.sh`: the two firewall scripts into `/usr/local/sbin` and the IO-accounting drop-ins under `/etc/systemd` |
| `/usr/bin/bash` | `deploy.sh`, to run `scripts/sysbox-install.sh` |
| `/usr/bin/rm` | `deploy.sh`, only when it moves an old `fleet-messenger` install: `rm -f /usr/local/sbin/messenger-firewall` |

As a sudoers file, edited with `visudo -f /etc/sudoers.d/vapula`:

```sudoers
# Vapula fleet account. Replace "fleet" with the account's name.
Cmnd_Alias VAPULA_UNITS  = /usr/local/sbin/vapula-firewall, \
                           /usr/local/sbin/beads-firewall, /usr/bin/chown
Cmnd_Alias VAPULA_DEPLOY = /usr/bin/install, /usr/bin/bash, \
                           /usr/bin/rm -f /usr/local/sbin/messenger-firewall
fleet ALL=(root) NOPASSWD: VAPULA_UNITS, VAPULA_DEPLOY
```

Be clear about what this grants. `bash` and `install` as root with any
arguments are equivalent to full root, and so is `chown`: `bash` stays because
`sysbox-install.sh` runs `apt-get` and edits `/etc/docker/daemon.json`, and
`install` because the deploy places root-owned files from a fresh staging
directory under `/tmp`, whose name is not known in advance. So the list documents what
the deploy runs rather than confining it. Give the account to nothing else,
and review `deploy.sh` before you grant it. If you would rather not keep the
deploy rules permanently, they are needed only while `deploy.sh` runs;
`VAPULA_UNITS` must stay. Each deploy ends with a `root actions:` line naming
what it ran as root.

A host deployed before this change may hold root-owned files under
`~/agent-fleet/controller` (`DEPLOYED.json` and `__pycache__`). The next deploy
says so and runs `sudo chown -h -R -P fleet: ~/agent-fleet/controller` once;
later deploys find nothing to take back.

#### Network

- Make the host's `docker0` IPv4 address available to the host's broker,
  catalog, search MCP, and worker listener. The installer creates an isolated
  `fleet-workers` bridge and verifies that its containers cannot reach the UI
  port. Permit outbound access to Gitea, the model endpoint, the public
  Eyesol8 source on GitHub, npm, and container/package registries. Do not
  expose ports 8790, 8791, 8792, or 8801 to the LAN. In the `local` profile,
  UI port 8800 binds loopback; for remote browser access use the
  [HTTPS proxy profile](#browser-access).
- A host firewall that drops incoming traffic by default (ufw, firewalld, a
  hand-written nftables set) must accept the ports above from Docker bridges,
  and the model server's port if it runs on this host.

#### The local model server

Local agents need a model server that speaks the OpenAI-compatible `/v1` API
(llama.cpp's `llama-server`, Ollama, vLLM and similar). Vapula does not
install one. Worker containers call it **directly** from the `fleet-workers`
bridge, so its URL must work from inside a container, not just from the host.
`FLEET_OPENCODE_BASE_URL` is that URL including `/v1`, and
`FLEET_OPENCODE_MODEL` is the model ID the server lists at `/v1/models`. Each
worker gets them in its OpenCode configuration (`fleet/opencode_config.py`);
after bootstrap the Settings page owns them.

- **Server on another machine:** use its LAN address, for example
  `http://192.0.2.20:8080/v1`. Workers reach it through Docker's NAT.
- **Server on the fleet host:** `127.0.0.1` does not work, because inside a
  container it is the container itself, and workers are not given a
  `host.docker.internal` name. Use the host's `docker0` address (the value of
  `FLEET_DOCKER_HOST_IP`, normally `172.17.0.1`; check with
  `ip -4 addr show docker0`), for example `http://172.17.0.1:8080/v1`, and
  make the server listen on that address (or on all addresses, if your
  firewall keeps the port off the LAN). Do not use a port the fleet binds
  there (8790, 8791, 8792, 8800, 8801); the configuration check refuses one.

Check it from where workers run, on the host, once the first deploy has
built the worker image and the `fleet-workers` network:

```bash
docker run --rm --network fleet-workers fleet-worker:latest \
    curl -s http://172.17.0.1:8080/v1/models
```

It should list your model ID. Before the first deploy, any image with `curl`
on `--network bridge` reaches the host the same way.

#### Gitea

Vapula needs, in your Gitea (1.20 or newer, for the token scope names):

- a dedicated **bot account**, not an administrator, with a token. The fleet
  scanner, watchdog and catalog use it, and so does Vapula unless you give
  Vapula its own token. `python3 -m vapula.bootstrap bot` can create the
  account, token and access for you (step 3);
- an **operations repository** for the watchdog's incident issues
  (`FLEET_OPS_REPO`), and a **scratch repository** for the first jobs. Create
  both before step 3 and give the bot Write on them and on nothing else yet.
  Do not put them in an organization named `fleet`: that is Vapula's default
  organization for repositories it creates, and the scanner skips it.

The token's scopes are fixed by `vapula/bootstrap.py`, which checks them:

| Scope | Why |
| --- | --- |
| `read:user` | reading the bot's login and searching users |
| `write:issue` | reading and updating issues, comments and labels |
| `write:repository` | pushing branches and opening, updating and merging pull requests |
| `write:organization` | creating repositories in Vapula's organization; needed only when Vapula shares the bot's token (no `--vapula-token-file`) |

The bot token is checked during bootstrap; it never goes in `install.env` or
worker containers.

The basic installation needs neither Headroom nor a subscription login
([frontier models](#frontier-models-optional) are optional). Shared Beads
**server** enrollment is optional too; the scanner still needs the local `bd`
CLI and its seeded queue. Clone the published repository URL into a directory
named `vapula`, then run the following deploy-machine commands from that
clone; the host commands are marked separately below.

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
repository, model URL and model ID) have no default: `deploy.sh` refuses to
run, naming each missing key and the file it read. A blank `BEADS_SERVER_HOST`
means no shared Beads server: `deploy.sh` leaves the server, its backup timer
and its firewall off, and the scanner uses only its local queue. A blank
`BEADS_BACKUP_GIT_URL` leaves the backup timer off; it needs the host set.
The other keys have neutral defaults: the
Docker bridge `172.17.0.1`, `local` exposure, the public Eyesol8 source, and
empty (off) skills, search, broker upstream and remote MCP tunnel. For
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
failed required step. The rest of this step runs **on the host**, as the
fleet account, from `~/agent-fleet/controller` (bootstrap reads `GITEA_URL`
and `FLEET_OPS_REPO` from `~/.config/agent-fleet/install.env`, which the
deploy wrote).

**Set up the bot.** Choose one of two paths.

*With a site administrator's token* (simplest). Signed in to Gitea as a site
administrator, open Settings → Applications and generate a token with
`admin: Read and write`, `repository: Read and write` and `user: Read`
(`write:admin`, `write:repository`, `read:user`). Save it in a private file and
let bootstrap do the rest:

```bash
cd ~/agent-fleet/controller
(umask 077; cat > ~/gitea-admin-token)    # paste the token, then Ctrl-D
python3 -m vapula.bootstrap bot --bot fleet-bot --repo OWNER/SCRATCH \
    --admin-token-file ~/gitea-admin-token
rm ~/gitea-admin-token
python3 -m vapula.bootstrap --repo OWNER/SCRATCH --start
```

`bootstrap bot` creates the bot user (not an administrator) with a random
password that is never shown or stored, makes the bot's token with the four
scopes in the table above, writes it to `~/.config/agent-fleet/gitea-token`
(mode 0600), and gives the bot Write on each `--repo` and on `FLEET_OPS_REPO`.
Running it again changes nothing. It will not overwrite a token file that
holds another token unless you pass `--replace`; for a bot account that
already exists it needs `--reset-password`, because Gitea makes a token only
with the user's password. Because the token file then exists, the second
command does not ask for a bot token.

*By hand*, without an administrator token. Run
`python3 -m vapula.bootstrap bot --bot fleet-bot --repo OWNER/SCRATCH` with no
`--admin-token-file`: it changes nothing, prints the same steps for Gitea's
web pages with your URLs filled in, and exits nonzero. In short: create the
user `fleet-bot` (as an administrator, or through Gitea's sign-up page);
signed in as `fleet-bot`, generate a token with `issue`, `repository` and
`organization` set to Read and write and `user` set to Read; add `fleet-bot`
as a collaborator with Write on the scratch and operations repositories; save
the token to a private file and pass it to bootstrap:

```bash
(umask 077; cat > ~/fleet-bot-token)      # paste the token, then Ctrl-D
python3 -m vapula.bootstrap --bot-token-file ~/fleet-bot-token --repo OWNER/SCRATCH --start
rm ~/fleet-bot-token
```

**Later repositories.** Write access is what makes the scanner track a
repository. For a personal repository you create later, add the bot as a
collaborator yourself, or let each scan do it: with an **owner token**
(scopes `write:repository` and `read:user`, made by the repository owner) in
`~/.config/agent-fleet/owner-gitea-token`, the scan grants the bot Write on
the owner's new repositories, never changes an existing permission, and skips
those listed in `fleet.bot_grant_skip`. Nothing creates this token for you;
see [Bot access on the owner's new repositories](../docs/runbook.md#bot-access-on-the-owners-new-repositories).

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

Prepare the scratch repository so a job can get all the way to a merged pull
request. Each item below is something the controller checks:

- **Tests the verifier finds.** Before it opens a PR, the controller reruns
  the repository's tests in a networkless verifier container. The default
  command is `python -m unittest discover -s tests -v`, so add at least one
  passing `tests/test_*.py`. A repository with no tests found is refused before
  a PR. To use another command, commit a `.fleet.json` at the root with
  `{"verify_command": "..."}` (see [docs/design.md](../docs/design.md)).
- **CI that reports a commit status on pull requests.** Pull requests go to
  the repository's `integration` branch, which Vapula creates from the default
  branch if it is missing (start it at the same commit as the default branch
  if you create it yourself). Vapula merges a PR there only when its head's
  commit statuses include a `success` and the rest are `success` or
  `skipped`; a red status stalls the job, and one with
  no status at all waits in `awaiting-ci` and stalls after 30 minutes. With
  Gitea Actions, that means Actions enabled on the repository, a runner
  registered for it, and a workflow under `.gitea/workflows/` with an
  `on: pull_request:` trigger and no branch filter that excludes
  `integration`, running the same tests.
- **A `.gitignore`** for generated files (`__pycache__/` and the like), so
  test output does not end up in the change.

Promoting `integration` to the default branch is a separate review pull
request that the fleet opens and a human merges. In the UI, give the local
contact this representative task against the scratch repository:

> Add `smoke.txt` at the repository root containing `Vapula smoke OK` followed
> by a newline. Run the existing tests. Keep the change to that file.

The expected path is a new thread, a real worker container, a passing test
result, and a branch and PR link in the thread. Inspect the PR diff for just
`smoke.txt`, and wait for the scratch repository's CI status and the merge
into `integration`.

For scanner intake, the repository needs a label named exactly `agent`
(create it under Issues → Labels if it is missing; the scanner creates its
`tier:*` and health labels itself, but not this one for ordinary intake). Create a separate scratch issue and have a
**trusted labeler** apply `agent`; the scanner ignores the label from anyone
else. The bot always qualifies; for a personal repository, its owner does too.
An organization repository has no default human labeler, so first add the
person's Gitea login on the Settings page (Other configuration tab), which
saves it in the host's `~/.config/agent-fleet/fleet-settings.json`:

```json
"fleet": {"trusted_labelers": ["alice"],
          "repo_trusted_labelers": {"example-org/scratch": ["bob"]}}
```

`trusted_labelers` applies to every tracked repository and
`repo_trusted_labelers` to the one named; neither can remove the defaults, and
a repository's own `.fleet.json` cannot add labelers. The next scan timer
pass should claim the issue, launch a worker, and report its result in the
scan journal and issue/PR. The timer starts a scan every 3 minutes, but only a full sweep, at most
15 minutes apart, picks up a new issue. To test at once on the host, run
`touch ~/.local/state/agent-fleet/full-sweep-requested`, then
`systemctl --user start agent-fleet-scan.service`. Check
`journalctl --user -u agent-fleet-scan.service -n 100 --no-pager` and the
issue timeline. Do not use a production issue for this smoke.

Add an issue label such as `base:opmodel` before applying `agent` to pick an
existing branch for the worker and pull request. Automatic merge uses that
branch's current `.fleet.json`. To change the target on a queued ticket,
have a trusted labeler reapply `agent` after changing the base label.

### Where to change settings after bootstrap

The Settings page edits agent identities, engines and models, the default team,
per-agent concurrency limits, the usage threshold, the local endpoint and scanner trust rules. Vapula validates
these changes and saves them in
`~/.config/agent-fleet/fleet-settings.json`; later worker launches and capacity
decisions use them without a restart, including within an existing team job.
Already launched worker attempts keep their launch configuration. The Other
configuration tab also edits host and owner settings, and reports when a deploy
or restart is still needed.

| Setting | Source of truth after bootstrap | Apply step |
| --- | --- | --- |
| Agents, models, default team, per-agent concurrency limits, usage threshold, local endpoint | Settings page → `fleet-settings.json` | Save in UI; later worker launches and capacity decisions use the new values. |
| Scanner `trusted_labelers`, `repo_trusted_labelers`, `bot_grant_skip` | Settings page → `fleet-settings.json` under `fleet` | Save in the Other configuration tab; the next scanner run reads the new rules. `bot_grant_skip` lists the `owner/name` repositories the scan never grants the bot write access on; it defaults to none. |
| Deploy destination (`FLEET_HOST`) | `~/.config/agent-fleet/deploy.env` (or `controller/install.env`, or `FLEET_INSTALL_CONFIG`) on the deploying machine | Choose the target when running `controller/deploy.sh`; the running host cannot change its own deploy destination. |
| Gitea URL, catalog/ops repositories, broker upstream, model service defaults, search, Beads host/backup, skills, Eyesol8, remote MCP tunnel, Docker bridge and browser exposure/origin | Settings page → `~/.config/agent-fleet/install.env.pending` on the host after the first UI save | Save in Other configuration, then run the guarded `controller/deploy.sh` and verify affected services. A marker makes later deploys read the UI-managed host values, so an older deploy-machine file cannot silently replace them. |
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
| Frontier Claude/Codex | Not needed for local jobs | Log in through the broker and give it an upstream proxy, as in [Frontier models](#frontier-models-optional). Verify one frontier job through the broker before using it for real work. |
| Worker web search | Off when `FLEET_SEARXNG_URL=` | Point it at a reachable SearXNG service; deploy starts the search MCP and writes `search.env` only after it responds. Verify `search: up` in deploy output. |
| GUI tools | Eyesol8 is included in the worker image | Use a job that needs display tools; the image smoke proves Eyesol8 imports, while an actual display task proves the external GUI path. |
| Shared repository Beads | Scanner's local queue only (`BEADS_SERVER_HOST=` blank) | Follow [Shared Beads server](#shared-beads-server-optional). Check the server unit and an enrolled test bead. |
| Shared fleet skills and remote MCP tunnel | Off when their config values are empty | Configure a skills Git repository or follow [remote MCP setup](docs/remote-mcps.md); confirm the checkout or tunnel unit before relying on them. |

### Frontier models (optional)

Claude and Codex agents use the owner's Claude and ChatGPT subscriptions. The
logins live only in the credential broker (`fleet-broker.service`, on
`docker0` port 8790); workers get a short-lived per-worker grant, never the
login itself. To add one, on the host as the fleet account, in an interactive
SSH session (`ssh -t`):

```bash
cd ~/agent-fleet/controller
python3 -m broker.login claude    # or: python3 -m broker.login codex
```

The command runs the vendor CLI (versions pinned in `broker/login.py`) in a
throwaway `fleet-worker:latest` container, so run it after the first deploy.
For `claude`, run `/login` in the session, finish it in your browser, then
`/exit`; for `codex`, follow the device code it prints. Only the resulting
credential file is kept, in `~/agent-fleet/broker/credentials/` (mode 0700);
no restart is needed. The broker refreshes it from then on, so do not copy a
login from another machine. Then, on the Settings page, add an agent with the
Claude Code engine and a Claude model, or the OpenCode engine and a Codex
model.

The broker does not call the vendors itself. It forwards worker requests
(`/v1/messages` for Claude, `/v1/responses` for Codex, with the subscription's
OAuth token and, for Codex, a `ChatGPT-Account-Id` header added) to
`FLEET_BROKER_UPSTREAM`, which defaults to `http://<docker0>:8787`. Something
must listen there that routes those requests to Anthropic and to ChatGPT. The
reference installation runs the Headroom proxy for this (version 0.37.0,
installed as a `uv` tool, in a user unit named `headroom-proxy` bound to
`docker0` port 8787; see [the runbook](../docs/runbook.md#agent-backends)).
This repository does not install or configure Headroom, and the broker is
written against how Headroom routes requests. The upstream must be a plain
`http://` URL on a trusted address: the broker's worker proxy does not open
TLS connections.

#### Google Antigravity (optional)

An Antigravity agent runs Google's own `agy` CLI, pinned in the worker image.
Unlike Claude and Codex, its login is not held by the broker: Antigravity's
terms forbid third-party software from using or refreshing its token, so `agy`
itself holds it (see [the design](../docs/design.md#antigravity)). One owner
sign-in fills a master home on the host, and each worker gets a throwaway copy.
To sign in, after the first deploy, on the host as the fleet account in an
interactive SSH session (`ssh -t`):

```bash
~/agent-fleet/controller/scripts/antigravity-login.sh login
```

The script runs `agy` interactively in the worker image with
`~/agent-fleet/antigravity` (mode 0700) as its home. Sign in with the Google
account whose plan the fleet should use, then leave `agy` (`/quit`). The script
then sets `useG1Credits: false` in that home's `settings.json`, and each
worker starts `agy` with the same setting from a read-only file. That guards
against an accident only: a worker holds the token, so an agent could start its
own `agy` without the setting. **Also turn off AI-credit overage on the Google
account and keep no AI-credit balance there.** Only the account setting stops
paid spend. Then check what the fleet will gate on:

```bash
~/agent-fleet/controller/scripts/antigravity-login.sh check
```

It prints `usage: antigravity quota N%` and each quota bucket. This runs
`agy -p /usage`, exactly as the broker's status poll does, which spends no
quota. If the check says the usage is unreadable, Antigravity stays gated; file
the printed error against the parser in `fleet/antigravity.py`. Restart the
broker so its next poll sees the sign-in sooner
(`systemctl --user restart fleet-broker.service`; this drops running Claude and
Codex grants, so do it while no frontier worker runs). Otherwise the poll
picks it up within two minutes.

Finally, on the Settings page, add an agent with the Antigravity engine and a
model (`gemini-4-argon`, or `gemini-4-argon-low|medium|high` to pin a thinking
level). The Auto (frontier) agent never picks Antigravity. Only agents set to
it do, one worker at a time, in any role: an Antigravity agent can build,
plan, review (its own work too) and lead a team. If the worker image was built while Google's download failed,
it has no `agy` and `check` reports a poll error; deploy again to retry. When `agy` reports `Authentication expired`, its
jobs stall with "the owner must sign in again": run `login` again.

### Shared Beads server (optional)

Most installs do not need this. With `BEADS_SERVER_HOST=` blank, the scanner
uses its own local queue (`~/agent-fleet/beads/fleet`) and `deploy.sh`
installs no server, backup timer or Beads firewall. The shared server is one
Dolt SQL server on the host that lets workstations and the fleet see the same
beads for repositories you enroll one by one. To set it up:

1. Install a pinned [Dolt](https://github.com/dolthub/dolt) release binary at
   `/usr/local/bin/dolt`, and create its data directory:
   `mkdir -p ~/beads-server`. Create a SQL user for clients, and write the
   password to `~/.config/beads/credentials` (mode 0600) on the host and each
   workstation; [docs/beads.md](../docs/beads.md#step-2-owner-controller-prerequisites)
   has the commands, written for the reference host.
2. Set `BEADS_SERVER_HOST` to the host's **LAN** address (never `docker0`; the
   configuration check refuses it), and optionally `BEADS_BACKUP_GIT_URL` for a
   nightly off-host backup. Keep `/usr/local/sbin/beads-firewall` in the
   sudoers file above.
3. Deploy. It installs `beads-firewall`, which keeps worker containers off
   ports 3307 (SQL) and 50051 (remotes API), and starts `beads-dolt.service`
   once `~/beads-server` and `dolt` exist; the deploy prints
   `beads-server: enabled`.
4. Enroll repositories from a workstation with `bin/beads-enroll`, as in
   [docs/beads.md](../docs/beads.md#step-6-owner-enroll-a-repo-for-fleet-intake).

### Upgrade, backup, and restore

Keep the install configuration under operator control and use a clean checkout
of the new revision for each upgrade. From its root, run
`bash controller/deploy.sh` without `--first-install`. The deploy stamp
prevents an older checkout from replacing code the host already runs. It
preserves paused scanner/watchdog timers and can defer a broker or Vapula
restart while workers still hold sessions; a `deploy PARTIAL` result is not a
fully active upgrade. Follow the printed pending-restart instruction only
after the live workers settle, then confirm `DEPLOYED.json` reports the new
active commit and the user units are healthy. When only `fleet-broker.service`
is pending, `bash controller/deploy.sh --finish-broker-restart` restarts it
with the fleet quiesced and then finishes the deploy
(`scripts/broker-restart.sh`). It refuses while any agent container runs. It
stops the scan timer, waits up to 45 minutes for a running scan and stops
Vapula, then starts again whatever was running; the watchdog keeps running. If
you restarted the broker by hand instead, rerun `bash controller/deploy.sh`
from the same or a newer commit, without `--force`: it sees the broker's new
InvocationID and records the deploy active. Do not use `--force` to skip a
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
| Missing host tool, `bd`, or sudo | Install the named tool before retrying; `ssh HOST 'command -v uv || ls ~/.local/bin/uv'` must find `uv`. `~/.local/bin/bd --version` must be 1.3+. `ssh HOST sudo -n true` must succeed; compare `sudo -l` with the [sudoers list](#sudo-on-the-host). |
| UI does not start or only works locally | Check `journalctl --user -u vapula.service -n 100 --no-pager`, `VAPULA_EXPOSURE`, `VAPULA_PUBLIC_ORIGIN`, and the [proxy headers](#browser-access). A proxy profile must bind loopback. |
| Worker cannot use the model | Test the exact `FLEET_OPENCODE_BASE_URL` and model ID from a container on `fleet-workers`, as in [the model server](#the-local-model-server). A server on the host must listen on `docker0`, not only `127.0.0.1`, and a host firewall must let Docker bridges reach its port. Check the worker/container and Vapula journals. |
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

### Prompt bench

Before a change to a worker prompt lands (`vapula/prompts.py`,
`vapula/team_prompts.py`, the scanner's worker prompts), run the prompt bench
in `evals/` on the old and the new code and compare. It runs on the fleet host,
where the worker image, Docker and the local model are:

```bash
python3 -m evals.bench run --out /tmp/before.json --repeat 2   # on master
python3 -m evals.bench run --out /tmp/after.json --repeat 2    # on the branch
python3 -m evals.bench compare /tmp/before.json /tmp/after.json
```

The bench has three fixed tasks on a small Python repository
(`evals/fixtures/ledger`): a bug fix, a small feature and a refactor
(`evals/tasks.py`). Each run starts a real worker on the local tier through
`fleet.launch`, with the prompt `vapula.prompts.bead_prompt` renders for that
task. It then scores three things: the task's own tests, a hidden check the
worker never sees (`evals/checks/<task>.py`), both run in the network-isolated
verifier, and a short checklist the local model grades the diff against.
`compare` prints each task's hidden-check pass rate and checklist score, and
exits 1 when a task passes its hidden check less often or loses more than a
quarter of its checklist score. The local model varies from run to run, so use
`--repeat` and read one changed item as noise.

It never spends money: `run` refuses unless `FLEET_OPENCODE_BASE_URL` reaches
only loopback or private addresses and is not the subscription broker, and
workers run on the local tier only. A run takes one worker at a time, about as
long as three small fleet tasks. `tests/test_evals.py` covers the bench with a
fake worker and judge, and proves each hidden check fails on the untouched
fixture and passes with a reference solution.

### Clean-install smoke test

`tests/smoke/clean_install.sh` checks the installation sequence above end to
end on any machine with Docker. From the repository root:

```bash
bash controller/tests/smoke/clean_install.sh
```

It builds a throwaway Debian 12 host in a container (systemd as PID 1, sshd,
and its own Docker daemon inside), installs the prerequisites from
[The host](#the-host) with `tests/smoke/prepare_host.sh`, starts a throwaway
`gitea/gitea:1.22` with an administrator, a scratch repository holding one
test and an operations repository, and runs `deploy.sh --first-install` from a
separate deploying-machine container over SSH. On the host it then runs
`vapula.bootstrap bot` with the administrator token, `vapula.bootstrap
--start`, mints a job API client and submits the representative task from
step 4. A canned OpenAI-compatible server (`tests/smoke/stub_model.py`) on the
host's `docker0` answers for the model: it writes the plan, `smoke.txt` and an
approving review, so the real controller plans, builds, verifies, reviews,
pushes and opens the pull request. The script stands in for the scratch
repository's CI by posting a success status on the pull request, waits for
the job to reach `merged`, restarts Vapula, and checks that the job API still
reports it merged and that `integration` holds `smoke.txt`. Everything is
removed on exit; set `SMOKE_KEEP=1` to keep the containers for debugging.

It needs a Docker daemon that can run `--privileged` containers on a cgroup v2
host, at least 4 CPUs (worker containers ask for 4), about 40 GB free for
Docker, and outbound access to Debian, Docker, npm, PyPI, GitHub and the image
registries. A run takes 20 to 60 minutes, mostly the worker image build. Two
things are not covered: Sysbox, which cannot nest in the container, is
registered as a placeholder runtime unless `SMOKE_SYSBOX=real` (only live
checks use it), and the throwaway Gitea's self-signed certificate is trusted
on the host. Without a usable `docker` the script prints `SKIPPED: no Docker on
this runner` and exits 0. CI runs it as the `clean-install` job after each
merge to master and on a manual run; on a runner whose job containers have no
Docker socket it reports the skip.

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

`legacy-lan` keeps an older install's HTTP listener on all interfaces while
it is migrated. It cannot be selected for a first install. Existing installs
should move to `proxy` before exposing the UI outside their trusted LAN.
