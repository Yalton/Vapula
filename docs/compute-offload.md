# Compute offload — run a command on an idle host

Status: built and in daily use. What runs today:

- **Client:** `bin/vapula run`, as described under
  [Client](#client-vapula-run) and [The repository file](#the-repository-file).
  `bin/vapula run --help` is the reference for options and exit codes.
- **Runner:** `runner/vapula_runner/`, as described under [Runner](#runner),
  with warm build directories, pruning, the crash sweeper and the network
  fence. `runner/README.md` has the wire protocol, ticket format and install.
- **Router:** the Go router (`go/internal/server/compute_routes.go`,
  `compute_capacity.go`, `compute_warm.go`, `compute_power.go`), documented
  under [Router](#router) and in `controller/docs/job-api.md` ("Compute
  offload"). It keeps hosts and runs in memory, with no tables and no queue.
  When no host is free it answers 503 (`"reason": "no host free"`,
  `Retry-After: 5`), and the client polls again until `--wait` runs out. It
  chooses among enabled, live, non-busy hosts that carry the required labels
  and fit the run's size (`cores`, `max_run_cpus`, `max_run_memory_bytes`,
  `max_runs`, free cores, power gate), ranking free warm slot first, then
  `slot_room`, then most free cores.

Not enforced by the Go router:
- persistent `compute_hosts`/`compute_runs` tables and a router queue;
- idle-core gating, CPU pressure gating, and exclusive labels;
- per-client compute limits and a controller-side image allowlist (each
  runner enforces its own image allowlist);
- `GET /runs`, MCP compute tools, and verify routed through the pool.

`vapula pool disable`, `enable` and `prune` are served by vapulad
(`vap-no9n`). They need the owner's token or `may_manage_compute`.

`compute.enabled` is only echoed by `GET /api/v1/compute/pool`. The routes
are always registered. A scoped client needs `may_run_compute` in its
`api_clients` entry in `~/.config/vapula/config.json`.

A companion load-gate spec describes the local gate that decides when a command should be offloaded.
This document covers everything after that decision.

## What this is for

Agent sessions run heavy tests on whatever machine they happen to be on. On
2026-11-13 one test sweep took a 16-core workstation to load 175 while two
other machines in the same network sat idle with 12 and 16 free cores. The
same will happen on the controller host when several fleet workers each
start a heavy test.

Compute offload lets a client hand Vapula a shell command and a copy of its
working tree. Vapula picks an idle host from a pool, runs the command there
in a disposable container, streams the output back, and returns the
command's exit status. To the caller it behaves like running the command
locally, only slower to start.

Both kinds of client use it: interactive sessions on a workstation and
Vapula's own fleet workers.

## Non-goals

- Deciding whether a command is heavy. That is loadgate's job, or the
  caller's.
- Running agents or models on pool hosts. A run is one shell command.
- A general batch scheduler. There are no dependencies between runs, no
  priorities beyond first come first served, and no fair-share accounting.
- GPU scheduling beyond an exclusive lock on a labelled host.
- Replacing bespoke per-repo remote evaluation scripts. It may later be rebuilt on
  this; that is not part of this work.

## Terms

- **Run**: one command executed once on one pool host.
- **Pool host**: a machine registered to take runs. The first two are
  `worker-a` and `worker-b`. Host names are configuration, never code.
- **Runner**: the daemon on a pool host that executes runs.
- **Router**: the controller module that assigns runs to hosts.
- **Snapshot**: an archive of the caller's working tree as it is on disk,
  including uncommitted changes.

## Shape

```
client (vapula run)            controller (router)            pool host (runner)
       |  1 create run ------------->|                               |
       |<----- 2 host + ticket ------|<---- heartbeat, pressure -----|
       |  3 upload snapshot ---------------------------------------->|
       |                             |                  4 container  |
       |<=========== 5 output stream, exit status ===================|
       |  6 fetch declared outputs <---------------------------------|
       |                             |<----------- 7 result ---------|
```

The controller is the control plane only. Snapshots and output travel
directly between client and runner, authorised by a short-lived ticket the
controller signs. Reasons: the controller is a standard-library
`ThreadingHTTPServer` and should not relay hundreds of megabytes per run,
and a run should not fail because the controller restarted mid-stream.

The runner makes only outbound calls to the controller (register,
heartbeat, report). Clients must be able to reach the runner's data port.

## Client: `vapula run`

A subcommand of `bin/vapula`, beside `agents`, `config`, `bench` and
`pool`. It speaks to vapulad's `/api/v1` at `VAPULA_URL` (from the environment, else
`~/.config/vapula/client.env`) with the token in `VAPULA_TOKEN`, else
`~/.config/vapula/token`. Of the step-1 `VAPULA_RUN_*` variables it
still reads `VAPULA_RUN_MAX_SNAPSHOT`, plus `VAPULA_RUN_VERBOSE` and
`VAPULA_RUN_WAIT_SPAN`. A leftover `VAPULA_RUN_SECRET` gets a warning that
it is no longer used.

```
vapula run [options] -- COMMAND [ARGS...]

  --profile NAME             read .vapula/run.NAME.toml instead of .vapula/run.toml
  --requires LABEL[,LABEL]   host labels needed (overrides the repository file)
  --cpus N                   cores to request (default: from the repository file, else 2)
  --timeout SECONDS          wall-clock cap (default 3600)
  --wait SECONDS             how long to queue for a host (default 120, at most 14400)
  --host NAME                pin to one host (for debugging)
  --clean                    ignore and replace any kept build directory for this tree
  --detach                   print the run id and return; do not stream
  --status ID                check a detached run's status and output tail on its runner
  --fetch ID                 fetch a detached run's declared outputs from its runner
  --cancel ID                cancel a detached run on its runner
  --gpus                     give the run the host's GPUs (the runner must offer them)
  --dry-run                  print the chosen host, image and snapshot size; run nothing
```

Behaviour:

- Runs from anywhere inside a git working tree. The snapshot root is the
  tree's top level; the command runs in the same relative directory the
  caller was in.
- Streams the run's standard output and standard error to the client's
  standard output, in order, as they are produced (the runner's stream
  merges both).
- Exits with the command's exit status. If declared outputs cannot be
  fetched or are refused, exit status `0` becomes `70`; a non-zero exit
  status is left alone.
- Interrupting it (Ctrl-C, or the caller's own timeout killing it) cancels
  the run and removes the container, unless `--detach` was given.
- `--wait` may be up to 14400 seconds (four hours); a larger figure is held
  to that, with a note. The Go router does not queue: when no host is free
  it answers 503 (`"reason": "no host free"`, `Retry-After: 5`) at once,
  and the client polls again until the `--wait` deadline passes; only then
  does it exit 75, with `no host free within N seconds`. Every other refusal
  ends the wait at once. While it waits the client prints at most one line a
  minute on standard error, `still no free host after S of N seconds
  (HOST: why it is passed over; ...)`, computed from `GET /pool` with the
  same client rules `--dry-run` uses.

### Exit codes that mean "not your command"

An agent must be able to tell a failing test from a failing pool. These
codes are reserved for the infrastructure and are printed with a one-line
reason on standard error:

| Code | Meaning | What the caller should do |
|---|---|---|
| 64 | call or tree refused before anything is sent (including a snapshot over the limit) | fix the invocation or exclude large paths |
| 69 | controller or runner unreachable | fall back to a capped local run |
| 70 | runner failed (image, container, disk, or outputs fetch refused/failed), or Vapula stopped the run to protect the power supply | retry once, then fall back |
| 75 | no host free within `--wait` | retry later or fall back |
| 78 | `client.env` or `.vapula/run.toml` unusable | fix the configuration |
| 124 | run timed out (`--timeout`) | raise `--timeout` or split the run |
| 130 / 143 | interrupted (`SIGINT` / `SIGTERM`) | — |

A command that itself exits `69`, `70`, `75`, or `124` is passed through
unchanged; the only difference is that no `vapula run:` line is printed on
standard error. That distinction (exit code plus the `vapula run:` prefix on
stderr) is enough for `loadgate` and worker instructions to tell pool
failures from command failures.

loadgate's deny message and the worker instructions both name the fallback
(`loadgate capped -- COMMAND` on a workstation).

## The repository file

A repository opts in and describes its needs in `.vapula/run.toml`:

```toml
image    = "gitea.example/fleet/run-dotnet8:latest"   # must be on the runner's allowlist
requires = ["dotnet8"]
cpus     = 8
timeout  = 3600

[cache]                       # named volumes that survive between runs
nuget = "/home/worker/.nuget/packages"

[warm]                        # build directories kept between runs (opt-in, see below)
paths = ["bin", "obj", "tests/Core.Tests/bin", "tests/Core.Tests/obj"]   # directories by name; no wildcards
max_size = "14g"              # optional: keep more than the host's usual 5 GB, where the host allows it

[snapshot]
exclude = ["Assets/**/*.png", "*.import"]   # on top of .gitignore
git_history = 50                            # optional shallow Git history

[outputs]                     # copied back into the caller's tree after the run
paths = ["TestResults/**"]

[env]                         # optional environment variables for the run container
DATABASE_URL = "postgresql://test:test@postgres:5432/test"

[services.postgres]           # optional declarative side-service containers
image = "postgres:16-alpine"  # must be on the runner's images or service_images allowlist
ready = ["pg_isready", "-U", "test"]
ready_timeout = 30
memory = "512m"
cpus = 1

[services.postgres.env]
POSTGRES_USER = "test"
POSTGRES_PASSWORD = "test"
POSTGRES_DB = "test"
```

Top-level `gpus = true` asks for the host's GPUs, as `--gpus` does.

Without the file, `vapula run` needs `--requires` and uses the default
image. Nothing is copied back unless `outputs` names it. Top-level
`network` is accepted; unknown keys are refused. `[snapshot] exclude`
reads like `.gitignore` lines without negation or character classes.
`[snapshot] git_history` is a non-negative integer. Omit it or set it to
`0` for a files-only snapshot.

Side services declared under `[services.<name>]` run on a private
`--internal` Docker bridge network for the duration of the run, reachable
from the run container by their `<name>` hostname. The runner waits for
each service's `ready` command (if set) via `docker exec` before starting
the run container, and tears down all service containers and the private
network when the run finishes. No Docker socket or DinD is exposed to the
run container.

### Profiles

A repository that needs a second kind of run (another image, labels or
snapshot, such as a game's engine smoke tests beside its unit tests) adds
`.vapula/run.NAME.toml`, a complete run file with the same keys, and selects
it with `vapula run --profile NAME`. Nothing is merged from `run.toml`. A
profile keeps its own warm slot, so its build directories never meet the
default run's. A missing profile file is refused (78), never run with the
default file; a name is lower-case letters, digits, `-` and `_` (64 otherwise).

### Images

Vapula keeps a small set of general run images, one per toolchain, built
from Dockerfiles under `runner/images/` (owner decision, 2026-11-13). The
first are `run-dotnet8`, `run-godot47` (Godot 4.7 mono, headless, with the
.NET 8 SDK), `run-python`, `run-go` (Go 1.26, with gcc for `go test -race`) and
`run-rust` (rustup, gcc and the Linux -dev packages of GUI and game crates). A repository names one of them; it does not
supply its own Dockerfile. Each runner enforces its own image allowlist.

A run installs none of the repository's dependencies: the command does,
into the workspace or the worker home. The home is a 1 GiB tmpfs mounted
with `exec`, so `pip install --user` and the native extensions it puts
under `~/.local` load (Docker mounts a tmpfs `noexec` unless told
otherwise, which failed with "failed to map segment from shared object";
vap-a1jb). It is still `nosuid,nodev`. Larger installs belong in a virtual
environment under `/workspace`, for a uv workspace `uv sync --frozen
--all-packages --all-extras` (`uv run` alone syncs only the root package,
not the other members, and a test runner declared as a `dev` extra is
installed only with `--all-extras`). A fleet job's worker is different: Vapula installs the declared
dependencies itself before the agent starts, a uv workspace from its
`uv.lock` (vap-oho0).

## Snapshots

The snapshot is every file git considers part of the tree: tracked files as
they are on disk, plus untracked files that are not ignored
(`git ls-files -co --exclude-standard`), minus `[snapshot] exclude`. It is
a compressed tar stream. Committed-only snapshots are not enough: sessions
test uncommitted work, usually in a worktree.

With a positive `[snapshot] git_history`, the CLI adds a fresh `.git`
directory with a detached HEAD at the caller's commit and one local
remote-tracking ref, `origin/master` or `origin/main`. If both exist, the CLI
uses `origin/HEAD` when it names one of them and otherwise uses
`origin/master`. The value sets the shallow fetch depth from the two tips.
If either tip is missing or the shallow history changes their merge base,
the CLI refuses the snapshot before upload. Refresh the tracking ref locally
if it is missing or stale, and increase the depth if the common history is
too far back.

The index is initialized from HEAD. Staged and unstaged changes appear as
working-tree changes, and new files appear as untracked. The CLI uses only
local Git objects and ships no source repository config, remote URLs, hooks,
or reflogs. The working-tree exclusions still apply. Git history can contain
committed copies of excluded paths, and Git reports excluded HEAD files as
missing from the working tree. Use a runner with shallow snapshot support
and a run image that includes Git.

Limits: the client refuses a snapshot above a configured size (default
1 GB of compressed tar bytes), including any Git data. It prints the ten
largest paths. To reduce the size, exclude working-tree paths or lower the
history depth if the merge base is still reachable.

Version 1 sends the whole snapshot every time. On a local network that is
seconds for a few hundred megabytes. If measurements show the transfer
dominating short runs, the follow-up is a manifest exchange (client sends
paths and hashes, runner asks only for what it lacks); it is deliberately
not in version 1.

## Router

The Go router lives in `go/internal/server/compute_routes.go`,
`compute_capacity.go`, `compute_warm.go`, and `compute_power.go`. It keeps
registered hosts and runs in memory only (no database tables): a restart
forgets registrations until runners get 409 on their next heartbeat and
register again, and adopts still-running runs from their heartbeats or
results. Disabled hosts persist in `vap_compute_disabled`.

### Choosing a host

The Go router (`go/internal/server/compute_capacity.go`, `compute_warm.go`,
`compute_power.go`) applies these rules:

1. Keep configured hosts that have registered, are enabled, heartbeated
   within 5 minutes (`hostLiveWindow`), carry every required label, and
   match `--host` when given.
2. Drop hosts whose `cores` are below `ceil(cpus)` or whose runner does not
   take a run of this size (`cpus > max_run_cpus` or
   `memory > max_run_memory_bytes`, when the runner registered limits).
3. Drop hosts that have no room right now: marked `busy` by their runner
   (see "Staying out of the way of other work"), holding `max_runs` active
   runs, having fewer free cores (`cores - promised`) than `ceil(promised)`,
   or barred by `compute.power` (`hosts_that_need_a_reading` with no fresh
   reading). A run counts on its host from its lease until its result is in:
   while its runner lists it in `running_runs`, and, before the runner first
   lists it, for 5m30s (`leasedRunWindow`), so an unused lease does not hold
   a place forever.
4. Of the remaining hosts, prefer one that holds a free warm slot for this
   tree (`compute_warm.go`), then one whose `warm_repository_max_bytes`
   allows the repository's requested warm `max_size`, then the most free
   cores.
5. Check the pool-wide power gate (`compute_power.go`): refuse with
   `"no host free"` if load is above `start_max`, or if the run requests at
   least `heavy_cpus` within `heavy_spacing_seconds` of the previous heavy
   start.
6. With no host available, answer 503 immediately — there is no router
   queue. Answer `"no host free"` (with `Retry-After: 5`) when a configured
   host could take the run later (offline, not registered yet, busy, full,
   or held by power), so `vapula run --wait` polls again. Answer
   `"no host can take the run"` when no configured host matches the labels,
   pin, or run size, so `vapula run` exits 75 at once.

The router does **not** filter or rank on idle cores (`cores_in_use_elsewhere`),
CPU pressure (`compute.high_pressure`), or exclusive labels
(`compute.exclusive_labels`).

### What the client (`bin/vapula`) applies

- For an actual run, the client does not choose the host: it sends
  `POST /api/v1/compute/runs` and polls again on 503 `"no host free"` until
  `--wait` expires (capped at 14400 seconds), backing off on runner busy/full
  refusals and brief controller restarts.
- For `--dry-run` and the periodic `still no free host` wait lines,
  `bin/vapula` (`_choice`, lines 1287–1384) evaluates `GET /api/v1/compute/pool`
  using:
  - power holds (`power.hold`, and `power.hold_large` when `cpus >= large_cpus`);
  - host eligibility: `enabled`, `live`, not `busy`, required `labels`,
    `--host` pin, `cores >= ceil(cpus)`, `max_run_cpus`, and
    `max_run_memory_bytes`;
  - warm-runner preference: when the request has `[warm]` and any eligible
    host has `warm_slots: true`, non-warm hosts are dropped (slightly
    stricter than the Go router, which ranks warm hosts ahead without
    dropping non-warm ones);
  - current capacity: `free_cores >= ceil(cpus)` and `running < max_runs`;
  - ranking: free warm `slot` first, then `slot_room`, then most
    `free_cores`, tie-broken by host name.
- `_choice` also contains checks for `exclusive_labels`/`exclusive`,
  `idle_cores`/`idle_slack`, and `over_pressure`/`pressure`/`high_pressure`.
  Because the Go router does not emit those fields in `GET /pool`, those
  checks pass every host through against `vapulad`.

### GPU runs

A run gets no GPU unless it asks for one and its runner offers one. The
runner's `gpus` setting (`"all"`, a count such as `1`, or
`device=0[,1...]`) names what it gives; it is empty by default, and then a
request asking for a GPU is refused with 403. Give it at install with
`runner/install.sh ... --set gpus=all`: the installer writes the whole
configuration from its arguments, so a key added to the file by hand is
lost when the runner is installed again. A request asks with
`"gpus": true` (`vapula run --gpus`, or `gpus = true` in the repository
file); the runner adds `--gpus <its setting>` to the container and nothing
else. The request never names devices. Routing to a GPU host is the label's
job: label the host `gpu` and run

```
vapula run --requires gpu --gpus -- nvidia-smi
```

The host needs the NVIDIA driver and the NVIDIA Container Toolkit; when
Docker cannot find a GPU driver the runner says so in its error.

### Staying out of the way of other work

A pool host is somebody's machine first. Two host-level controls and the
power gate keep runs off it; neither host control touches a run that is
already there:

- **The host says it is busy with other work** (`vap-oq6f.54`). The
  runner's configuration may name lock files (`busy_locks`). Before each
  heartbeat, and when a run request arrives, the runner looks each up in
  the kernel's list of locks (`/proc/locks`) and takes no lock itself, so a
  tool that takes its lock without waiting is never refused because of
  the runner. A file another process holds a lock on, exclusive or shared,
  means the host is busy; a file that does not
  exist means it is not, and so does one that merely exists. The runner
  says so in its registration and heartbeats (`busy`, `busy_reason`), and
  the router gives such a host no run, pinned or not. A run that reaches
  the runner in the seconds between the lock being taken and the next
  heartbeat is refused at the data port (503, `"reason": "host busy"`);
  the runner heartbeats at once, and `vapula run` gives the run back and
  asks the router for a host again: after the pause the runner names (at
  most 10 seconds) the first three times, every 30 seconds after that,
  until `--wait` is over. The number of such answers does not end the
  wait, which may be hours long. A host that stays full until the run's
  ticket is over (five minutes) is given back and asked about again in
  the same way.
  This is what keeps runs off a host while an interactive benchmark
  holds `~/bench/lock` there: without it, pool runs
  took four cores of two hosts in the middle of them.
- **The operator disabled the host** (`vap-no9n`): `vapula pool disable
  HOST --reason "..."`, and `vapula pool enable HOST` to undo it. They
  need the owner's token or a client with `may_manage_compute` in its
  `api_clients` entry. A disabled host gets no run, pinned or not, and is
  not waited for. It stays disabled when its runner registers again and
  when vapulad restarts (the `vap_compute_disabled` table).

Runners also report `host_cores` and `cores_in_use_elsewhere` from
`/proc/stat` and `GET /pool` echoes them, but the Go router does not gate
or rank hosts on idle cores or CPU pressure.

**Power** (`vap-kpp2`). Hosts that share a power supply share its ceiling,
which no figure of a single host shows. With `compute.power` in the
controller's configuration the router reads the supply's load, in percent,
every `read_every_seconds` (15), and holds the pool to it:

- Above `start_max` (80) no new run starts. The answer is "no host free",
  so a client with `--wait` polls again.
- A run of `heavy_cpus` (4) cores or more starts at least
  `heavy_spacing_seconds` (120) after the one before it, so that the first
  shows in the reading before the second starts. Smaller runs are not spaced.
- When every reading has been above `stop_above` (95) for
  `stop_after_seconds` (120), the newest run is stopped, and after as long
  again the next. Its client says why and exits 70: the command did not fail.
- With no reading measured within the last four periods, the hosts named in
  `hosts_that_need_a_reading` are given no run and the others go on without
  the limits above. Nothing is stopped on a load nobody saw.

`source` names the kind of reading. There is one, `prometheus`: `url` is the
server and `query` a selector that names exactly one series. The time of its
newest sample counts, not that of the answer: a sample monitoring still
serves long after it was measured is no reading. Another
kind is one more entry in `powerMeters` (`go/internal/server/compute_power.go`).
Without `source` nothing is read or held. `GET /pool` shows it as `power`:
the `load`, and in `hold` and `hold_large` why no run, or none of
`large_cpus` cores or more, starts now.

### API

Under `/api/v1/compute` (`go/internal/server/compute_routes.go`,
`compute_manage.go`; full reference in `controller/docs/job-api.md`):

| Verb and path | Caller | Purpose |
|---|---|---|
| `POST /runs` | client | lease a host, data URL and ticket, or answer 503 immediately |
| `GET /runs/{id}` | client | state, host, exit status, failure reason |
| `POST /runs/{id}/stop` | client | cancel |
| `POST /runs/{id}/ticket` | client | a fresh ticket for the run: status, outputs and cancel on the runner, never a start |
| `GET /pool` | client | hosts, labels, free cores, active runs, `busy`, `enabled`, `live`, warm-slot flags, runner staleness, power state |
| `POST /hosts/{name}/disable`, `/enable` | manager | take a host out of scheduling or put it back |
| `POST /pool/prune` | manager | queue a warm-slot/cache prune for runners |
| `POST /hosts/register` | runner | announce data URL, labels, cores, version/hashes, limits, warm-slot settings, busy state |
| `POST /hosts/heartbeat` | runner | running runs, slots, load, busy state, prune/update status; answers runs to stop, prune request, wanted hashes |
| `POST /runs/{id}/result` | runner | exit status, state |
| `GET /runner/bundle` | runner | download the deployed runner bundle for `self_update` |

## Runner

A new top-level directory `runner/`, installed on each pool host as one
systemd unit. Standard-library Python, like the controller, so a pool host
needs only Python and Docker.

For each run it:

1. Accepts the snapshot on its data port, checking the controller's ticket
   (HMAC over run id, client, expiry and a SHA-256 of the run request, with
   a per-runner secret; valid for one run, that one request, and a few
   minutes). The format is in `runner/README.md`, "Tickets". A run usually
   outlasts those minutes: for its status, its outputs and cancel the
   client asks the router for a fresh ticket, signed over the run id, the
   client and an expiry and no request, which starts nothing.
2. Unpacks it into a fresh directory under its work root.
3. Starts one container with the same hardening the fleet uses today
   (`controller/fleet/isolation.py`, `_hardening_args`): unprivileged user,
   all capabilities dropped, `no-new-privileges`, a process limit, a memory
   limit, `--cpus` set to the request, a tmpfs home, `--rm`. `/dev/shm` is
   as large as the memory limit rather than Docker's 64 MB: .NET backs
   anonymous memory-mapped files with it, and `dotnet format` of a large
   solution filled 64 MB and crashed (vap-9vwy). Its pages count against the
   memory limit, so this adds no memory. The workspace
   is the only host path mounted. Declared caches are named Docker volumes.
4. Streams the container's output to the client.
5. On exit, packs the declared outputs for the client, reports the result
   to the controller, and deletes the workspace directory.

### Which runner a host runs

Each runner reports two hashes when it registers (`runner/vapula_runner/bundle.py`):
`code_hash`, of the runner code it runs (`vapula_runner/`, `systemd/`,
`install.sh` and `images/`, without tests or caches), and `images_hash`, of
the run images' build contexts as `install.sh install --build-images` last
built them (kept in `~/vapula-runner/images.sha256`). `controller/deploy.sh`
packs the runner of the commit it deploys into `runner.tar.gz` on the
controller host, with the same two hashes in `runner.sha256` and
`images.sha256`, in `compute.runner_bundle_dir` (default
`~/agent-fleet/runner-bundle`). The pool listing compares them: the `RUNNER`
column of `vapula pool list` says `current`, `stale`, `images stale`,
`images unknown`, or `unknown` for a runner from before the hashes.

A runner with `self_update` on updates itself (`runner/vapula_runner/update.py`,
vap-mqap.2). The controller puts the deployed hashes in every heartbeat
answer (`"runner": {"code_hash", "images_hash"}`) and serves the bundle at
`GET /api/v1/compute/runner/bundle?code_hash=...` to runner tokens only
(409 when a deploy has replaced that hash since). A runner whose
hashes differ waits until it has no run, refuses new ones, downloads the
bundle, unpacks it under its work root (tarfile's `data` filter), checks
that the unpacked code and images have the wanted hashes, runs that bundle's
`install.sh install --no-start` (adding `--build-images` when the images
differ, and `--no-fence` on a host without the fence), and exits with
status 75 so systemd starts the new code. Its configuration is kept. A
failed update is logged, sent in the heartbeats as `update_error` (shown in
`vapula pool list`), and tried again for the same hashes after ten
minutes. A run is not reserved from the moment the update begins, so the
restart cancels none. Turning it on: `docs/runbook.md`, "Updating the runners".

### Warm build directories

A fresh tree per run means every run compiles the whole project. For a
short test that can cost more than the test. A repository may therefore
opt in to keeping its build directories between runs by listing them under
`[warm]` in its repository file (owner decision, 2026-11-13, on condition
that they stay organised and bounded). Source is still unpacked fresh every
run; only the listed paths persist.

**Slots.** Kept build directories live in warm slots. A slot is one
labelled Docker volume holding the `[warm]` paths for one tree, where a
tree is identified by repository, client and the client's working-tree
path (so two worktrees of one repository do not overwrite each other's
build output). Volume names are readable:
`vrun-warm-<repository>-<short hash of client and tree path>`.

**Bounded by construction.** Growth is capped by counts, not left to
pruning alone:

- At most 3 slots per repository per host. A fourth tree evicts the least
  recently used slot.
- A size cap per slot (default 5 GB). A run that leaves its slot over the
  cap has the slot deleted, and the run's result says so.
- A repository whose build output is larger asks for more with `max_size`
  under `[warm]`. That is a wish and raises nothing by itself: a host gives
  it only when its own configuration names the repository
  (`warm_repository_max_bytes`) with at least that size. Elsewhere the run
  is cold, with the reason, because a run in a slot too small for it would
  be stopped part way. A larger slot is also refused while the disk could
  not take it and still keep `warm_large_min_free_bytes` free (40 GB). The
  name is the one the client says (from the `origin` remote), as for caches
  and slots; nothing in the repository's files can change it.
- A total budget per host for all warm slots and caches together (default
  40 GB, set per host). Over budget, least recently used goes first.

**One run per slot.** A slot is held by one run at a time. A second run for
the same tree, arriving while the first is active, runs cold in a fresh
directory and does not wait.

**Timestamps.** Incremental builds compare file modification times, so the
snapshot preserves them from the caller's disk and the runner restores
them on unpack. Without this every run would rebuild everything and warm
slots would be pointless.

**Staleness.** Leftover build output can make a test pass that would fail
on a clean build. `vapula run --clean` discards the slot before the run.
The controller's verify step is meant to always run clean; that is not
built yet (it belongs to the verify step itself, vap-oq6f.15), so until
then nothing but `--clean` and the rules below discards a slot. A slot is
also discarded when the run image changes.

**As built** (`runner/README.md`, "Warm slots", has the detail). Where the
runner differs from the paragraphs above:

- **Warm paths are directories named in full, without wildcards.** Each is
  mounted into the run before the command starts, so it must be known by
  name. A snapshot that holds files under a warm path is refused, and
  outputs beneath a warm path are not copied back.
- **The router follows the slot** (`vap-oq6f.45`, `vap-d0k7`;
  `go/internal/server/compute_warm.go`). Runners list their slots in the
  heartbeat (by key, with whether a run holds each); the router computes
  the same key for the request it signs and prefers a host that lists it
  free, then one whose `warm_repository_max_bytes` allows the requested
  `max_size`. It is a preference among the hosts that fit: a run never
  waits for its slot.
- **Per-ticket client name.** The slot's key is built from the client name
  in the ticket, the repository, and the tree. In Go, `vapulad` signs
  every run ticket for the fixed client name `cli`
  (`go/internal/server/compute_warm.go`).
- **The client's times are not trusted alone.** The runner keeps the list
  of the last snapshot's files per slot and gives a new or changed file its
  own present time, so an edit made during a run, or on a machine whose
  clock is behind, is never taken for built already.
- **A slot is kept only after a command that ended by itself.** After a
  timeout, a cancel or a runner failure it is deleted. It is also deleted
  when the image's ID changes under the same name, when the runner's
  records of it are missing, and when it cannot be measured.
- **Slots belong to one runner.** Two runners on one host do not share or
  count each other's slots.
- The total budget counts warm slots only; cache volumes are not measured
  yet.
- Docker 26 or later on the host; on an older one runs are cold.
- The three defaults are still the guesses below: nothing has been
  measured.

### Pruning

The runner prunes on a timer (hourly) and before each run when disk is
short:

- warm slots and cache volumes unused for 14 days;
- least recently used slots and caches while the host is over its budget;
- containers and workspace directories carrying the runner's label that do
  not belong to a live run (the crash case; also done at start-up). This
  part is built: the sweeper runs at start-up and every five minutes, never
  touches volumes, and tells two runners on one host apart by a label made
  from the work root (`runner/README.md`, "The crash sweeper");
- run images unused for 30 days.

Each heartbeat reports the host's warm and cache disk use, so
`compute_pool` and `GET /pool` show it per host. `vapula pool prune
[--host NAME] [--all]` prunes on demand; `--all` removes every slot and
cache.

**As built** (`runner/README.md`, "Warm slots", has the detail). Built for
warm slots and cache volumes: the hourly pass and the pass asked for when a run starts with
the work root's disk, or the one Docker keeps its data on, short
(`prune_min_free_bytes`, which the run does not wait for; with Docker's
disk that short the run gets no warm slot), deletion after 14 days without use, the shared
budget (`warm_budget_bytes` across warm slots and cache volumes together), and both `warm_bytes`
and `cache_bytes` in each heartbeat. Cache volume usage is recorded per runner in `warm/caches.json`
(so with two runners on one host each knows only its own use; Docker still protects live mounts),
cache volumes keep no instance label so existing volumes are not orphaned, and dirty unheld caches
are measured during prune passes using the last run's image if still allowed. Unused run images are
pruned (`prune_image_unused_seconds`, `runner/README.md`). `vapula pool prune` is built (`vap-no9n`): vapulad
queues the prune for each registered host (or one, with `--host`), hands it
to the host's runner in its next heartbeat answer, and offers it until the
runner reports the result in a later heartbeat. A queued prune is kept only
in memory, so a vapulad restart drops one no runner has taken yet. Where the runner is more careful than the list above:

- A pass deletes only volumes Docker lists under this runner's own labels,
  never one a run holds, and at most 16 in one pass.
- The host's clock is not believed at once: nothing is deleted for its age
  in the pass at start-up, within 10 minutes of the clock being set, or
  while the clock is earlier than the latest recorded use.
- A volume with the runner's labels and no record of it (the runner died
  while making it, or its records were lost) is deleted after an hour, not
  at once.
- "Disk is short" is measured where the work root is, which need not be
  where Docker keeps its volumes.

### Leaving no mess

The owner's requirement is that runs leave no stray files on pool hosts.

- The container and the workspace directory are removed when the run ends,
  whatever the outcome, including client disconnect and timeout.
- The only state that survives a run is cache volumes and warm slots. Both
  are labelled Docker volumes, never loose files on the host's disk, both
  must be declared in the repository file, and both are bounded and pruned
  as above.
- The runner's whole footprint is its work root, its labelled containers,
  its labelled volumes and its images. Uninstalling it and deleting those
  returns the host to its previous state.

### Network

Many test commands need to download dependencies once (`dotnet restore`),
so a run's container has outbound network access. It must not be able to
reach the home network: the runner install adds a firewall rule that blocks
private address ranges from the run network, with an explicit allowance for
the package cache or registry if one is configured. A repository file may
set `network = "none"` for runs that need nothing.

**As built** (`runner/install.sh`; `runner/README.md`, "Installing on a
pool host"). The runner is a systemd user unit of an ordinary account, and
the steps that need root are separate commands. Runs are attached to a
Docker network of their own, and iptables rules for packets from its
bridge reject private, carrier-shared and link-local destinations and
everything addressed to the host itself, with allowances for named
`ADDRESS:PORT` pairs and for port 53 of the host's private name servers
(without which no name would resolve). A root unit puts the rules back at
boot, and the runner does not start until they are in place. IPv6 is
switched off on that network instead of being fenced. The same install
opens the data port in ufw to a named source range when ufw is active.

## Trust

Compute offload gives every permitted client the ability to execute
arbitrary commands on pool hosts. The controls are:

- A boolean scope on `api_clients`, `may_run_compute`, checked on every
  compute route (`go/internal/server/client_scope.go`). Off by default.
  There are no per-client compute run, core, or hourly rate limits in
  `vapulad`.
- Runners use their own token type (`compute.runners`) and can only
  register, heartbeat, download the runner bundle, and report results. A
  runner token cannot submit jobs or runs.
- Signed run tickets and per-runner image allowlists. A repository file
  names an image; it cannot name container flags. The router signs each
  ticket for the run request bytes, and the runner refuses to start any
  other request with that ticket and enforces its own image allowlist and
  limits. The ticket does not cover the snapshot.
- The container hardening and network rule above. A run cannot see the
  host's files, other runs, Docker, or local services.
- Active and recent runs are kept in memory with run id, host, command,
  state, and exit status.

A run's command and snapshot come from an agent and are untrusted. Nothing
on a pool host may treat run output as instructions or configuration.

## Fleet workers

The worker image carries `bin/vapula`. Workers reach pool hosts' data ports
directly, like workstation clients; no controller relay exists. A direct run
carries on through a controller restart; the restarted controller learns the
run again from its runner's next heartbeat or result (`vap-696t`).

Workers are not gated (owner decision, 2026-11-13). They get the command
and instructions, nothing enforced inside the container. Verify steps in
`vapulad` do not route through the pool.

## Failure handling

- **Runner dies mid-run**: heartbeat stops; after 5 minutes
  (`hostLiveWindow`) the host stops taking new leases. When the runner
  starts again, its crash sweeper removes the leftover container and
  workspace directory.
- **Client dies mid-run**: the runner notices the closed stream and cancels,
  unless the run was detached.
- **Controller restarts mid-run**: the stream is direct, so the run
  continues; the runner retries its result report until accepted.
- **Timeout**: the runner stops the container, the client exits 124 with a
  one-line reason, matching `timeout(1)`.
- **No host free**: the router does not queue; the client polls on 503 until
  `--wait` expires and then exits 75.

## Related

- `docs/design.md`: the fleet's design and its isolation model.
- `controller/docs/job-api.md`: tokens, scopes and the compute API.
- `runner/README.md`: runner wire protocol, tickets, warm slots, and install.
