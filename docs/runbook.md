# Vapula runbook

How a running install works and how to operate it: the services, where they
live, the routine commands and checks, and the procedures for the fleet's
tokens, holds and team jobs. Installing is covered by the
[controller guide](../controller/README.md); the reasoning behind the fleet's
rules is in [design.md](design.md).

Throughout, `$HOST` is the SSH destination of the host that runs the fleet
(`FLEET_HOST` in the install configuration, such as
`fleet@fleet-host.example.net`), and commands run there as that fleet account
unless they say otherwise. Gitea is `https://gitea.example.net`, the owner's
account `example-owner`, and the fleet bot `vapula-bot`.

## What is running

Everything runs as systemd user units of the fleet account (lingering, so they
start at boot without a login), plus Docker containers.

| | |
|---|---|
| UI and job API | Vapula, user unit `vapula`, `127.0.0.1:8800` (or behind a same-host HTTPS proxy; see [Browser access](../controller/README.md#browser-access)); password set with `vapula password` (see [Changing secrets](#changing-secrets)) |
| Worker listener | Vapula's team MCP endpoint for workers, `172.17.0.1:8801/team-mcp`, reachable only from the `fleet-workers` bridge |
| Scanner | `agent-fleet-scan.py`, user timer `agent-fleet-scan.timer` (5 minutes after boot, then every 3 minutes: a light pass, or a full sweep every 15 minutes) |
| Watchdog | `agent-fleet-watchdog.timer` (every 5 minutes); files incidents in `FLEET_OPS_REPO` |
| Broker | `vapula-broker` user unit (Go), `172.17.0.1:8790`; sole holder of the frontier logins |
| Workers | `fleet-worker:latest`, built from `controller/worker-image/Dockerfile`; one container `fleet-worker-*` per job, which also runs the job's tests |
| Web search | Compose project `fleet-search`: mcp-searxng in front of your SearXNG (`FLEET_SEARXNG_URL`), MCP at `172.17.0.1:8791/mcp`; optional |
| Gitea catalog | vapulad's own catalog listener, read-only Gitea search for workers on docker0 port 8794 (`VAPULA_CATALOG_LISTEN`) |
| Shared Beads server | `beads-dolt.service` and `beads-backup.timer`; optional ([beads.md](beads.md#shared-server)) |
| Compute pool | optional: the runner on each pool host, user unit `vapula-runner` there ([Compute pool](#compute-pool)) |
| Local model | your OpenAI-compatible server (`FLEET_OPENCODE_BASE_URL`), not installed by Vapula |
| Model proxy | whatever listens at `FLEET_BROKER_UPSTREAM` (default `172.17.0.1:8787`) for frontier traffic, not installed by Vapula |

`172.17.0.1` stands for docker0's address, `FLEET_DOCKER_HOST_IP`.

```
Vapula (:8800)          agent-fleet-scan.timer
              \                    /
               fleet/launch.py  (one worker container per task)
                 |-- local tier:  OpenCode --> local model server (VAPULA_MODEL_BASE_URL)
                 |-- codex tier:  OpenCode --> vapula-broker (:8790) --> model proxy --> ChatGPT subscription
                 `-- claude tier: Claude Code CLI, headless --> vapula-broker --> model proxy --> Claude subscription
```

The worker image is plain `python:3.13-slim-trixie` with Node 22 copied in,
plus `opencode-ai` and `@anthropic-ai/claude-code` at pinned versions. Every
worker runs as the controller's uid with no capabilities, `HOME=/tmp` and only
its own checkout mounted, on the default bridge with internet access. It also
carries the Docker CLI and the Compose plugin, so a verify command can run
`docker compose config`, but no Docker socket, so a worker cannot start
containers. The job's tests run in that same container (see
[How a job's tests run](#how-a-jobs-tests-run)).

`controller/deploy.sh` deploys the Go binaries and rebuilds the worker image
when its inputs change: `controller/worker-image/`, `bin/vapula`, and the
Eyesol8 and Arc commits pinned in `deploy.sh` (`FLEET_EYESOL8_REV`,
`FLEET_ARC_REV`; Arc comes from `FLEET_ARC_REPO`, set in
`~/.config/agent-fleet/arc-build.env` on the deploying machine). The hash of
those inputs is kept in `~/.config/agent-fleet/worker-image.sha256` on the
host. A new build is tagged `fleet-worker:<hash>`. It is smoke-tested offline
and then tagged `fleet-worker:latest`, which new workers use. The image it
replaces stays tagged as `fleet-worker:previous`. To roll back, run
`docker tag fleet-worker:previous fleet-worker:latest`. Workers that are
already running keep their image. `deploy.sh --force` rebuilds even when
nothing changed.

### The real-provider check

Before a new worker image or release goes live, `deploy.sh` runs
`vapula-providercheck` on the host: one short turn (write one file) on each
provider whose code or program the change touches, on the first model named for
it and with no fallback. All providers run when the image, the routing, the
tier table or the shared harness code changed; the local model runs with any of
them. A failed turn is retried once, then run with the live build and image.
Only a failure the live build does not share keeps the old version live, and
that build is not checked again. Every other failure deploys and files an agent
fault bead. A provider out of usage is skipped, and so is Antigravity unless the
AI credit balance reads 0. A broker change is checked after the new broker
starts, so it can only raise the alert.

At most 4 checks run in 24 hours and each stops after 10 minutes; past the
limit the deploy goes ahead, the skip is filed once a day, and the next deploy
checks those changes as well. For an urgent repair put `[skip provider check]`
in a commit message, or set `FLEET_SKIP_PROVIDER_CHECK=yes`.

Each deploy then prunes Docker on the host. Untagged images with the fleet
label `io.vapula.fleet=1` go, such as the old `previous` image. When the
install configuration sets `FLEET_DOCKER_PRUNE_BUILD_CACHE=yes`, build cache
unused for `FLEET_BUILD_CACHE_AGE` (default `168h`) goes too. Set it only on
a host whose Docker serves the fleet alone. A failed prune only warns.

It deploys the Go binaries and restarts `vapula.service` only when `go/` or
`controller/systemd/vapula.service` changed. The hash of those two trees is
kept in `~/.config/agent-fleet/vapulad.sha256` on the host and written after
a healthy restart. A merge that touches only docs, the runner, the UI or the
worker image prints `vapulad: unchanged (<hash>), not restarted` and leaves
running jobs alone. The UI is read from disk on every request, so it needs no
restart. `--force`, `--first-install`, or a stopped service always redeploys.

| Installed path on the host | Repo copy |
|---|---|
| `~/agent-fleet/controller/` | `controller/` (scanner, `fleet/`, `broker/`, `catalog/`, `vapula/`) |
| `~/agent-fleet/search/` | `controller/search/` (`compose.yml`) |
| `~/.config/systemd/user/*.service`, `*.timer` | `controller/systemd/` |
| `~/.config/agent-fleet/install.env` | rendered from your install configuration by `deploy.sh` |
| vapulad's `$VAPULA_STATE_DIR/settings.json` | fleet settings, edited on Vapula's settings page or by hand |
| `~/agent-fleet/beads/` | the scanner's queue (`fleet/`), per-repository memory, Vapula's mirror (`messenger/`) |
| `~/vapula/projects/` | worker checkouts (`FLEET_WORKSPACE_ROOT`). On an older host the first deploy after the rename moves `~/openhands/projects` here and leaves a symlink at the old path (`controller/scripts/workspace-migrate.sh`) |

## Routine commands

```sh
# fleet
systemctl --user list-timers agent-fleet-scan.timer agent-fleet-watchdog.timer
journalctl --user -u agent-fleet-scan -f             # one scan per run
systemctl --user status vapula vapula-broker
docker ps --filter name=fleet-worker-                # running workers
~/agent-fleet/current/bin/vapula-broker login claude   # or codex; needs ssh -t (or Settings -> Providers -> Sign in again)

# a dry-run scan by hand
cd ~/agent-fleet/controller
python3 agent-fleet-scan.py --dry-run --token-stdin < ~/.config/agent-fleet/gitea-token
```

## Gotchas

**Worker files belong to uid 10001.** Workers run as uid 10001 with the
controller's group, so checkouts are made group-writable before a launch and
files a worker creates may need `sudo` to read from a shell. The scanner and
Vapula take their checkouts back with `sudo chown` afterwards.

**Local model servers truncate silently.** A request longer than the model's
context window is cut, not refused, so a long agent session degrades rather
than errors. Give the local model a window comfortably larger than a task
needs, and check after any context change that the model still fits in GPU
memory: a server that spills onto the CPU reports no warning, only slows down.

**Model server errors do not end a job.** When the model server fails a turn
(a restart, an overload, an upstream error, or a malformed history such as two
assistant messages in a row), the worker waits (5 s, then up to 2 minutes
between tries) and sends "continue" into the same OpenCode session, so no work
is lost; each retry shows on the thread as a `model_retry` event. After 20
minutes of failures the job goes back to the queue as `model_unavailable`,
uncharged. A wrong model name or key fails at once, since a retry cannot fix it.

**How vapulad talks to an agent.** No pipe connects vapulad to an agent. The
agent runs detached in its worker container (`docker exec -d`). Its stdin,
stdout and stderr, its pid and its exit code are files in the job's control
directory: `ctl` in the job's directory, mounted at `/vapula-ctl`.

- vapulad appends each request to `agent.in`; the agent follows that file.
- vapulad reads `agent.out` from the start.
- Claude Code and Antigravity get one set of files per turn (`turn-<n>.*`).

When vapulad attaches to an agent that is already running, it sends nothing
that is already in the request log. It answers only the agent's questions
that have no answer yet, and waits for the reply to the prompt in progress.
Thread event ids come from positions in the log, so replaying it records
nothing twice. A `layout` file marks the directory's format. A directory with
another layout is refused, not reused.

**Restarting vapulad does not stop or wait for jobs.** On SIGTERM vapulad
exits at once; agents keep working in their worker containers. Each job has a
directory under `$VAPULA_STATE_DIR/jobs/` holding `job.json` (the container,
branch, broker grant, and how far the job got), the checkout `repo` and the
control files `ctl`. On start, vapulad reattaches every item it was running
whose `job.json` and container are intact, and continues it where it was:

- during the agent's work: it attaches to the running agent as above;
- during the job's main verify run: the run keeps going in the container,
  writing `ctl/verify.out` and, when it ends, `ctl/verify.exit`. The new
  vapulad follows it to its end, matched by run id, commit and command,
  instead of starting it again. A long test suite therefore survives a
  deploy. A different verify run (the base-branch comparison, a flaky
  rerun) is stopped instead: the branch with its work-in-progress commit is
  checked out clean, and the agent's finished turn is read again from its
  log, so the verify runs again;
- after the agent finished: it goes straight to opening or merging the PR,
  which is safe to repeat.

Items whose container is gone go back to the queue. First, what their agent
changed is committed and pushed to the job's branch, so the next attempt
continues from it; when that cannot be done (the job has a pull request, a
guard stops the change, or the forge is down) it is held as a bundle. The
item's error detail says which. Then orphan cleanup removes every other worker
container and job directory. `deploy.sh` always
restarts vapulad, with or without running jobs.

**Every worker exit says why.** When an agent's output ends early, Vapula
waits up to 10 s for its exit file and records why it stopped:

- the exit code in words: SIGKILL, SIGTERM, crash, normal exit, or none recorded;
- whether the memory cgroup OOM-killed a process since the agent started (the
  host's `oom_kill` count is compared with the count saved in `<run>.oom0`, so
  an earlier OOM in the same container is not blamed);
- the container's own state, if it stopped;
- the end of the agent's stderr.

If the container cannot be inspected, that is recorded too. Stopping an agent
or a test run kills its process group, then every other process in the
container except init and its idle process. OpenCode runs its server and its
shell tools in process groups of their own.

**Headroom, if it is your model proxy.** The broker is written against how the
Headroom proxy routes requests. Three things matter:

- Run it with `--no-optimize` (passthrough). Its token-mode compression
  rewrites prose inside file contents the agent has already read; the agent
  then writes the mangled text back and spends its turns repairing damage it
  cannot see, using more tokens, not fewer.
- It refuses private (RFC1918) upstreams as SSRF unless they are listed in
  `HEADROOM_ALLOWED_BASE_URLS`.
- `headroom doctor` probes 127.0.0.1 only. Bound to docker0 alone, the proxy
  reads as down; a `systemd-socket-proxyd` unit on `127.0.0.1:8787` gives it a
  loopback entrance as well.

## Merge styles and the commit identity

Vapula reads which merge styles a repository allows from the forge; there is no
setting. A repository that allows merge commits gets one. Otherwise Vapula uses
the repository's default style, or the first style it allows. GitHub
repositories get a merge commit.

With fast-forward only, a pull request whose branch is behind its base is
rebased, pushed, checked by CI again and then merged, up to `max_rebases`
times. A conflict ends the job as a rebase conflict. An earlier review approval
stands after such a rebase.

Vapula's commits carry the author and committer `Vapula Bot <vapula@noreply.localhost>`
and are not signed. A project whose commits must carry another address names it
in the `.fleet.json` on its default branch:

```json
"commit_author": {"name": "Vapula Bot", "email": "bot@example.com"}
```

`email` is required, `name` may be left out. Only the default branch counts, read
when the job starts, so a job cannot change its own sender. A value that is not
an address stops the job before the agent starts. A fast-forward merge adds no
commit. A merge commit, and a squashed or rebased one, is written by the forge
under the account Vapula merges with.

## A background watch that crashes

A panic in one of vapulad's background watches (intake, scheduler, fault watch,
canary and the others started in `go/cmd/vapulad/main.go`) does not end
vapulad. It is logged with its stack, filed once as an agent fault, and the
watch starts again after a minute, then after twice as long each time, up to an
hour. While a watch waits to start again `/healthz` answers 503 and names it. A
watch that hangs without panicking is not detected,
and a panic in a goroutine that a watch starts of its own still ends the
process.

A panic while a job runs ends that job only: its work is saved as after a
restart that could not resume it, it needs the owner with phase `job_panicked`,
and it is filed as an agent fault. Vapula does not retry it by itself. The stack
is in vapulad's log. A goroutine the worker harness starts for a job is not
covered and can still end the process.

## Security

Workers never hold a subscription credential: the broker issues each frontier
worker a grant that is revoked when it stops. Workers see only their own
checkout and cannot reach each other. The broker, catalog and search listen on
docker0 only.

A worker can write anything under its checkout, including the git directory,
and git runs hooks and config (`core.fsmonitor`, filter drivers,
`credential.helper`) from the repository it works in. So vapulad never runs git
on the worker's copy. After the clone it moves the job's git directory to
`<job dir>/git`, outside the worker's mount, and gives the worker a copy as
`/workspace/.git`. Every git command vapulad runs on the checkout uses
`<job dir>/git` through `GIT_DIR` and `GIT_WORK_TREE`, with hooks and fsmonitor off, and without descending into a
repository the worker made inside the checkout (`GIT_CONFIG_COUNT` entries in
the environment, so git's own child processes get them too). What the agent does to its own copy changes
nothing vapulad commits or pushes; the worker's files are what count. A job
that started before this change keeps its git directory in the checkout, with
hooks off.

Vapula binds loopback in the `local` and `proxy` exposure profiles. An older
install may still use `legacy-lan`, which listens on `0.0.0.0:8800` behind the
password; it cannot be chosen for a new install, and existing installs should
move to `proxy` ([Browser access](../controller/README.md#browser-access)).

Workers cannot reach Vapula's port 8800 at any host address; they get their
own listener on `172.17.0.1:8801`, which only the `fleet-workers` bridge may
reach. `vapula-firewall` (`/usr/local/sbin`, from
`controller/scripts/vapula-firewall.sh`) puts the rules in an `iptables` chain
`VAPULA-A` or `-B`, jumped to from one `INPUT` rule commented
`vapula`. Check them with
`sudo iptables -S INPUT | grep vapula` and
`sudo iptables -S VAPULA-A` (or `-B`).

- The rules are not saved across reboots. `vapula.service` reapplies them in
  `ExecStartPre=/usr/bin/sudo -n /usr/local/sbin/vapula-firewall`, so the fleet
  account needs passwordless sudo for that command (see
  [Sudo on the host](../controller/README.md#sudo-on-the-host), which lists
  every command the units and `deploy.sh` run with sudo).
- At boot Vapula starts with the other user units (linger). The scan timer
  fires 5 minutes after boot (`OnBootSec=5min`), and `agent-fleet-scan.service`
  is ordered `After=vapula.service`, so a scan that fires while
  Vapula is still starting waits for it. That is ordering only: if
  Vapula fails to start (its `ExecStartPre` included), scans still run and
  their workers can reach 8800 until Vapula starts. Vapula launches its
  own workers only after `ExecStartPre` has run.
- A missing `fleet-workers` network is created by the script with the same
  flags `deploy.sh` uses (the script is where they live), so a reboot that
  loses it does not stop Vapula.
- `deploy.sh` reapplies the rules with every Vapula restart; running workers
  keep running through it.

### Changing secrets

The owner changes secrets in Settings → Other configuration → Credentials, or
on the Vapula host with the `vapula` command; both use the same locked writer
for `~/.config/vapula/config.json`. In Settings every change needs the current
password typed again, works only from a web login (never an API token), and a
new token is shown once. The page is plain HTTP on the LAN, so someone who can
watch that network could read a password or token typed there; use the host
commands when that matters. In Settings, what a change takes away applies at
once: a new password signs out every other login and the old password stops
working, and a revoked or replaced token stops working. A new token, and any
change made with the host commands, waits for
`systemctl --user restart vapula.service`; until then Settings says a restart
is pending. Five wrong current passwords in 15 minutes pause Settings changes
for the rest of that window. On the host a new token is printed once, on stdout; only its
SHA-256 is kept.

```sh
vapula password                              # owner password for the web UI (prompts twice, no echo)
vapula client-token NAME --owner               # an API client that acts as the owner
vapula client-token NAME --repo owner/name --contact AGENT   # a scoped client; rerun to rotate its token
vapula client-token NAME --revoke
vapula coord-principal NAME --repo owner/name --beads-actor NAME
vapula forge-token --file PATH               # PATH: VAPULA_FORGE_TOKEN_FILE or VAPULA_OWNER_FORGE_TOKEN_FILE
```

`password`, `client-token` and `coord-principal` edit `~/.config/vapula/config.json`
(`--config` for another file) and keep every other key. `forge-token` reads the
token from the terminal or one line of stdin, checks it against the forge in
`--forge-url` (default `VAPULA_FORGE_URL`) and refuses one the forge rejects.
All files are written with mode 0600. The `vapula` binary is in the install's
`bin` directory (`~/agent-fleet/current/bin/vapula` on a default install); it
is not on `PATH` unless you add it.

### The private-data scan

Before a job's branch is pushed to a repository the public can read, the lines its commits add, their file names and messages are checked for private addresses, `.lan` names, home folders and email addresses; a finding stops the push. Watcher repairs are checked everywhere. Optional keys of `private_scan` in `config.json`, read at start:

- `public_list`: `"owner/name:path"` of a JSON file on the forge, `{"repos":[{"repo":"owner/name","visibility":"public"}]}`, naming the repositories that are mirrored elsewhere. A repository the forge calls private is scanned too when an entry for it is not `"private"`. Unset, only the forge's own visibility counts. If the file cannot be read, private repositories are scanned. The Vapula bot account needs read access to it.
- `patterns` (kind to regular expression) and `allow` replace the built-ins.

A `private_scan` object at the top level of `api-clients.json` replaces the one in `config.json`, so it can be versioned and shipped like the client policy; `vapula api-clients check` refuses a mistake in it. A release older than this key refuses the whole file, so deploy Vapula first.

A mistake anywhere in `private_scan` is logged and leaves the scan on with the built-in patterns for every repository.

## Persistence

`loginctl enable-linger <fleet account>` must be set, so the user units start
at boot without a login. Check with `loginctl show-user <fleet account>
--property=Linger`.

A job's directory (`<state dir>/jobs/<job>`) is removed once its outcome is
recorded. Before that, vapulad copies the agent's output from its `ctl`
directory to `<state dir>/worker-transcripts/<job>/`: the prompt (`*.in`), the
last 2 MB of each stream (`*.out`) and the last 64 KB of stderr (`*.err`), with
the worker's broker grant replaced by `[redacted]`. It keeps the newest 300,
none older than 14 days, and at most 8 MB per job, newest files first. Look
there when a job failed or a worker was killed.

A job that ends unfinished (`failed`, `needs_owner`, `blocked`, stopped) also
has its unpublished work held, and so does one whose work could not be pushed
when it went back to the queue. A benchmark or a walk keeps none. A person's
retry of an ended job starts from the base branch, not from the held work; the
automatic retry of a failed bead still pushes its work to the job's branch and
continues from it. Its job page, job API (`kept`) and bead note name the file,
apart from the job's report:
`<state dir>/held-work/<job>@<commit>@<tree>.bundle`: a git bundle of one commit
on `<commit>`, which the forge holds. Each attempt's work has its own bundle.
Nothing in it is pushed, so a change the tamper guard stopped stays on the host.
It has no ignored files. To look at it, in a clone of the repository run
`git fetch <file> refs/vapula/held && git checkout FETCH_HEAD`; do not run the
files.

The same record (the `kept` column of the attempt) names what was left out: each file over 10 MB, a file git could
not read, and a file holding a credential. The credential check knows sign-in
files, Google tokens and the job's own broker grants, in file text and file
names. It does not find other kinds of key, so treat a bundle as private. A
bundle is at most 50 MB (over that nothing is kept, and the record lists the
files). Vapula keeps at most 100 bundles for up to 14 days, removes the oldest
first, and logs each removal. It prunes at start, once a day and after each new
bundle.

A vapulad before this one kept whole checkouts in `<state dir>/held-checkouts/`.
Vapula no longer adds to or prunes that directory; releasing a chat still reads
it.

Each deploy that rebuilds vapulad puts its binaries in
`~/agent-fleet/releases/<commit>/` and points `~/agent-fleet/current` at it.
Every deploy then keeps the newest 5 releases and always the live one
(`VAPULA_KEEP_RELEASES` in the environment or the install configuration
changes the count), so an older release is there
to point `current` back at. Each release is about 80 MB.

## Fleet limits

How long a job waits, retries and repairs before it gives up is set in the
optional `limits` section of `~/.config/vapula/config.json`. A key that is not
set keeps the default below. Durations are Go durations (`90s`, `15m`, `2h`);
counts are whole numbers of at least 1. vapulad refuses to start on an unknown
key or a bad value, so a typo cannot silently leave a default in place. Restart
`vapula.service` after editing.

```json
{"limits": {"ci_wait_timeout": "30m", "max_repairs": 3}}
```

| Key | Default | What it bounds |
| --- | --- | --- |
| `lease_ttl` | `5m` | how long a claimed work item's lease lasts |
| `max_batch` | `4` | most work items one scheduler tick (every 3 s) claims |
| `max_launch_failures` | `3` | failed worker launches before the item goes to the owner |
| `max_starts` | `10` | starts one job gets, across provider changes, the ladder, reviews and restarts, before it stops and goes to an agent; a wait for a provider does not count, and Retry gives the starts back |
| `max_infra_requeues` | `3` | requeues for a model server that stays down before the owner is told |
| `model_retry_window` | `20m` | how long a turn retries a failing model server; keep it below `idle_timeout` |
| `frontier_retry_window` | `3m` | how long a turn retries a failing frontier provider before the job moves to the next provider (vap-m8ue) |
| `max_repairs` | `2` | repair turns for a failing verify command |
| `idle_timeout` | `30m` | stop a worker idle this long, unless its agent sets `idle_minutes`; `0s` never stops |
| `checkin_interval` | `30m` | how often a running job's record gets a line saying what its agent did since the last one (the job API's `checkin`); `0s` never. Only `idle_timeout` stops a job; there is no total-time cap |
| `ci_poll_interval` | `15s` | how often a PR's CI is checked |
| `ci_wait_timeout` | `15m` | how long one check of a PR may run, and how long a PR waits for its first check |
| `ci_queue_timeout` | `6h` | how long the checks of a PR may wait for a free runner; also how long a default-branch repair waits for its first check |
| `max_rebases` | `2` | rebases of a PR after a merge conflict, or because a fast-forward-only base moved on |
| `max_ci_repairs` | `3` | agent rounds that fix a PR whose CI failed: each gets the failing CI log lines, and its fix is pushed to the PR |
| `max_review_repairs` | `2` | agent rounds that fix what the PR reviewer asked to change, before the PR goes to the owner |
| `forge_retry_window` | `2m` | how long a starting job retries a forge that answers with errors before it is requeued |
| `publish_retry_window` | `15m` | the same, once the work is committed and only publishing remains |

**A forge that is away** (no connection, or a proxy answering 502, 503, 504 or
520 to 524 for it) is waited for without limit, by both windows and by the CI
wait: the job stays where it is, keeps its work and its agent slot, and runs no
model meanwhile, then goes on when the forge answers. After 30 minutes the
waiting jobs file one fault for an agent. Stopping the job ends the wait.
Two steps still end with their window: saving the work of a job whose end is
already decided (the work is then held), and the review's comment on the pull
request. Certificate errors and an address the client cannot use are not a
forge that is away.
A forge that answers and refuses (401, 403, 404, a rejected push) ends the
step at once, and one that answers 500 or 429 is retried for the window. A job
requeued after the window starts again until the forge works, and after 30
minutes of that the same fault is filed.

Per-agent slots (`max_concurrent`) and `idle_minutes` stay in the agent
settings; a repository's `.fleet.json` cannot change these limits.

### What the fleet will do: `vapula config show`

`vapula config show [owner/name]` prints vapulad's effective configuration,
from `GET /api/v1/config/effective` (same login or token as the rest of the
API). Every value carries its source:

- `default`: nothing set it;
- `env NAME`: vapulad's environment;
- `config.json`: the `limits` section above;
- `agent settings`: the agent's settings in the UI (`max_concurrent`,
  `idle_minutes`, runtime and model);
- `.fleet.json`: the repository's file, on its default branch;
- `detected`: the pipeline found it, e.g. a verify command from `tests/` or
  `go.mod` when `.fleet.json` names none.

Sections: `vapulad` (forge, model, worker image; tokens and keys show only as
`set` or `not set`), `limits` (the values the running vapulad loaded; an
edit to `config.json` shows after the restart), `agents` (each agent's
runtime, provider and model after routing, its slots and idle stop), and with
a repository, what the pipeline reads there: verify command, integration
branch, `git_authority`, whether Vapula merges a green PR itself, smoke check,
beads database. The
repository part uses the same code as the pipeline, so it cannot disagree
with what a job does. GitHub repositories are not read; the view says so.
`--json` prints the API's body.

### Default agent: `tier`

A repository's `.fleet.json` `"tier"` names the agent its beads marked only
`fleet` go to: `"frontier"` the frontier agent, `"local"` (or the retired
`"local-coder"`) the local agent. A bead's own `agent:<id>` label still wins,
and a tier naming an agent that is not configured, or is archived, falls back
to the local agent.

### Failed beads: `ladder`

A bead whose job fails on the model is tried twice on its agent. A repository
whose `.fleet.json` sets a `ladder` (for example `["local", "frontier"]`) then
moves it one step up; at the top of the ladder, or with no ladder, the bead is
labelled `fleet:failed` for the owner. Without a ladder a failed bead never
moves to a frontier agent (owner decision 2026-12-12). A bead pinned with
`agent:<id>` stays with that agent.

### Finished epics: `journey_walk`

When every child of a fleet epic has closed, Vapula walks the epic before
closing it. A walk is one agent session, on the repository's default agent, on
the integration branch with all of the epic merged: it uses the program the
way the epic's users would, following `try_command` if the repository sets
one, and writes what it found to `.fleet-journeys.json`. It changes and
publishes nothing. A clean walk closes the epic. Each bug it finds is filed
as a `bug`, `fleet` bead under the epic and worked like any other bead; once
they have all closed the epic is walked again, and that walk is told what the
last one found. Every walk is noted on the epic.

The epic is labelled `human` for you after three walks that found bugs,
after two walks in a row that left no usable result (a missing or malformed
result file, or a worker that failed), or when you stop a walk. Removing the
label gives the epic one more walk; the same limits then apply to that walk. A repository whose `.fleet.json`
on its default branch sets `"journey_walk": false` has its finished epics
closed without a walk (owner decision 2026-12-12: on by default).

### Integration branch

A repository whose `.fleet.json` on the default branch sets
`"integration_branch": "integration"` has its jobs start from that branch and
their pull requests target it. Vapula creates the branch from the default
branch the first time a job needs it. A green PR into it is merged by Vapula
unless `git_authority.merge` names another mode; moving work from it to the
default branch is yours. Naming the default branch itself stops the job for
the owner, since Vapula would then merge past you.

Whether Vapula merges a job's PR is decided by the `git_authority` in
`.fleet.json` on the job's base branch, read before the agent runs and saved
with the job. A job whose own change edits `git_authority` cannot grant its
PR a merge. A job saved before this rule existed reads it from the base
branch's last fetched commit. The `smoke_check` that vapulad probes from the
host after the PR opens is read the same way, so a job cannot point that
probe at another URL or remove it.

Vapula merges only a PR that something tested. When the base branch has no
verify command (no `verify_command` in `.fleet.json`, no `tests/` folder and no
`go.mod`), the PR is left open for you to merge even when `git_authority` lets
Vapula merge, and the job says why. A job cannot add a command to earn the
merge: the command is read from the base branch, like `git_authority`.

### A mistake in config.json

vapulad never becomes more open because of a mistake in `config.json`
(`~/.config/vapula/config.json`). The log names the key, never its value, and
one agent-fault bead is filed where `canary.fault_database` names a database.

| What is wrong | What vapulad does |
|---|---|
| A key has the wrong type, an `api_clients` entry has an unknown key, or two clients share a name | Every request that needs a login gets 503 until the file is fixed and vapulad restarted |
| `VAPULA_REQUIRE_AUTH` is set and there is no `password_scrypt` (also a missing file) | Anonymous requests and logins get 401; set one with `vapula password`. API tokens in the file still work |
| `api-clients.json` is refused | No API token is accepted; the owner's login works |
| An unknown key elsewhere | Reported and ignored |
| Not valid JSON | vapulad does not start |

A file that goes wrong while vapulad runs changes nothing until a restart:
the settings read at start stay in use. Check a file before a restart with
`vapula config check [FILE]`; `controller/deploy.sh` does this with the new
release before it goes live.

### Keys vapulad does not read

The Python controller also read these `.fleet.json` keys. No repository set
them, and the owner chose on 2026-12-12 not to port them; vapulad ignores
them: `verify_timeout_seconds`, `verify_repos`, `module_tags`,
`module_summary`, `broker_budget` and `broker_deadline_seconds`. Where this
guide or [design.md](design.md) still describes them, it describes the
Python controller.

## Agent backends

A bead carries `tier:local` or `tier:frontier`. Frontier resolves at launch to
whichever subscription has more room (`fleet/usage.py`). Vapula's planner
sets no tier: every bead of a direct task runs on that thread's agent. Two
failures on a tier escalate to the next (`local`, then `frontier`), and failing
at the top marks the ticket `agent-stuck`.

The `local-small` tier is retired. `tier:local-small` labels stay on the
repositories that have them, but the scanner no longer creates the label, and
an issue carrying it gets a `tier:local` bead, with a line in the scan log. A
bead, discovery or `.fleet.json` tier or ladder that names `local-small` runs
on `local`. A `settings.json` that still has
`fleet.local_small_endpoint` or a local-small agent loads with both removed
and a warning; Vapula saves the result as the next version (and its
`.last-good` copy) the first time it reads it.

A `tier:*` label added to an issue after its bead was synced takes effect only
while the bead has no attempts at any tier; once a worker has run it, the bead's
tier belongs to escalation and later label changes are ignored.
If an issue carries two tier labels, the first one Gitea lists wins. Removing a
tier label does not revert the bead; it keeps the tier it has.

| Tier | Runtime | Model path | Cost |
|---|---|---|---|
| local | OpenCode, detached container | your local model server (`VAPULA_MODEL_BASE_URL`) | free |
| codex | OpenCode, detached container | broker to the ChatGPT subscription | subscription |
| claude | Claude Code CLI, headless (`claude -p`) | broker to the Claude subscription | subscription |

A local OpenCode worker sends every request to `VAPULA_MODEL_ID`, including OpenCode's own short calls that title and summarise the session. Set `FLEET_OPENCODE_SMALL_MODEL` in vapulad's environment to the id of a smaller model on the same server (for example `fast`) and those calls go there instead (vap-3dfu). It is unset by default. The same id as the job's model does nothing.

`VAPULA_DEFAULT_MODELS` in vapulad's environment names the model a new agent starts with on the Settings page, per provider: `VAPULA_DEFAULT_MODELS=claude=opus,codex=<codex model>,antigravity=<antigravity model>`. A provider it leaves out starts blank, and the owner picks a model from the provider's list. Agents already saved keep their own models.

The Claude tier uses Claude Code itself because the Claude subscription serves
only Claude Code. Logins live in the broker store and are created there with
`vapula-broker login claude|codex`; they are never copied from another home,
so the broker is their only refresher.

The broker is the Go `vapula-broker` (`go/cmd/vapula-broker`, unit
`controller/systemd/vapula-broker.service`). `deploy.sh` runs it whenever its
code or unit changed (`scripts/broker-switch.sh`). It saves its grants in
`~/agent-fleet/broker/grants.json` (token digests, never tokens), so a restart
keeps running jobs' grants. It replaced the Python `fleet-broker.service` on
2026-12-11 (vap-4tf6.4), and the Python broker's code is gone from the repo;
`scripts/broker-switch.sh` still checks after each start that the broker reads
the claude and codex logins (its `status` op). Logins are
created with `vapula-broker login claude|codex`
(`go/cmd/vapula-broker/login.go`), which runs the pinned vendor CLI in a
throwaway worker-image container and keeps only the login file; the broker
reads it without a restart.

The broker does not call the vendors itself: it forwards worker requests to
`FLEET_BROKER_UPSTREAM` (default `http://<docker0>:8787`), which must be a
model proxy that routes them to Anthropic and ChatGPT, such as Headroom (see
[Gotchas](#gotchas) and the controller guide's
[Frontier models](../controller/README.md#frontier-models-optional)).

### Web search

OpenCode workers (local, and Vapula's direct workers) search the web through
your SearXNG, never OpenCode's built-in `websearch`, which calls the hosted Exa
service (`OPENCODE_ENABLE_EXA`). With `FLEET_SEARXNG_URL` set (a SearXNG with
JSON output enabled), `deploy.sh` starts `search/compose.yml` as Compose
project `fleet-search`:
[mcp-searxng](https://github.com/ihor-sokoliuk/mcp-searxng) serving Streamable
HTTP at `http://172.17.0.1:8791/mcp`, the bridge address workers already use
for the broker.

Only after `docker compose up --wait` succeeds does the deploy write
`FLEET_SEARXNG_MCP_URL` to `~/.config/agent-fleet/search.env`, which the scanner
and Vapula units load. `fleet/opencode_config.py` then adds a remote MCP
entry named `searxng` (tools `searxng_*`) to every local OpenCode config; with
the variable unset there is no entry and workers simply have no search.
`webfetch` stays enabled. Read-only workers deny `searxng_*` along with
`webfetch` and `websearch`. Checks on the host:

```bash
curl -s "https://searxng.example.net/search?q=searxng&format=json" | jq '.results | length'   # your FLEET_SEARXNG_URL
curl -s http://172.17.0.1:8791/health
```

To turn search off without a redeploy: remove `search.env`, restart
`vapula` (the scanner reads it on its next run), then
`docker compose -p fleet-search down`.

### Gitea catalog (reusable repositories)

Workers hold no credentials, so vapulad reads Gitea for them on a listener
of its own (`go/internal/catalog`), separate from port 8800: the catalog has
no login, so it must never be on an address the LAN reaches. It serves
GET-only routes: `/search?q=`, `/readme`, `/tree`, `/file` and `/archive`
(`curl http://<docker0 address>:8794/` lists them). Nothing a worker sends is
passed to Gitea as a path, header or method, and any other method gets 405.
Every job gets the listener's URL as `FLEET_CATALOG_URL` while the catalog is
on, so a skill such as `search-first` can look in your own Gitea before
package registries.

Only owners in `FLEET_CATALOG_OWNERS` (install configuration) are listed or
served; an empty list turns the catalog off, it never means every owner.
Archived repositories count as retired: `/search` leaves them out and every
other route answers them as not found, exactly like a repository outside the
owners or one the token cannot read.

It reads with `~/.config/agent-fleet/catalog-token` (`VAPULA_CATALOG_TOKEN_FILE`
names another file): a token of a read-only service account (for example
`vapula-catalog`), not the owner's own account. That account is granted read
on the owner's repositories and organisations, and its token has only the
**Repository: Read** scope, so it can write nothing. A repository the account
was not granted read on is not in the catalog. Without that file the catalog
is off: it never falls back to the bot's `gitea-token`, which can write. The
token stays in vapulad: it is not passed to jobs, sent in a response or
logged. To create or rotate it: signed in to Gitea as the service account,
Settings, Applications, Generate New Token, Repository: Read and nothing else.
Then, from your workstation:

```bash
ssh -t $HOST 'umask 077; cat > ~/.config/agent-fleet/catalog-token'   # paste, Enter, Ctrl-D
ssh $HOST systemctl --user restart vapula.service
```

`deploy.sh` writes `~/.config/agent-fleet/vapulad-catalog.env` on the host
(`controller/scripts/catalog-env.sh` checks the values and drops a trailing
`# comment`): `VAPULA_CATALOG_LISTEN`, by default port 8794 on the host's
docker0 address (set `VAPULA_CATALOG_LISTEN` in the install configuration
for another one, or `off`), and `VAPULA_CATALOG_OWNERS`, the install
configuration's `FLEET_CATALOG_OWNERS`: the deploying machine's, else the
host's `install.env`. A change to either restarts vapulad. The address must
be a literal IP that is loopback or the docker bridge's own address (the
interface `VAPULA_CATALOG_BRIDGE`, by default `docker0`); a LAN address, a
wildcard such as `0.0.0.0` or a host name is refused by both deploy.sh and
vapulad. A refused or missing value leaves the
catalog off with a warning and never stops the deploy. With no owners, no
`VAPULA_FORGE_URL` or no token, vapulad logs `catalog off` and runs without
it. vapulad binds the address in the background, every 5 seconds for up to
5 minutes, so its start never waits for docker0; jobs may get the URL a
little before it answers.

Each request is bounded: 10 minutes for an archive, 2 minutes for anything
else. At most two archives are fetched at once; another waits 5 seconds and
then gets 503. A forge redirect is followed only within the same repository
on the forge's own host; any other answers 502. `/search` asks the forge
once per owner (owner ids are read once), then merges the matches, newest
first, up to 20. Checks:

```bash
journalctl --user -u vapula | grep -E 'catalog (listening|off)'
curl -s "http://$(ip -4 -o addr show docker0 | awk '{print $4}' | cut -d/ -f1):8794/search?q=godot" | jq '.[].repo'
```

The Python `fleet-catalog.service` it replaced (`172.17.0.1:8792`) was retired
once a real job had used the new listener (vap-y6sk): `deploy.sh` stops and
removes its unit on a host that still has one.

### GUI programs and games (Eyesol8)

Writing workers on every tier get the Eyesol8 MCP server
(`FLEET_EYESOL8_REPO`, by default <https://github.com/Yalton/Eyesol8>), which
runs a program in a private headless display and lets the agent screenshot it
and send keyboard and mouse input (`display_start`, `display_screenshot`,
`display_input`, `display_stop`, and so on). `deploy.sh` clones it on the
deploying machine at the commit pinned in `FLEET_EYESOL8_REV` and ships it in
the worker image's build context, so the host needs no access to it; a failed
fetch stops the deploy.

Workers have no GPU and no capabilities, so only Eyesol8's `xvfb` backend works
(Mesa llvmpipe, software rendering). `display_start` defaults to `gamescope`,
which fails in a worker: agents must pass `backend="xvfb"`. A Godot game also
needs `--rendering-driver opengl3`. The image smoke opens an Xvfb session,
screenshots it and sends input. To bump Eyesol8, change the pinned commit in
`deploy.sh` and redeploy. Claude Code workers can drop it with
`FLEET_CLAUDE_MCP=serena,playwright`.

The image also carries the official standard Godot 4.6.3 as `godot`, so a
worker can run a GDScript game (not a C#/.NET one) and look at it. On a fresh
checkout, import first, then start it through Eyesol8:

```sh
godot --headless --path . --import
# display_start command:
#   ["godot", "--audio-driver", "Dummy", "--rendering-driver", "opengl3", "--path", "."]
#   backend "xvfb", ready_frame true
```

Forward+ projects fall back to the Compatibility renderer this way.

### Remote MCP servers

Optional remote MCP servers for writing workers are configured in
`~/.config/agent-fleet/mcp.env`; see [remote-mcps.md](../controller/docs/remote-mcps.md).

## Usage gating

**A job on an agent over a usage line moves to the next agent.** Each
provider of `fleet.usage_guard.providers` (settings.json, editable on the
settings page) has two lines:

- `limit_percent`, the weekly line: Claude 90 percent, no line for Codex and
  Gemini. It is judged exactly as `GET /api/v1/usage-guard` judges it
  (`controller/docs/job-api.md`), so while the reading of a provider with a
  weekly line is missing or older than `max_age_minutes` (30), its background
  jobs wait too, and one alert goes out. A provider without a weekly line does
  not wait for a reading.
- `five_hour_limit_percent`, the five-hour line: 70 percent for every
  provider. Set 100 to stop only at a used-up window.

The last good reading counts for `max_age_minutes`, across restarts of vapulad
and of the broker, so a short outage holds and alerts nothing. A settings file
from before the two lines, with one `fleet.usage_threshold`, keeps that value
as its five-hour line; 0, which switched the old gate off, becomes 100.

Before each claim, vapulad judges the lines. An agent pinned to Claude or
Codex whose provider is over one starts no new background job. Each of its
queued jobs moves to the next agent in the fallback order, skipping agents
that are over their own lines. The order is `fleet.fallback_order` in
settings.json. Its default is Claude, then Antigravity (Gemini), then Codex,
then the local model (the owner, 2026-12-13, vap-vvgh). The local model is a
step only for a job that is safe for it. A size:l bead, a large job, or a bead
that has already moved up its ladder is not safe. The PR of a job that falls
to local is held for review (see "Local-model PRs wait for a frontier or owner
review"). The job keeps its place in the queue, its thread names the new
agent, and a `usage_gate` note in the thread gives the reason (the owner,
2026-12-12: move rather than wait). A job with no such agent stays queued, is
passed over so the jobs behind it start, and starts once the reason is gone.
`GET /api/threads/{id}` shows such a job's `queue.blocker` as `usage`, and
`queue.reason` says which line holds it.

**Two marks let a job past a line.** Both are set when the job is submitted.

- **Asked by the owner:** `owner_asked` on `submit_job` or the job API, with a
  few words of what was asked. The job passes the weekly line (and the wait
  for its reading), not the five-hour line, and each start is logged:
  `usage guard: owner-asked start: reason="..."`. Work an automation, a
  schedule or another bot started on its own does not carry the mark, so only
  an owner token may set it: every scoped API client that sends `owner_asked`
  is refused with 403. (`GET /api/v1/usage-guard?kind=owner-asked` still
  answers any client; it only answers and logs.)
- **Basic work:** the jobs of the API clients named in
  `fleet.usage_guard.basic_clients` (edit the file). Neither line holds them.
  Use a token of its own for the starter of sign-in renewals, backups,
  restores and outage repairs; the submitter cannot choose the mark. The
  repair job vapulad starts itself for a red default branch is basic without
  being listed; no other job of its own is.

Neither mark passes a window that is used up.

- A job whose `past_usage_gate` is `on`, or `inherit` from an agent with
  `past_usage_gate: true`, passes both lines, and the wait for a missing
  reading, and waits only when a window is at 100%. `off`
  keeps the gate even when the agent waives it. API clients cannot set `on`;
  it is the owner's.
- Local agents never wait. The frontier agent (Nova) does not wait either: it
  moves to another provider in `fleet.fallback_order`, or to local (below).
  When every one of its providers is out, only the jobs that are safe for
  local run on its local fallback. The others wait, with the reason in
  `queue.reason`, until a provider has usage again.
- A provider that needs a sign-in, or refused a job for its usage, holds
  whatever the lines say; the job starts by itself afterwards.
- A running job is not stopped by the weekly line or a missing reading. Over
  the five-hour line it is stopped at its next tool-call boundary, its work is
  saved and it goes to the next provider, if one would take it. When its
  provider refuses it at the limit, it moves to the next agent
  (`usage_limit`).
- A project's `weekly_budget_pct` and `daily_pace_pct` are stored but not
  enforced (vap-dqju.16).

**The frontier agent (Nova) picks its provider by usage.** Each time a
frontier agent (runtime `auto` or provider `frontier`) is resolved for a job
or a PR review, vapulad drops every provider in the agent's `models` that is
over a line, and runs on the first one left, Claude before Codex. A marked or
basic job sets aside the lines that do not hold it when no provider is left.
When every provider is out, it runs on its `fallback_model` on the local model
server (the owner, 2026-12-12). A provider the broker reports as not usable
(needs login, error) is left out too. An agent with a fixed provider is never
moved. A job picks its provider once, when it starts, and a PR review once per
review, so a restart or repair round never moves it to another provider
mid-run.

**Pausing an agent.** Set `"paused": true` on an agent in `settings.json`
(through `PUT /api/settings`) to stop new jobs starting for it, for example
before restarting the model server it uses. Its queued jobs wait, jobs
already running carry on, and other agents are not affected. Remove the flag
to resume. A paused agent's slot count is `store.SlotsPaused` (-1), while a
slot count of 0 still means no limit.

**Large jobs have a daily budget (vap-hms8).** A job submitted with
`large: true`, through `POST /api/v1/jobs` or the jobs MCP's `submit_job`,
must name a frontier agent (Nova, id `frontier`). Each one counts against
the day's large-job budget, `round(daily_cap * (1 - used/100))`, where `used`
is the mean of the frontier providers' seven-day usage. A provider that needs
login or cannot be read counts as 100%. The budget is set by the owner's
decision of 2026-12-12: 10 a day at full headroom, 8 at 20% used, 6 at 40%.

Past the budget, a submit is refused with 429 (REST) or a tool error (MCP),
with code `large_budget_exhausted` and `next_day_at`, and the work waits for
the next day. `GET /api/v1/large-jobs/budget` and the MCP tool
`large_job_budget` report the budget, so a dispatcher can ask before it
sends. A resubmitted `client_ref` is not counted again.

The flag is not the only test (vap-493h). A job for a frontier agent whose
task names a bead (a `bead: <id>` line) is a large job when that bead carries
the label `size:l`, whether or not the client set `large: true`. Vapula reads
the label itself from the repository's enrolled beads, on every way in: the
REST API, `submit_job`, and the web app's submit route. A `size:l` bead sent
to another agent is not counted. A bead that bd cannot show, or a repository
without enrolled beads, is not counted, and vapulad logs it.

The numbers are set in `config.json`:

```json
"large_jobs": {"daily_cap": 10, "usage_window": "seven_day", "combine": "mean", "timezone": "America/Chicago"}
```

`combine: "min"` uses the provider with the most headroom instead of the
mean. The day boundary is `large_jobs.timezone`, falling back to
`orchestrator.timezone` and then the host's zone.

## Shared skills

Fleet workers can get skills from one versioned Git repository,
`FLEET_SKILLS_REPO` in the install configuration (one directory per skill,
each with its `SKILL.md`, at the repository root; empty for none). `deploy.sh`
clones it to `~/agent-fleet/skills` on the host, or fast-forwards an existing
checkout, using the host's own SSH key. Not the bot token: any repository the
bot can see becomes a tracked fleet repository. `FLEET_SKILLS_DIR` overrides
the checkout path the controller mounts (`fleet.settings.skills_dir`).

Every worker mounts the checkout read-only:

- Claude Code workers at `/fleet-skills/.claude/skills`, loaded with
  `--add-dir /fleet-skills`. Nothing is mounted under `~/.claude`: Docker would
  create that directory root-owned inside the tmpfs home, where Claude Code
  must write.
- OpenCode workers at `~/.agents/skills`, one of OpenCode's global skill
  locations.

A missing checkout (before the repository exists, or after a failed clone)
mounts nothing: each launch logs `skills: no shared skills checkout at ...`
and the worker starts without fleet skills. A failed clone or pull only warns,
so it never stops a deploy.

Commit skills to that repository, push, and redeploy. To update them without a
full deploy:

```sh
ssh $HOST git -C agent-fleet/skills pull --ff-only
```

The mount is a live bind of the checkout, so running workers see the new
files too; Claude Code watches `--add-dir` skills and reloads them, while
OpenCode may only list a new skill to a worker started after the pull.

Only give the fleet skills that work headless: a worker has no person to ask.

### Skills copied from another repository

If some fleet skills are maintained in another skills repository, keep that
one as their source of truth and never edit the copies in the fleet skills
repository; `bin/sync-fleet-skills` overwrites them. The skills it copies are
listed in `SKILLS` at the top of the script. A change reaches workers this way:

1. Edit the skill in the source repository, commit, and push.
2. From a clean, current checkout of the source, run
   `bin/sync-fleet-skills /path/to/source --dry-run` to see the change,
   then again without `--dry-run`. It clones the fleet skills repository
   (`--fleet-skills`, else `FLEET_SKILLS_REPO` from the environment or
   `~/.config/vapula/client.env`) into a temporary directory, replaces each
   listed skill's directory with the version committed at the source's HEAD
   (so deleted files go too), pushes a branch `sync/agentskills-<commit>` and
   opens a pull request with `tea`. If the fleet copy already matches it says
   so and opens nothing. It refuses when a listed skill is missing from HEAD
   or has uncommitted files; other skills in the checkout may be dirty and
   are never copied.
3. Merge that pull request.
4. Redeploy, or pull on the host as above.

To send another skill to the fleet, check that it works headless, add it to
`SKILLS`, and run the sync.

To take one out, remove it from `SKILLS` and delete its directory in the fleet
skills repository in a pull request of its own; the sync leaves a directory it no
longer lists alone.

## The Gitea bot

The fleet authenticates to Gitea as a dedicated bot account (`vapula-bot`
here), a write collaborator on each repository it works. `python3 -m
vapula.bootstrap` sets it up (see the controller guide). Its token lives on the
host at `~/.config/agent-fleet/gitea-token`; workers never receive it, and the
controller pushes and opens pull requests itself.

Gitea token scopes are per category, not per repository: `write:repository`
grants access to every repository the account can see. A separate account
added to chosen repositories is the only way to scope an agent's reach, which
is why the bot exists rather than a "repo-scoped" token of yours.

The host's own SSH key (`~/.ssh/id_ed25519`) is for the host's Git access, such
as the skills checkout. It is a host key, never available inside worker
containers.

## The fleet scanner

`agent-fleet-scan.py` finds `agent`-labelled issues across every repository
the bot can push to, projects them into its Beads queue, claims ready work and
starts one worker per bead through `fleet/launch.py`. The architecture and its
reasoning are in [design.md](design.md).

It runs from the user timer `agent-fleet-scan.timer` (every 3 minutes; a full
sweep of every repository at most every 15, light passes over the active ones
between, see [design.md](design.md#trigger-polling-not-webhooks)) as
`~/agent-fleet/controller/agent-fleet-scan.py --token-stdin`.
Vapula also starts a scan right away (`systemctl --user start --no-block
agent-fleet-scan.service`) once the owner's change on the Projects page has
landed: a project start, hand-off or usage-gate change after its label write,
a bead pinned to an agent, or an answer to a bead's question. It does the same
when a scan's worker, review or repair container (`fleet-worker-*`) exits, so
the bead's next step does not wait for the timer; Vapula watches `docker
events` for that (`vapula/container_exits.py`, vap-emhw.2). Repeated changes
coalesce into one scan. A change while a scan runs waits for that scan to end,
then one more scan follows. Nothing starts while `agent-fleet-scan.timer` is
stopped (paused, or a deploy in progress); the timer scans once it is back.
The page shows "Starting now" until that scan ends (`vapula/scan_trigger.py`).
Workers are detached containers, so they outlive the scan; later scans read
each worker's outcome, verify the candidate in a networkless verifier and open
the pull request. Each scan also reaps orphan workers and stale verifier
containers.

**The forge `agent` issue label is retired** (owner decision, 2026-12-12).
Vapula does not turn labelled forge issues into work, and never will again:
work comes only from beads in a repository's enrolled Beads database. Labelling
an issue `agent` does nothing. To have an issue worked, file it as a bead. The
trusted-labeler settings (`fleet.trusted_labelers`,
`fleet.repo_trusted_labelers`) are no longer read.

A repository enrolled for bead intake runs whatever ready beads its database
holds, so write access to that database is the trust boundary. The fleet only attaches to databases
`beads-enroll` made: a `.fleet.json` naming one the server lacks is skipped and
alerted each scan, never created (see [beads.md](beads.md)).

The claim is the bead's, taken with `bd ready --claim` in the scanner's queue,
so a second scan while workers run skips everything already in progress. A
worker that dies or ends without a usable candidate hands its bead back as a
failed attempt; see [design.md](design.md#failure-handling).

There is no host-wide agent cap. Each agent's concurrent job limit
(Settings, Agents, `max_concurrent`) is the only one: it counts that agent's
ticket workers, reviews, repairs and Vapula's direct and team jobs. Each scan
starts agents until every agent is at its limit; reviews and repairs go before
new claims, and a full agent's beads wait while the other agents keep
claiming. Workers outlive the scan. Keep the local agent's limit within your
model server's slots; frontier tiers are also bounded by the usage gate. For a
one-off run, `--max-spawn N` caps how many one scan starts.

A worker has no time limit: one that keeps working runs until it finishes.
The only automatic stop is **Stop when quiet for** (Settings, Agents;
`idle_minutes`, default 30), which stops a worker with no output or tool
activity for that long as hung; 0 turns it off. After an idle stop Vapula
still collects whatever the worker changed and runs the verify command on it
once (no session is left to repair in). The bead's
hand-back comment says when the idle stop fired.

**Degenerate model output ends the job (vap-39xd).** A model stuck repeating
itself is not activity. Two rules watch what a turn streams, on every agent:

- Same chunk: on an ACP agent (OpenCode), the same stream chunk more than 20
  times in a row no longer resets the idle stop, and 500 in a row cancels the
  turn. Chunks of only one or two symbols ("/", "//") count as the same chunk.
- Nothing new: on every agent (OpenCode, Claude Code, Antigravity), when the
  last 8,000 characters streamed since the last tool call (whitespace
  dropped) are less than 10% new 16-character text, the turn is cancelled.
  This catches a sentence or paragraph repeated in a loop. Normal work,
  repetitive code included, scores far above that.

On OpenCode, the first time a fresh session in the same agent and workspace
gets the task again, with a note to check the changes already made; the
looping context is dropped. This is recorded as a `model_retry` event. Only
one restart is made per run, even across a vapulad restart. If the fresh
session degenerates too (or a Claude Code or Antigravity turn degenerates at
all), the job fails as `model_degenerate`. Its reason names the agent, the
model and what repeated, and it is not run on that model again. A direct or
project job moves once to the next provider's agent (the usage fallback
order, `fleet.fallback_order`); a local agent has none, so its
job stays failed. A bead skips its second try on the same agent and moves
straight up its repository's ladder, or is labelled `fleet:failed` at the
top. A frontier worker's
credential grant lasts 30 days and is revoked when the run ends, so it never
cuts a run short. If Vapula's own broker refuses the agent anyway (a stale
or spent grant, too many requests at once, a login or vendor outage; Claude
Code reports these with `"api_error_type":"fleet_broker"`), the job is
requeued as `broker_refused` and gets a fresh grant on its next run; after
the infrastructure requeue limit it goes to the owner as
`broker_refused_exhausted`. A request the broker never forwards (a model or
route it does not allow) goes to the owner at once as `broker_policy`. An
older settings file that still has `max_runtime_minutes`
loads with the key ignored.

### Bot access on the owner's new repositories

vapulad adds the bot as a write collaborator on the owner's new
repositories when it starts and every 10 minutes after
(`go/internal/maintenance/bot_access.go`, vap-ygek.24), so a job on a new
repository can push its branch without granting by hand. The owner's
repositories are those the owner account owns and those of every
organisation `fleet.org_owners` names the owner of. Gitea personal repositories share only through per-repository
collaborators and the bot cannot add itself, so this step uses a separate
**owner token** at `~/.config/agent-fleet/owner-gitea-token` on the host
(`VAPULA_OWNER_FORGE_TOKEN_FILE` overrides the path). vapulad reads it on each
pass, so a replaced token needs no restart. It does nothing else.

**The owner token is an owner-held exception** (decided by the owner on
2026-12-13). Every other agent and service uses its own non-admin forge
account; this file alone is a token of the owner's admin account. The owner
holds it: only the owner creates or replaces it, and it lives only on the
Vapula host, in a file with mode 600. Its only use is the bot-access pass in
`go/internal/maintenance/bot_access.go`, which adds the bot as a collaborator
on the owner's new personal repositories, because Gitea personal
repositories share only through per-repository collaborators. Nothing else
in Vapula may read or use it; new code that needs forge access gets its own
account.

What it does:

- Reads the owner's login (`GET /user`) with the owner token and the bot's
  login from the bot token. Neither is hard-coded.
- Lists the owner's repositories (`GET /user/repos`, every page, at most 20)
  and keeps those the owner owns that are not archived, not empty and not in
  `fleet.bot_grant_skip`.
- Grants only where the bot has no collaborator access at all:
  `GET /repos/{owner}/{repo}/collaborators/{bot}` returns 404, or, when that
  check is not decisive, `.../permission` says `none`. Then it sends
  `PUT /repos/{owner}/{repo}/collaborators/{bot}` with `{"permission": "write"}`.
  **It never changes an existing permission.** A repository where you gave the
  bot read access on purpose stays read-only, on the skip list or not.
- Logs each grant in vapulad's journal as
  `bot access: gave vapula-bot write on example-owner/<repo>`.
- Has limits: at most 10 grants per pass and a 30 s timeout on each call.
  Anything left over is picked up by the next pass.

**Archived repositories are skipped** (vap-nu7j). An archived repository is
read-only whatever access the bot has, so no worker could push to it. Every
scan, full or light, leaves such a repository out of its tracked set: no issues
are synced and no repo beads are claimed there. Its open queue beads are given
the `fleet:repo-archived` label, which dispatch never claims. A bead can name
the repository by the name it had before a transfer, for example
`example-owner/example-app` after a move to `Archive/`. So the scan looks up
each untracked repository that still has open beads, and Gitea follows the
rename. Each skip is logged as `skipping archived repo <repo>: …`. Beads already
claimed, and closed beads, are left as they are. If the repository is
unarchived, the label is taken off by the next scan.

A missing, empty or unreadable token, or one Gitea refuses (401/403, which
includes a token without `write:repository`), is logged once in vapulad's
journal (`bot access: ...; grants skipped`) and logged again only when the
problem changes. Other Gitea errors are logged per repository and retried on
the next pass.

The skip list is `fleet.bot_grant_skip` in vapulad's `settings.json` (in
its state directory), a list of `owner/repo` names matched without case. When
it is unset, only `agents/Vapula` is skipped. List the repositories the bot must never get write access to, such
as private notes or a repository you want only read access on, and keep it
there before you create the owner token. The settings page does not edit it;
edit the file, and a later save from the page keeps it:

```json
"fleet": {"local_endpoint": "http://model-host.example.net:8080/v1",
          "bot_grant_skip": ["example-owner/private-notes", "example-owner/website"]}
```

**Other accounts on new repositories** (vap-vq55). Agent runtimes and
services that use their own forge accounts need access to the owner's new
personal repositories too; organisation repositories are covered by teams.
List them in `fleet.extra_collaborators` in `settings.json`, and the same
pass grants each one, by the same rule as the bot: only where the account has
no access at all, never changing access it already has, skipping the same
repositories, and logging each grant as
`bot access: gave <login> <permission> on <owner>/<repo>`. The 10 grants per
pass count every account together.

```json
"fleet": {"extra_collaborators": [
  {"login": "example-agent", "permission": "write"},
  {"login": "example-reader", "permission": "read"}]}
```

`permission` is `read` or `write`; admin is never granted. A list longer
than 50, an invalid login, a login listed twice or another permission is
refused on save from the settings page, and, if the file was edited by hand,
stops the whole pass (logged once as `bot access: fleet.extra_collaborators:
...; grants skipped`) until it is fixed. A UI save keeps the list.

**Creating the owner token.** The owner does this once; `deploy.sh` never
creates it. Signed in to Gitea as the owner, open Settings → Applications.
Generate a token with the scopes `write:repository` and `read:user`, then save
it on the host:

```sh
ssh -t $HOST '~/agent-fleet/current/bin/vapula forge-token --file ~/.config/agent-fleet/owner-gitea-token'
# paste the token at the prompt
```

The next scan uses it. Delete the file to turn the grants off; the scan then
alerts once and carries on.

### Moving a repository to another owner

A Gitea transfer (for example `example-owner/watchtower` to `example-org/watchtower`) keeps the bot as a collaborator, so the scanner keeps seeing the repository under its new name. Vapula follows the API's redirect from the old name to the new one, so a stored or typed old name still resolves. What still carries the old name is state the fleet and Vapula keep themselves: Vapula's database rows, the fleet queue's finished beads, the Beads memory workspace, scanner state files and `settings.json` entries. Move it after the transfer, on the controller host, with Vapula stopped:

```
cd ~/agent-fleet/controller
set -a; . ~/.config/agent-fleet/install.env; set +a   # GITEA_URL, to check the new name's spelling
python3 -m fleet.repo_moved example-owner/watchtower example-org/watchtower            # lists what would change
systemctl --user stop vapula
python3 -m fleet.repo_moved example-owner/watchtower example-org/watchtower --apply
systemctl --user start vapula
```

Spell both names exactly as Gitea does; the scanner keys its state files by that spelling, and the command refuses a spelling Gitea or the fleet's own records disagree with. It holds the scanner's lock while it runs. It refuses, changing nothing, while a scan is running, while the fleet or Vapula still has live work under the old name, or when state already kept under the new name would clash. A dry run lists every planned change and each clash, then exits 2 if anything clashes, as `--apply` would, so a script can gate `--apply` on the dry run's exit status. A clash is usually a stale entry under the new name; remove it and run again. SSH remotes are not redirected: repoint clones with `git remote set-url origin git@HOST:NEWOWNER/NAME.git`. If the new owner is an org, add it to `BEADS_OWNER` (comma-separated) on each client.

### Owner decisions and the fork token

An abandoned dependency gets an owner-decision issue labelled
`maintenance-decision` and never `agent`. The owner answers it with exactly
one label: `maintenance-choice:swap`, `maintenance-choice:fork` or
`maintenance-choice:remove`. The scanner reads the issue timeline and acts only
when the repository owner added that label (not the bot, not a collaborator,
not a trusted labeler). It then adds `agent` itself, and the next sync creates
the bead with the choice after checking the timeline again. Two or more choice
labels get one comment asking for a single choice and nothing else. If someone
other than the bot adds `agent` before the owner has chosen, the scanner
removes it and says why, once. On an organisation-owned repository the owner is
the login `fleet.org_owners` names for that organisation; **when it names none,
choices there are not acted on**, and the scan log says so.

For "remove", the worker records what users lose as `users_lose` in its
outcome file (status `removed`). The change is refused until it does. The list
is kept in bead metadata (`maintenance_users_lose`) and in the worker's final
report. It does not reach the PR body yet.

For "fork", the controller creates the fork on Forgejo under the owner's
account before the worker starts. It names it `<owner>/<upstream-repo>`, or
`<owner>/<upstream-repo>-fork` when that name is taken. It migrates it from
GitHub (`mirror: false`), gives the fleet bot write access, and then, as the
bot, opens an enrollment pull request on it adding `.fleet.json` with
maintenance on. The fleet never merges that PR: the owner protects the fork's
default branch and merges it. Running it again finds the fork and the PR and
creates neither again. An empty fork (a failed migration) stops the bead with
the reason, as do three failed attempts in a row.

Forgejo does not let one user create repositories in another user's namespace,
so this needs **the owner's own token** at `~/.config/vapula/fork-token` on
the host. It does exactly two things: the migrate call, and adding the bot as a
write collaborator on the fork. Everything else uses the bot's token.
`deploy.sh` never creates it. With no token, the bead is marked `agent-stuck`
with a reason pointing here. The fleet never falls back to another token. The
owner mints it once, with repository write scope:

```sh
ssh gitea.example.net 'docker exec -u git gitea gitea admin user generate-access-token \
    --username example-owner --token-name vapula-fork --scopes write:repository --raw' \
  | ssh $HOST 'umask 077; mkdir -p ~/.config/vapula; cat > ~/.config/vapula/fork-token'
```

That runs the Gitea CLI inside a Gitea container named `gitea`; adjust it to
how your Gitea runs, or generate the token in the web UI (Settings,
Applications) with the same scope and save it to the same file.

Then remove `agent-stuck` from the bead. The next scan creates the fork.

### What a stopped worker said

Stopping a worker removes its container and, with it, the Docker log that
holds a Claude Code worker's whole conversation. Before every stop the scanner
therefore saves the log to
`~/.local/state/agent-fleet/worker-transcripts/<container>--<repo>-<bead or issue>.log`
(under `FLEET_STATE_DIR`; a worker with no known bead is just
`<container>.log`). The scan log prints `transcript saved to <path>` and the
queue bead carries the path as `worker_transcript`. The file starts with
`# key: value` lines (conversation, repo, bead, phase, the worker's final
status), then the last 2 MB of `docker logs --timestamps`; an OpenCode worker's
conversation events follow as JSON lines, again at most the last 2 MB. Known
credentials and common token shapes are replaced with `[redacted]`. Transcripts
are deleted after 14 days, and only the newest 300 are kept. A transcript that
cannot be saved is reported as `transcript not saved (...)` and the stop goes
ahead. Workers Vapula runs for jobs are not covered; their conversations are
in Vapula's own store.

### How a job's tests run

Each job gets one worker container (`fleet-worker-<hash>`). It starts with an
idle process under `--init`, and the agent, its repair turns and the repo's
verify command run inside it with `docker exec`. The tests therefore see what
the agent installed, inside `/workspace` and outside it, with the same
network. There is no second, offline test environment and no classifier
sorting failures into kinds: CI and the pull request are the independent check.

Before the agent starts, Vapula installs the Python dependencies the
repository declares, read from its files with no per-repository setting:
`pyproject.toml` (`dependencies`, every `optional-dependencies` extra and every
`dependency-groups` group) and `requirements*.txt` (top level and
`requirements/`). They go into the worker's user site with pip in one run; if
that fails, each part is installed on its own. The project itself is not
installed. The output streams to the thread as `verify` tool events. A restart
during the install runs it again (`deps_set_up` in job.json). A failed
install does not stop the job: the agent can still install what it needs.

The first prompt also tells the agent to try what it built: start the
program, use the changed path the way a user would (Playwright for web pages,
eyesol8 or `godot --headless` for games and GUIs, real input for commands),
and record the steps in `.fleet-evidence/tried-it.md`, or one line
`Not user-reachable: <why>`. The `.fleet.json` key `try_command` tells it how
the program starts; without it the agent works that out from README.md or
AGENTS.md. The record is shown on the pull request under **Tried it**, as
inert indented text, and `.fleet-evidence/` is never committed. Bench jobs
get no try-it step.

When the agent ends a turn with changes on disk, Vapula commits them as a
work-in-progress commit and runs the verify command (`verify_command` in
`.fleet.json`, else `pytest` for a `tests/` folder or `go test ./...` for a
`go.mod`). Its output streams to the thread as `verify` tool events, so a test
run that prints keeps the idle timer alive and one that hangs silently ends at
the idle stop. Tracked and untracked files the run left are then removed
(`git checkout -- .` and `git clean -fd`); ignored files such as installed
dependencies stay.

A job's own working notes never enter a commit of any target repository,
whatever that repository's `.gitignore` says: `.scratch/` (the agent's working
space) and `.fleet-evidence/` are excluded from the checkout's status at job
start, unstaged by every commit step, and left out of the "did the worker
change anything" checks. A job whose only change was such files ends `no
changes` and opens no pull request (CIT-694: a run of 269 `.scratch/` files
once became yalt/orchestrator PR 166).

- **It passes:** the work-in-progress commits are squashed into one commit,
  force-pushed to `vapula/<bead>`, and the PR goes through the normal CI and
  merge path.
- **It fails, but only on a host hiccup:** when the command's last step is
  `go test ...` or `pytest ...` (also `python3 -m pytest`) and the output names
  the failed tests (`--- FAIL: TestX` with its `FAIL\t<package>` line, or
  `FAILED <id>`), those tests are rerun once on their own, keeping the
  command's `cd` steps. If they pass, the run counts as passed and the PR body
  names them as flaky. Build, setup, vet, collection and fixture errors, more
  than 20 failed tests, and commands joined with anything other than `&&`
  are never rerun.
- **It fails:** the output goes back into the agent's same session as its next
  prompt (up to two repairs). On the first failure Vapula also runs the
  command on the base branch in the same container and tells the agent
  whether those failures already happen without its change; the agent decides
  which failures are its own and says which already existed.
- **It still fails after the repairs:** the PR is opened with a `WIP:` title,
  which Forgejo and Gitea refuse to merge, and its body quotes the failing
  output. Vapula never merges it, the bead stays open, and the item goes to
  the owner as `verify_failed_pr_open`. A later run that passes rewrites the
  title without `WIP:`.
- **The worker image lacks a tool:** the command fails as it does on the base
  branch, with the same exit code, because a program is not found (also after
  one repair turn) or there is no Docker daemon. With CI workflows in the repository, Vapula opens a
  normal pull request whose body names the command that could not run, and the
  checks judge it: green on the pushed commit merges it as usual (review and
  merge authority still apply), red gets the CI repair rounds. With no check
  on that commit, or checks still running at the wait limit, nothing is merged,
  the title gets `WIP:` and the job ends `verify_failed_pr_open`. With no CI
  workflow, or for a missing network, it ends that way at once. Green checks say nothing about what the command does after the missing
  tool (`a && b`), so the repository's CI has to cover it.

Before the squashed commit is made, and before a CI repair round's commit is
pushed, Vapula checks the change itself:

- **Credentials.** A change that adds a Google sign-in file
  (`oauth_creds.json`, `google_accounts.json`, `mcp-oauth-tokens.json`), a
  path in agy's credential home, or a line that holds a Google OAuth token or
  the job's own broker grant is not published. The item goes to the owner as
  `credential_check` / `credential`, naming the files but never the secret
  (`go/internal/scheduler/credentials.go`).
- **Standard-library fakes in tests.** Lines the change adds to Python test
  files (`test_*.py`, `*_test.py`, anything under `tests/`, `conftest.py`,
  `sitecustomize.py`) are read for fakes of the standard library under test:
  `hashlib.sha256 = ...`, `patch('json.loads')`, `monkeypatch.setattr(math,
  ...)`, writes to `sys.modules`. Patching the project's own code, and the I/O
  boundary modules (`os`, `subprocess`, `time`, `socket` and the like), is
  allowed. A flagged change is not published; the item goes to the owner as
  `tamper_check` / `tamper`, naming each file and line. The rules are in
  `go/internal/scheduler/tamper_check.py`, run with the host's `python3`
  (3.10 or newer). If that cannot run, the change is not published either
  (`tamper_check` / `env_error`). A change with no Python test lines never
  runs it.

### Resuming a stuck bead

A stuck bead stays `in_progress` with its candidate kept. Removing
`agent-stuck` resumes it only for these holds (the bead's `publication_state`):

- `repair-stuck`: the retained candidate gets a fresh in-place repair, or a
  conflict repair goes back to waiting for CI.
- `ci-wait-stuck`: after the workflow or runner is fixed, the candidate waits
  for CI again with a fresh deadline.
- `merge-conflict`: after the conflict is resolved on the branch, the
  candidate waits for CI again. If it still conflicts it is marked again,
  with a fresh budget of conflict repairs.
- `test-tamper`: after the work is fixed or clarified, the refused
  candidate is dropped and the bead is queued from the start.

Every other hold ignores the label: failing at the top of the ladder,
exhausted CI remediation (the attempt count is kept in pull request comments),
and a closed pull request. Fix those by hand. A green, mergeable pull request
from the bot still merges while its bead is stuck. An enrollment hold clears
by itself once `.fleet.json` is fixed. The stall notice on the issue says
which of these applies.

#### Every PR is reviewed before it merges (vap-fx5p)

Once CI is green on a job's pull request, a reviewer agent reviews it before
vapulad merges it, or before it is handed to the owner where git authority
leaves the merge to the owner. Direct jobs from the jobs MCP are reviewed the
same way. A WIP PR (verify still failing) goes to the owner unreviewed.

- **Who reviews.** On devbox it is Nova (the frontier agent) for every job,
  local jobs included (`{"*": "frontier"}`, the owner, 2026-12-12), so the
  reviewer follows the usage rule under Usage gating.
  `fleet.review_agents` in `settings.json` maps an author
  agent ID to its reviewer, with `"*"` for every other author, for example
  `{"local": "claude", "*": "codex"}`. With no entry, or one naming an
  unknown or archived agent, the author's own agent reviews in a fresh
  session. A reviewer on a paid provider gets its own broker grant for the
  review only.
- **How.** The reviewer runs in the job's worker on the PR's head commit,
  in a fresh session (never the author's conversation), with the task and
  the diff, which vapulad writes to `.fleet-review.diff` (the worker's own
  git directory does not follow the commits vapulad pushes). It writes its
  verdict to `.fleet-review.json` with a per-review nonce from
  its prompt, so a file the author planted is refused. When a hook or rule
  of the repository refuses that file, the reviewer ends its answer with the
  same JSON instead, and vapulad takes it from there; the nonce still has to
  match (vap-wvlb). A reviewer that finishes with no usable verdict either
  way moves the review to the next provider, as a provider failure does;
  only when none is left does the PR go to the owner as `review_failed`,
  naming the providers tried. A review that moves to Gemini runs in the
  job's container, which may have been started for Claude or Codex: the
  container is then started again with the Antigravity sign-in mounted (the
  checkout is a bind mount, so nothing is lost). A reviewer whose provider
  refuses the sign-in marks that provider signed out for the fleet, so the
  next review or job leaves it out without spending a turn, and Settings →
  Providers shows it as **Sign-in expired** with **Sign in again**
  (vap-tbsm). Afterwards the
  checkout is reset to the reviewed commit, so nothing the reviewer changed
  is published, and the file is never committed.
- **The verdict** is posted on the PR as a comment (`Vapula review: approved`
  or `changes requested`, with the findings) and in the thread as a
  `pr_review` event. It is a comment, not a forge review: the bot account
  opened the PR, and forges refuse an approval on one's own PR. The gate is
  vapulad's saved verdict in `job.json`.
- **Changes requested.** The findings go to the author agent as a repair
  round, like a CI repair: its fix is pushed as `Address review on PR #N
  (round K)`, CI runs again, and the new head is reviewed again. After
  `max_review_repairs` rounds (2) the PR goes to the owner, open, as
  `review_changes_requested`.
- **Follow-ups, not repairs (vap-bc0j).** The author works in its checkout
  only: it cannot reach hosts, use credentials it was not given, change
  another repository or file beads. When the task asks for such work, the
  reviewer lists it under `follow_ups` (title, description, `hands_on` when
  it needs a host, a credential or another repository) instead of asking for
  changes, and judges the PR on the rest. vapulad files each follow-up as a
  bead in the job repository's beads, at most 5 per review and each title
  once per job, and lists the bead ids in the review comment. Labels come from
  `fleet.follow_up_labels` (default `["fleet:follow-up"]`; `["-"]` for
  none) plus `fleet.hands_on_label` on a hands-on one (default
  `agent:hands-on`, which intake leaves out of the
  fleet, vap-9m7t; `"-"` for none). A follow-up that could not be filed (no beads
  enrolled, bd failed) is named in the comment as `not filed` and tried again
  by the next review. Before this, such a request sent the author into repair
  rounds it could never pass, and the leg stalled as a `Stalled:` bead for
  the owner (homelab-xqmw).
- **Review again.** A job whose PR passed its checks but whose review did
  not finish (`review_failed`), or whose review repair round did not finish
  (`review_repair_failed`, for example a killed agent: nothing of the repair
  was pushed, vap-tc5d), shows **Review again** on its page beside
  **Retry** (`POST /api/threads/{id}/review-again`). It reruns only the
  review of the PR as it stands: the job starts from a fresh checkout of the
  PR's branch, skips the agent, and goes through CI, the review and the
  merge. The review still skips the model that wrote the PR, read from the
  job's last run. Red CI or requested changes go to the author as usual.
  **Retry** still reruns the whole job, and a message or a hand-off after a
  Review again runs the agent (vap-iu4c).
- **No verdict is not approval.** A verdict that cannot be used (no file,
  wrong nonce, not approve or request_changes) gets one more turn to fix it.
  A reviewer that does not finish, or still leaves no valid verdict, sends
  the PR to the owner as `review_failed`, unmerged.
- **A provider fails.** A reviewer whose provider stops it (usage limit,
  refused model, expired sign-in, or an outage that outlasts
  `frontier_retry_window`) reviews again on the next provider the reviewer
  agent names (Nova: in `fleet.fallback_order`), with a grant of its own
  there, and on its local fallback model when none is left. The provider and
  model that wrote the PR never review it. A failure on local, or a fourth
  one, sends the PR to the owner as `review_failed`, naming what each
  provider said (vap-m8ue).
- **The author's provider fails.** The same failures move a writing job to
  the next provider its agent may use; the failures are kept on the job, and
  when every provider has failed the job goes to the owner with what each
  one said. When every provider the agent may use needs a fresh sign-in, the
  job waits and starts by itself after the sign-in.
- **A sign-in expired.** Settings → Providers lists each provider's sign-in
  state and the agents it affects; an agent on a signed-out provider says so
  where its model list would be. **Sign in again** runs the provider's own
  sign-in tool through the broker with no terminal: open the sign-in page it
  links, sign in, then paste the code that page shows (Claude), enter the
  code the button shows (Codex), or paste the code or the full address of
  the page Google ends on (Gemini). The old login stays until the new one
  works, an unfinished attempt stops after 15 minutes, and jobs waiting for
  the sign-in start by themselves once it works (vap-c4f8). Gemini's button
  needs the fleet's Antigravity home to exist, so the very first Gemini
  sign-in on a new install is still `scripts/antigravity-login.sh login` in a
  terminal (vap-mcxm).
- A rebase onto the base after a merge conflict is not reviewed again; it
  brings in only the base's commits, and at most a commit regenerating arc's
  architecture blocks.
- A rebase that conflicts only in arc's generated blocks resolves itself
  (vap-h959). Parallel PRs routinely conflict in the architecture map's file
  and symbol counts: the `// arc:likec4:begin`/`end` block of
  `architecture/*.c4`, or the `<!-- arc:begin -->`/`end` block of
  `ARCHITECTURE.md`. When every conflicted file has such a block, and the
  job's commit changed nothing outside it, the base's version is kept and the
  rebase goes on. A commit left empty is skipped. Then
  `arc sync --push=false --quiet && arc render` runs in the job's worker
  container, the regenerated files are committed, and the PR is reverified
  and pushed. Any other conflict, a repository without `.arch/registry.yaml`,
  or a job without a worker container aborts the rebase as before
  (`rebase_conflict`). So does a failed regeneration, which first puts the
  checkout back on the unrebased branch. Only `architecture/*.c4` and
  `ARCHITECTURE.md` are ever resolved. The worker image's arc (`deploy.sh`
  `ARC_REV`) may be older or newer than the version a repository's CI pins.
  If CI then rejects the regenerated map, the job takes the normal CI-failure
  route.

#### Local-model PRs wait for a frontier or owner review (vap-vvgh)

The owner's decision of 2026-12-13 (yalt/map
`decisions/2026-12-13-survive-a-frontier-outage.md`): a job whose agent ran
on the local model never has its PR merged by vapulad on its own, whatever
the repository's `git_authority.merge` says.

- **In the job.** The PR is still reviewed. When the reviewer ran on a
  frontier provider and approved, the PR merges as any other does. When the
  reviewer ran on the local model (its frontier providers were out of
  usage), or there was no review, the job ends `done`/`pr_opened` with
  error kind `held_for_review`. The PR stays open and gets the label
  `fleet.held_review_label` (default `fleet:needs-review`; `"-"` for none).
  In a repository where the owner merges, the PR gets the label too and
  waits for the owner as before; it is not queued for a frontier review.
- **When frontier usage is back.** On each owner-PR pass (every few
  minutes) vapulad asks which agent can run on a frontier provider now:
  `fleet.held_review_agent` when set, otherwise the first active, unpaused
  agent on a frontier provider of `fleet.fallback_order` (default
  `claude, antigravity, codex, local`) that is over no usage
  line ("Usage gating"). The broker meters Claude and Codex. Antigravity,
  which it does not meter, counts as having usage until it refuses a job
  (below). When the broker cannot be read, no agent counts. The held job is then queued again on that agent
  (phase `frontier_review`), on the same branch. The agent is told that the
  local model did the work, and that it should review it and fix what is
  wrong. Its run is a frontier job, so its PR is verified, reviewed and
  merged under the repository's git authority.
- **Limits.** Each held job gets at most two frontier runs. After that, or
  while no frontier agent has usage, its PR waits for the owner. A review
  run that no frontier provider could take (each refused it for usage, or
  none had usage when it started) goes back to waiting as held and is not
  counted. A PR the owner merges or closes in the meantime settles the job
  as usual.
- **A provider that refuses a job is out for an hour.** When a provider
  refuses a job for its usage or rate limit, vapulad counts it as out of
  usage for an hour (`go/internal/server/provider_refusals.go`), on top of
  what the broker reports, and also while the broker cannot be read. This is
  how the fleet learns that Antigravity is out. Nova leaves the provider out
  of its models and runs the job again itself, on its next provider. A job
  not safe for the local model then waits (the unsafe-only hold, whatever
  `past_usage_gate` says). If such a job still finds only the local model
  when it starts (the broker went down, or a provider went out since the
  claim), it is requeued (phase `no_frontier`). After four such starts, or
  four refusals in a row, it goes to the owner.
- **A drill shows the held path on purpose (vap-htif).** Tick the providers
  under Usage drill on the Settings page's Fleet tab and save (vap-f4r8); the
  Other configuration tab then lists the drill under Needs your attention.
  The same setting, on the host, is
  `fleet.drill_frontier_out` in vapulad's settings file: a list of providers
  (`["claude", "antigravity"]`) or to `["*"]` for every frontier provider.
  That file is `settings.json` in `VAPULA_STATE_DIR`; `vapula config show`
  prints its path as `settings_file`. A host that ran the retired Python
  controller may still have an older `fleet-settings.json` elsewhere, which
  nothing reads: a drill set there does nothing (vap-mglj). Before
  submitting a drill job, run `vapula config show` and check that
  `drill_frontier_out` says `on:` with the providers, and that the
  frontier agents' `runtime` lines show the local model.
  vapulad then treats them as out of usage, as in a real outage: Nova runs
  on its local fallback, an agent pinned to a drilled provider holds its
  queued jobs (even with `past_usage_gate`) and reviews on its local
  fallback, unsafe jobs wait, and no agent counts as a held-PR reviewer. A
  local job's PR is therefore reviewed on the local model and held with the
  label; the review comment names the reviewer agent and the provider it ran
  on (`reviewer: frontier on local`). The broker's own report is ignored for drilled providers, and the
  drill holds while the broker cannot be read. To end the drill, remove the
  key or set it to `[]`. The file is read on each check, so the change
  takes effect at once, with no restart; on the next owner-PR pass the held PRs get
  a frontier review. Live check: set `["*"]`, submit a local job on a
  scratch repository, see the PR labelled and open, clear the setting, and
  see it reviewed and merged.

#### What a CI repair is told about the failure

When CI fails on a pull request that vapulad may merge itself, the job is not
failed at once: an agent run in the same worker repairs it, up to
`max_ci_repairs` rounds (3). A worker cannot open the job log links on its
pull request (the repository is private and the worker has no forge login),
so vapulad reads each failed job's log through the Actions API first
(`/actions/runs` maps the status link's run number, its `index_in_repo`, to
the run id, then `/actions/runs/<id>/jobs` and `/actions/jobs/<id>/logs`;
`go/internal/adapters/ci_logs.go`). The prompt holds the task, the failing
lines and the end of each failed log, with the forge token redacted. When no
log can be read, it says why and asks the agent to reproduce the failure
locally.

Each round runs the verify command after its turns like the first run, then
its changes become one commit, `Fix CI on PR #N (round K)`, pushed to the PR
branch, and vapulad waits for CI again. A round that changes nothing fails the
job, quoting the agent; a round whose agent does not finish, or whose push
fails, goes to the owner with the PR left open. The round count is saved in
the job's `job.json` before the agent starts, so a restart follows the same
round instead of starting another. A pull request left for the owner to
merge waits for CI the same way and gets the same rounds, so the owner is
handed it green; vapulad never merges it. If CI runs into
`ci_wait_timeout` or `ci_queue_timeout`, it is handed over as it is. If the rounds run out, the
job goes to the owner as `ci_failed` with the failing lines and the PR left
open. vapulad keeps checking a handed-over PR every 5 minutes. If its CI
turns red later, for example after a re-run once the base branch moved, the
bead gets a note with the failing lines and the label `needs-owner`. That
happens once per red head commit, and the PR stays followed until it is
merged or closed.

A pull request that conflicts with its base and is also red gets no CI
repair: a CI fix would still leave it unable to merge. Once it has conflicted
on the same head for two scans it is marked `merge-conflict`. Its one bounded
conflict repair is then told the CI failure too, with the same log excerpt, and
fixes both. Only a conflicted pull request whose checks are still pending (or
never ran) past the CI deadline is handed back.

A conflict worker that finishes without a usable resolution (conflict markers
or unmerged paths left, or nothing merged from the base) is retried once on
the same head, told what was wrong and what the first worker last said. The
reason is kept as `conflict_retry_reason`. A second such finish is marked
`repair-stuck`; its reason names the files that still had conflict markers and
quotes the worker's final message. Where the two sides contradict each other
(both created the same file with different behavior), the worker is told the
base wins and the pull request's additions are refitted onto it.

#### A repo bead rebuilt after its conflict repairs fail

When a repo bead's pull request (branch `bead/<id>`) still conflicts after its
two conflict repairs, or the second repair leaves no usable resolution, the
bead does not go to a human yet. The scan comments on the pull request, closes
it unmerged, notes that on the server bead, and queues the bead again from
nothing: a new worker starts from the integration branch as it is now and is
told that an earlier attempt was discarded and to build on what is there. The
new candidate replaces the old `bead/<id>` branch and gets a new pull request.

This happens once per bead. The mirror records it as `conflict_rebuild`
(`closing` until the pull request is closed, then `yes`) and
`conflict_rebuild_pr` (the pull request the fleet closed, which is never read
as a human's close). If the rebuilt work conflicts again and its repairs fail
too, the bead is handed back as before, and the reason says it was already
rebuilt once. Removing `human` and `fleet:failed` after that makes one rebuild
available again.

Not rebuilt, and handed back as before: issue-sourced and maintenance pull
requests, a pull request that carries a commit someone else pushed
(`outside_head`), and a conflict resolution that fails verification (see the
next section: that pull request stays open for `fleet:adopt-head`).

#### A repo bead given up after a failed conflict resolution

When a conflict worker's resolution fails verification on a repo bead, the
fleet gives the bead up (`fleet:failed`, `human`) but leaves its reviewed pull
request open. Removing those two labels starts the work again from nothing.
To keep the pull request instead:

1. Push a fixed merge commit to the bead's branch (`bead/<id>`).
2. On the server bead, add `fleet:adopt-head` and remove `human` and
   `fleet:failed`.

The next scan claims the bead, reopens its mirror and returns the
publication to waiting for CI on the head you pushed, with no builder or
reviewer run. That head's CI is its gate, as for any commit pushed to a
fleet pull request, and the pull request merges when it is green. A head
that still conflicts gets a new bounded conflict repair. The scan removes
`fleet:adopt-head` when it acts on it. If the pull request is no longer open,
or the bead's last run was not a conflict resolution it gave up on, the scan
hands the bead back with `human` and a note saying why.

### Red default-branch CI

Fleet merges are checked on the integration branch. The default branch's own
workflows, often upstream ones a fork inherits, run only after the owner merges
the review pull request, and nothing else reads them. So every maintenance
scan, due or not, reads the combined status of the default-branch head
(`fleet/maintenance_ci.py`). A `failure` or `error` starts an episode. The
episode files one issue, "Default branch `<branch>` CI is failing", labelled
`ci-failing` and never `agent`, so no worker takes it. The scan also records an
alert on every scan while the branch is red; the alert list counts the repeats.
Pending or missing statuses leave the episode open. The next green status
ends it (the owner closes the issue), and a later failure files a new issue
that links the previous one.
The episode is kept in the repository's maintenance scan state (`default_ci`).
If the status cannot be read, the scan log says `default-branch CI not read`
and the scan goes on.

## Team jobs

A team job lets several agents work one request across up to five
repositories. In Vapula, open Team jobs, then New team job, describe the
request and pick the repositories. A lead agent splits the request into
pieces; builders build them; a piece reviewer checks each one; a final reviewer
checks the whole. Everything runs through the same Vapula as chats and
direct tasks. The usual usage gate applies, and each active worker uses a slot
on the agent that runs it. Set the **Concurrent job limit** for each contact in
**Settings → Agents**. The default is 2 for local agents and 3 for frontier
agents. When an older file has `fleet.max_direct_workers`, the upgrade copies
that value to agents without an explicit limit and removes the legacy key. If
you roll back to an earlier Vapula build after this upgrade, restore the
last-good copy of `settings.json` before starting the older build, since
previous releases reject the per-agent `max_concurrent` schema.

### The team

A team is a lead, one to eight builders, a piece reviewer, a final reviewer and
`max_parallel` (1 to 8), the number of pieces built at once. Its effective cap
is bounded by the combined limits of the distinct active agents on its roster.
Each piece still needs a slot on its assigned builder or reviewer. The default
team is the **Default team** tab in Settings
(the `team` section of the fleet settings; `GET /api/settings` returns it, and
an old settings file gets one filled in on upgrade). A new job copies the
default team and keeps its own copy, so changing the default never touches jobs
already running.

To change one job's team, open the job and press **Change team**. That edits
only this job, can add or remove repositories, and wakes a job that needs you.
Every agent in a team must be unarchived and take direct tasks, or the job (or
the change) is refused. The lead is shown the team's builders cheapest tier first and picks a builder for each piece. Every model the fleet runs is an agent you can see in Fleet settings: nothing
reviews on a model that no agent has. If the piece reviewer would run the
same model that built the piece, another fleet agent reviews instead: the
first unarchived local agent that takes direct tasks and runs a model none of
the piece's builders used. That agent is the review's agent, so the piece's
note ("reviewed by Qwen (@qwen) instead of Forge: same model as the builder"),
the task map and the timeline name it. A different model is preferred, not
required: when no such agent exists, the team's piece reviewer reviews on the
builder's own model, and the piece's note, the review attempt's detail and the
job's timeline say it was a same-model review. If a piece's reviewer fails and
no other reviewer can replace it, the retry falls back once to the builder's
own local agent, unless the failed review already ran on its model; a second
failure sticks the piece (see States). To avoid same-model reviews, add a local
agent on another model in Fleet settings. A leftover `review_models` key in
`config.json` is ignored.

### States

A job is in one of these states:

| State | Meaning |
|---|---|
| `queued` | Created, not started yet; the next tick starts it. |
| `leading` | The lead is running, or has been woken and will run next. |
| `running` | Pieces are building, in review, publishing or waiting for CI, or are ready to start. |
| `final-review` | The final reviewer is running over the integration branches. |
| `needs-you` | Nothing can move without you; the job's reason says why. |
| `merged` | The lead said done after an approving final review. |
| `failed` | Accepted by the store but not set by the team engine today. |

The cases that put a job in `needs-you`, each with its reason on the job: the
lead, piece reviewer or final reviewer is archived, deleted or cannot take
direct tasks ("change the team to continue"); the lead ran `lead_runs` times
without a piece merging; the lead's plan was refused too many times in a row; the final review found gaps
too many times; the lead finished with nothing left to run; or a step raised
repeated errors for 30 minutes. A message to the job, **Retry**, or **Change
team** resumes it, and resuming resets the lead-run, refused-plan and
final-round counters to zero. A removed builder is milder: its pending pieces
get a note and wait for the lead to reassign them.

A piece goes `pending`, `building`, `reviewing`, `publishing`, `awaiting-ci`,
`merged`; or ends `stuck` or `cancelled`. A leftover from the legacy store may
also be in state `done`: that value is kept for compatibility and its exact
semantics are unverified — do not read it as "work finished, merge pending". A
builder that fails once is retried once; a second failure sticks the piece. A
failed piece reviewer follows the fallback under *The team*; when those runs are
exhausted, or its verdicts keep failing validation, the piece sticks with a note
saying so and the lead wakes on it. A piece is never approved without a review
verdict on record: as in a direct job's PR review, a failed reviewer or a
missing valid verdict is not an approval, and the job parks in `needs-you` once
nothing else can run.

### Limits

The caps live in `config.json` under `"team"`, an object of positive
integers. They let a job run for days while it keeps making progress: they
bound unfinished work and stalls, not the job's lifetime. Any key you leave out
keeps its default. A bad key or value stops Vapula starting with a
config error that lists the valid names. The service reads the file at start,
so restart `vapula` after a change.

| Key | Default | What it caps |
|---|---|---|
| `pieces` | 12 | Unfinished pieces (pending, building, reviewing, publishing or awaiting CI) at once. Merged, stuck and cancelled pieces do not count, so a job may keep adding pieces in batches (piece ids run to `p999`). |
| `lead_runs` | 25 | Lead runs in a row without a piece merging before the job needs you. Every merged piece resets the count. |
| `invalid_batches` | 2 | Refused lead plans in a row before the job needs you. |
| `review_rounds` | 2 | Times a piece reviewer may ask for changes before the piece is stuck. |
| `final_rounds` | 2 | Final reviews before the job needs you. |
| `worker_budget` | none | Ceiling on the credential broker budget of a frontier (Claude or Codex) lead or piece reviewer. Left out, they get the repository's `broker_budget`, which is no token cap unless the repository's `.fleet.json` sets one; the broker's wall-clock deadline still applies. Builders always get the repository's `broker_budget`; local workers are unaffected. The old name `budget` is still read as `worker_budget`; setting both is a config error. |
| `final_review_budget` | none | Ceiling on the final reviewer's broker budget when it runs on a frontier tier. Left out, the final reviewer has no token cap. |

```json
{ "team": { "pieces": 20, "worker_budget": 300000 } }
```

A worker that stops because the broker refused it with `budget exhausted`
(only possible when one of these ceilings, a repository `broker_budget`, or a goal job's
`token_budget` is set) says so: a builder's piece note reads `the builder ended ERROR: budget
exhausted`, and a final reviewer's `final-review-failed` checkpoint carries the
same text, so the lead sees it.

Resuming a job also resets `lead_runs`, `invalid_batches` and
`final_rounds`. The lead sees what is left in its state file as `pieces_left` (unfinished
pieces it may still add) and `lead_runs_left` (runs left before it must merge
something).

### What the workers see

Each worker gets its own workspace directory under `FLEET_WORKSPACE_ROOT`,
named `<job>-lead<n>`, `<job>-<piece>-build<n>`, `<job>-<piece>-review<n>` and
`<job>-final<n>`. What is inside depends on the role:

- The lead's workspace holds `.fleet-lead-state.json`, which the lead reads:
  the request, your messages, the repositories, the builders (cheapest first),
  every piece with its state, note, PR and review notes, earlier final reviews,
  the checkpoints that woke it and the limits left. The lead writes
  `.fleet-lead.json`, a list of actions (`say`, `read_repos`, `ask_repo`,
  `add_pieces`, `reassign`, `cancel_pieces`, `final_review`, `done`).
  Vapula validates the whole batch and removes the file; an invalid batch is
  refused whole and the lead is told why. `done` is refused unless a final
  review approved after the last merge. The first repository is the workspace
  itself; the job's other repositories, and any the lead asked to read with
  `read_repos`, are checked out read-only under
  `.fleet-repos/<owner>__<name>/`.
- A piece reviewer's workspace holds `.fleet-review.json`, its verdict
  (`approve` or `changes`, with notes).
- A final reviewer's workspace holds `.fleet-final-review.json`, its verdict
  (`approve` or `gaps`), and the job's other repositories under `.fleet-repos/`.
- A verdict file fails only for structural errors: no verdict, unknown keys
  or values, or a `changes`/`gaps` verdict with nothing listed. A risk reason
  over 200 characters or a note over 1000 is cut to the limit with an
  ellipsis, and empty or extra (beyond five) risk reasons are dropped
  (vap-vu7x). For fleet publication reviews, the bead's `review_raw` keeps
  the reviewer's file as written.
- A builder gets only the piece's repository.

Once an hour Vapula removes the workspaces, trusted `-controller` copies and
side files (`.pr-body.md`, `.bead*.json`, ...) of every chat and team job that
ended `merged` or `failed` more than 7 days ago (`engine.WORKSPACE_RETENTION`). The chat or job, its messages and its history stay; Delete still
forgets it. A `stalled` or `stopped` one can be retried, so its workspaces stay
until it is deleted. Nothing is removed while one of its workers runs, a
verification runs in one of its checkouts, or the controller still owes it
follow-through (review pulls, closing beads, undelivered callbacks).
One sweep clears at most 10 threads; a backlog is cleared a minute apart. The scanner's own
workspaces (`<owner>-<repo>-issue-<n>`, `-bead-`, `-pr-`) are not touched.

### Pieces and pull requests

Each repository has an integration branch (`integration` unless its settings
say otherwise), created from the default branch when the job first needs it.
A piece's builder works on its own branch cut from that branch. After the
piece reviewer approves, Vapula pushes the branch and opens a pull
request into the integration branch, then waits for CI. A green PR is merged
by Vapula (or by the scanner, which may get there first). A PR whose
merge conflicts is closed and the piece rebuilt on the new integration branch,
once; a second conflict sticks it. Nothing reaches the default branch from a
team job; merging integration into it is yours. When the job finishes,
Vapula opens a pull request from each repository's integration branch into
its default branch, if the integration branch is ahead, listing the job's
epics, pieces and their pull requests with the completion summary. An open one
(the scanner's, or an earlier job's) is reused and its description replaced.
The finished job's message links them, the job's header the job repository's
one; the fleet never merges them.
If Gitea fails, Vapula retries every minute until it opens.

### Reading a stuck piece

A `stuck` piece is shown in the job's graph with its note. The lead wakes on
it and decides: reassign it to another builder, cancel it, or add pieces around it.
If the lead leaves it, the job parks in `needs-you` once nothing else is left to run.
To see why it stuck, read in this order:

1. The piece's note: the reason (the builder ended with a bad status, the
   reviewer still asked for changes after the allowed rounds, the piece
   reviewer's runs were exhausted or kept writing unusable verdicts, CI failed,
   no CI checks after 30 minutes, the PR was closed unmerged, or a second
   conflict).
2. Its last review: the piece reviewer's verdict and notes are listed under the
   piece in the job.
3. Its PR, linked from the piece. A stuck piece has its open PR closed with the
   reason, so look at the closed PR and its CI run, and the builder's events
   under `Builder · <piece>`.

### Using it from the job API

`POST /api/v1/jobs` takes direct jobs only (vap-ygek.10;
`controller/docs/job-api.md`, "Bearer job routes"). A team job is started from
the Vapula UI or `bin/fleet-handoff`.

### Beads mirror

Each team job gets an epic, and each piece a child bead with its dependencies,
in Vapula's own bd workspace (`~/agent-fleet/beads/messenger`, or
`VAPULA_BEADS_DIR`), closed as pieces merge or are cancelled and when
the job is done. It is a view only. If `bd` fails, Vapula logs
`beads mirror failed` and the job carries on, so a missing mirror never means a
lost piece.

### Known gaps

- There is no Stop or Delete for chats or jobs yet. A job you no
  longer want can only be left in `needs-you` or `merged`; archiving its lead
  parks it in `needs-you`, and open PRs and branches must be closed by hand.
- A restart keeps merged pieces. Fleet workers keep running and are
  reattached; an interrupted lead run is run again.

## Compute pool

Compute offload is optional: there is no pool until a host is registered in
`compute.runners`, and nothing else in Vapula depends on it. It lets
a client run a command (`vapula run -- COMMAND`) on an idle machine of a
pool instead of on its own. Design: [compute-offload.md](compute-offload.md).
The runner's install, configuration and wire protocol:
[runner/README.md](../runner/README.md). The controller's side:
`controller/docs/job-api.md`, "Compute offload".

A pool host runs one thing, the runner, as a systemd user unit of an
ordinary account in the `docker` group. In this section `NAME` is the
host's name in the pool, and commands under "on the host" run there as
that account.

### Turning it on

In the controller's `config.json` (`~/.config/vapula/config.json` on
`$HOST`), then `systemctl --user restart vapula`:

```json
"compute": {
  "enabled": true,
  "images": ["run-python:local", "run-dotnet8:local"],
  "exclusive_labels": [],
  "runners": []
}
```

`images` is the allowlist a run request's image must be on; each runner
keeps its own as well. `runners` is written by the next step, not by hand.
vapulad does not enforce `images` (each runner keeps its own allowlist),
and `enabled` is only reported by `GET /api/v1/compute/pool`: the routes
are always registered. A scoped client that may use the pool needs
`"may_run_compute": true` in its `api_clients` entry.

### Holding the pool to its power supply

Optional, for hosts that share one UPS or power supply. In `compute`, then
restart `vapula`:

```json
"power": {
  "source": "prometheus",
  "url": "http://PROMETHEUS:9090",
  "query": "network_ups_tools_ups_load{job=\"ups\"}",
  "hosts_that_need_a_reading": ["NAME"]
}
```

The query must give one series, the load in percent. The limits have
defaults (no start above 80, the newest run stopped after two minutes above
95, runs of four cores or more two minutes apart); `docs/compute-offload.md`,
"Power", lists the keys that change them. `vapula pool list` ends with the
load and what is held. "no reading" there means the query gives nothing:
`journalctl --user -u vapula | grep 'power supply'` says why.

### Minting a runner token

On `$HOST`, as Vapula's account. It writes the host's entry into
`compute.runners` and the two values into `~/runner-secrets`, and shows
neither:

```sh
umask 077; python3 - NAME > ~/runner-secrets <<'EOF'
import hashlib, json, os, secrets, sys
name, path = sys.argv[1], os.path.expanduser("~/.config/vapula/config.json")
config = json.load(open(path))
runners = config.setdefault("compute", {}).setdefault("runners", [])
entry = next((r for r in runners if r["name"] == name), None)
if entry is None:
    runners.append(entry := {"name": name})
token, secret = "vaprun_" + secrets.token_urlsafe(32), secrets.token_hex(32)
entry.update(token_sha256=hashlib.sha256(token.encode()).hexdigest(), ticket_secret=secret)
with open(path + ".new", "w") as handle:
    handle.write(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
os.replace(path + ".new", path)
print(f"ticket_secret={secret}\nrunner_token={token}")
EOF
systemctl --user restart vapula
```

Run again for the same host it replaces both values, and the host then
needs the new pair. To remove a host, delete its entry from
`compute.runners` and restart. Carry the file to the host as it is
(`chmod 600`) for the install's `--secrets-file`, and delete it on both
machines afterwards; do not put the values on a command line.

### Adding a host

The host needs Docker and a Python that is 3.12 or later, or 3.11.4,
3.10.12, 3.9.17 or a later patch release of those. Debian 12's Python
3.11.2 is too old: `uv python install 3.12` for the runner's account, and
the install finds it. Copy `runner/` to the host, then, in it:

```sh
# on the host, as the runner's account
./install.sh install --build-images \
    --host <THE HOST'S LAN ADDRESS> --port 8787 \
    --image run-python:local --image run-dotnet8:local --default-image run-python:local \
    --label linux --label python --label dotnet8 \
    --controller-url http://<THE CONTROLLER'S LAN ADDRESS>:8800 \
    --set max_runs=1 --set max_cpus=4 --set pool_cpus=4 --set self_update=true \
    --secrets-file ~/runner-secrets && rm ~/runner-secrets

# on the host, as root (the only steps that need it)
sudo ./install.sh root-install --user <THE ACCOUNT> --port 8787 --allow-from <CLIENTS' RANGE, such as 192.0.2.0/24>
sudo /usr/local/lib/vapula-runner/install.sh root-check
```

Add `--dry-run` to either to see what it would do first. The root step puts
a fence around the run containers' network (they reach the internet, and
nothing on a private address except a package cache or registry named with
`--allow ADDRESS:PORT` and the host's name servers on port 53), opens the
data port in ufw when ufw is active, and turns on lingering. The runner
does not start until the fence is in place. What each step does, and where
everything is put: `runner/README.md`, "Installing on a pool host".

Check that it worked:

```sh
systemctl --user status vapula-runner; journalctl --user -u vapula-runner -n 20      # on the host
curl -sS -m 5 -o /dev/null -w '%{http_code}\n' http://<THE HOST'S LAN ADDRESS>:8787/   # on a client: any status; a timeout is the host's firewall
vapula run --dry-run --host NAME -- true      # on a client: the pool lists the host and would choose it
vapula run --host NAME -- true                # exits 0
```

The data port must be reachable from every machine that runs `vapula run`
(workstations, the controller, the worker network) and should be from
nowhere else. `vapula run` exiting 69 with `cannot reach runner NAME ...
timed out` while the runner is active on the host is a host firewall
dropping the port: run `root-install` again with the right `--allow-from`,
or add the rule to the firewall you use.

Then check the fence, once per host, with `ADDRESS` any machine of the home
network (the controller will do):

```sh
vapula run --host NAME -- python3 -c "import urllib.request as u; u.urlopen('http://ADDRESS:8800/', timeout=5)"                     # must fail
vapula run --host NAME -- python3 -c "import urllib.request as u; print(u.urlopen('https://pypi.org/simple/', timeout=20).status)"   # 200
```

### Updating the runners

A runner with `self_update` in its configuration (`--set self_update=true`
at install, as above) keeps itself at the runner of the last controller
deploy: `controller/deploy.sh` leaves that runner on the controller host,
the controller names its hashes in every heartbeat answer, and a runner
whose code or run images differ waits until it has no run, takes no new
one, downloads it, checks it, runs its `install.sh install` (with
`--build-images` when the images differ) and restarts. `vapula pool list`
shows each host's `RUNNER` as `current`, `stale`, `images stale` or
`unknown`, and a failed update in `NOTE`; the runner logs why and tries the
same update again after ten minutes.

To turn it on for a host installed without it, once, on the host as the
runner's account, from a copy of `runner/` of the deployed commit:

```sh
./install.sh install --secrets-from-config --host <THE HOST'S LAN ADDRESS> \
    --image run-python:local --image run-dotnet8:local --set self_update=true   # the host's own images and settings
```

`--secrets-from-config` writes the configuration again from the options
given, so give every option the host was installed with. A host without
`self_update` is updated by hand the same way, without the `--set`.

### Keeping runs off a host

Three ways, and none of them stops a run that is already on the host.

**Other work that takes a lock file.** Name the file in the runner's
configuration on that host, as the runner's account, and restart the
runner. The path is absolute (no `~`), and the runner's account must be
able to read the file:

```sh
# on the host, as the runner's account: install again with the same arguments as before, and
./install.sh install ... --set 'busy_locks=["/home/<ACCOUNT>/bench/lock"]'
# or add the line to ~/.config/vapula-runner/config.json and: systemctl --user restart vapula-runner
```

While another process holds the file with `flock`, the host takes no new
run, and the pool shows it as busy with the path. A file that exists and is
not held, or does not exist, changes nothing. timing benchmarks that
hold `~/bench/lock` on the hosts they run on; this is what keeps
pool runs out of them.

**The operator's switch**, from any machine with the owner's token or a
client token with `may_manage_compute`:

```sh
vapula pool list
vapula pool disable NAME --reason "benchmarks until Friday"
vapula pool enable NAME
```

It takes effect at the next host choice, with no restart. A disabled host
is given no run, also not one that names it (`vapula run --host NAME`
answers 75, `NAME is not an enabled pool host`), and stays disabled when
its runner or the controller restarts. `list` shows each host as disabled,
no runner, silent, busy, in use, loaded or open, with the reason, and its
idle cores under `IDLE`.

**Cores in use by other work.** A run of N cores is given only to a host
with N cores idle over the whole host: all its cores, less those that work
Vapula did not start is using, less those of the pool runs it has. This is
what keeps runs off pool hosts while somebody's benchmark or test
run is going on there without a lock file; nothing is configured for it.
The runner measures the cores in use from `/proc/stat` over the last 30
seconds and takes off what its own runs used, so a pool run does not make
its host look busy. When no host has the room, runs wait up to their
`--wait`; `vapula run --host NAME` waits too, and is not started on top of
the other work (ask for fewer `--cpus` to get onto a host that is in
use). Other work often holds a host for an hour or two: `--wait` takes up
to 14400 seconds (four hours; the default is 120), and a run that waits
says about once a minute how long it has waited and why each host is
passed over. To see why a host is passed over:

```sh
vapula pool list                                # NOTE: why a host takes no run
vapula run --dry-run --cpus 4 -- true           # "passed over: NAME (9.6 of 12 cores are in use by other work, 2.4 idle)"
```

`IDLE` is `-` for a host whose runner does not report it (a runner from
before this, or a host without a readable `/proc/stat`): every core of it
counts as idle, as before, so update the runner on a host other people use.
A host given to the pool with all its cores is still filled: other work of
up to half a core is let pass.

**CPU pressure.** Pressure says a host has more to do than it has cores,
not that its cores are in use: a 12-core host read 0.45 with ten of
its twelve cores busy. The rule above is the one that keeps runs off a host
in use; this one is kept for a host that is oversubscribed. A host whose CPU pressure (`some avg10` of
`/proc/pressure/cpu`, a percent of time) is above `compute.high_pressure`
(default 20) is given no run; when every host that fits is above it, runs
wait up to their `--wait` and are not started on a loaded host. `vapula run
--host NAME` still goes there. Set another number for the pool with
`"high_pressure": N` under `compute` in `config.json`, or for one host in
its entry of `compute.runners`, and restart the controller; 100 turns the
rule off. The default is a guess: read `pressure` in the pool listing while
a host does its ordinary work before changing it.

### Labels and exclusive labels

A host's `labels` (the install's `--label`) say what it offers, and a run
goes only to a host that has every label it requires (`vapula run
--requires`, or `requires` in the repository's `.vapula/run.toml`). To
change them, run the install again with the new set and
`--secrets-from-config`.

`compute.exclusive_labels` on the controller names labels that take a whole
host, such as `gpu`: a run that requires one is given only a host with no
run on it, and that host is given nothing else until it ends. Runs that do
not require the label may still use the host when no exclusive run is
there. The list is read at each host choice, after the restart that loads
the changed `config.json`.

### Budgets

- **Per host**, in the runner's configuration (`--set`): `max_runs` (runs
  at once), `max_cpus` (the most one run may ask for), `pool_cpus` (cores
  the host gives the pool over all its runs), `default_memory` and
  `max_memory`, `max_timeout`.
- **Disk**, per host: `warm_max_slots` (kept build directories per
  repository, default 3), `warm_max_slot_bytes` (5 GB each) and
  `warm_budget_bytes` (40 GB together). Over a bound, the least recently
  used free slot is deleted. The defaults are guesses, not measurements.
- **A larger kept build directory for one repository**, per host:
  `--set 'warm_repository_max_bytes={"OWNER/NAME": 15032385536}'`, with
  `warm_budget_bytes` large enough for it and the host's caches. The
  repository asks for it with `max_size = "14g"` under `[warm]` in its
  `.vapula/run.toml`. Update the runner first: one from before this key
  refuses a configuration that has it.

`GET /api/v1/compute/pool` (what `vapula run --dry-run` reads) shows each
host's cores, free cores, idle cores, running runs and warm disk use, and
whether it is disabled, busy with other work, in use by other work or
above its pressure threshold.

### Pruning

The runner prunes by itself: warm slots unused for 14 days
(`prune_unused_seconds`) every hour (`prune_interval`), and at once when a
run starts with less than 10 GB free (`prune_min_free_bytes`). Containers
and run directories a crash left are removed when the runner starts and
every five minutes. Not built yet: pruning of cache volumes (`vrun-cache-*`)
and of images, and `vapula pool prune`. Until then, to empty a host's warm
slots and caches by hand, with no run under way:

```sh
# on the host
systemctl --user stop vapula-runner
docker volume ls -q --filter label=vapula.runner=1 | xargs -r docker volume rm
rm -rf ~/.local/share/vapula-runner/work/warm
systemctl --user start vapula-runner
```

### Checking that a host is clean

Between runs a host holds only what the list below shows. With no run
under way:

```sh
# on the host
docker ps -a --filter label=vapula.runner=1              # nothing
ls ~/.local/share/vapula-runner/work                     # outputs  started.log  warm: no vrun-* directory
docker volume ls --filter label=vapula.runner=1          # only vrun-warm-* and vrun-cache-* volumes
```

To take a host out of the pool and leave nothing of the runner on it:

```sh
~/vapula-runner/install.sh uninstall                          # on the host, as the runner's account
sudo /usr/local/lib/vapula-runner/install.sh root-uninstall   # on the host, as root
runner/install.sh check-clean                                 # from a copy of the repository: exit 0, "Nothing of the runner is left"
# on $HOST: delete the entry NAME from compute.runners in config.json, then restart vapula
```

`check-clean` lists any file, labelled container or volume, or run network
that remains. Images carry no label; `uninstall` removes the ones the
runner's configuration allowed, and `docker image ls` shows the rest.

## Live-check sandbox (Sysbox)

Live checks run a repository's
scenario inside a Docker-in-Docker container with its own engine, never
against the host's real Docker socket. That container runs under the Sysbox
runtime, so the inner `dockerd` works without `--privileged`. Sysbox is
registered as an extra runtime, `sysbox-runc`. Docker's default runtime stays
`runc`, so workers and every other container run as before.

`deploy.sh` installs it as its last step with `scripts/sysbox-install.sh`
(sysbox-ce 0.7.1, the `.deb` from the GitHub release, checked against a
pinned sha256). Once `docker info` lists `sysbox-runc`, the step does nothing.
It skips with a warning, and leaves the deploy and the host as they were, when
less than 5 GB is free under `/var/lib/docker` or the download
fails. A failed install or verification fails the deploy.

The package's own installer would add `"bip": "172.20.0.1/16"` and a
172.25.0.0/16 address pool to `/etc/docker/daemon.json` and restart Docker,
and it refuses while any container exists. That would move docker0 off
172.17.0.1, where search, the catalog and Vapula's worker listener live, onto
fleet-workers' 172.20.0.0/16. So the script first writes both keys with
the values Docker already uses: docker0's current address and Docker's
built-in pools. The installer then only adds the runtime and reloads `dockerd`
with SIGHUP, which stops no container. The `daemon.json` from before is kept
as `/etc/docker/daemon.json.pre-sysbox`. A `bip` or pool list that is already
set is never changed.

The installer also starts `sysbox-mgr.service` and `sysbox-fs.service`, adds a
`sysbox` user and raises inotify, keyring and `pid_max` sysctls.

Checks:

```bash
docker info --format '{{json .Runtimes}}' | jq 'keys'   # includes "sysbox-runc"
docker info --format '{{.DefaultRuntime}}'               # runc
systemctl status sysbox-mgr sysbox-fs --no-pager
docker run --rm --runtime=sysbox-runc docker:29-dind dockerd --version
# a nested engine, no --privileged:
docker run -d --name sysbox-smoke --runtime=sysbox-runc docker:29-dind
docker exec sysbox-smoke sh -c 'until docker info >/dev/null 2>&1; do sleep 1; done; docker run --rm hello-world'
docker rm -f sysbox-smoke
```

To remove it: `sudo apt-get purge sysbox-ce`, then take `sysbox-runc` out of
`runtimes` in `daemon.json` and `sudo kill -HUP $(pidof dockerd)`. Leave `bip`
and `default-address-pools` in place, since they match Docker's defaults.

### Where the scenario lives

A repository's scenario script (`maintenance.scenario.path` in `.fleet.json`)
lives in a directory of its own, such as `live-check/scenario.sh`, next to its
own helper files and any Dockerfile it builds. A maintenance fix may not change
anything in that directory, so a candidate cannot prove itself with a scenario
it rewrote. A script in `src/` would therefore refuse every fix to the program
there, and a script at the repository root would protect only itself.

The controller refuses a scenario candidate whose script is at the repository
root or in a directory that already holds other repository files, and sends it back
to the worker for repair with the reason. An owner writing the scenario by hand
should follow the same rule.
