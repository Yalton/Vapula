# Vapula compute runner

The daemon on a pool host that executes runs for `vapula run`. Design:
`docs/compute-offload.md`. This file is the contract between the runner and
its clients: the configuration file, the ticket, and the wire protocol of
the data port.

| File | What it is |
|---|---|
| `vapula_runner/execute.py` | one run in a hardened container, and its clean-up |
| `vapula_runner/server.py` | the data port: snapshot in, output stream out, outputs afterwards |
| `vapula_runner/ticket.py` | run tickets and the canonical run request; the controller signs with a byte-for-byte copy, `controller/vapula/run_ticket.py` (its deploy ships no `runner/`), and `controller/tests/test_compute_router.py` fails when the two differ |
| `vapula_runner/control.py` | the control loop: registers with the controller, heartbeats, stops runs on its word, reports results |
| `vapula_runner/cores.py` | how many of the host's cores other work is using, from `/proc/stat` less what the runner's own runs used; sent with every heartbeat ("Other work on the host") |
| `vapula_runner/warm.py` | warm slots: build directories kept between runs of one tree, and their bounds |
| `vapula_runner/warm_request.py` | the `warm` object of a run request, checked |
| `vapula_runner/disk.py` | where Docker keeps its volumes, and what is free there |
| `vapula_runner/warm_limits.py` | how large one slot may get: the host's limit, and more for a repository the host names |
| `vapula_runner/sweep.py` | the crash sweeper: removes containers and run directories that no live run owns |
| `vapula_runner/prune.py` | the pruner: on a timer, deletes warm slots, cache volumes and run images that are no longer used |
| `vapula_runner/__main__.py` | the daemon |
| `images/` | the run images |
| `install.sh`, `systemd/vapula-runner.service` | the install on a pool host: the unit, the configuration, the fence for the run network, the data port; and the uninstall ("Installing on a pool host") |

Tickets are signed by the controller, which holds each runner's secret
(`compute.runners`). A client machine holds a job API token and no runner's
secret: `vapula run` asks the controller for a host and is given a ticket.

## Requirements

- Docker. Warm slots need Docker 26 or later (`volume-subpath`); on an
  older one every run is cold and its result says why.
- Python with tarfile extraction filters and nothing else: **3.12 or later,
  or a patched older release (3.11.4, 3.10.12, 3.9.17 or later)**. The
  daemon refuses to start on a Python without them. Tested on 3.9.25,
  3.12.13 and 3.14.8. The older releases stay supported: their directory
  walks recurse, so a run that leaves a tree more than about a thousand
  directories deep has its outputs reported as not packed (never a crash),
  and its directory is emptied by the clean-up helper container instead of
  by the daemon.
  **Debian 12's `/usr/bin/python3` is 3.11.2 and cannot run it**: the daemon
  exits at import with "the runner needs tarfile extraction filters". Such
  a host needs another interpreter and no other change to the system:
  `uv python install 3.12`, then start the runner with the path
  `uv python find 3.12` prints. `./install.sh check-python` says whether an
  interpreter will do, and `install.sh install` checks before it enables
  the unit and finds the uv one by itself.

## Running it

```sh
python3 -m vapula_runner --config /etc/vapula-runner/config.json
```

Run it from this directory, or with this directory on `PYTHONPATH`, as the
user that owns the work root and may use Docker. It logs to standard error.
On SIGTERM or SIGINT it stops listening, cancels every run and waits for
each to remove its container and directory; then, if it has a controller,
it reports those runs' results for at most 5 seconds, and exits.

`python3` here must be 3.12 or later, or 3.11.4, 3.10.12, 3.9.17 or a later
patch release of those ("Requirements" has the route for a host whose
system Python is older).

The data port must be reachable from every machine that runs `vapula run`,
and from nowhere else if you can help it. A host firewall that drops it
(ufw, when active, does) shows as `vapula run` exiting 69 with `cannot
reach runner NAME ... timed out` and a hint about the firewall, while the
runner itself answers on the host. Check from a client machine, where any
HTTP status is an answer and a timeout is a firewall:

```sh
curl -sS -m 5 -o /dev/null -w '%{http_code}\n' http://<HOST'S LAN ADDRESS>:8787/
```

On a pool host, do not start it by hand: use the install below, which also
puts the fence around the run containers' network.

## Installing on a pool host

`install.sh` installs the
runner as **one systemd user unit** of an ordinary account that is in the
`docker` group, and removes it again without a trace. Every command takes
`--dry-run`, which prints what it would do and changes nothing;
`./install.sh --help` lists the options.

Why a user unit and not a system unit: the daemon needs Docker and nothing
of root, so its code, configuration, work root and unit all live in one
account's home, an interpreter installed by `uv` for that account is used
where it is, and installing, upgrading and removing the runner need no
root at all. It is also how every other Vapula service runs. The cost is
that the account must linger (or the runner stops at logout), which is one
of the root steps. What does need root is kept apart in three commands the
owner runs himself with `sudo`: `root-install`, `root-check`,
`root-uninstall`.

| What | Where |
|---|---|
| code | `~/vapula-runner/` (this directory without `tests/`) |
| configuration, mode 600 | `~/.config/vapula-runner/config.json` |
| work root | `~/.local/share/vapula-runner/work/` |
| unit | `~/.config/systemd/user/vapula-runner.service` |
| run network | the Docker network `vapula-run`, bridge `vaprun0`, labelled `vapula.runner=1` |
| root's side | `/etc/vapula-runner/fence.conf`, `/usr/local/lib/vapula-runner/install.sh` (root's own copy of the script), `/etc/systemd/system/vapula-runner-fence.service`, `/etc/systemd/system/vapula-runner-fence.timer`, `/run/vapula-runner/` |

### 1. As the runner's account

Build or pull the run images first (`images/README.md`; `--build-images`
builds each `--image` named `NAME:local` from `images/NAME`). The secrets
are the two that `docs/runbook.md`, "Minting a runner token", makes on the
controller. They are read from a file (mode 600) or from standard input,
as `ticket_secret=...` and `runner_token=...` lines; they are never taken from the command line or the
environment, and never printed, also not by `--dry-run`.

```sh
./install.sh install \
    --host <THIS HOST'S LAN ADDRESS> --port 8787 \
    --image run-python:local --image run-dotnet8:local --default-image run-python:local \
    --label linux --label python --label dotnet8 \
    --controller-url http://<CONTROLLER'S LAN ADDRESS>:8800 \
    --set max_runs=1 --set max_cpus=4 --set pool_cpus=4 \
    --secrets-file ~/runner-secrets        # or --secrets-stdin; delete the file afterwards
```

`--set KEY=VALUE` takes any other key of the configuration file, the value
as JSON; a list is written so, quoted for the shell: `--set
'busy_locks=["/home/bench/eval/lock"]'`. In order, the command: finds an interpreter that can run the
runner (`python3`, else `uv python find 3.12`, or `--python PATH`) and
stops with the reason if there is none; copies the code; writes the
configuration after checking it with the runner's own rules; makes the
work root and the run network; renders the unit with that interpreter;
enables and starts it. Nothing is enabled when the interpreter or the
configuration is refused.

Run again without a `--secrets` option it replaces the code and the unit
and keeps the configuration (an upgrade). `--secrets-from-config` rewrites
the configuration from the options, keeping the secrets it has: that is
how a host that was set up by hand is moved onto the run network.

### 2. As root: the fence, the data port, lingering

```sh
sudo ./install.sh root-install --user <ACCOUNT> --port 8787 \
    --allow-from 192.0.2.0/24 \
    --allow 192.0.2.30:3142          # only if runs need a package cache or registry on the home network
sudo /usr/local/lib/vapula-runner/install.sh root-check
```

**The fence** (`docs/compute-offload.md`, "Network"). Runs with network
access are attached to `vapula-run` (`docker_network` in the
configuration), never to Docker's default bridge. For packets that come in
from its bridge `vaprun0`, two iptables chains decide:

- `VAPULA-RUN-FWD`, jumped to from Docker's `DOCKER-USER` chain (packets to
  another machine): each `--allow ADDRESS:PORT` returns (one address or
  range, one TCP port), each allowed name server returns for port 53, then
  `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10` and
  `169.254.0.0/16` are rejected. Everything else, the internet, goes on to
  Docker's own rules untouched.
- `VAPULA-RUN-IN`, jumped to from `INPUT` (packets to this host itself, on
  any of its addresses): the same allowances, then everything is rejected.
  A run cannot reach the runner's own data port, the controller if it is
  on this host, or anything else that listens here.

The network is made with traffic between containers switched off, so two
runs do not see each other, and without IPv6, which the fence does not
cover. Runs with `network = "none"` and the runner's helper containers have
no network at all.

Names must still resolve. Docker's resolver asks the host's name servers
from inside the container's network when they are not on the loopback, and
at home that is usually the router. `--allow-dns auto` (the default)
therefore allows port 53, and nothing else, to each private name server in
the file Docker reads (`/etc/resolv.conf`, or systemd-resolved's
`/run/systemd/resolve/resolv.conf`), and says which. `--allow-dns none`
allows none, and `--allow-dns A,B` names them. The addresses are fixed at
`root-install`: run it again if the name servers change.

**Lasting.** iptables rules do not survive a reboot. `root-install` writes
the settings to `/etc/vapula-runner/fence.conf`, copies the script to
`/usr/local/lib/vapula-runner/` (owned by root, so that root never runs a
file the runner's account can write) and enables
`vapula-runner-fence.service`, which applies them at boot and each time
Docker starts or restarts. The chains are replaced in one step
(`iptables-restore --noflush`), so applying again never leaves a moment
without them. Once they are in place the unit makes
`/run/vapula-runner/fence-vaprun0`, and **the runner's unit does not start
until that file is there** (`ExecStartPre`; systemd tries again every 5
seconds). After a reboot the runner therefore waits for the fence, and a
host where it cannot be applied (no iptables, or a Docker that does not
filter with iptables and so has no `DOCKER-USER` chain) runs no runner
rather than an unfenced one. Something that flushes the firewall afterwards
(`iptables -F`, a firewalld reload) removes the fence until
`vapula-runner-fence.timer` re-applies it (every minute) or `root-check`
runs; if re-applying fails, `fence-apply` removes the marker file so the
runner will not start unfenced. `sudo systemctl restart vapula-runner-fence`
puts it back immediately.

`install --no-fence` and `root-install --no-fence` leave all of this out:
runs then stay on Docker's default bridge and can reach the home network.
For a host where the fence cannot be had, and only with repositories you
trust.

**The data port.** When ufw is active it drops the data port, so
`root-install` adds `ufw allow from RANGE to any port PORT proto tcp` for
each `--allow-from`, and refuses to go on without one (`--no-data-port-rule`
if you keep that rule yourself). Name the machines that may run code on the
pool: the workstations, the controller, the worker network. When ufw is
absent or inactive nothing is added and the command prints the equivalent
rule for firewalld, nftables and iptables. ufw filters what comes in to the
host; it does not touch the fence, and the fence does not touch it.

**Lingering.** `loginctl enable-linger ACCOUNT`, so the unit starts at boot
and outlives the account's sessions.

### 3. Check

```sh
systemctl --user status vapula-runner        # active (running)
journalctl --user -u vapula-runner -n 20     # "listening on ...", "registering as a pool host"
sudo /usr/local/lib/vapula-runner/install.sh root-check
```

Then from a client, with `ADDRESS` something on the home network such as
the controller: a run lands on the host, the home network is closed to it,
and the internet is open.

```sh
vapula run --host NAME -- true
vapula run --host NAME -- python3 -c "import urllib.request as u; u.urlopen('http://ADDRESS:8800/', timeout=5)"   # must fail
vapula run --host NAME -- python3 -c "import urllib.request as u; print(u.urlopen('https://pypi.org/simple/', timeout=20).status)"   # 200
```

### Removing it

```sh
~/vapula-runner/install.sh uninstall                          # as the runner's account, first
sudo /usr/local/lib/vapula-runner/install.sh root-uninstall   # then the owner
./install.sh check-clean                                      # from the repository: exit 0 when nothing is left
```

`uninstall` stops and removes the unit (a clean stop cancels the runs),
then removes this runner's containers and warm volumes (filtered by
`vapula.runner.instance`, the hash of its resolved work root), the images
the configuration allowed (`--keep-images` leaves them), the work root,
the configuration and the code. Unlabelled-instance cache volumes and the
run network are removed only when no other runner's unit or work root is
on the host, or with `--remove-caches`. `root-uninstall` removes the fence, its unit and
files, and the ufw rules `root-install` added; it refuses while the
runner's unit is still installed, because a runner without the fence is
the one state this must not leave. Lingering is left as it was found or
set. `check-clean` lists what is left and is the answer to "is this host
clean": files, labelled containers and volumes, the run network. Images
carry no label, so look at `docker image ls` once.

## Configuration file

A JSON object. The file holds the ticket secret and the runner token, so
the daemon refuses to read it unless only its owner can (`chmod 600`).
Unknown keys are refused. Neither secret is taken from the command line or
the environment, and neither is ever logged.

```json
{
  "host": "192.0.2.20",
  "port": 8787,
  "work_root": "/var/lib/vapula-runner",
  "ticket_secret": "64 hex characters from: python3 -c 'import secrets; print(secrets.token_hex(32))'",
  "images": ["gitea.example/fleet/run-dotnet8:latest", "gitea.example/fleet/run-python:latest"],
  "default_image": "gitea.example/fleet/run-python:latest"
}
```

Required:

| Key | Meaning |
|---|---|
| `host` | The one address the data port listens on, as an IP address of this machine. There is no default. A wildcard (`0.0.0.0`, `::`) and a host name are refused. |
| `port` | The data port. |
| `work_root` | Absolute path of the directory the runner keeps everything in. On a local file system: the runner locks it (`flock`) and does not start on one that gives no lock, as some network mounts do. One runner per work root. |
| `ticket_secret` | 32 to 256 printable ASCII characters without spaces; the same rule as the controller's `ComputeRunner.ticket_secret`. One secret per runner. |
| `images` | The image allowlist. A request for any other image is refused. An empty list refuses every run. |

Optional, with defaults. "spec" marks a value taken from
`docs/compute-offload.md`; the rest were chosen when this was written and
are open to change once step 1 has been measured.

| Key | Default | Meaning |
|---|---|---|
| `default_image` | none | Used when a request names no image; must be in `images`. |
| `docker_network` | `bridge` | The Docker network a run with network access is attached to. `host` is refused. `install.sh` sets it to `vapula-run`, the network its fence covers ("Installing on a pool host"); on the default `bridge` nothing keeps a run off the home network. |
| `gpus` | none | The GPUs a run that asks for them gets: `"all"`, a count (`1` to `99`), or `device=N[,N...]`. Passed to `docker run --gpus`. Empty means runs get no GPU, and a request with `"gpus": true` is refused with 403. The host needs the NVIDIA Container Toolkit. |
| `max_runs` | 2 | Runs at once, counted from the accepted upload until the run's directory is gone. Registered with the controller, which sends no run to a host that has this many. |
| `max_connections` | 32 | Connections at once; one more is closed at once. Must be above `max_runs`. |
| `max_connections_per_address` | 8 (mine) | Connections at once from one source address; one more is closed at once. At most `max_connections`. Machines behind one address translation share it. |
| `default_cpus` | 4 (spec) | Cores for a request that names none. |
| `max_cpus` | every core | The most one request may ask for. Registered with the controller, which sends no larger run here. |
| `pool_cpus` | `max_cpus`, or every core | A whole number: the cores this host gives to the pool over all its runs at once. The controller counts each run's cores down from it. Set it above `max_cpus` to hold several runs of up to `max_cpus` each. |
| `default_memory`, `max_memory` | `8g`, `8g` | Memory limit for a run, and the most a request may ask for (a number with `b`, `k`, `m` or `g`). |
| `default_timeout` | 3600 (spec) | Seconds of wall clock for a request that names none. |
| `max_timeout` | 14400 | The longest a request may ask for. |
| `pids_limit` | 1024 | Process/thread limit of a run's container. |
| `max_snapshot_bytes` | 1073741824 (spec: the client's 1 GB) | Largest snapshot, compressed. |
| `max_unpacked_bytes` | 8589934592 | Largest snapshot, unpacked. |
| `max_members` | 200000 | Most files, directories and links in a snapshot. A directory that a member's path implies counts, whether or not the tar lists it. |
| `max_outputs_bytes` | 1073741824 | Most bytes of declared outputs of one run. |
| `max_caches` | 8 | Most cache volumes one request may name. |
| `warm_max_slots` | 3 (spec, not measured) | Warm slots kept per repository on this runner; the least recently used free one is evicted for a new tree. 0 switches warm slots off: every run is cold. |
| `warm_max_slot_bytes` | 5368709120 (spec, not measured) | Most bytes one slot may hold after a run. A slot found larger is deleted and the run's result says so. |
| `warm_budget_bytes` | 42949672960 (spec, not measured) | Most bytes all slots of this runner and cache volumes may hold together; over it, the least recently used free slots are deleted, and cache volumes only when no free slot is left. |
| `warm_repository_max_bytes` | none | Repositories that may keep a larger slot on this host when their run file asks for it (`[warm] max_size`): an object of at most 64 full names, as in the `origin` remote, to bytes, each at most `warm_budget_bytes`, such as `{"example-owner/example-app": 15032385536}`. A run that asks for more than it may keep here is cold. |
| `warm_large_min_free_bytes` | 42949672960 (chosen, not measured) | What must stay free on the disk slots are kept on once a slot above `warm_max_slot_bytes`, and every slot in use, grew to its limit. With less the run is cold. |
| `warm_max_total_slots` | 64 (mine, not measured) | Most warm slots this runner keeps over all repositories together, at least 1. A new tree evicts the least recently used free one; if runs hold them all, the run is cold. |
| `busy_locks` | none | Lock files of other work on this host: a list of at most 16 absolute paths (no `~`). While another process holds one of them with an exclusive `flock`, the runner takes no new run and tells the controller the host is busy. See "Other work on the host". |
| `prune_interval` | 3600 (spec: hourly) | Seconds between two passes of the pruner, at least 1. The first pass runs when the daemon starts. |
| `prune_unused_seconds` | 1209600 (spec: 14 days) | A warm slot or cache volume not used for longer than this is deleted by the pruner. At least 60. |
| `prune_image_unused_seconds` | 2592000 (spec: 30 days) | An allowlisted run image not used for longer than this is deleted by the pruner (`docker image rm` without `-f`, skipped if another tag or any container uses it). `0` disables image pruning. |
| `prune_min_free_bytes` | 10737418240 (mine, not measured) | When a run starts and the file system of `work_root`, or the one Docker keeps its data on, has less free than this, a pruning pass is asked for now. The run does not wait for it. While Docker's is that short, a run that asks for a warm slot runs cold. 0: never asked, never cold for this. |
| `header_timeout` | 10 | Seconds for a request's first line and headers, in all. |
| `body_idle_timeout` | 30 | Seconds an upload may send nothing. |
| `upload_timeout` | 900 | Seconds for a whole upload. |
| `send_timeout` | 60 | Seconds a write to a client may block before the client counts as gone. |
| `outputs_timeout` | 900 (mine) | Seconds for a whole download of a run's outputs. A download cut off by it leaves the outputs in place for another try. |
| `keepalive` | 20 | Seconds of silence before a keep-alive frame. |
| `ticket_max_lifetime` | 600 | A ticket that expires further ahead than this many seconds is refused. |
| `retain_seconds` | 900 | How long a finished run's state and unfetched outputs are kept. |
| `sweep_interval` | 300 | Seconds between two passes of the crash sweeper, at least 1. The first pass runs when the daemon starts. |
| `sweep_min_age` | 60 | Seconds a leftover first seen after start-up must have been seen before the sweeper removes it. What the first pass finds is removed at once. |
| `controller_url` | none | The controller's address, `http://HOST:PORT` (`https` works too; a path prefix is kept). With it the runner joins the pool (below). A URL with a user name, password, query or fragment is refused. Goes with `runner_token`: one without the other is refused. |
| `runner_token` | none | This runner's token, `vaprun_...`, made on the controller (`docs/runbook.md`, "Minting a runner token"). |
| `labels` | none | What this host offers, such as `["linux", "python", "dotnet8"]`: at most 32 names of lower-case letters, digits, `_`, `.` and `-`. A run goes only to a host that has every label it requires. Label `X` is not offered while the image `run-X:TAG` named in `images` is missing from Docker on the host (checked at most once a minute); the runner logs a warning and registers again without it, then again with it once the image is built. |
| `self_update` | `false` | With the controller, update this runner to the one the controller last deployed, when no run is going (`docs/compute-offload.md`, "Which runner a host runs"). |
| `controller_timeout` | 5 | Seconds, in all, one call to the controller may take. |

## In the pool, or standing alone

Without `controller_url` the runner stands alone, exactly as before: it
serves its data port to whoever holds a valid ticket and calls nobody.

With `controller_url` and `runner_token` it also runs a control loop, in one
thread of its own, against the controller's `/api/v1/compute` routes
(`controller/docs/job-api.md`, "Compute offload"):

- At start it registers: its labels, the cores it gives the pool
  (`pool_cpus`; without it `max_cpus`, or every core), its memory, its
  version, the address of its data port (`http://<host>:<port>`), and what
  it takes: `max_runs`, the most cpus one run may ask for (`max_cpus`, or
  every core) and the most memory (`max_memory`). The cores of the pool and
  the limit of one run are two values: until `vap-oq6f.34` only the first
  was registered, as `max_cpus`, and the controller sent runs this runner
  then refused. The controller knows the runner by its token. A controller
  from before these fields refuses a registration that has them (400):
  the runner logs one warning and registers once more with only `labels`,
  `cores`, `memory_mb`, `version`, and `data_url`, then offers the full
  registration again every five minutes. It also registers `warm_slots: true`: that it
  takes a request with `warm`. A controller from before that field refuses
  it too (400); the registration is then sent once more without it, one
  warning is logged, and the heartbeats leave `slots` out until the runner
  registers again.
- Every 5 seconds (the controller's answer to registering may say 1 to 15)
  it sends a heartbeat: the CPU pressure of the host (`some avg10` of
  `/proc/pressure/cpu`, or null where the kernel has none), the ids of
  its runs, and `disk`: `warm_bytes`, what its warm slots held when each was
  last measured (the sum of the runner's records; Docker is not asked), and
  `cache_bytes`, what its cache volumes held when each was last measured
  during a prune pass (using the last run's image if still on `images`). A run is listed
  from its accepted upload until its result has been reported. It also
  sends `slots`: the warm slots it holds, each `{"key", "free"}` with the 32
  hex digits that end the slot's volume name and whether no run holds it;
  the 64 most lately used when there are more. The controller's router
  prefers this host for the next run of a tree whose slot is listed free
  (`controller/docs/job-api.md`, "Warm slots in host choice"). The list
  comes from the runner's records without asking Docker and without waiting
  for a slot that is being made. A heartbeat refused with 400 is sent again
  without `slots` at once (a controller replaced by an older one), so no
  heartbeat is lost to it.
- Registration and every heartbeat also say whether the host is busy with
  other work: `busy`, and `busy_reason` when it is ("Other work on the
  host"). A controller from before those fields refuses them (400). The
  runner then sends what that controller knows (first without them, then
  also without `warm_slots` and `slots`), logs one warning, and tries the
  full form again every five minutes and whenever it registers; when the
  controller takes more than before, the runner registers again so that it
  is known for what it is. Until then that controller does not know the
  host is busy, and only the refusal at the data port keeps runs off it.
- Registration and every heartbeat also say how many cores other work is
  using: `host_cores`, all the cores the host has, and
  `cores_in_use_elsewhere` ("Other work on the host"). The second is left
  out until there are two samples to compare, and both where `/proc/stat`
  cannot be read. A controller from before these fields refuses them (400)
  and is sent the form before them, as above; it then gives the host runs
  by its pool cores and its pressure alone.
- The heartbeat's answer lists runs to stop. Each is cancelled as
  `POST .../cancel` cancels it. An id the runner does not know, or of a run
  that has ended, is ignored.
- A heartbeat answered 409 means the controller has forgotten the runner (it
  restarted): the runner registers again and carries on.
- When a run ends, its result is reported: `finished` with the exit status,
  `cancelled`, or `failed` with a reason (a run that reached its time limit
  is `failed`, "the run reached its time limit of N seconds"). The report is
  repeated until the controller answers 200. A 400 or 404 means the
  controller will never take it, and it is dropped with a warning.

The loop cannot hold up or end a run. Runs hand their results to it in
memory and never wait for it. Every call has a deadline
(`controller_timeout`), no redirect is followed, and the token goes only to
the configured address. While the controller is down, slow or answering
nonsense, runs start, run and finish as they do alone; the loop tries again
after 5, 10, then 15 seconds, and up to 256 unreported results are kept
in `unreported.json` (mode 600) under `work_root` (past that the oldest
is dropped, with a warning).

Because they are saved on disk, unreported results survive a runner
restart and are reported on the next start (the router replaces its own
failure reason with a runner result that arrives later).

### Other work on the host

A pool host is usually somebody's machine for something else. To keep new
runs off it while that work goes on, name the lock file the work takes:

```json
"busy_locks": ["/home/<ACCOUNT>/eval/lock"]
```

Before each heartbeat, and when a run request arrives, the runner looks
each file up in the kernel's list of locks (`/proc/locks`). It takes no
lock itself and never opens, writes or creates the file, so a tool that
takes the lock without waiting (`flock -n`) is never refused because of
the runner.

- Another process holds a lock on the file, exclusive or shared: the host
  is busy. The runner
  says so to the controller (`busy`, with the path in `busy_reason`), which
  sends it no run, also not one that names the host. A run that arrives
  all the same, chosen on a heartbeat from before the lock was taken, is
  refused with 503 and `"reason": "host busy"`; the runner heartbeats at
  once, and `vapula run` asks the controller for another host.
- The file does not exist, or its directory does not: not busy. So is a
  file that exists and that nobody holds, which is how such lock files
  spend most of their time.

Work that holds no lock is seen by the cores it uses (`cores.py`). With
every heartbeat the runner reads the first line of `/proc/stat`, takes the
share of time the cores were busy since the heartbeat before (not idle, and
not waiting for a disk), and multiplies by the number of cores. From that
it takes what its own runs used, and sends the rest as
`cores_in_use_elsewhere`: the mean over the last 30 seconds, so that one
spike or one quiet second does not flip the host. The controller gives a
run of N cores only to a host with N idle: `host_cores` less
`cores_in_use_elsewhere` less the cores of the pool runs it has given the
host. Nothing here is configured, and the runner refuses no run by it: the
controller decides.

- What a run used is read from its container's cgroup, `cpu.stat` under
  `/sys/fs/cgroup/system.slice/docker-<id>.scope` (Docker with the systemd
  cgroup driver) or `/sys/fs/cgroup/docker/<id>` (the cgroupfs driver),
  both cgroup v2. It is what the run *used* that is taken off, not what it
  may use, so a run that is idle does not hide other people's work, and a
  run working at its limit does not make the host look busy to the
  controller, which has already counted its cores.
- Where that file is not found (cgroup v1, another layout), and for the
  span in which a run ended, the run is taken off for the cores it is
  allowed. The host may then look more idle than it is while a run of the
  pool uses less than it may.
- The runner's own CPU time is taken off too. Helper containers are not.
- Not Linux, or no readable `/proc/stat`: nothing is sent, and the
  controller takes every core as idle.
- The file exists and cannot be looked at (a directory the runner's
  account may not enter, a link that leads nowhere useful), or the list of
  locks cannot be read: busy, with the reason, since the runner cannot
  tell.
- Runs that are already going are not touched: they finish, can be read
  and cancelled, and report their results.

A process that only waits for the lock does not count. The list is the
host's own: a runner in a container would see only the locks of its own
process namespace, so the runner must run where the other work does. The runner logs one line when the host
becomes busy and one when it no longer is.

For a host that should take no run for a while whatever runs on it, the
owner disables it instead: `vapula pool disable NAME --reason "..."`, and
`vapula pool enable NAME`.

### Adding a host to the pool

Three things, and no code. `NAME` is the host's name in the pool (lower-case
letters, digits and `-`).

1. On the controller's machine, mint the runner's token and ticket secret:
   `docs/runbook.md`, "Minting a runner token". That writes the host's entry
   into the controller's `config.json` and the two values into a file for the
   host. Run again it replaces both, so the host then needs the new pair.
2. The controller's `config.json` then holds, under `compute`, one entry per
   host; set `enabled`, and `images`, the allowlist a request's image must be
   on, and restart the controller:

   ```json
   "compute": {
     "enabled": true,
     "images": ["<REGISTRY>/run-python:latest"],
     "runners": [
       {"name": "pool-host-1", "token_sha256": "<SHA-256 OF HOST 1 TOKEN>", "ticket_secret": "<HOST 1 TICKET SECRET>"},
       {"name": "pool-host-2", "token_sha256": "<SHA-256 OF HOST 2 TOKEN>", "ticket_secret": "<HOST 2 TICKET SECRET>"}
     ]
   }
   ```

3. On the host, install the runner with `install.sh` ("Installing on a
   pool host"): the host needs Docker and a Python of 3.12 or later, or
   3.11.4, 3.10.12, 3.9.17 or a later patch release (on Debian 12, whose
   3.11.2 is too old, `uv python install 3.12` first). It writes the
   runner's configuration file (mode 600), which then looks like this,
   and starts the daemon:

   ```json
   {
     "host": "<THIS HOST'S LAN ADDRESS>",
     "port": 8787,
     "work_root": "/home/<ACCOUNT>/.local/share/vapula-runner/work",
     "docker_network": "vapula-run",
     "ticket_secret": "<THIS HOST'S TICKET SECRET, AS IN compute.runners>",
     "images": ["<REGISTRY>/run-python:latest"],
     "default_image": "<REGISTRY>/run-python:latest",
     "max_cpus": 8,
     "labels": ["linux", "python"],
     "controller_url": "http://<CONTROLLER'S LAN ADDRESS>:8800",
     "runner_token": "<THIS HOST'S RUNNER TOKEN, vaprun_...>"
   }
   ```

The controller counts cores: without `pool_cpus`, `max_cpus` is both the
most one run may ask for and the number of cores the host gives to the pool.
`vapula run` asks for 4 when nothing says otherwise, and a request above a
host's `max_cpus` is not sent to it. The data
port must be reachable from the client machines (a host firewall such as
ufw must allow it: `root-install --allow-from`, and "Running it" has the
check), and the controller from the host. A client needs a job API token with `may_run_compute`
(set in its `api_clients` entry), in `VAPULA_TOKEN` or
`~/.config/vapula/token`, and `VAPULA_URL` if the controller is not at the
default address; that is all of its configuration.

## Tickets

Every request carries a ticket for the run id in its address. This is
ticket format v2; v1, which did not cover the run request, is refused.

```
Authorization: Vapula-Ticket v2.<expires>.<client>.<request>.<mac>
```

- `expires`: whole seconds since the Unix epoch, decimal.
- `client`: the client's name (1 to 128 printable ASCII characters without
  spaces), UTF-8, base64url without padding.
- `request`: the SHA-256 of the run request, base64url without padding (43
  characters), or `-` for a ticket that cannot start a run.
- `mac`: HMAC-SHA256, base64url without padding, keyed with the runner's
  secret, over the bytes
  `"vapula-run-ticket" NUL "v2" NUL <run id> NUL <client> NUL <expires> NUL <request>`,
  with `<request>` exactly as it is written in the ticket (the 43
  characters, or `-`). The version is part of what is signed, so a v1 MAC
  is never a v2 MAC.

There are two kinds of ticket, told apart by the `request` field:

- **A ticket that starts a run** names the one run request it was signed
  for. The hash is taken over the bytes of the request as they travel: the
  content of the `Vapula-Run` header once its base64url is decoded. The
  runner hashes the bytes it received, before it reads them as JSON, and
  refuses the start (403) unless the hash is the one in the ticket. It does
  not encode the request again, so there is no encoding of the runner's
  that could differ from the signer's; the spelling of the base64 (padded
  or not) is not part of the request. Signer and sender agree on the bytes
  by both using the canonical encoding below.
- **A ticket without a request** (`-`) cannot start a run (403). It is
  bound to the run id and the client, as every ticket is, and is all that
  status, outputs and cancel need. The controller signs this kind when a
  run's own client asks for a fresh ticket
  (`POST /api/v1/compute/runs/{id}/ticket`, `controller/docs/job-api.md`):
  it takes only the run id and the client's name, not the request.

A ticket that starts a run is also accepted for that run's status, outputs
and cancel while it lasts; the request field is not looked at there.

`vapula_runner/ticket.py` is the one implementation: `sign(secret, run_id,
client, expires, request=None)` with `request` the bytes that will be sent,
`verify(secret, ticket, run_id)`, `check_request(found, received)`,
`canonical_request(object)` and `request_digest(bytes)`. It imports only
the standard library and nothing else from the runner, and works on Python
3.9, so the controller carries the file as it is (`controller/vapula/run_ticket.py`:
change one, copy it over the other). `bin/vapula` does not
import it and repeats `canonical_request` only (it signs nothing);
`controller/tests/test_vapula_run.py` holds the two to the same bytes.
Signers should give a ticket `ticket.DEFAULT_LIFETIME` (300 seconds).

What the runner enforces:

- The signature is compared in constant time, before the expiry is looked
  at. A refused ticket is answered 401 with one of: `malformed`, `bad
  signature`, `expired`, `expires too far ahead`.
- A ticket is bound to its run id: presented for another run it does not
  verify. A run id is a lower-case letter or digit followed by up to 62
  lower-case letters, digits and dashes.
- A start is bound to its request: any other request, or the same one with
  one byte changed, is answered 403 `signed for another run request`, and a
  ticket without a request 403 `not signed to start a run`. The comparison
  takes constant time, the answer and the log name no hash, and the run id
  is not used up, so the request the ticket was signed for can still be
  sent.
- A ticket starts one run. The first upload that is accepted uses the run
  id up, whether the run then succeeds or not; the runner remembers it, on
  disk as well, until the ticket has expired, and for as long as it still
  knows the run. A second upload for that run id is answered 409. A new run
  needs a new run id.
- Status, outputs and cancel need a ticket that is valid at that moment.
  A run that outlasts its ticket (most do) needs a fresh ticket for the
  same run id and the same client; a ticket naming another client is
  answered 403. The client gets one from the controller, which signs it
  while the run goes on and for an hour after it ended; `vapula run` asks
  before it fetches the outputs of a run whose first ticket is over. A
  finished run's status and outputs are here for `retain_seconds` (900 by
  default) and no longer, whatever ticket is shown.
- The runner's and the signer's clocks must agree to well within a
  ticket's lifetime.
- Neither the secret nor a ticket is written to the log.

### The canonical run request

The one encoding of a run request. A client sends exactly these bytes
(base64url, in `Vapula-Run`) and a signer hashes exactly these bytes, so a
router can sign for the request it approved without seeing what the client
will send. `canonical_request` in `ticket.py` is the definition in code.

The request is a JSON object (see the table under "Wire protocol"),
written as JSON in UTF-8 with:

- **No white space** anywhere outside strings: `{"a":1,"b":[2,3]}`.
- **Object keys in ascending order of their Unicode code points**, at every
  depth. (Not UTF-16 order: U+FFFF sorts before U+1F600.) Lists
  keep their order.
- **Strings** between double quotes, every character as itself in UTF-8,
  except: `"` as `\"`, `\` as `\\`, and the characters below U+0020 as
  `\b` `\t` `\n` `\f` `\r` where JSON has such a short form and as
  `\u00XX` with lower-case hexadecimal digits otherwise. Nothing else is
  escaped: not `/`, not U+007F, not non-ASCII. Strings are not normalised:
  `é` as one code point and as `e` with a combining accent are different.
  A string that is not valid Unicode (a lone surrogate) cannot be encoded.
- **Whole numbers** in decimal without a sign for zero or positive values,
  with `-` for negative ones, no leading zeros, no exponent, no fraction.
- **Other numbers** (floats): one that is a whole number of magnitude below
  2^53 is written as that whole number (`4.0` and `-0.0` become `4` and
  `0`), so `--cpus 4` and `cpus = 4` are one request. Any other is written
  as the shortest decimal text that reads back as the same double, in the
  form Python's `repr` gives it: `2.5`, `0.1`, `1e-07`, `1e+22`,
  `9007199254740992.0`. Not-a-number and the infinities cannot be encoded.
- `true`, `false`, `null` as in JSON; `true` is not `1`.
- **Nothing added and nothing left out.** The encoding does not know the
  request's keys or their defaults. A request without `detach` and one with
  `"detach": false` do the same on the runner and are still two requests
  with two hashes; so are a request without `image` (the runner's default
  image) and one that names that image. A signer signs the object it
  approved, and the client sends that object.
- At most 16 lists and objects inside one another.

In Python: `json.dumps(request, sort_keys=True, separators=(",", ":"),
ensure_ascii=False, allow_nan=False).encode("utf-8")`, after turning each
whole float below 2^53 into an `int`.

Example: the request `{"command": ["pytest", "-q"], "image":
"run-python:local", "cpus": 2.0}` is the 63 bytes

```
{"command":["pytest","-q"],"cpus":2,"image":"run-python:local"}
```

## Wire protocol

HTTP/1.1 without TLS. One request per connection; the runner closes it.
Refusals are JSON, `{"error": "one line"}`.

### `POST /v1/runs/<run id>`: upload the snapshot and run the command

Request headers:

- `Authorization`: the ticket.
- `Content-Length`: required; chunked uploads are not accepted (411).
- `Vapula-Run`: the run request, a JSON object, UTF-8, base64url (padding
  optional). One header line, so at most about 64 kB. Its decoded bytes
  must be the ones the ticket was signed for: send the canonical encoding
  ("The canonical run request").

Request body: the snapshot, one gzip stream holding a tar (see "Snapshot").

The run request. Only `command` is required; any other key is refused.

| Key | Type | Meaning |
|---|---|---|
| `command` | list of strings | The program and its arguments. Never passed through a shell on the host. |
| `image` | string | Must be in the runner's `images`; default `default_image`. |
| `workdir` | string | Directory to run in, relative to the snapshot's top; default the top. Must exist in the snapshot. |
| `cpus` | number | At most `max_cpus`. |
| `memory` | string | Such as `"4g"`; at most `max_memory`. |
| `timeout` | number | Seconds; at most `max_timeout`. |
| `network` | `"default"` or `"none"` | `"default"` is the runner's `docker_network`. A request cannot name a network. |
| `caches` | object | Name to path, as `[cache]` in `.vapula/run.toml`: `{"nuget": "/home/worker/.nuget/packages"}`. The name (a lower-case letter or digit, then up to 40 of `a-z 0-9 _ . -`) becomes the volume `vrun-cache-<scope>-<name>` (scoped to the ticket's `repo` via `ticket.cache_scope`, or `vrun-cache-<name>` when unscoped); the path must be below `/home/worker`. |
| `outputs` | list of strings | Paths to pack after the run (see "Outputs"). |
| `warm` | object | Build directories to keep for the next run of the same tree (see "Warm slots"): `{"paths": ["obj", "tests/Core.Tests/obj"], "repo": "example-owner/example-app", "tree": "9f2c...", "clean": false, "max_bytes": 15032385536}`. `paths`, `repo` and `tree` are required; `max_bytes` asks for a slot above the host's usual limit. |
| `gpus` | boolean | Give the run the runner's `gpus`. Refused with 403 when the runner offers none. A request cannot name devices. |
| `detach` | boolean | Keep running when this connection closes. |

A request cannot supply docker flags, mounts, volumes, a user, or a
network name; `warm` names directories of the tree, and which volume they
are kept in is the runner's to say. The container is always the one `execute.py` builds: user
10001, all capabilities dropped, `no-new-privileges`, process, memory and
CPU limits, a tmpfs home, and the unpacked snapshot as the only host path.

Answers before the run starts:

| Status | Meaning | Run id used up |
|---|---|---|
| 400 | The request or the snapshot is refused; the body says why. | only if the upload had been accepted (a refused snapshot or `workdir`) |
| 401 | No ticket, or it is refused. | no |
| 403 | The ticket was not signed for this request, or cannot start a run; or the image is not on the runner's allowlist. | no |
| 408 | The upload stalled or took too long. | yes |
| 409 | The run id has already been used. | - |
| 411, 413 | No `Content-Length`; snapshot too large, compressed or unpacked, or too many members. | 413 after the upload began: yes |
| 503 | The runner is at `max_runs` or stopping. `Retry-After` is set. Same ticket and run id may be tried again. In the pool this is rare: the controller counts the runs it sent and sends no more than `max_runs`. | no |
| 503 with `"reason": "host busy"` in the body | The host is busy with other work (`busy_locks`), for as long as that takes. Nothing was kept of the request. A client in the pool gives the run back to the controller and asks it for a host again. | no |

A refusal sent while the client is still uploading may reach it as a reset
connection instead; the runner reads up to 16 MB of the rest to make that
unlikely for small snapshots. For a 401 or a 404 it reads only what
arrives within a quarter of a second, so that a sender without a ticket
cannot hold a connection: a client that gets a reset on an upload should
check its ticket and run id before trying again.

Attached (the default): status 200, `Content-Type:
application/vnd.vapula.run-stream`, and a body of frames until the
connection closes. A frame is one type byte, a four-byte big-endian payload
length, and the payload:

| Type | Payload | Meaning |
|---|---|---|
| `O` | bytes | Output of the command, standard output and standard error merged in the order they were written. |
| `K` | empty | Keep-alive; ignore it. |
| `X` | JSON | The command ended. Always the last frame. |
| `E` | JSON | The runner could not run the command (image, container, Docker). Always the last frame. |

The final frame is sent after the last output, after the outputs are
packed, and after the container and the run's directory have been removed.
Its JSON:

```json
{"run_id": "r1", "state": "finished", "detached": false,
 "exit_status": 0, "outcome": "exited", "error": "", "clean": true,
 "outputs": {"available": true, "files": 3, "bytes": 2048, "skipped": [], "error": ""},
 "warm": {"state": "warm", "kept": true, "bytes": 734003200, "reason": ""}}
```

- `outcome`: `exited` (`exit_status` is the command's own), `timeout`
  (`exit_status` 124) or `cancelled` (137).
- `outputs`: `null` when the request declared none or the run was
  cancelled. `skipped` lists paths that matched but were not packed, with
  the reason (at most 50).
- `warm`: only when the request had `warm`. `state` is `warm` (the run
  found what an earlier run of the tree built), `new` (it started with an
  empty slot) or `cold` (no slot: `reason` says why). `kept` says whether
  what this run built is there for the next one; when it is not, `reason`
  says why and `bytes` is the size found, if it was measured. With `kept`
  true, a `reason` says why the earlier slot was replaced before the run.
  The status JSON carries the same; there it is `null` until the run has
  asked for its slot.
- `clean`: false when something the run created could not be removed, or
  the clean-up itself failed; the runner's log says what.
- `error`, on a runner failure, says which step failed. Docker's own
  message, which can name paths on the host, is in the runner's log only.
- An `E` frame has `"state": "failed"`, `"code": 70`, `"exit_status":
  null` and the reason in `error`.

What a client should exit with (`docs/compute-offload.md`, "Exit codes"):

| Seen | Exit |
|---|---|
| `X` frame | its `exit_status` (124 after a timeout) |
| `E` frame, or the stream ends without a final frame | 70 |
| cannot connect | 69 |
| 503 until `--wait` runs out | 75 |
| 503 `host busy` from each host the controller gave, the first and three more, or until `--wait` runs out | 75 |
| any other refusal | not the command's status; 70 with the reason is suggested |

**Cancelling by disconnecting.** While attached, the client sends nothing
after the snapshot and keeps the connection open. If it closes the
connection, half-closes it, or sends anything more, the run is cancelled:
the container is killed and removed, and the directory deleted. A client
that vanishes without closing is noticed when a frame goes unacknowledged:
on Linux about `keepalive` plus `send_timeout` after its network went
silent.

Detached (`"detach": true`): once the snapshot is unpacked and the request
checked, the answer is 202 with the status JSON below, and the run goes on
after the connection closes. It ends by itself, by its timeout, by a
cancel request, or when the daemon stops.

### `GET /v1/runs/<run id>`: status

200 with the JSON of the final frame, plus `"output_tail"`: the last 64 kB
of output as text. `state` is `starting`, `running`, `finished` or
`failed`. 404 once the runner has forgotten the run (`retain_seconds` after
it finished, or a restart).

### `GET /v1/runs/<run id>/outputs`: the declared outputs

200 with `Content-Type: application/gzip` and `Content-Length`: a gzip tar
of regular files, named relative to the snapshot's top, with their
modification times and permission bits. 409 while the run has not
finished; 404 when there is nothing to fetch.

The tar is deleted as its last block is sent, so it can be fetched once. A
download that breaks earlier can be repeated until the runner forgets the
run.

### `POST /v1/runs/<run id>/cancel`

202 with the status JSON. The run ends as `cancelled`; an attached client
still receives its final frame.

## Snapshot

One gzip stream (not xz, bzip2 or zstd, and not several gzip members)
holding a tar; pax format, which Python's `tarfile` writes by default,
keeps sub-second modification times. The runner unpacks it into a fresh
directory and restores the modification time of every file, link and
directory in it, because incremental builds compare them. Ownership in the
tar is ignored.

Accepted: regular files, directories, symbolic links and hard links.
The whole snapshot is refused, and what was unpacked is deleted, for:

- an absolute path, or one with `..` in it;
- a path or link target longer than 3072 bytes or more than 200
  directories deep;
- a pax global extended header (`tarfile` and GNU tar write none unless
  asked to);
- a symbolic link whose target is absolute or leads outside the tree; every
  link is resolved again when the tree is complete, so a chain of links
  cannot lead out either;
- a hard link to anything but a regular file unpacked before it;
- a device node, fifo, sparse file or any other special member;
- a member below a symbolic link, or a second member with the path of an
  earlier one (directories excepted): nothing is ever written through or
  over something already unpacked;
- more than `max_members` members, more than `max_unpacked_bytes` of file
  content, a compressed stream that inflates beyond that (a decompression
  bomb), an extended header over 1 MB or extended headers of more than
  4 MB together, a truncated stream, a bad checksum, or data after the end.

A path in a refusal or a log line is cut to 120 characters.

Setuid, setgid and sticky bits and write permission for group and others
are cleared; directory modes are not taken from the tar. The standard
library's `data` extraction filter is applied to every member as a second
judge beneath these checks. On recent Pythons that filter also rewrites a
link target such as `a/../b` to `b`.

## Outputs

`outputs` entries are paths relative to the snapshot's top, with `/`:
`*` and `?` match within one name, `**` any number of directories, and a
path that matches a directory takes everything in it (`TestResults/**`,
`tests/**/bin`, `coverage.xml`). `[` has no special meaning. An absolute
path, or one with `..`, `.` or an empty part, is refused with the request.

After the command ends, by itself or by its timeout, the runner walks the
workspace without following links and packs the regular files that match.
A link the run created is never read through, so nothing outside the
workspace can be packed; it is listed in `skipped`, as are special files
and files or directories the runner's user cannot read (a file the run left
at mode 600 is one: `vap-oq6f.20`). Empty directories are not packed.

## Warm slots

A request with `warm` asks the runner to keep the listed build directories
for the next run of the same tree. Everything else is unpacked fresh for
every run, as before. `docs/compute-offload.md`, "Warm build directories",
is the design; where what is built differs from it, this section says so.

**The request.**

| Key | Meaning |
|---|---|
| `paths` | 1 to 128 directories, relative to the snapshot's top: names of `A-Z a-z 0-9 . _ -` joined by `/`, at most 255 characters and 16 levels, never `.`, `..` or `.git`, none inside another. The runner takes concrete paths only; `vapula run` also accepts wildcard patterns whose last segment is literal (such as `tests/**/obj`) and expands them against the snapshot's directories before sending. |
| `repo` | Which repository this is, as the client names it (1 to 200 printable characters). |
| `tree` | Which working tree: 1 to 64 of `A-Z a-z 0-9 . _ -`. `vapula run` sends a hash of the client machine's name and the tree's real path, which tells the runner neither. |
| `clean` | `true` deletes the tree's slot before the run (`vapula run --clean`). |

**The slot.** One Docker volume per client, repository and tree:
`vrun-warm-<repository>-<key>`, where the key is the first 32 hex digits
(128 bits) of a SHA-256 over the client's name, `repo` and `tree`; the
name is at most 83 characters. The client's name is
the one in the ticket, never anything in the request, so a client can
reach its own slots only: two agents with different tokens working in one
tree have two slots, and each counts towards the repository's three. The
volume is labelled `vapula.runner=1`, `vapula.runner.kind=warm`,
`vapula.runner.instance` (this runner's; volumes of another runner on the
host are never listed, counted or removed), and the repository, key and
image under `vapula.runner.warm.*`.

**How a path reaches the run.** Each warm path has one directory in the
volume's top, named by a hash of the path, and Docker mounts that directory
over the path in the workspace (`volume-subpath`). The runner's own process
never opens, lists or writes anything inside a slot; only containers do.

- The mount point is made by the runner in the unpacked snapshot, as a real
  directory. A warm path that goes through a file or a link of the snapshot
  is refused (400).
- **A snapshot that holds anything under a warm path is refused (400).**
  Mounted over, those files would be missing from the run without a word.
  Build output belongs in `.gitignore` or `[snapshot] exclude`; `vapula
  run` checks this before it sends anything.
- A `workdir` strictly inside a warm path is refused (400); the path itself
  is fine.
- **Outputs beneath a warm path are not copied back**: they are in the
  volume, where the runner does not read. Declare outputs outside the warm
  paths.
- The run cannot remove or rename the mount point itself (the kernel
  answers "busy"), only what is in it.

**What a run can plant in a slot, and what meets it.** The next run's
container, and two helper containers. Nothing on the host follows a path
into a slot:

- A link in a slot is resolved inside the next run's container, where it
  reaches what that container could reach anyway. The directories in the
  volume's top are made by a helper and are above what a run can see, so a
  run cannot turn one into a link; if one were a link out of the volume,
  Docker refuses the mount.
- The size is measured by `du -sxk` in a helper container: no network,
  read-only root and a read-only mount of the volume, every capability
  dropped but `DAC_READ_SEARCH`, without which a directory the run closed
  to everyone (`chmod 000`) would hide its contents from the count. `du`
  does not follow links and `-x` stays in the volume. The helper has 120
  seconds; a slot that cannot be measured in that time, or at all, is
  deleted. Docker's own `docker system df -v` was not used: it measures
  every volume of the host in one call that nothing bounds.

**What keeps a warm run correct.** Build tools decide by modification time.
The client sends each file's time and the runner restores it (checked for
this step: `write_snapshot` in `bin/vapula` sends the time as a decimal
number of seconds in the pax header, good to under a microsecond, and
`unpack_snapshot` restores it for files, directories and links). That
alone is not enough: a file edited while an earlier run was building, or
on a client whose clock is behind this host's, would carry a time before
the build output and look built already. So the runner keeps, per slot,
the list of the last snapshot's files, and before a warm run:

- a file that is new, or whose time or size differs from the last
  snapshot's, is given this host's present time, which is after everything
  the earlier run wrote;
- a file that is the same keeps the time it had in the earlier run.

The time given is never earlier than the end of the slot's last kept run,
nor than any time an earlier run gave a changed file, whatever the host's
clock did in between: the end of a run on record never moves back.

What that does not catch, and `--clean` is for:

- a file changed without its time or size changing, and output left behind
  by a source file that was deleted. A build on the client's own disk does
  not catch these either;
- **a symbolic link that now points elsewhere.** Only regular files are
  compared and stamped. A link is unpacked with its new target, but if the
  file it now points to did not change itself, nothing looks newer to a
  build tool;
- **a file whose mode changed and nothing else** (made executable, say): it
  is unpacked with the new mode and keeps its old time;
- **another command, other flags or another environment on the same
  tree.** The slot belongs to the tree, not to the command. Build output
  made with `-O0` is found again by a run with `-O2` unless the build
  system itself keeps track of its flags;
- **an image whose name was given to another image while a run was under
  way.** The image ID recorded for a slot is the one Docker gave before
  the run that built it, so the next run sees the change and replaces the
  slot. But if the name moved between that question and the start of the
  container, one run built with the newer image under the older one's ID,
  and the slot is kept until the image changes again.

The link and mode cases are not stamped because nothing a runner could
stamp is clearly right: the file a link points to may be outside the
workspace, or a directory, or shared with other links.

A slot is used only when everything about it is known. It is deleted and
made again, never trusted, when: the request says `clean`; the image named
differs, or the same name now has another image ID; the runner's records
of the slot are missing or say a run was cut off in it (the runner died);
the list of files is missing. And **a slot is kept only after a command
that ended by itself**: after a timeout, a cancel or a runner failure it is
deleted, because a killed build can leave half-written output that looks
finished. That is stricter than the design, which says nothing of it.

**Bounds.** `warm_max_slots` per repository (default 3): a new tree evicts
the least recently used slot that no run holds; if runs hold them all, the
new run is cold. `warm_max_total_slots` (64) over all repositories of the
runner, in the same way: a repository's name is the client's text, so the
bound per repository alone bounds nothing. `warm_max_slot_bytes` (5 GB):
measured after every run, once the run's container is gone; over it the
slot is deleted and the result says so. A repository named in
`warm_repository_max_bytes` may ask for more, up to the size given there,
while the disk keeps `warm_large_min_free_bytes` free (`warm_limits.py`);
a run that asks for more than it may have is cold, never given a smaller
slot that would cut it off. `warm_budget_bytes` (40 GB) over
all slots and cache volumes: slots go first, the least recently used of them first. A slot that cannot be removed is
passed over for the next least recently used one, and at most 16 removals
are tried to make room for one run. The first three are the design's
starting guesses and have not been measured against any real build.

**Bounding a slot while a run writes to it.** While a run holds a warm
slot, a watchdog thread measures the slot every 15 seconds with the same
read-only `du` helper (`Slots.watch`). If the slot passes
its limit, the watchdog cancels the run, the run fails with
the limit in `error`, and `release` deletes the oversized slot.
(Hosts using `ext4` for Docker's data root, so
filesystem project quotas are not used.)

When a run starts and Docker's data root (asked of Docker once at
start-up, `docker info`; the work root's disk when Docker names no local
directory) has less than `prune_min_free_bytes` free, the run gets no warm
slot (`warm.reason`: "this host is short of disk space for kept build
directories") and a pruning pass is asked for.

**After a restart.** Before the daemon serves anything it deletes every
slot its records say a run holds or that could not be removed: no run can
hold one then, no run would use one as it is, and until it went it would
count with the size of before its last run. At most 16, and it gives up
after 3 removals that fail; the pruner's passes take the rest, without
waiting for their age.

**Pruning.** `prune.py` runs a pass when the daemon starts, every
`prune_interval` seconds (an hour), and when a run starts with less than
`prune_min_free_bytes` free under the work root or under Docker's data
directory (asked for at most once a minute; the run never waits for it and cannot fail by it). A pass:

- deletes a slot whose last use (the end of the last run that kept it) is
  more than `prune_unused_seconds` (14 days) ago;
- deletes a slot that no run holds and whose record says a run holds it
  (the run was cut off) or that it could not be removed, whatever its age;
- deletes a volume that carries this runner's labels and has no usable
  record, once passes have seen it so for an hour. Such a volume would be
  replaced, not used, by the next run of its tree;
- forgets a record whose volume is gone (asked of Docker again by name);
- deletes cache volumes by the same rules of age and record, never one a run
  holds;
- while slots and cache volumes are over `warm_budget_bytes` together,
  deletes least recently used slots, and cache volumes only when no free slot
  is left;
- deletes an allowed run image not used for `prune_image_unused_seconds`
  (30 days), unless a run uses it or another tag points at it (`0` keeps all).

For slots, what a pass can touch is what `docker volume ls` returns for the three
labels `vapula.runner=1`, `vapula.runner.kind=warm` and this runner's
`vapula.runner.instance`, and is named `vrun-warm-*`; before each removal
the volume's labels are read again. So it never takes a cache volume
(`vrun-cache-*`), another runner's slot or anything unlabelled for a slot,
whatever the records say. It never removes a slot a run holds: a slot is
made (volume, record and the run's hold) in one stretch under one lock, and
every decision of a pass is made under that lock.

- **At most 16 removals are tried in one pass**, the longest unused first,
  whether they work or not; the rest wait for the next. A slot that cannot
  be removed (a container still uses it) is passed over, in the pass by age
  and in the pass for the budget alike, and tried again in the next pass.
  With a Docker that answers nothing, that is up to 16 calls of 60 seconds.
- **The clock.** Age is counted by the host's wall clock, which is all a
  record that outlives the process can hold. No slot is judged by age until
  the wall clock has kept step (within a minute) with the monotonic clock
  for 10 minutes of this process, so not in the pass at start-up and not
  after the clock was set; nor while the clock is earlier than the latest
  use on record. So a host that boots with a wrong clock that is then
  corrected prunes nothing by it. A clock that stays years ahead is not
  told from a host that was away for years: then 16 slots go per pass. If
  the clock was once ahead and a slot was used then, no slot goes by age
  until that slot is used again or evicted; the log says so once.
- **Lost records.** `state.json` is written to a temporary name, synced
  and renamed, so it is whole or the old one. If it is missing or unreadable
  every slot is a volume without a record: nothing goes for an hour, a tree
  that runs in that hour gets a new slot which stays, and then the others
  go, 16 a pass.
- **A Docker that fails or hangs** costs passes and nothing else: without
  the listing a pass touches nothing and forgets nothing, and the next comes
  after a minute. Every docker call is bounded (60 seconds) and killed with
  its process group at the limit. The pruner has a thread of its own and
  SIGTERM stops a pass before its next removal.
- **On demand.** `vapula pool prune [--host NAME]` asks the runners for a pass
  now; with `--all` that pass takes slots and cache volumes that no run holds
  whatever their age, within the same limits per pass.
- The 16, the hour and the 10 minutes are mine and not measured.

**One run per slot.** A second run for a tree whose slot is held runs cold
at once, in a fresh directory, and its result says so.

**A cancel while the slot is prepared.** A new slot, or a new warm path of
an old one, is prepared by a helper container (`vrun-<run id>_warm`) that
may take as long as pulling the image (the run's create timeout, 15
minutes). A cancel, a client that goes away or the daemon stopping does not
wait for it: within a fraction of a second the `docker run` is ended with
its process group, the helper is removed by name, and the slot is deleted,
as after any run that was cut off. The run ends `cancelled` and its result
says `the run was cancelled while its slot was prepared`. A helper the
runner could not remove (it died, or Docker made the container only after
the removal) carries the run's and the runner's labels, and the crash
sweeper removes it once the run is over. A cancel while preparing a new
cache volume (`vrun-<run id>_init<N>`) is interrupted the same way: the
helper and the half-made cache volume are removed and the run ends
`cancelled`. The helper that measures a slot
after a run (`_measure`, at most 2 minutes) is not interrupted.

**Never a failed run for a slot.** Whatever goes wrong with a slot (Docker
does not answer, a volume cannot be made or removed, an older Docker), the
run goes ahead cold and `warm.reason` says why. A slot that should have
been deleted and could not be is never used as it is.

**Runners from before this step** refuse a request with `warm` (400,
unknown key). A runner registers that it takes such requests
(`warm_slots`), and the controller's router does not give one to a runner
that did not say so while another host that is heard from and could take
the run did: the run waits for that host. In a pool where no runner says
so, the run is still placed and refused; bring at least the runners a
repository's labels select to this version before it adds `[warm]` to its
file.

**Mixed versions, in the order that works.** Upgrade the controller first,
then the runners, and **restart every runner after the controller was
upgraded**. A runner that met a controller from before warm slots
registered without `warm_slots` and sends no `slots`, and goes on so until
it registers again: a restart of the runner, or of the controller (the
runner's next heartbeat is answered 409 and it registers anew, offering
both again; nothing else was needed for that in the code). Until then
the controller takes it for an older runner. While only some hosts take
warm requests:

- a warm run may wait out its whole `wait` for the only host that takes
  them, while other hosts stand idle;
- if that host is disabled, or has not been heard from for 15 seconds, the
  run is not held for it: it goes to an older runner, which refuses it
  with 400, and nothing retries it without `warm`.

**Slot keys were 16 hex digits before this version** and are 32 now, in
the volume names, in heartbeats and on the controller. Both sides must be
of this version or later: a controller of this version refuses a heartbeat
with 16-digit keys (the runner then leaves `slots` out, as for an older
controller), and a volume named with a 16-digit key is never found again
and goes by age. No slot existed on any host when this changed.

## What is and is not protected in transit

The data port is plain HTTP on the local network, as the design has it.

- **Not encrypted.** Anyone who can read the traffic between client and
  runner sees the snapshot (the source tree), the command, the output, the
  outputs, and the ticket.
- **The request is integrity-protected, the rest is not.** The ticket
  covers the run id, the client's name, the expiry and the run request
  (image, command, working directory, limits, network, caches, outputs,
  detach): a request altered on the way, or another request sent with the
  same ticket, is refused. It does not cover the snapshot, the output
  stream or the outputs download, so someone who can alter traffic can
  still change the files the approved command runs on, and what the client
  is shown.
- **A captured ticket** is good until it expires, for that run id only.
  With it one can read that run's status and outputs, or cancel it. It
  cannot start the run a second time. Taken before the client's own upload
  arrives, it can start the run with the request it was signed for and no
  other, on a snapshot of the thief's choosing.
- **What holds regardless:** no request without a valid ticket reaches
  Docker or the disk; a ticket cannot be forged, stretched or moved to
  another request without the secret; and whatever a request says, the run
  stays inside the container boundary and the runner's allowlist and
  limits.

Keep the port reachable only from machines that may run code on the pool
(the install step's firewall rule), and treat the network segment as
trusted.

## What the runner leaves on a host

- `<work_root>/vrun-<run id>/`: one directory per run, removed when the run
  ends, whatever the outcome.
- `<work_root>/outputs/<run id>.tar.gz`: a finished run's packed outputs,
  until fetched, forgotten (`retain_seconds`) or the daemon stops or starts.
- `<work_root>/started.log`: run ids whose ticket has not yet expired.
- Containers and volumes labelled `vapula.runner=1` (see `execute.py`):
  `vrun-<run id>` for the run and `vrun-<run id>_init<N>` and
  `vrun-<run id>_clean` for its short-lived helpers (`_` cannot be in a
  run id, so a helper never has another run's name), `vrun-<run id>_warm`
  and `vrun-<run id>_measure` among them. Only `vrun-cache-*` and
  `vrun-warm-*` volumes outlive a run. Each container also carries
  `vapula.runner.instance`, a short hash of the resolved work root, which
  says whose it is when two runners share a host. Warm slots carry it too;
  cache volumes do not, and are shared by the runners of a host.
- `<work_root>/warm/`: what the runner knows of its slots (`state.json`)
  and, per slot, the list of the last snapshot's files
  (`<volume>.files.json`). Made with the first warm run. Deleting it is
  safe: every slot is then replaced at its next run, and the pruner deletes
  those that have no next run after an hour ("Warm slots", pruning).
- Warm slots stay until their tree's next run replaces them, the repository
  or the host is over its bounds, or they have not been used for
  `prune_unused_seconds` (14 days). Cache volumes go by the same age and the
  same budget ("Pruning").
- No Docker log of a run's output: the container runs with
  `--log-driver none`, and the output exists only in the stream to the
  client.

### The crash sweeper

A runner that is killed mid-run (`kill -9`, a power cut) cleans up nothing,
and a clean-up can fail. `sweep.py` takes what that leaves. When the daemon
starts, and every `sweep_interval` seconds after, it removes every container
that carries this runner's instance label and every `vrun-<run id>`
directory in the work root, unless a live run owns it. After a crash, the
first pass of the restarted runner removes the container and the directory.

- **Containers first.** A pass removes the containers of every leftover
  before any directory, so a directory that cannot be deleted never keeps
  a container running. Directories that would not go in the last pass are
  tried after the others.
- **What counts as live** is the runner's own table of runs, asked again
  under its lock just before each removal. While the sweeper removes the
  leftovers of a run id, a request with that run id is answered 409. A run
  that has been admitted and has no container yet is live.
- **Never touched**: a live run's container, helpers and directory;
  `outputs/` and `started.log`; anything else in the work root that is not a
  real directory named `vrun-<run id>`; every volume (the sweeper never runs
  `docker volume`, so cache volumes stay); containers without this runner's
  instance label, so another runner's on the same host, and anything not
  labelled at all. One exception, by name: the container `vrun-<run id>` of
  a run whose marked directory is in this work root is removed with that
  directory when it carries `vapula.runner=1` and that run's
  `vapula.runner.run`, with or without an instance label. A container of
  that name without those labels is left alone, and so is the directory.
- **One runner per work root.** The daemon holds a lock on the work root
  and a second daemon given the same one exits with `another runner is using
  the work root`. A daemon that stops while one of its runs is still
  cleaning up keeps the lock until the process ends. Two runners on one host need two work roots, and then
  have two instances.
- **Nothing outside the work root.** A link named `vrun-...` in the work
  root is left alone and logged once. A directory is deleted only when it
  resolves to itself directly in the work root and holds the runner's marker
  for that run id. The marker is written under a temporary name and
  renamed, so it is whole or absent. A directory without one is removed only
  if it holds nothing but a marker file (torn, or still under its temporary
  name) and an empty `workspace`: what a runner that died while making it
  leaves. The
  deletion is the same code as at the end of a run: it follows no link, and
  files only the run user can delete are deleted by the `_clean` helper
  container, in the run's own image if `images` still allows it and else in
  `default_image`.
- **A Docker that fails or hangs** costs sweeps and nothing else. The
  listing has 30 seconds and each removal its own limit; without a listing
  the pass touches nothing and the next one comes after 30 seconds; a pass
  ends after three failures of Docker (a directory that will not go is not
  one). A docker command that runs over its limit is killed with every
  process it started. The sweeper has a thread of its own, so
  the data port and the control loop go on, and SIGTERM does not wait for
  it. What it logs never includes the ticket secret or the runner token.
- **The controller is told.** In the pool, a run whose directory was made
  before this daemon started is reported to the controller as `failed`,
  with the reason that the runner stopped during the run. The controller
  has usually failed such a run as `runner lost` already; the run stays
  failed and takes the runner's reason.

A run container started by a runner from before the instance label existed
is removed with its run directory, as above. What such a runner left
without a run directory in this work root (a helper container, or a
container whose directory is already gone) carries no instance label and is
not swept: look once after the upgrade, with no run under way, with
`docker ps -a --filter label=vapula.runner=1`.

## Tests

```sh
cd runner && python -m pytest tests -q -p no:cacheprovider
```

The unit tests use a stand-in `docker` and listen on 127.0.0.1 only.
`tests/test_install.py` is `install.sh`: it runs the script with a
temporary home and stand-ins for docker, systemctl, loginctl, ufw and
iptables, and the root steps only with `--dry-run`. Whether the fence
holds on a real host is not something a test here can say; "Installing on
a pool host", step 3, is that check. The
tests named `test_real_*` start containers from `run-python:local` (or
`$RUNNER_TEST_IMAGE`) and skip when that image is not present.
`tests/test_control.py` is the control loop, against a scripted controller
with a clock the tests move. `tests/test_sweep.py` is the sweeper; its
`test_real_*` test kills a process in the middle of a real run and sweeps
with a work root of its own, so it sees no other container of the machine.
`tests/test_warm.py` is the warm slots, with a stand-in for Docker and a
clock the tests move; its `test_real_*` tests make volumes that carry the
instance label of the test's own work root, check first that none was
there, and remove only those. `tests/test_prune.py` is the pruner, the same
way; its `test_real_*` test makes its own volumes, among them one labelled
for another runner and one cache volume, and checks that only its own old
slot goes. The whole path, client to router to runner and
the result back on the router, is `controller/tests/test_compute_end_to_end.py`:
it needs the controller, so it lives with the controller's tests.
