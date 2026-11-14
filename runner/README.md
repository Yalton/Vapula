# Vapula compute runner

The daemon on a pool host that executes runs for `vapula run`. Design:
`docs/compute-offload.md`. This file is the contract between the runner and
its clients: the configuration file, the ticket, and the wire protocol of
the data port.

| File | What it is |
|---|---|
| `vapula_runner/execute.py` | one run in a hardened container, and its clean-up |
| `vapula_runner/server.py` | the data port: snapshot in, output stream out, outputs afterwards |
| `vapula_runner/ticket.py` | run tickets; also imported by the controller to sign them |
| `vapula_runner/__main__.py` | the daemon |
| `images/` | the run images |

Not here yet: registering with the controller, heartbeats, result reports,
warm slots, pruning and the crash sweeper, the install script and the
firewall rule for the run network. Until the router exists, whoever holds
the runner's secret signs its own tickets.

## Requirements

- Docker.
- Python with tarfile extraction filters and nothing else: **3.12 or later,
  or a patched older release (3.11.4, 3.10.12, 3.9.17 or later)**. The
  daemon refuses to start on a Python without them. Tested on 3.9.25,
  3.12.13 and 3.14.8. The older releases stay supported: their directory
  walks recurse, so a run that leaves a tree more than about a thousand
  directories deep has its outputs reported as not packed (never a crash),
  and its directory is emptied by the clean-up helper container instead of
  by the daemon.

## Running it

```sh
python3 -m vapula_runner --config /etc/vapula-runner/config.json
```

Run it from this directory, or with this directory on `PYTHONPATH`, as the
user that owns the work root and may use Docker. It logs to standard error.
On SIGTERM or SIGINT it stops listening, cancels every run and waits for
each to remove its container and directory before it exits.

## Configuration file

A JSON object. The file holds the ticket secret, so the daemon refuses to
read it unless only its owner can (`chmod 600`). Unknown keys are refused.

```json
{
  "host": "192.168.1.20",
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
| `work_root` | Absolute path of the directory the runner keeps everything in. |
| `ticket_secret` | 32 to 256 printable ASCII characters without spaces; the same rule as the controller's `ComputeRunner.ticket_secret`. One secret per runner. |
| `images` | The image allowlist. A request for any other image is refused. An empty list refuses every run. |

Optional, with defaults. "spec" marks a value taken from
`docs/compute-offload.md`; the rest were chosen when this was written and
are open to change once step 1 has been measured.

| Key | Default | Meaning |
|---|---|---|
| `default_image` | none | Used when a request names no image; must be in `images`. |
| `docker_network` | `bridge` | The Docker network a run with network access is attached to. `host` is refused. The firewall rule of the spec's "Network" section belongs to this network and is not installed by this step. |
| `max_runs` | 2 | Runs at once, counted from the accepted upload until the run's directory is gone. |
| `max_connections` | 32 | Connections at once; one more is closed at once. Must be above `max_runs`. |
| `max_connections_per_address` | 8 (mine) | Connections at once from one source address; one more is closed at once. At most `max_connections`. Machines behind one address translation share it. |
| `default_cpus` | 4 (spec) | Cores for a request that names none. |
| `max_cpus` | every core | The most a request may ask for. |
| `default_memory`, `max_memory` | `8g`, `8g` | Memory limit for a run, and the most a request may ask for (a number with `b`, `k`, `m` or `g`). |
| `default_timeout` | 3600 (spec) | Seconds of wall clock for a request that names none. |
| `max_timeout` | 14400 | The longest a request may ask for. |
| `pids_limit` | 256 | Process limit of a run's container. |
| `max_snapshot_bytes` | 1073741824 (spec: the client's 1 GB) | Largest snapshot, compressed. |
| `max_unpacked_bytes` | 8589934592 | Largest snapshot, unpacked. |
| `max_members` | 200000 | Most files, directories and links in a snapshot. A directory that a member's path implies counts, whether or not the tar lists it. |
| `max_outputs_bytes` | 1073741824 | Most bytes of declared outputs of one run. |
| `max_caches` | 8 | Most cache volumes one request may name. |
| `header_timeout` | 10 | Seconds for a request's first line and headers, in all. |
| `body_idle_timeout` | 30 | Seconds an upload may send nothing. |
| `upload_timeout` | 900 | Seconds for a whole upload. |
| `send_timeout` | 60 | Seconds a write to a client may block before the client counts as gone. |
| `outputs_timeout` | 900 (mine) | Seconds for a whole download of a run's outputs. A download cut off by it leaves the outputs in place for another try. |
| `keepalive` | 20 | Seconds of silence before a keep-alive frame. |
| `ticket_max_lifetime` | 600 | A ticket that expires further ahead than this many seconds is refused. |
| `retain_seconds` | 900 | How long a finished run's state and unfetched outputs are kept. |

## Tickets

Every request carries a ticket for the run id in its address:

```
Authorization: Vapula-Ticket v1.<expires>.<client>.<mac>
```

- `expires`: whole seconds since the Unix epoch, decimal.
- `client`: the client's name (1 to 128 printable ASCII characters without
  spaces), UTF-8, base64url without padding.
- `mac`: HMAC-SHA256, base64url without padding, keyed with the runner's
  secret, over the bytes
  `"vapula-run-ticket" NUL "v1" NUL <run id> NUL <client> NUL <expires>`.

`vapula_runner/ticket.py` is the one implementation: `sign(secret, run_id,
client, expires)` and `verify(secret, ticket, run_id)`. It imports only the
standard library and nothing else from the runner, and works on Python 3.9,
so the controller and `bin/vapula` can load the file as it is. Signers
should give a ticket `ticket.DEFAULT_LIFETIME` (300 seconds).

What the runner enforces:

- The signature is compared in constant time, before the expiry is looked
  at. A refused ticket is answered 401 with one of: `malformed`, `bad
  signature`, `expired`, `expires too far ahead`.
- A ticket is bound to its run id: presented for another run it does not
  verify. A run id is a lower-case letter or digit followed by up to 62
  lower-case letters, digits and dashes.
- A ticket starts one run. The first upload that is accepted uses the run
  id up, whether the run then succeeds or not; the runner remembers it, on
  disk as well, until the ticket has expired, and for as long as it still
  knows the run. A second upload for that run id is answered 409. A new run
  needs a new run id.
- Status, outputs and cancel need a ticket that is valid at that moment.
  A run that outlasts its ticket (most do) needs a fresh ticket for the
  same run id and the same client; a ticket naming another client is
  answered 403.
- The runner's and the signer's clocks must agree to well within a
  ticket's lifetime.
- Neither the secret nor a ticket is written to the log.

## Wire protocol

HTTP/1.1 without TLS. One request per connection; the runner closes it.
Refusals are JSON, `{"error": "one line"}`.

### `POST /v1/runs/<run id>`: upload the snapshot and run the command

Request headers:

- `Authorization`: the ticket.
- `Content-Length`: required; chunked uploads are not accepted (411).
- `Vapula-Run`: the run request, a JSON object, UTF-8, base64url (padding
  optional). One header line, so at most about 64 kB.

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
| `caches` | object | Name to path, as `[cache]` in `.vapula/run.toml`: `{"nuget": "/home/worker/.nuget/packages"}`. The name (a lower-case letter or digit, then up to 40 of `a-z 0-9 _ . -`) becomes the volume `vrun-cache-<name>`, shared by every client of this runner; the path must be below `/home/worker`. |
| `outputs` | list of strings | Paths to pack after the run (see "Outputs"). |
| `detach` | boolean | Keep running when this connection closes. |

A request cannot supply docker flags, mounts, volumes, a user, or a
network name. The container is always the one `execute.py` builds: user
10001, all capabilities dropped, `no-new-privileges`, process, memory and
CPU limits, a tmpfs home, and the unpacked snapshot as the only host path.

Answers before the run starts:

| Status | Meaning | Run id used up |
|---|---|---|
| 400 | The request or the snapshot is refused; the body says why. | only if the upload had been accepted (a refused snapshot or `workdir`) |
| 401 | No ticket, or it is refused. | no |
| 403 | The image is not on the allowlist. | no |
| 408 | The upload stalled or took too long. | yes |
| 409 | The run id has already been used. | - |
| 411, 413 | No `Content-Length`; snapshot too large, compressed or unpacked, or too many members. | 413 after the upload began: yes |
| 503 | The runner is at `max_runs` or stopping. `Retry-After` is set. Same ticket and run id may be tried again. | no |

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
 "outputs": {"available": true, "files": 3, "bytes": 2048, "skipped": [], "error": ""}}
```

- `outcome`: `exited` (`exit_status` is the command's own), `timeout`
  (`exit_status` 124) or `cancelled` (137).
- `outputs`: `null` when the request declared none or the run was
  cancelled. `skipped` lists paths that matched but were not packed, with
  the reason (at most 50).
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

## What is and is not protected in transit

The data port is plain HTTP on the local network, as the design has it.

- **Not encrypted.** Anyone who can read the traffic between client and
  runner sees the snapshot (the source tree), the command, the output, the
  outputs, and the ticket.
- **Not integrity-protected.** The ticket covers the run id, the client's
  name and the expiry. It does not cover the request (image, command,
  limits) or the snapshot, so someone who can alter traffic can change what
  runs, within what the runner's own configuration allows.
- **A captured ticket** is good until it expires, for that run id only.
  With it one can read that run's status and outputs, or cancel it. It
  cannot start the run a second time. Taken before the client's own upload
  arrives, it can start the run with a request of the thief's choosing.
- **What holds regardless:** no request without a valid ticket reaches
  Docker or the disk; a ticket cannot be forged or stretched without the
  secret; and whatever a request says, the run stays inside the container
  boundary and the runner's allowlist and limits.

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
  run id, so a helper never has another run's name). Only `vrun-cache-*`
  volumes outlive a run.
- No Docker log of a run's output: the container runs with
  `--log-driver none`, and the output exists only in the stream to the
  client.

A crash can leave a run's directory or container behind; the sweeper that
removes them at start-up is a later step.

## Tests

```sh
cd runner && python -m pytest tests -q -p no:cacheprovider
```

The unit tests use a stand-in `docker` and listen on 127.0.0.1 only. The
tests named `test_real_*` start containers from `run-python:local` (or
`$RUNNER_TEST_IMAGE`) and skip when that image is not present.
