# Compute offload — run a command on an idle host

Status: built and in daily use (checked against the code 2026-12-12,
vap-qc2p). This file began as the design, written 2026-11-13 for the
Python controller, which was removed at the cutover (vap-gtqq). What runs
today:

- **Client:** `bin/vapula run`, as described under
  [Client](#client-vapula-run) and [The repository file](#the-repository-file).
  `bin/vapula run --help` is the reference for options and exit codes.
- **Runner:** `runner/vapula_runner/`, as described under [Runner](#runner),
  with warm build directories, pruning, the crash sweeper and the network
  fence. `runner/README.md` has the wire protocol, ticket format and install.
- **Router:** much smaller than the design below. It is the Go
  `go/internal/server/compute_routes.go`, and
  `controller/docs/job-api.md` ("Compute pool") documents its routes. It
  keeps hosts and runs in memory, with no tables, and it never queues.
  When no host is free it answers 503 with `Retry-After`, and the client
  asks again until `--wait` runs out. It chooses among live hosts with the
  labels the run asks for, the most cpus and memory a host takes for one
  run, and the most free cores.

Not built, though the sections below describe it:
- the `compute_hosts` and `compute_runs` tables, and the router's queue;
- exclusive labels;
- the router's use of pressure, busy, idle-core and warm-slot data (the
  runner reports them; the router ignores them);
- per-client limits and the image allowlist on the router;
- `GET /runs`;
- the MCP tools;
- verify routed through the pool.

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
  --cpus N                   cores to request (default: from the repository file, else 4)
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
- `--clean` and `[warm]` are accepted in step 1 and do nothing until warm
  slots are wired.
- Interrupting it (Ctrl-C, or the caller's own timeout killing it) cancels
  the run and removes the container, unless `--detach` was given.
- `--wait` may be up to 14400 seconds (four hours); a larger figure is held
  to that, with a note. The router holds one request for at most 600
  seconds, so the client keeps one deadline and asks again in spans of at
  most 600 seconds (the last one is what is left) until a host takes the
  run or the deadline has passed; only then does it exit 75, with `no host
  free within N seconds` naming the whole wait. Every other refusal ends
  the wait at once, as before. Each span is a new queued run that the
  router ends itself when the span is over, so between spans nothing is
  queued, and a run that waits longer than one span gives up its place in
  the arrival order every ten minutes: runs that asked later can be placed
  before it. While it waits the client says so on standard error: `waiting
  for a free host, up to N seconds` once, then at most one line a minute,
  `still no free host after S of N seconds (HOST: why it is passed over;
  ...)`, the reasons being those `--dry-run` prints, read from the pool
  listing when the client asks again. Interrupting the wait hangs up on
  the router, which cancels the queued run when it notices; nothing is
  left queued.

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
image    = "gitea.example/fleet/run-dotnet8:latest"   # must be on the controller's allowlist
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
supply its own Dockerfile. The repository file still takes any image on
the controller's allowlist, so per-repository images can be allowed later
without changing the format.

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

Shallow history is supported for CLI uploads. MCP by-reference submission
accepts a repository and commit. The controller fetches a files-only Gitea
archive and buffers the compressed snapshot in a temporary file for upload
to the runner. Runners never hold Gitea credentials.

Set `compute.reference_archive_budget_bytes` in the controller's
`config.json` to limit the total compressed temporary-file bytes across all
clients. It takes a positive integer and defaults to 2 GiB (2147483648
bytes). Each reference run reserves 1 GiB, or the entire budget if it is
smaller, before entering the host queue. That reservation is also the
maximum compressed archive size for the run. The controller releases it
when dispatch ends and the temporary file is closed. If the reservation
would exceed the budget, the controller returns HTTP 429 with
`Retry-After: 60` and creates no run. CLI snapshot uploads go directly to
the runner and use none of this budget.

## Router

Design; the built router is far smaller (see the status at the top and
`controller/docs/job-api.md`). As designed: a new controller module beside `job_api.py`. It owns two tables added to
`store_schema.py`:

- `compute_hosts`: name, labels, cores (what the host gives the pool),
  memory, runner version, data URL, last heartbeat, last pressure reading,
  running runs, enabled flag (and the owner's reason when it is off),
  whether its runner says the host is busy with other work (and why), all
  the cores the host has and how many of them other work is using, and
  what its runner takes: runs at once, and the most cpus and memory of one
  run.
- `compute_runs`: id, client, repository hint, command, requested labels,
  cores (and the cpus and memory as asked), host, state,
  queued/started/finished times, exit status, failure reason.

### Choosing a host

1. Keep hosts that are enabled, heartbeated within 15 seconds, do not say
   they are busy with other work (see "Staying out of the way of other
   work"), carry every required label, and have the image available or
   pullable.
2. Drop hosts whose runner does not take a run of this size (cpus or
   memory above its limit for one run), whose free cores (cores minus
   cores promised to running runs) are below the request, or which already
   hold as many runs as their runner takes at once. Runs are counted from
   the router's own record, not from the last heartbeat.
3. Drop hosts holding an exclusive run, and, if the request is exclusive,
   hosts with any run.
4. Drop hosts that do not have as many cores idle as the run asks for:
   all the host's cores, less those in use by work Vapula did not start,
   less those of the pool runs it already has (see "Staying out of the way
   of other work"). This holds for a run that names the host too.
5. Drop hosts whose CPU pressure is above the threshold, unless the run
   names the host (`--host`).
6. Of the rest, prefer a host that holds a free warm slot for this tree
   (see "Warm build directories"), then one whose configuration lets the
   repository keep as large a slot as it asks for; then take the most idle cores (hosts
   without reported idle cores rank after those with them); break ties
   by lowest CPU pressure, then most free cores.
7. If none remain, queue the request in arrival order until `--wait`
   expires, then answer 75. A request that no enabled host could ever take
   (labels no host has, or a size above every host's limits) is not queued:
   it is answered at once, also 75.

The Go router (`go/internal/server/compute_capacity.go`) applies steps 1
and 2: enabled, live, not busy, the labels, the size of one run, the free
cores and the number of runs (vap-lia4), and of step 6 the warm slot
(`compute_warm.go`, vap-d0k7) and then the most free cores. A run counts on its host from its
lease until its result is in: while its runner lists it in `running_runs`,
and, before the runner first lists it, for five and a half minutes, the life
of its ticket and one heartbeat more, so a lease nobody took up does not hold
a place for good. A full or busy host makes the answer "no host free", so
the client waits. The idle-core, pressure and exclusive-label
rules and the queue are not in the Go router yet: a client waits and asks
again instead of queueing.

A host label may be marked exclusive in configuration (for example `gpu`,
in `compute.exclusive_labels` on the controller): a run that requires it
takes the whole host. It is given only a host with no run on it, and while
it runs that host is given nothing else, whatever cores it has free. This
replaces the hand-rolled `flock` box lock in a benchmark harness's
`tools/remote-bot-eval`.

A run that does not require the label may still use a host that carries it,
whenever no exclusive run is there: the label says what the host has, and
only requiring it asks for the host whole. An exclusive request that finds
its hosts busy queues like any other and is not answered "no host can take
the run". While it waits, the host it could take that has the fewest runs
is kept from the runs queued behind it, so that it empties; without that, a
host that always has some small run on it would never be free. No host is
kept back while one it could take has no run on it and is only promised to a
run ahead in the queue. A waiting exclusive run can so close one host to
other runs for as long as it waits; who may require such a label is not
restricted yet.

The rule is the router's. A runner does not know which labels are
exclusive, and a runner standing alone has no such rule.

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
job: label the host `gpu`, mark the label exclusive, and run

```
vapula run --requires gpu --gpus -- nvidia-smi
```

The host needs the NVIDIA driver and the NVIDIA Container Toolkit; when
Docker cannot find a GPU driver the runner says so in its error.

### Staying out of the way of other work

A pool host is somebody's machine first. Four things keep runs off it, and
none of them touches a run that is already there:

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
- **Other work is using the host's cores** (`vap-oq6f.58`). A run of N
  cores is given only to a host with N cores idle, counted over the whole
  host: all its cores, less those in use by work that is not the pool's,
  less those of the pool runs it already has. This is the rule that keeps
  a run off a host where somebody's benchmark, test run or transcode is
  going on and holds no lock. When no host has the room the run waits in
  the queue as for a full pool, up to `--wait`. A run that names its host
  with `--host` obeys it as well: the point is not to slow down work the
  pool does not own, and naming the host does not make that work matter
  less. To look into a host that is in use, ask for fewer cores.
- **The host is short of CPU** (`vap-oq6f.32`). Runners report pressure
  from `/proc/pressure/cpu`: the time tasks spend waiting for a CPU, which
  says a host has more to do than it has cores. A host above the threshold is dropped, not ranked
  last: when every host that fits is above it, the run waits in the queue
  as it does for a full pool, up to `--wait`, and is not started on a host
  that is already short. A run that names its host with `--host` is the one
  exception: naming a loaded host is how one is looked into.

**Cores in use.** The runner reads the first line of `/proc/stat` with
every heartbeat: the time all cores together spent busy (user, nice,
system, irq, softirq and steal; not idle, and not waiting for a disk) out
of all the time there was. That share times the number of cores is the
cores in use on the host. From it the runner takes what its own runs used,
and reports the rest as `cores_in_use_elsewhere`, with `host_cores`, all
the cores the host has (`cores` stays what it gives the pool).

- What a run *used* is taken off, read from its container's cgroup
  (`cpu.stat`, `usage_usec`), not what it *may* use. A run that is allowed
  four cores and is using none yet would otherwise hide four cores of
  somebody else's work, and a second run would be started on top of that
  work. The router counts a pool run once, on its side, for the cores it
  may use: so a pool run working at its limit on an otherwise idle host
  leaves `cores_in_use_elsewhere` near zero and does not make the host
  look busy to the router that put it there.
- Where the container's count cannot be read (cgroup v1, or a layout other
  than Docker's two under cgroup v2), and for the one span in which a run
  ended and its cgroup went with it, the run is taken off for the cores it
  is allowed. That errs towards a host looking idle; the other way round a
  pool run would count as other work and close the host to the pool.
- The runner's own process (unpacking a snapshot, packing outputs) is
  taken off as well. Its helper containers are not: they are short and
  held to one core.
- The figure is the mean over the last 30 seconds, each span between two
  heartbeats weighted by its length, so one spike or one quiet second does
  not flip a host. A job that starts on a host therefore shows in full
  after 30 seconds, and a sixth of it after the first heartbeat. A span in
  which a counter went backwards is left out. Until a runner has two
  samples it sends `host_cores` alone.
- Other work of up to half a core is let pass (`idle_slack` in the pool
  listing): a run of N cores is given to a host with N minus 0.5 idle. No
  host is wholly idle, and without it a host that gives the pool all its
  cores could never be filled.

This is the check that matters for a host other people use. On 2026-11-15
a 12-core host reported a pressure of 0.45 while a ten-thread test run
was going on there, and 3.56 a minute after it ended: ten threads on twelve
cores wait for nothing, so the pressure stayed near zero while the host was
almost fully used, and a pool run of four cores would have been started on
top of it. By the cores in use the same host reads about ten of twelve in
use and two idle.

**Pressure.** What is measured is the `some avg10` line: the percent of the last ten
seconds in which at least one task waited for a CPU. It is a share of time
between 0 and 100, not a load figure that grows with the number of tasks,
so the threshold is compared as it is on hosts of any size and is not
divided by the host's cores. Hosts still differ in what is normal for them,
so the threshold is `compute.high_pressure` for the pool (default 20) and
may be set per host (`high_pressure` in the host's entry of
`compute.runners`). The default is a guess; no pool host has been measured.

Each state shows in `GET /pool` (`enabled` and `disabled_reason`, `busy`
and `busy_reason`, `host_cores`, `cores_in_use_elsewhere` and `idle_cores`,
`over_pressure` and `high_pressure`) and in `python3 -m
vapula.compute_admin list`, which has a column for the idle cores and says
how many cores other work is using. `vapula run --dry-run` prints, under
the host it would be given, one `passed over:` line for each host that
could take the run and is given none now, with the reason.

**Power** (`vap-kpp2`). Hosts that share a power supply share its ceiling,
which no figure of a single host shows. With `compute.power` in the
controller's configuration the router reads the supply's load, in percent,
every `read_every_seconds` (15), and holds the pool to it:

- Above `start_max` (80) no new run starts. The answer is "no host free",
  so a client with `--wait` queues.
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

A runner from before `busy` says nothing of it and is read as not busy; one
from before `cores_in_use_elsewhere`, or on a kernel whose `/proc/stat`
cannot be read, says nothing of its cores and every one of them counts as
idle, as before. A controller from before a key refuses a registration or
heartbeat that has it (400); the runner then sends the form that
controller knows, logs one warning, and tries the full form again every
five minutes and when it registers anew.

### API

As designed. The built routes are in `controller/docs/job-api.md`: all of
these except `GET /runs`, and `POST /runs` never queues. Under
`/api/v1/compute`, added to the route table in `job_api.py`:

| Verb and path | Caller | Purpose |
|---|---|---|
| `POST /runs` | client | create a run; answers host, data URL and ticket, or queues |
| `GET /runs/{id}` | client | state, host, exit status |
| `POST /runs/{id}/stop` | client | cancel |
| `POST /runs/{id}/ticket` | client | a fresh ticket for its own run: status, outputs and cancel on the runner, never a start |
| `GET /runs` | client | this client's recent runs |
| `GET /pool` | client | hosts, labels, free cores, idle cores, pressure, whether each is disabled, busy elsewhere, in use by other work or above its pressure threshold, queue length, the power supply's load |
| `POST /hosts/register` | runner | announce name, labels, cores, version, data URL, and the runs and run size it takes |
| `POST /hosts/heartbeat` | runner | pressure, running runs, whether the host is busy with other work, its cores and how many other work is using; answers runs to stop |
| `POST /runs/{id}/result` | runner | exit status, timings, failure reason |

### MCP tools

Not built. As designed, added to `TOOLS` in `controller/vapula/mcp.py`, each a thin wrapper over a
route above, following the existing `_route` pattern:

- `compute_pool`: what is free right now.
- `list_runs`, `run_status`, `stop_run`.
- `submit_run`: repository, commit, command. For committed code only, since
  the MCP server cannot see a caller's files. It returns a run id at once;
  `run_status` returns the tail of the output and the exit status. MCP
  clients cut long calls, so this never blocks for the length of a run.

Submitting a dirty working tree is done with the CLI. This split is an
owner decision.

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
column of `vapula pool list` says `current`, `stale`, `images stale`, or
`unknown` for a runner from before the hashes.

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
- **The router follows the slot** (`vap-oq6f.45`; `controller/docs/job-api.md`,
  "Warm slots in host choice"). Runners list their slots in the heartbeat
  (at most 64, by key, with whether a run holds each); the router computes
  the same key for the request it signs and prefers a host that lists it
  free. A host whose CPU pressure is above the threshold is not among the
  hosts that fit at all (`vap-oq6f.32`). It is a preference among the
  hosts that fit: a run never waits for its slot. A runner from before warm
  slots is not sent a request with `warm` while another host could take it.
- **Per client means per token.** The slot's key is the authenticated
  client name of the ticket with the repository and the tree, so two
  agents with different tokens in one working tree have two slots, each
  counted towards the repository's three.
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
are measured during prune passes using the last run's image if still allowed. Not built: pruning
of unused run images. `vapula pool prune` is built (`vap-no9n`): vapulad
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

- A new boolean scope on `ApiClient`, `may_run_compute`, checked on every
  compute route. Off by default.
- Per-client limits: concurrent runs, cores per run, runs per hour. A
  request that ended without ever having a host (no host free, no host can
  take the run, stopped while it queued) is not one of the hour's runs, so
  asking a busy pool again does not use the hour up. Such requests are held
  to ten a minute per client instead, and each one that waits is one of the
  client's concurrent runs while it waits.
- Runners use their own token type and can only register, heartbeat and
  report. A runner token cannot submit jobs or runs.
- An image allowlist on the controller. A repository file names an image;
  it cannot name container flags. The router signs each ticket for the run
  request it approved (image, command, limits, network, caches, outputs),
  and the runner refuses to start any other request with that ticket, so
  what the controller allowed is what runs. The runner's own allowlist and
  limits still apply beneath it. The ticket does not cover the snapshot.
- The container hardening and network rule above. A run cannot see the
  host's files, other runs, Docker, or local services.
- Every run is recorded with client, command, host and exit status.

A run's command and snapshot come from an agent and are untrusted. Nothing
on a pool host may treat run output as instructions or configuration.

## Fleet workers

The worker image gains `bin/vapula`, and a worker's token gets
`may_run_compute` through the existing credential broker. Worker
instructions say when to use it. Workers already run with `--cpus 4` and
8 GB, so one worker cannot take the controller host down alone; the value
here is that a heavy test finishes sooner on an idle host and several
workers do not queue behind four cores each.

Worker containers are deliberately limited in what they can reach on the
network and may not be able to connect to a pool host's data port. This
must be checked before the worker step. If they cannot, the controller
relays for them: the worker uploads its snapshot to the controller and
reads output from it, and the controller forwards both to the runner
(owner decision, 2026-11-13). The worker network is not opened to pool
hosts. The relay was never built: workers reach the pool hosts' data ports and
use the direct path like workstation clients. A direct run carries on
through a controller restart; the restarted controller learns the run
again from its runner's next heartbeat or result (vap-696t).

Workers are not gated (owner decision, 2026-11-13). They get the command
and instructions, nothing enforced inside the container. Separately, the
controller's own verify step (`verify()` in `controller/fleet/isolation.py`)
runs through the pool when compute is enabled and a host is free, and
locally as today otherwise. That moves the heaviest predictable load off
the controller host without depending on any agent's judgement. Measure how
often workers offload on their own before building a gate for them.

## Failure handling

- **Runner dies mid-run**: heartbeat stops; after 30 seconds the router
  marks the run failed with reason `runner lost` and the client exits 70.
  When the runner starts again, its first sweep removes the run's container
  and directory and reports the run as failed: the run the router gave up
  stays failed, with the runner's reason in place of `runner lost`.
- **Client dies mid-run**: the runner notices the closed stream and cancels,
  unless the run was detached.
- **Controller restarts mid-run**: the stream is direct, so the run
  continues; the runner retries its result report until accepted.
- **Timeout**: the runner stops the container, the client exits 124 with a
  one-line reason, matching `timeout(1)`.
- **Queue**: a queued request holds no resources; when `--wait` expires the
  client exits 75. A `--wait` above 600 seconds is several queued requests
  one after the other (see the client's behaviour above).

## Build order

Each step ends with a command the owner can run to see it work.

1. **Runner and `vapula run`, one host, no router.** Host and secret from
   client configuration. Proves snapshot of a dirty tree, container,
   caches, streaming, exit codes, cleanup. Test: in a .NET repository worktree
   with an uncommitted change, `vapula run -- dotnet test
   tests/Core.Tests --filter <one test>` on `worker-a`; then confirm
   `docker ps -a` and the work root on `worker-a` are empty.
2. **Router**: tables, registration, heartbeat, host choice, queue, tickets,
   scope. Second host added. Test: two concurrent runs land on different
   hosts; a third with `--cpus` above what is free queues and then exits
   75.
3. **Exclusive labels**, limits, the crash sweeper, **warm slots and
   pruning**. Test: run the same test twice in one tree and see the second
   skip most of the build; create a fourth tree's slot and see the oldest
   removed; `vapula pool prune --all`, then confirm `docker volume ls` on
   the host shows none of the runner's volumes.
4. **MCP tools** and by-reference submission.
5. **Worker image and broker scope**, worker instructions, the relay if the
   worker network needs it, and the controller's verify step routed
   through the pool.
6. **Runner install script and runbook section**, including the firewall
   rule and how to add a host.

Controller tests run as CI does, from `controller/`:
`python -m pytest <tests> -n 8 --dist loadgroup -q -p no:cacheprovider`.
Runner tests that need Docker follow the existing convention and skip when
`FLEET_AGENT_IMAGE` names no real image.

## Open questions for the owner

- **Warm slot defaults.** Three slots per repository, 5 GB per slot and
  40 GB per host are starting guesses. Set them from what step 1 measures
  for a .NET project's build output.
- **Verify through the pool.** The verify step runs network-isolated today.
  Pool runs have outbound network by default. Verify runs sent to the pool
  must keep `network = "none"`; confirm the run images carry everything
  verify needs offline.

## Related

- `docs/design.md`: the fleet's design and its isolation model.
- `controller/docs/job-api.md`: tokens, scopes and the existing API.
- `controller/fleet/isolation.py`: the container hardening this reuses.
