# Beads

[Beads](https://github.com/gastownhall/beads) (`bd`) is a dependency-aware
issue tracker for coding agents, stored in [Dolt](https://github.com/dolthub/dolt).
Vapula uses it in three ways:

- **The shared server.** One Dolt SQL server on the host holds the beads of
  every enrolled repository, so workstations and the fleet see the same queue
  ([Shared server](#shared-server)).
- **Fleet intake.** vapulad reads ready beads from enrolled repositories and
  works them, claiming each bead when a worker starts and closing it when its
  pull request merges ([Step 6](#step-6-owner-enroll-a-repo-for-fleet-intake)).
- **Repository memory.** Not used by the Go vapulad (below).

The host needs `bd` 1.3 or newer. `bd` sends anonymous usage metrics on first
use; `bd metrics off` turns them off.

## Why Beads

`bd update <id> --claim` and `bd ready --claim` claim atomically: a second
actor racing for the same bead is refused by name. Gitea's assignee PATCH is
last-writer-wins, so the scanner's Gitea claim is a PATCH followed by a
read-back, and `design.md` avoids the remaining race by giving each fleet a
disjoint set of repositories. On the shared server the race is closed in the
database.

`bd ready` lists only beads with no open blockers, so dependencies gate the
work.

The actor comes from `--actor`, else `$BEADS_ACTOR`, else git `user.name`,
else `$USER`. Set it deliberately on every machine; an unset git identity
records "Your Name".

## Repository memory

The Python controller put `bd memories` from the host at the top of each
worker prompt. The Go vapulad does not: workers get no repository memory from
Beads. Memories stay in the databases (`bd remember`, `bd forget`) for the
sessions that read them with `bd prime`.

## Shared server

One Dolt server on the host (SQL on port 3307) holds the
beads for every enrolled repository. Each repository gets its own database.
Do not start it with `--remotesapi-port`: Dolt signs a caller without a
password in as `root`, whose `root@localhost` account has none by default, so
any account on the host could copy and overwrite every database (vap-nn3f).
Step 2 drops that account, which also matters when the server listens on
127.0.0.1: otherwise every account on the host is `root` on the SQL port.
The server, its firewall and the backup timer run on devbox as user units
(`controller/systemd/beads-dolt.service`, `beads-backup.timer`). The current
`controller/deploy.sh` deploys only vapulad and its worker image: it no longer
installs or changes any of these, so the steps below that say "deploy" were
written for the Python-era deploy and are now done by hand. The install guide's
[Shared Beads server](../controller/README.md#shared-beads-server-optional)
section is the short version of the steps below.

Claims and leases (bd 1.3):

- Every claim carries a 5-minute lease. The TTL is fixed: no `bd config` key,
  environment variable or flag changes it. Only the holder (same `--actor`)
  can renew it, with `bd heartbeat <id>`.
- The lease row lives in the server's `leases` table (in `dolt_ignore`, so no
  commits), so every client of the server shares it. Any fleet stub can renew
  a claim another stub took.
- An expired lease changes nothing by itself. `bd ready --claim` and
  `bd update --claim` from another actor still refuse the bead, and a
  heartbeat revives the lease. Only `bd reclaim` acts on it. A bare
  `bd reclaim` reverts every bead whose lease expired more than 10 minutes ago
  (its default `--older-than`) to open and unassigned. After that, the old
  holder's heartbeat and `unclaim --if-assignee` both fail.
- vapulad claims a bead as assignee `vapulad` when a worker starts it and
  does not heartbeat the lease (the Python-era fleet watchdog is gone). So a
  bare `bd reclaim` hands a long-running fleet bead back as open; run
  `bd reclaim --assignee <you>` to reap only your own dead workers.

### Starting beads in a new repo: `beads-init`

Every repository whose origin is your Gitea (`VAPULA_GITEA_HOST`, owner `BEADS_OWNER`) keeps its beads on the shared server; other people's repositories and GitHub repositories never do. A plain `bd init` makes an embedded database instead, and the agents page then shows "No shared Beads database" for the repository. So start beads with `bin/beads-init PREFIX` rather than `bd init`, anywhere in the clone:

- Origin `git@HOST:OWNER/...`, `ssh://git@HOST/OWNER/...` or `https://HOST/OWNER/...`: it runs `beads-enroll PREFIX` from the clone root, so the workspace starts in server mode (`.beads/metadata.json` has `"dolt_mode": "server"`). `--database NAME` is passed on to `beads-enroll`; any other argument is refused, because enrollment takes no `bd init` arguments.
- Anything else, including no origin: it runs `bd init --prefix PREFIX` with any extra arguments (for example `--stealth`) and never contacts the server.

`VAPULA_GITEA_HOST` and `BEADS_OWNER` name the host and owner it matches (`BEADS_OWNER` may list several, such as your user and the orgs you run: `example-owner,example-org`); they come from the environment or `~/.config/vapula/client.env` (see [Client settings](../adapters/coordination-bridge/README.md#client-settings)). With either unset, no repository counts as yours and it runs plain `bd init`. It finds `beads-enroll` next to its own real path, so a symlink works: `ln -s /path/to/Vapula/bin/beads-init /path/to/Vapula/bin/beads-enroll ~/.local/bin/`. Agent instructions that say `bd init --stealth` should say `beads-init PREFIX --stealth`, which keeps the stealth mode for other people's repositories.

PREFIX follows the same rule as `beads-enroll`: `^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$`, kept as typed, so mixed case such as `Lads` works on both paths. In one of your repositories the server database is `--database NAME` if given, else the prefix with `-` turned into `_`, and an existing database with that name is attached, not replaced. Pick one no other repository uses.

Repositories that already have an embedded workspace are flagged. The presence hook (`adapters/coordination-bridge/hook.py`) shows a warning at session start (Claude Code, Codex and Antigravity; Antigravity's agent relays it) when the checkout's origin is one of your repositories and its `.beads/metadata.json` is not in server mode. It names the `beads-enroll` command to run; after that, bring the kept copy over with `beads-migrate` as in Step 4.

### Step 1: suite

`cd go && go test -race ./...` must pass (the `.fleet.json` verify command).

<a id="step-2-owner-controller-prerequisites"></a>

### Step 2 (owner): host prerequisites

Run these as the fleet account on the host (`$HOST` below is its SSH
destination, `fleet-host.example.net` its LAN name or address).

- Install a pinned Dolt release binary at `/usr/local/bin/dolt` (the official release tarball). Check: `ssh $HOST /usr/local/bin/dolt version`.
- Install `bd` 1.3 or newer on the host. Check: `ssh $HOST 'bd --version'`; then watch `journalctl --user -u vapula -n 50` for a bead intake pass without `bd` errors (embedded databases migrate on first use after a `bd` upgrade).
- `mkdir -p ~/beads-server && cd ~/beads-server && dolt config --global --add user.name fleet && dolt config --global --add user.email fleet@fleet-host.example.net`; start once by hand on 127.0.0.1 and, from `~/beads-server`, create the user and drop the password-free `root` that Dolt makes on the first start: `dolt sql -q "CREATE USER 'beads'@'%' IDENTIFIED BY '<secret>'; GRANT ALL ON *.* TO 'beads'@'%'; DROP USER IF EXISTS 'root'@'localhost';"`. Check, from another directory: `dolt --host 127.0.0.1 --port <port> --user root --no-tls sql -q "select 1"` with an empty password answers "Access denied". `beads-enroll`, `beads-migrate` and the backup sign in as `beads`; `dolt sql` in `~/beads-server` still works for administration (checked with Dolt 2.9.1).
- Write `~/.config/beads/credentials` (mode 0600) on the host and on each workstation with a `[fleet-host.example.net:3307]` section holding `password = <secret>` (the section name is the `BEADS_SERVER_HOST` value and port). `BEADS_CREDENTIALS_FILE` overrides the path. bd 1.3 reads this file for every command except `bd init --server`, which only takes `BEADS_DOLT_PASSWORD`. So `beads-enroll` reads the password from this file and gives it to `bd init` alone, through its environment, never its arguments. A `BEADS_DOLT_PASSWORD` already set wins. With neither, init runs without a password (fine for a passwordless test server; against a server with a password it fails with "Access denied for user 'beads'"). A hand-run `bd init --server` needs `BEADS_DOLT_PASSWORD=<secret>` in front of it.
- Check two things the units rely on but cannot verify themselves. `beads-dolt.service`'s `ExecStartPre` runs `sudo -n /usr/local/sbin/beads-firewall`, so the fleet account needs passwordless sudo for that path (see [Sudo on the host](../controller/README.md#sudo-on-the-host)). The server is a user unit, so `loginctl enable-linger <fleet account>` must be on or it will not start at boot.

### Step 3 (owner): deploy

Install and start `beads-dolt.service` (and its firewall helper) from `controller/systemd/` and `controller/scripts/beads-firewall.sh` by hand; `deploy.sh` no longer does it. Checks:

- `nc -zv fleet-host.example.net 3307` from a workstation succeeds.
- `ssh $HOST "docker run --rm --network fleet-workers busybox nc -zv -w 3 fleet-host.example.net 3307"` fails (and the same for `--network bridge`).
- `ssh $HOST 'sudo iptables -S INPUT'` shows both DROP rules.

### Step 4 (owner): move an existing repository's beads onto the server

For a repository whose beads already live in an embedded workspace, start on the machine holding the authoritative copy:

- `bd export --include-memories -o /tmp/<prefix>.jsonl`, then `beads-enroll <prefix>` in the clone, then `bd import -i /tmp/<prefix>.jsonl`. Check that `bd list --all | wc -l` and `bd memories | wc -l` equal the counts from before.
- On every other machine with a copy, enroll first, then migrate. `beads-enroll <prefix>` moves the embedded `.beads` aside to `.beads.embedded-<stamp>` and points the clone at the server. Then run `beads-migrate --compare <prefix> --local <the kept .beads.embedded-* copy, or the clone holding it> --dry-run`, then the same command without `--dry-run`, and pick what to import. `beads-enroll` attaches to an existing database without writing to it (see below), is idempotent (a second run prints "already enrolled"), and restores the original `.beads` if it fails partway.
- Many clones on one machine: `bin/beads-enroll-repos FILE` runs both steps for each clone FILE lists (one path per line, optionally followed by the server database), with `beads-migrate --all` importing every bead and memory the server lacks. It refuses a clone whose `.beads/` files git tracks (a server stub names the server's address, so untrack them in that repository first), a clone an agent session is working in, and a database name the server already has. It names the database after the forge repository when the embedded name differs, so Vapula finds it; compares the issue ids and memory keys before and after; copies `.beads/hooks` back when `core.hooksPath` points there; hides the kept copy through `.git/info/exclude`; and asks Vapula whether it lists the repository's beads. `--dry-run` prints the plan. Keep FILE outside the repository, since it names paths on your machine.
- The fleet's per-repository memory directories on the host (`~/agent-fleet/beads/<owner>-<repo>`): for each repository being enrolled, `beads-migrate --compare <prefix> --local ~/agent-fleet/beads/<owner>-<repo> --dry-run`, then import. These are embedded copies, so the same rule applies: enroll the repository first, and point `--local` at the old copy.

Issue prefix and database name. `beads-enroll PREFIX [--database NAME]` takes the repository's issue prefix as it is, capitals and hyphens included, so existing issue IDs do not change. The server database is a separate name: by default the prefix with each `-` turned into `_` (`beads-enroll My-Service` keeps IDs like `My-Service-abc` in database `My_Service`; `beads-enroll AlephNought` uses database `AlephNought`). `--database NAME` (or `--database=NAME`) names it outright; it must match `^[A-Za-z][A-Za-z0-9_]*$`, and the prefix must match `^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$`. A clone already enrolled on this server keeps the database its `.beads/metadata.json` names, so a rerun with just the prefix still prints "already enrolled". An embedded `.beads/metadata.json` whose `dolt_database` differs from the default is reported, not reused unasked, because an embedded name need not be the server's; pass `--database <that name>` to reuse it. `beads-migrate --compare PREFIX` picks the same default database and takes the same `--database NAME`; `beads-enroll` prints the matching command. bd keeps a database's issue prefix in the database itself, so the `issue-prefix` written to `.beads/config.yaml` only matters when `bd init` creates the database.

How enrollment attaches to the server. `bd init --server --external` against a database that already exists writes to it: it adds a dolt commit and rewrites the metadata `repo_id` and `clone_id`. In a git worktree of an enrolled clone (or with `BEADS_DIR` set) it refuses outright with "Found existing Dolt database ... Aborting.", because it checks the main clone's `.beads` instead. So `beads-enroll`, the scanner's stubs and `beads-migrate` never run `bd init` against an existing database. They share one implementation, `bin/beads_server_stub.py`. `beads-enroll` runs it like this:

1. Write the workspace by hand: `.beads/metadata.json` (server mode, host, user, database), `.beads/dolt-server.port` and `.beads/config.yaml` (`dolt.auto-start: false`, `issue-prefix`, `dolt.port`).
2. Probe it with `bd count --json`, which only reads. If the count succeeds, the database exists and the workspace is done; the server was not written to, unless its init had been cut off (below).
3. If bd reports `database "<database>" not found on Dolt server`, or a database with no beads tables, remove the hand-written workspace and run `bd init --prefix <prefix> --database <database>`, which creates the database. Only this step gets the password (through its environment). Any other probe failure, such as a wrong password, stops without running init.

The Python scanner's stubs did steps 1 and 2 only, so the fleet never created a database; the stubs it left under `~/agent-fleet/beads/server-<name>` are what vapulad's intake discovers now (Step 6). vapulad never creates a database. It does write a stub for a repository that has none when the shared server already holds a database for it (vap-nc24): whenever a bead route, a project or a handoff looks the repository up, vapulad lists the server's databases through an existing server-mode stub (cached for two minutes), takes the one whose name matches the repository's (ignoring case, `-` as `_`), checks that bd can read its `issue_prefix` through a scratch stub, copies the database's `_project_id` into it, and moves it into place as `server-<name>`. A database named differently from its repository (such as `vap` for Vapula) still needs its stub made by hand. Enroll the repository with `beads-enroll` (or `fleet-handoff`), which alone creates or repairs a database.

`bd init` gets 900 seconds (or `BEADS_INIT_TIMEOUT`, a whole number of seconds above 0); every other bd call gets the caller's limit. On timeout its whole process group is killed. A cut-off init can leave a database with the full schema but no `issue_prefix` in its `config` table and no `_project_id` in its `metadata` table: bd counts and lists it but refuses every write and import ("issue_prefix config is missing"). When `beads-enroll`'s probe finds such a database, it counts its `issues` rows. With none, it finishes the init as bd would have and `beads-enroll` prints "finished an interrupted init": it stores `issue_prefix` = the requested prefix and, if missing, a fresh uuid4 `_project_id`, each with an `INSERT ... WHERE NOT EXISTS` (never `REPLACE`, so a concurrent enroll's row is never overwritten; a different prefix found afterwards fails the enroll, and a rerun attaches as it is). With any issues it refuses and changes nothing, since they were written under some other prefix: look at their ids and store that prefix by hand with `bd sql "INSERT INTO config ..."`.

Every attached or finished stub then copies the database's `_project_id` into `.beads/metadata.json` as `project_id`, as `bd init` does in the clone that creates a database. With it, bd refuses to open any other database through that workspace ("PROJECT IDENTITY MISMATCH — refusing to connect"), so a stale port file or a wrong server fails instead of touching another project's issues. Without it bd skips the check and `bd doctor` warns "Missing project_id ... cross-project data leakage cannot be detected"; nothing else changes, so older stubs and clones keep working. A database that has an `issue_prefix` but no `_project_id` is attached unchanged and its stub gets no `project_id`: a made-up one would exist in that stub alone. Never edit a `project_id` by hand to a value the database does not hold; every bd command in that workspace then fails with the mismatch error.

So the first enroll of a prefix creates its database, and every later enroll and every scanner stub, in any clone, worktree or stub directory, attaches without a commit. `beads-enroll` finds `beads_server_stub.py` beside itself (through symlinks), so run it from a repository checkout or point `BEADS_SERVER_STUB` at the file. In a git clone, an attached enrollment also does what `bd init --stealth` would have: it adds `.beads/` to `.git/info/exclude` unless git already ignores it, and sets `git config beads.role maintainer` if no role is set. A stub outside any git repository, such as the scanner's, makes bd print "warning: beads.role not configured" on stderr for `list` and `ready`. That warning is harmless: no bd config key sets the role (only `git config beads.role`), and with no git remote bd falls back to maintainer. `bd doctor` may show a cosmetic "Repo Fingerprint differs" warning on older clones.

bd 1.4 sends no password to a server address that only `.beads/metadata.json` names, and remembers, per clone, one that `BEADS_DOLT_SERVER_HOST` named on a call that opened the database (`bd dolt test` does not). So `beads-enroll`, `beads-enroll-repos`, `beads-migrate`, `stale-beads` and `fleet-handoff` set that variable to the configured `BEADS_SERVER_HOST` for each bd call on a server-mode folder, and for no other: with it, bd takes a local database for a server one. `beads-enroll` ends by opening the database this way, also when it prints "already enrolled", so plain `bd` works in the clone afterwards. A new clone or a moved folder is confirmed by rerunning `beads-enroll PREFIX` in it.

`bd init --server` also writes `dolt_server_port` into `.beads/metadata.json`. For a non-loopback host, bd then prints "dolt_server_port in metadata.json is deprecated" on every command. `beads-enroll`, the scanner's stubs and `beads-migrate` therefore keep the port in `.beads/dolt-server.port` and remove the key from the metadata. bd 1.4 no longer reads that file for a server on another machine and takes `dolt.port` from its config instead, so they also write that line to `.beads/config.yaml`; bd 1.3 accepts it. Workspaces made before that are covered by the same line in the user's own `~/.config/bd/config.yaml`: `deploy.sh` sets it on the host (`controller/scripts/bd-user-port.sh`), and each workstation needs it once. An older clone is fixed by rerunning `beads-enroll <prefix>` in it (it still prints "already enrolled"); the scanner moves the port out of its own stubs on their next call. To fix a clone by hand, put the port on its own line in `.beads/dolt-server.port` and delete the `dolt_server_port` line from the metadata.

### Step 5 (owner): claim atomically in your own bead runner

If you work beads from a shell loop of your own, claim in the same call that
picks the bead, so you never race the fleet. Instead of

```bash
while bead=$(bd ready --json | jq -c '.[0] // empty'); [ -n "$bead" ]; do
```

use

```bash
while bead=$(bd ready --claim --json | jq -c 'if type == "array" then .[0] // empty else . end'); [ -n "$bead" ]; do
```

Check: with the fleet idle, one pass of the loop on a test bead shows assignee = your actor in `bd show`.

### Step 6 (owner): enroll a repo for fleet intake

vapulad's intake loop (`go/internal/intake/watcher.go`, every 30 seconds) reads `bd ready` from two kinds of repository:

- **Projects.** A repository handed off with the jobs MCP's `handoff_project` (`controller/docs/job-api.md`, "MCP server"), or the Projects page, is an active project in vapulad's `projects.json`. Its ready beads are taken, limited to the project's epics when it names any, and run on the bead's `agent:<id>` label, else the project's agent.
- **Discovered repositories.** For each directory `~/agent-fleet/beads/server-<name>` on the host that holds a `.beads` stub, vapulad looks for a Forgejo repository (and, with a GitHub token, a GitHub one) whose name matches `<name>`, ignoring case and treating `-` as `_`. A match is read in marked mode: a bead is taken only when it, or an open bead above it (its epic, up to six levels), is labelled `fleet` (run on the agent the repository's `.fleet.json` `tier` names, else `local`), `agent:<id>` (run on that agent), or `tier:local` or `fleet:intake` (run on `local`). The nearest `agent:<id>` wins, so a bead's own label overrides its epic's. A bead marked `team:<name>` is not taken (team jobs do not run in vapulad yet), nor is one whose nearest marks name both a team and an agent. Archived repositories are skipped. The stubs were made by the Python scanner and by `beads_server_stub.py`. A repository whose database is not named after it (SlopSuite's is `slop`) names it in `.fleet.json` as `beads.database`. vapulad reads that from the default branch through the forge, reuses a stub that points at the database, or writes `server-<name>` for it (vap-1y7r). Intake itself also writes the stub for a repository whose `.fleet.json` declares `beads.database` and that has no stub for it yet. It does this in each discovery pass, when the shared server holds that database, so a repository that declares its database needs no folder made on the host (vap-yk2y.1). The declared database wins over a stub that only matches the repository's name. A repository that declares no database is discovered by its name, as above, once a lookup (a bead route, a project, a handoff) or `handoff_project` has written its stub.
- **Which server bd may contact.** bd 1.4 sends no password to a server address that only a folder's `metadata.json` names. For each call on a server-mode folder vapulad sets `BEADS_DOLT_SERVER_HOST` to `BEADS_SERVER_HOST` from the install configuration (`~/.config/agent-fleet/install.env`, or the environment), which bd uses and confirms, so no confirmation is made by hand. A folder naming another server is ignored in favour of the configured one. Do not set `BEADS_DOLT_SERVER_HOST` for the whole service: bd then takes a local database for a server one. With a server configured, a project is refused when the server has a database for its repository but no folder could be made, or when the databases could not be listed. A repository with no database on the server still gets a local one; Vapula does not create server databases.
- **Stopped projects.** A repository, configured or discovered, is not offered to the fleet when its project is stopped (vap-yk2y.8). vapulad reads each project's `state` and `repo` from a knowledge store, Stolas today, and drops every repository a project in a skipped state names. The skipped states default to `archived` and `abandoned`. A `finished` project still gets work. It is configured in `~/.config/vapula/config.json`:

  ```json
  "project_states": {"stolas_url": "http://STOLAS-HOST:8940/mcp", "skip_states": ["archived", "abandoned"]}
  ```

  `token_file` (an absolute path) defaults to `~/.config/vapula/stolas-token` and needs an agent token (`stolas token add vapulad --role agent`), which vapulad uses only to read. The states are read again every 10 minutes. If a read fails, the last states read are kept and the next try is a minute later. Until a first read succeeds, nothing is dropped. A repository that two projects name with different states is not dropped. Each drop is logged once (`project states: OWNER/NAME is not offered to the fleet`). With no `stolas_url` the filter is off. Another store can be added behind `projectStateSource` in `go/internal/server/project_states.go`.

In both, beads labelled `fleet:held`, `human`, `fleet:failed`, `needs-owner` or `plan:pending` are skipped. The `.fleet.json` `beads.intake` key is not read: a discovered repository is always in marked mode, and a project takes every ready bead in its epics.

`bin/fleet-handoff` still writes `.fleet.json` and runs `beads-enroll` and `beads-migrate`. vapulad reads the `beads.database` that `.fleet.json` declares, so the repository is taken once its database is on the server. `bin/vapula agents` lists agent ids.

Every 5 minutes, before taking new work, vapulad closes each finished fleet epic: one a project names, or, in a marked repository, one labelled `fleet`, `agent:<id>` or `team:<name>`, that has at least one child and whose children and everything under them are closed. The close reason lists the children. An epic labelled `human` or `fleet:held` stays open. Nothing else closes an epic, and an open epic that blocks another holds all of that one's work.

When a worker starts a bead, vapulad claims it (`bd update --status in_progress --assignee vapulad`, refused if someone else holds it, in which case the work item is held). When the job's pull request merges, the bead is closed with "Merged in PR #N (url)". When the job fails, is held or needs the owner, the bead is put back to open and unassigned, and a note says why.

Two beads that name the same file path in their title or description (a token like `tally/cli.py` or `.arch/registry.yaml`) never run at the same time in the same repository: the second waits in vapulad's queue until the first's work item lets go of the path. Unlike the Python scanner's sibling waits, this holds across the whole repository, not only within one epic, and nothing is written on the bead.

Check, end to end on a throwaway bead in an enrolled repository: `bd create "Fleet smoke: add a comment to README" -p 3 -l agent:local`; within a minute `bd show <id>` shows assignee `vapulad`, and after the pull request merges the bead is `closed` with the PR URL in its reason.

### Step 7 (owner): backups

Set `BEADS_BACKUP_GIT_URL` (see `controller/install.env.example`) to a Git repository for the off-host copy, such as `git@gitea.example.net:example-owner/beads-backup.git`, and install `controller/systemd/beads-backup.{service,timer}` and `controller/scripts/beads-backup.sh` (as `~/.local/bin/beads-backup`) on the host by hand, then `systemctl --user enable --now beads-backup.timer`. `deploy.sh` no longer installs or enables it; on devbox the timer runs nightly at midnight. Check it by hand: `ssh $HOST 'systemctl --user start beads-backup.service; journalctl --user -u beads-backup -n 20'` succeeds and `~/beads-backup/<database>` exists for each database.

Each run of `controller/scripts/beads-backup.sh` writes a Dolt backup of every database under `~/beads-backup` on the host, then every database pushes `main` to that one repository under its own ref, `refs/dolt/<database>`; the script adds the `gitea` remote itself when a database has none (`CALL dolt_remote('add','gitea','<url>','--ref','refs/dolt/<database>')`). A database that already has a `gitea` remote pushes to it whatever the setting. A push that fails is tried again up to three times, 25 seconds apart, because the Git host's SSH server can drop one of the run's back-to-back connections. `BEADS_BACKUP_PUSH_TRIES` and `BEADS_BACKUP_PUSH_PAUSE` change those. Only a database whose last try also fails makes the run fail; the others still push. The repository needs an initial commit before Dolt can push refs to it.

Restore from the off-host copy:

```bash
dolt clone --ref refs/dolt/<database> git@gitea.example.net:example-owner/beads-backup.git <database>
```

A failed add or push makes the unit exit nonzero, but the remaining databases are still backed up.

## Links

- Repo: <https://github.com/gastownhall/beads>
- Docs: <https://beads.gascity.com/>
- Dolt: <https://github.com/dolthub/dolt>

## Stale beads

`bin/stale-beads` lists open beads that look stale in one repository (vap-yk2y.11). It adds the two cases that `bd stale` (no update for N days) and `bd orphans` (named in a commit but still open) miss:

- **Gone:** a bead names paths in the repository, and none of them exists any more. It predates a refactor. A path counts when its first segment is a top-level entry of the checkout. A glob (`run*.toml`) or brace list (`{a,b}.py`) counts when anything matches it. Paths in `git show REV:PATH` point at history on purpose and are not counted.
- **Dead:** with `--dead STATE`, the repository's project is stopped (for example `abandoned` in Stolas), so every open bead is listed.

Beads in progress are left alone. Listing changes nothing:

```sh
bin/stale-beads --repo PATH            # id, reason, title per line; --json for JSON
bin/stale-beads --repo PATH --close ID ...
```

`--close` closes only beads the same listing names, each with its reason (`stale-beads: ...`), and refuses any other id. `bd reopen ID` undoes it. The listing is a list of candidates. A bead that ports deleted code on purpose names gone paths too, so read each one before closing it.

## Canary

The canary checks the factory end to end on a schedule (vap-yk2y.10). The benchmark cannot do this: it stops after the check stage on a pinned checkout and never pushes, opens a pull request, waits for CI or merges, and that is where faults such as permissions show up. So vapulad files a real bead in a throwaway repository, and the normal intake takes it. The bead is labelled `fleet` and `canary`, and its title is `Canary run <stamp>`. The task is small and fixed: set `CANARY` in `src/pulseboard/canary.py` to the stamp, with a test that checks it. The task is written for `agents/agent-integration-lab`; another canary repository needs that layout or a change to `canaryBead` in `go/internal/maintenance/canary.go`.

Each hour vapulad checks every open canary bead's job (work item `bead:<repo>:<id>`):

- **Done:** the canary is closed as passed.
- **Failed, needs owner or held, with a factory error kind:** a fault bead is filed in `fault_database`. The factory kinds are `env_error`, `git`, `forge_unavailable`, `credential`, `config`, `tamper`, `files_missing`, `integration_branch` and `ci_error`, and those of a provider program that no longer runs: `failed`, `startup_env_error`, `provider_failed`, `model_refused`, `sign_in_failed`, `model_unavailable`, `broker_refused`, `broker_policy` and `unknown`. The fault bead is labelled `bug`, `canary-fault` and `canary-fault:<kind>`. While that bead is open, a repeat of the same kind adds a note to it instead of filing a second bead.
- **Failed with any other kind** (`code_fail`, `no_changes`, `ci_failed`, ...): that is the model's work, not the factory's. The canary is closed and nothing is filed.
- **Not taken, or not ended, within `every_hours`:** a `not_taken` or `not_finished` fault.

Each canary bead names one agent (`agent:<id>`), in turn: `canary.agents` in config.json, or by default the first agent pinned to each provider. A canary that another agent did is the fault `other_agent`, when a provider failure moved it; a move for usage is no fault.

After a canary ends, it is closed. A new one is filed when none is open and the newest canary started `every_hours` ago or more. The fault decision uses only the job's recorded error kind, never its log text.

It is off unless set. In `~/.config/vapula/config.json`:

```json
"canary": {"repo": "agents/agent-integration-lab", "database": "ail", "fault_database": "vap", "every_hours": 24}
```

The repository runs on the agent its `.fleet.json` `tier` names, so keep the canary on the local tier. Read in at start, so a change needs a restart.
