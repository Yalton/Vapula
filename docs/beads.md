# Beads

[Beads](https://github.com/gastownhall/beads) (`bd`) is a dependency-aware
issue tracker for coding agents, stored in [Dolt](https://github.com/dolthub/dolt).
Vapula uses it in three ways:

- **The fleet's own queue.** The scanner keeps a local Beads workspace
  (`~/agent-fleet/beads/fleet`) for the work it has taken from Gitea issues.
- **Repository memory.** Each worker prompt starts with what earlier agents
  learned about the repository, read on the host (below).
- **An optional shared server.** One Dolt SQL server on the host can hold the
  beads of every enrolled repository, so workstations and the fleet see the
  same queue and the fleet can take beads directly
  ([Shared server](#shared-server)).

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

The controller runs `bd memories` on the host and inlines the result, capped
at 2,000 characters, as hints at the top of the worker prompt. A worker sees
only its checkout, so a host path or a `bd` command in its prompt would be
useless. An enrolled repository reads its memories from the shared server;
any other reads its own directory under `BEADS_ROOT`
(`~/agent-fleet/beads/<owner>-<repo>`), kept outside the worker's clone
because each run starts from a fresh clone.

`bd memories` costs about 130 characters of prompt; `bd prime` costs nearer
5,000, so workers get the former.

**Workers read memory and never write it.** A local agent given a write step
once stored pytest's own output as if it were the test command. A wrong memory
is a plausible-looking instruction every later agent reads first, so memories
are seeded and curated by hand (`bd remember`, `bd forget`).

## Shared server

One Dolt server on the host (SQL on port 3307, remotes API on 50051) holds the
beads for every enrolled repository. Each repository gets its own database.
The server is optional: with `BEADS_SERVER_HOST` empty in the install
configuration, `deploy.sh` installs no server, backup timer or firewall, and
the scanner uses only its local queue. The install guide's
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
- The fleet watchdog (every 5 minutes) heartbeats the server bead behind
  every open fleet mirror, so a fleet lease is at most about a minute stale
  and a bare `bd reclaim` never touches it. If a heartbeat fails, the ops
  issue names the bead: the fleet has lost that claim.
- Never run `bd reclaim --older-than` below `6m` (the watchdog interval plus
  slack). To reap only your own dead workers, use
  `bd reclaim --assignee <you>`.

### Starting beads in a new repo: `beads-init`

Every repository whose origin is your Gitea (`VAPULA_GITEA_HOST`, owner `BEADS_OWNER`) keeps its beads on the shared server; other people's repositories and GitHub repositories never do. A plain `bd init` makes an embedded database instead, and the agents page then shows "No shared Beads database" for the repository. So start beads with `bin/beads-init PREFIX` rather than `bd init`, anywhere in the clone:

- Origin `git@HOST:OWNER/...`, `ssh://git@HOST/OWNER/...` or `https://HOST/OWNER/...`: it runs `beads-enroll PREFIX` from the clone root, so the workspace starts in server mode (`.beads/metadata.json` has `"dolt_mode": "server"`). `--database NAME` is passed on to `beads-enroll`; any other argument is refused, because enrollment takes no `bd init` arguments.
- Anything else, including no origin: it runs `bd init --prefix PREFIX` with any extra arguments (for example `--stealth`) and never contacts the server.

`VAPULA_GITEA_HOST` and `BEADS_OWNER` name the host and owner it matches (`BEADS_OWNER` may list several, such as your user and the orgs you run: `example-owner,example-org`); they come from the environment or `~/.config/vapula/client.env` (see [Client settings](../adapters/coordination-bridge/README.md#client-settings)). With either unset, no repository counts as yours and it runs plain `bd init`. It finds `beads-enroll` next to its own real path, so a symlink works: `ln -s /path/to/Vapula/bin/beads-init /path/to/Vapula/bin/beads-enroll ~/.local/bin/`. Agent instructions that say `bd init --stealth` should say `beads-init PREFIX --stealth`, which keeps the stealth mode for other people's repositories.

PREFIX follows the same rule as `beads-enroll`: `^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$`, kept as typed, so mixed case such as `Lads` works on both paths. In one of your repositories the server database is `--database NAME` if given, else the prefix with `-` turned into `_`, and an existing database with that name is attached, not replaced. Pick one no other repository uses.

Repositories that already have an embedded workspace are flagged. The presence hook (`adapters/coordination-bridge/hook.py`) shows a warning at session start (Claude Code, Codex and Antigravity; Antigravity's agent relays it) when the checkout's origin is one of your repositories and its `.beads/metadata.json` is not in server mode. It names the `beads-enroll` command to run; after that, bring the kept copy over with `beads-migrate` as in Step 4.

### Step 1: suite

`cd controller && python3 -m unittest discover -q -s tests` must report OK.

<a id="step-2-owner-controller-prerequisites"></a>

### Step 2 (owner): host prerequisites

Run these as the fleet account on the host (`$HOST` below is its SSH
destination, `fleet-host.example.net` its LAN name or address).

- Install a pinned Dolt release binary at `/usr/local/bin/dolt` (the official release tarball). Check: `ssh $HOST /usr/local/bin/dolt version`.
- Install `bd` 1.3 or newer on the host. Check: `ssh $HOST 'bd --version'`; then run one scan by hand (`systemctl --user start agent-fleet-scan.service`, `journalctl --user -u agent-fleet-scan -n 50`) and confirm the queue still dispatches (embedded databases migrate on first use after a `bd` upgrade).
- `mkdir -p ~/beads-server && cd ~/beads-server && dolt config --global --add user.name fleet && dolt config --global --add user.email fleet@fleet-host.example.net`; start once by hand on 127.0.0.1 and create the user: `dolt sql -q "CREATE USER 'beads'@'%' IDENTIFIED BY '<secret>'; GRANT ALL ON *.* TO 'beads'@'%';"`.
- Write `~/.config/beads/credentials` (mode 0600) on the host and on each workstation with a `[fleet-host.example.net:3307]` section holding `password = <secret>` (the section name is the `BEADS_SERVER_HOST` value and port). `BEADS_CREDENTIALS_FILE` overrides the path. bd 1.3 reads this file for every command except `bd init --server`, which only takes `BEADS_DOLT_PASSWORD`. So `beads-enroll` reads the password from this file and gives it to `bd init` alone, through its environment, never its arguments. A `BEADS_DOLT_PASSWORD` already set wins. With neither, init runs without a password (fine for a passwordless test server; against a server with a password it fails with "Access denied for user 'beads'"). A hand-run `bd init --server` needs `BEADS_DOLT_PASSWORD=<secret>` in front of it.
- Check two things the units rely on but cannot verify themselves. `beads-dolt.service`'s `ExecStartPre` runs `sudo -n /usr/local/sbin/beads-firewall`, so the fleet account needs passwordless sudo for that path (see [Sudo on the host](../controller/README.md#sudo-on-the-host)). The server is a user unit, so `loginctl enable-linger <fleet account>` must be on or it will not start at boot.

### Step 3 (owner): deploy

Set `BEADS_SERVER_HOST` to the host's LAN address in the install configuration, then `cd controller && ./deploy.sh` prints `beads-server: enabled`. Checks:

- `nc -zv fleet-host.example.net 3307` from a workstation succeeds.
- `ssh $HOST "docker run --rm --network fleet-workers busybox nc -zv -w 3 fleet-host.example.net 3307"` fails (and the same for 50051 and `--network bridge`).
- `ssh $HOST 'sudo iptables -S INPUT'` shows both DROP rules.

### Step 4 (owner): move an existing repository's beads onto the server

For a repository whose beads already live in an embedded workspace, start on the machine holding the authoritative copy:

- Try a remotes API push first: `bd dolt remote add fleet http://fleet-host.example.net:50051/<database> && DOLT_REMOTE_PASSWORD=<secret> bd dolt push --remote fleet`. Check: `beads-enroll <prefix>` in a scratch clone, then `bd list --all | wc -l` equals the local count.
- If the push fails (auth, missing database, or unsupported from embedded mode): `bd export --include-memories -o /tmp/<prefix>.jsonl`, then `beads-enroll <prefix>` in the clone, then `bd import -i /tmp/<prefix>.jsonl`. Check the same counts plus `bd memories | wc -l`.
- On every other machine with a copy, enroll first, then migrate. `beads-enroll <prefix>` moves the embedded `.beads` aside to `.beads.embedded-<stamp>` and points the clone at the server. Then run `beads-migrate --compare <prefix> --local <the kept .beads.embedded-* copy, or the clone holding it> --dry-run`, then the same command without `--dry-run`, and pick what to import. `beads-enroll` attaches to an existing database without writing to it (see below), is idempotent (a second run prints "already enrolled"), and restores the original `.beads` if it fails partway.
- The fleet's per-repository memory directories on the host (`~/agent-fleet/beads/<owner>-<repo>`): for each repository being enrolled, `beads-migrate --compare <prefix> --local ~/agent-fleet/beads/<owner>-<repo> --dry-run`, then import. These are embedded copies, so the same rule applies: enroll the repository first, and point `--local` at the old copy.

Issue prefix and database name. `beads-enroll PREFIX [--database NAME]` takes the repository's issue prefix as it is, capitals and hyphens included, so existing issue IDs do not change. The server database is a separate name: by default the prefix with each `-` turned into `_` (`beads-enroll My-Service` keeps IDs like `My-Service-abc` in database `My_Service`; `beads-enroll AlephNought` uses database `AlephNought`). `--database NAME` (or `--database=NAME`) names it outright; it must match `^[A-Za-z][A-Za-z0-9_]*$`, and the prefix must match `^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$`. A clone already enrolled on this server keeps the database its `.beads/metadata.json` names, so a rerun with just the prefix still prints "already enrolled". An embedded `.beads/metadata.json` whose `dolt_database` differs from the default is reported, not reused unasked, because an embedded name need not be the server's; pass `--database <that name>` to reuse it. `beads-migrate --compare PREFIX` picks the same default database and takes the same `--database NAME`; `beads-enroll` prints the matching command. bd keeps a database's issue prefix in the database itself, so the `issue-prefix` written to `.beads/config.yaml` only matters when `bd init` creates the database.

How enrollment attaches to the server. `bd init --server --external` against a database that already exists writes to it: it adds a dolt commit and rewrites the metadata `repo_id` and `clone_id`. In a git worktree of an enrolled clone (or with `BEADS_DIR` set) it refuses outright with "Found existing Dolt database ... Aborting.", because it checks the main clone's `.beads` instead. So `beads-enroll`, the scanner's stubs and `beads-migrate` never run `bd init` against an existing database. They share one implementation, `controller/fleet/server_stub.py`. `beads-enroll` runs it like this:

1. Write the workspace by hand: `.beads/metadata.json` (server mode, host, user, database), `.beads/dolt-server.port` and `.beads/config.yaml` (`dolt.auto-start: false`, `issue-prefix`).
2. Probe it with `bd count --json`, which only reads. If the count succeeds, the database exists and the workspace is done; the server was not written to, unless its init had been cut off (below).
3. If bd reports `database "<database>" not found on Dolt server`, or a database with no beads tables, remove the hand-written workspace and run `bd init --prefix <prefix> --database <database>`, which creates the database. Only this step gets the password (through its environment). Any other probe failure, such as a wrong password, stops without running init.

The scanner's stubs (`server_beads.stub`) and the coordination API's (`server_beads.existing_stub`) do steps 1 and 2 only: the fleet never creates a database. Every database name it reaches comes from a repository's `.fleet.json` or a bead's `fleet_blocked_by`, so creating on demand would turn a typo into a new, empty database the fleet then worked from. A database the probe reports missing, without beads tables, or (in the scanner) without an `issue_prefix` is refused as not enrolled and nothing is written; the probe's workspace is removed again. Enroll the repository with `beads-enroll` (or `fleet-handoff`), which alone creates or repairs a database.

`bd init` gets 300 seconds (or `BEADS_INIT_TIMEOUT`, a whole number of seconds above 0); every other bd call gets the caller's limit. On timeout its whole process group is killed. A cut-off init can leave a database with the full schema but no `issue_prefix` in its `config` table and no `_project_id` in its `metadata` table: bd counts and lists it but refuses every write and import ("issue_prefix config is missing"). When `beads-enroll`'s probe finds such a database, it counts its `issues` rows. With none, it finishes the init as bd would have and `beads-enroll` prints "finished an interrupted init": it stores `issue_prefix` = the requested prefix and, if missing, a fresh uuid4 `_project_id`, each with an `INSERT ... WHERE NOT EXISTS` (never `REPLACE`, so a concurrent enroll's row is never overwritten; a different prefix found afterwards fails the enroll, and a rerun attaches as it is). With any issues it refuses and changes nothing, since they were written under some other prefix: look at their ids and store that prefix by hand with `bd sql "INSERT INTO config ..."`.

Every attached or finished stub then copies the database's `_project_id` into `.beads/metadata.json` as `project_id`, as `bd init` does in the clone that creates a database. With it, bd refuses to open any other database through that workspace ("PROJECT IDENTITY MISMATCH — refusing to connect"), so a stale port file or a wrong server fails instead of touching another project's issues. Without it bd skips the check and `bd doctor` warns "Missing project_id ... cross-project data leakage cannot be detected"; nothing else changes, so older stubs and clones keep working. A database that has an `issue_prefix` but no `_project_id` is attached unchanged and its stub gets no `project_id`: a made-up one would exist in that stub alone. Never edit a `project_id` by hand to a value the database does not hold; every bd command in that workspace then fails with the mismatch error.

So the first enroll of a prefix creates its database, and every later enroll and every scanner stub, in any clone, worktree or stub directory, attaches without a commit. `beads-enroll` finds `server_stub.py` relative to its own path (through symlinks), so run it from a repository checkout or point `BEADS_SERVER_STUB` at the file. In a git clone, an attached enrollment also does what `bd init --stealth` would have: it adds `.beads/` to `.git/info/exclude` unless git already ignores it, and sets `git config beads.role maintainer` if no role is set. A stub outside any git repository, such as the scanner's, makes bd print "warning: beads.role not configured" on stderr for `list` and `ready`. That warning is harmless: no bd config key sets the role (only `git config beads.role`), and with no git remote bd falls back to maintainer. `bd doctor` may show a cosmetic "Repo Fingerprint differs" warning on older clones.

`bd init --server` also writes `dolt_server_port` into `.beads/metadata.json`. For a non-loopback host, bd then prints "dolt_server_port in metadata.json is deprecated" on every command. `beads-enroll`, the scanner's stubs and `beads-migrate` therefore keep the port in `.beads/dolt-server.port` and remove the key from the metadata. An older clone is fixed by rerunning `beads-enroll <prefix>` in it (it still prints "already enrolled"); the scanner moves the port out of its own stubs on their next call. To fix a clone by hand, put the port on its own line in `.beads/dolt-server.port` and delete the `dolt_server_port` line from the metadata.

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

The quick way is `bin/fleet-handoff`, run from the repository's clone on its clean, pushed default branch. It checks the agents against Vapula (it needs a job API token in `$VAPULA_TOKEN` or `~/.config/vapula/token`), enrolls the clone and offers its local beads with `beads-enroll` and `beads-migrate` if needed, labels the beads, and asks before it commits and pushes `.fleet.json`:

```bash
fleet-handoff --agent forge --epic proj-12 --verify "make test"  # one agent
fleet-handoff --team reporting --lead nova --builder forge --builder vector \
    --reviewer clio --bead proj-3 --bead proj-7                   # a standing team
fleet-handoff --all --verify "go test ./..."                     # every ready bead
```

Add `--dry-run` to see what would change. A coding agent hands epics off through the vapula-jobs MCP it already has: `handoff_project` returns the plan, and starts the project only when called again with `confirm: true`; `project_status` reports the epics, beads and pull requests (`controller/docs/job-api.md`). Its token needs `may_hand_off_projects`. The repository must be enrolled first, with `beads-enroll` in the clone. The separate `bin/fleet-handoff-mcp` server is gone (vap-uxa7), so Vapula has one MCP for jobs and projects. vapula-mail stays separate: it runs locally and carries messages between sessions, not fleet work.

`fleet-handoff` keeps the issue prefix and the server database apart, as `beads-enroll` does. In an enrolled clone it writes the database `.beads/metadata.json` names (`My_Service` for a clone with prefix `My-Service`), and refuses a `--prefix` that differs from `.beads/config.yaml`'s `issue-prefix` or a `--database` that differs from the enrolled one. In a clone not yet enrolled it takes the prefix from `--prefix` or `issue-prefix`, runs `beads-enroll PREFIX` (adding `--database NAME` when given), then `beads-migrate --compare PREFIX --database <the database the clone was enrolled in>`. `--prefix` follows `beads-enroll`'s prefix rule and `--database` its database rule.

By hand: add `"beads": {"database": "<database>"}` to that repository's `.fleet.json` on its default branch, naming the server database the clone's `.beads/metadata.json` gives as `dolt_database` (not the issue prefix, when the two differ). The fleet accepts a name that is a letter followed by up to 63 letters, digits and `_` (every name `beads-enroll` makes, such as `AlephNought` or `My_Service`), or an older all-lowercase name that may also hold `-` (`my_repo-2`): `^(?:[A-Za-z][A-Za-z0-9_]{0,63}|[a-z][a-z0-9_-]{0,63})$`. Anything else turns bead intake off with a printed warning. A well-formed name the server does not have, such as a typo or a repository not yet enrolled, is never created: each scan skips that repository's intake, prints `bead intake skipped (Beads database '<name>' is not enrolled ...)` and records a `<repo>: .fleet.json beads database not enrolled` alert, until `.fleet.json` names the enrolled database or `beads-enroll` creates it. The same rule applies to the `beadsDatabase` that coordination sessions report (`controller/docs/coordination-api.md`). Write the database's exact spelling: Dolt may find `alephnought` for `AlephNought`, but Vapula compares names exactly, so a different spelling gets its own scanner stub directory (`server-<database>` under `BEADS_ROOT`), does not match `fleet_blocked_by` entries or coordination claim records written with the other spelling, and on a case-insensitive filesystem shares that spelling's stub, which the coordination API then refuses as not matching.

Check, end to end on a throwaway bead: `bd create "Fleet smoke: add a comment to README" -p 3` on a workstation, then the next scan journal shows `claimed from the beads server`, then `bd show <id>` shows assignee `fleet`, a "Fleet opened pull request" note, and after merge `closed` with the PR URL as reason. Then give a second bead an impossible task, wait for give-up, and confirm the `fleet:failed` and `human` labels and the note.

While the smoke bead runs, check the watchdog keeps its claim alive. `journalctl --user -u agent-fleet-watchdog -n 20` on the host shows the watchdog runs succeeding, the fleet ops issue (in `FLEET_OPS_REPO`) names no "fleet no longer holds" or "not heartbeated" problem, and 10 minutes after the claim `bd reclaim --older-than 6m --id <id>` on the workstation reports nothing to reclaim.

By default the fleet takes every ready bead in the database. To hand off only some beads and keep working the rest yourself, use `"beads": {"database": "<database>", "intake": "marked"}`. The fleet then claims only beads that carry one of these labels, or that sit under an open bead or epic that carries one:

- `fleet`: hand off, and let the fleet choose the tier.
- `agent:<id>`: hand off to that agent only. `bin/vapula agents` lists the ids.
- `team:<name>`: hand off to a standing team. The team's roster is kept in the database's key-value store, for example `bd kv set team.reporting '{"lead":"nova","builders":["forge","vector"],"piece_reviewer":"clio","final_reviewer":"nova","max_parallel":2}'`. Each scan, the fleet gives the team's beads for one repository to a single Vapula team job, in epic mode. Beads that become ready while that job runs are sent to its lead to add to the plan. When the job merges, its beads are closed. If it fails or is stopped, they are handed back with `fleet:failed` and `human`. This needs the scanner's Vapula token, step 5 of "Deploying" in `controller/docs/job-api.md`.

A bead labelled both `agent:<id>` and `team:<name>` is handed to a human rather than guessed at.

The nearest `agent:<id>` wins: a bead's own label overrides its epic's. On Vapula's Projects page, a running project's open, unclaimed beads can each be given to another agent: choose Agent on the bead's box in the graph (owner route `POST /api/projects/<id>/beads/<bead>/agent`, with `{"agent": null}` to put the bead back on its epic's agent). Vapula writes `agent:<id>` on that bead only and records it on the project. It refuses beads that are running or claimed, closed, held, handed to a team, or epics. Handing the project to another agent moves only the epic pins, so these beads stay on the agent chosen for them. Releasing the project holds them with the rest of its work and then takes their pins off.

The Projects page draws one lane per open epic. An epic's lane comes after the lanes of every epic that blocks it, then by priority, then by age (vap-aab2). A bead shows as blocked when it waits on open work, or when any epic above it does: `bd ready` hands out nothing under a blocked epic. Its box names what it waits on, for example "blocked: M4 waits on M3". Work under no open epic is listed below, in a collapsed Finished section with a lane per highest closed epic, showing when it closed and its close reason. Deferred beads under a closed epic show there too. When every epic is closed, the page says "Project complete" with counts of closed, deferred and open beads. A closed epic needs no labels: writing a project's labels skips it, and the page drops any older failure on an epic that has since closed (vap-kik1). Each bead box links its pull request and says where it stands: open, CI running, merged with the time it merged, or closed. The scanner copies these onto the source bead as metadata (`fleet_pr`, `fleet_pr_url`, `fleet_pr_state`, `fleet_pr_merged_at`) when the pull request opens, before it closes a merged bead, and when it hands a bead back. A bead the scanner closed before then gets its merged pull request once, with the merge time read from Gitea. While an integration-to-default-branch pull request is open, every open epic's header, and the "Project complete" line, link it as "Review pull request #N" (vap-iriw).

Changing a claimed bead's `agent:` label on the server moves it only while no worker of it is running. That covers a retained repair parked for usage, a run paused at a usage limit, and a publication review or its repair that is due but not started. The scan moves the queue bead's pin, tier and usage labels to the new agent, and a review takes the new agent's provider. A run paused at a limit is rechecked at once on the new agent rather than waiting for the old one's reset. The retained checkout and attempt count are kept, so the new agent carries on the same work. A bead whose worker is running keeps its agent until that run ends. A review handed to an Auto agent keeps the provider it had.

Labels that apply whatever the intake mode:

- `plan:pending`: filed by a planning chat, or as a review theme, and not started yet. The fleet never claims it until the label is removed: by approving the plan, or, for a bead no planning chat owns, with Approve under "Waiting for approval" on Vapula's Projects page (Dismiss there closes it as "dismissed by owner").
- `fleet:held`: the owner held the bead back. The fleet never claims it until the label is removed.
- `usage:past-gate` and `usage:gated`: this project's override of the pinned agent's own `past_usage_gate` setting, on a bead or on an epic above it. They matter only for beads pinned with `agent:<id>` to a frontier agent. `usage:past-gate` lets that agent work the project's beads past the fleet usage gate (70%), up to the vendor limit, and never past 100%. `usage:gated` holds them at the gate even when the agent is allowed past it. The label on the bead itself, or on the nearest epic above it, wins. A bead that carries both counts as `usage:gated`, and the scan journal says so. The fleet reads the label when it claims the bead and copies it onto its queue entry as `usage:past-gate:<id>` or `usage:gated:<id>`. While any frontier agent is over the gate, each scan reads the label again for the beads still waiting in the queue, including runs paused at a usage limit, so a change reaches them before they are started or resumed. A run already in progress keeps the label it started with.

A misspelled key or value under `beads` turns intake off for the repository, and the scan journal says why. It never falls back to taking every bead.

Beads of one epic that change the same file run one after another (vap-l64b). When intake claims a bead, it reads the file paths its title and description name: a token with a file extension such as `tally/cli.py` or `README.md`, or a directory with a trailing slash such as `docs/`. No "Files:" label is needed. If another bead under the same epic (at any depth, so work discovered under a sibling counts) names one of the same paths and is in flight, the claim is handed back: the bead gets `fleet:waiting`, a note, and `fleet_sibling_wait` and `fleet_sibling_wait_path` metadata, and the scan journal prints `<repo> <bead>: waiting for <sibling>, both change <path>`. In flight means the fleet holds the sibling's claim, gave up on it (`fleet:failed`), or has a queue bead for it, and the sibling is not closed; running, in review, awaiting CI, in conflict repair and waiting on the owner all count. The bead is woken on the first scan after the sibling closes, so its worker starts from an integration branch that has the sibling's code. Among beads ready in one scan, the first the server hands out starts and the later ones wait. Every named path counts alike, `README.md` included, and paths must match exactly. A bead that names no file, or has no epic above it, is never held, and neither is a bead handed to a team. A waiting bead never holds another. `project_status` and the Projects page show the bead as blocked by its sibling, with the reason in `wait`. There is no per-repository switch. To start a held bead anyway, take the shared path out of its description and remove its `fleet_sibling_wait` metadata; the next scan wakes it.

Agents in these runs never ask questions mid-run. What the scanner does with what they leave:

- `assumed`: the agent made a judgement call and recorded it in `.fleet-assumptions.md`. The scanner removes that file from the change (it is never committed), writes its lines to the bead as a note, and adds `assumed`. The bead still runs, merges and closes as usual; the label only marks it for the owner to review, for example `bd list --label assumed --status closed`.
- `human` with a "needs the owner" note: the agent found no safe assumption and wrote its question to `.fleet-needs-owner.md` instead of finishing. The scanner does not verify, publish or merge that work. Any change is pushed to a branch `needs-owner/<bead-id>-<run>`, one per run, with no pull request, and the note says where it is. If the push fails, or the change is one publication refuses, the checkout is moved aside on the fleet host as `<checkout>.needs-owner-<run>` and the note gives that path. The bead is released with `human` only (not `fleet:failed`), so the run moves on to other ready beads, and beads that depend on it stay blocked. Answer in the bead, then remove `human` to let the fleet try again; done that way it starts fresh, so merge or copy anything you want kept from the `needs-owner/` branch first. An answer recorded as described next (from the bead's thread in Vapula) instead continues the run's work (vap-7al4.2): the next run starts from the `needs-owner/` branch that run pushed, as uncommitted changes over the same base, and is told to apply the answers and finish rather than start over. It is a new worker session, since a worker's conversation does not outlive its container; the question, the answers and the work carry the context. A bead whose work could not be pushed, or that has no answer newer than its hand-back, starts fresh. An answer recorded with `server_beads.add_owner_answer` is kept in the bead's `fleet_owner_answers` metadata (the newest 10, oldest first), noted on the bead, and shown to the next run under an "Owner answers" heading after the description; recording it also removes `human` and keeps any `agent:` pin and `fleet:ask`. In Vapula, the bead's ticket thread (titled `<bead id> <title>`) shows the agent's latest question and an answer box while the bead waits on you (`human` without `fleet:failed`); sending an answer there does exactly that. Once the bead no longer waits, the thread is read-only again. Vapula's Inbox (in the left column, with a count) lists every thread waiting on you, newest change first (`GET /api/inbox`): chats that need you or stalled, team jobs that need you, and, for each repo bead whose agent asked you something, its newest ticket thread with the question. Opening a row opens that thread, where a chat or team job takes your message as its next turn and a bead's thread takes your answer. The scanner deletes the `needs-owner/` branches it pushed (recorded in `needs_owner_branches`, never matched by name) only after the bead merged or was closed on the server, never while it is open with `human`; it also deletes the hidden `refs/vapula/wip/bead-<bead>/<run>` refs of usage-paused runs once the bead merges or is handed to a human. Assumptions the agent wrote before stopping are noted on the bead without the `assumed` label.
- Deferred, no label (vap-tkzf): the agent could not build the bead only because work from other open beads has not merged yet. It says so in a structured first line of `.fleet-needs-owner.md`, `fleet-reason: waits_for <bead id> <bead id>` (up to 10 ids, separated by spaces or commas, nothing else on the line), with its explanation below. The scanner keeps any work as for a question, then adds a blocking `bd` dependency on each named bead that exists in the same database and is not closed, records the deferral in the bead's `fleet_handback_deferrals` metadata, writes a note that names the beads and quotes the agent, and releases the claim without `human`. `bd ready` leaves the bead out until those beads close, and the fleet then tries it again from the start; `project_status` and the Projects page show it as blocked by them. The scan journal prints `<repo> <bead>: deferred until <ids> close (deferral 1 of 2); not handed to a human`. The bead goes to the owner with `human`, as a question, when none of the named beads is an open bead the bead can wait for (all closed, unknown, in another database, or refused by `bd`, such as its own parent), or when it was already deferred twice; the note says which. Any other first line, an unknown reason kind, or a word that is not a bead id makes the file an ordinary question. A sibling deferred this way never holds the bead it waits for under the same-file rule above. To let a bead wait a third time, lower or remove `fleet_handback_deferrals` on it.
- `fleet:not-reproduced`, closed: a bead labelled `bug` (or of type `bug`) whose agent reproduced against the current branch first and found the bug already fixed or not reproducible. It wrote `.fleet-bug-outcome.json` with its reason and the reproduction in `.fleet-evidence/evidence.md`, and changed nothing. The scanner notes both on the bead and closes it without a pull request; the run is not counted as a failed attempt. Reopen the bead, with the steps that show the bug, to have the fleet try again. Gitea issues labelled `bug` get the same comment, label and close. See [design.md](design.md#bug-reports-reproduce-first-vap-ec0r11).
- `fleet:failed` and `human`: the fleet gave up, for example a pull request still failing CI or review after the repair attempts. Other ready beads, including ones under the same epic, are still worked.
- `fleet_phase` and `fleet_phase_at` (server-bead metadata, not labels): once per scan, the scanner copies a claimed bead's queue phase onto its server bead when it changed, with the review step after a colon (for example `publication-review:review-running`, `awaiting-ci`, `verifying`). Vapula's Projects page shows it in plain words. A claimed bead whose newest worker is not live reads "between runs" with this phase, never "Running": the page says Running only while a worker session is live. Reviewer workers carry their source bead too, so a live review links to the bead's run. While a publication review or its repair is due but not started, the scanner also copies why as `fleet_wait` (for example `waiting for codex review usage`, or no launch slot left this scan), prints the same reason in the scan journal each scan, and keeps it in the queue bead's `review_wait`; the page shows it after the phase. The scanner clears `fleet_wait` once the review starts.
- `usage-wait` (on the fleet's own queue, not the server bead): a run stopped at a subscription usage limit. It is not a failure and never counts as an attempt; the same agent resumes the bead after the limit resets. While it waits, the server bead carries the metadata `fleet_usage_wait_until` (UTC) and `fleet_usage_wait_provider`, which Vapula's Projects page shows. The fleet removes both when the wait ends. A repair or CI-fix run on a pull request that stops at a usage limit waits the same way and is not counted either: it does not move the bead up a tier or toward `fleet:failed`. After the reset the same kind of run starts again on the same pull request. A repair carries on in the checkout it was repairing. A CI fix starts again from the pull request branch, and the scanner posts a comment on the pull request that hands back the attempt the stopped fix used. As with bead runs, three limit refusals in a row while the provider's usage read as available go to a human. A bead pinned to a frontier agent that has no usage left waits the same way before it ever runs. The fleet claims one such bead per agent and puts it in the wait, so the Projects page shows when that agent's usage resets. Further ready beads for that agent are handed back unclaimed until the wait ends. This applies only when the shortage was measured: when a scan cannot read a provider's usage, a queued bead stays queued. A waiting bead handed off to an agent on another provider ("Hand off to" on the Projects page) stops waiting for the old provider's reset. It starts as soon as the new agent has usage.

Plan beads inside a Vapula thread hand a `.fleet-needs-owner.md` bead to the owner the same way and move on to the next bead; see [design.md](design.md#needs-the-owner-inside-a-vapula-thread-vap-a8m5).

These files count only when the repository does not track them: a committed `.fleet-assumptions.md`, `.fleet-needs-owner.md` or `.fleet-bug-outcome.json` is ordinary project content and is left alone. A Gitea issue run's assumptions go into its pull request body instead.

A pinned run ends when no ready bead is left that the agent can take; a usage pause is not an end.

The scanner closes an epic by itself once its work is done (vap-0kjv). Each scan, before it claims anything, it looks at the open epics labelled `fleet`, `agent:<id>` or `team:<name>`. An epic is closed when it has at least one child and every child is closed, with a reason that names the children. Its fleet labels (`usage:*`, `fleet:*`, `plan:pending`) are taken off, but its `agent:` or `team:` pin stays. A child that is open, in progress, blocked or deferred keeps the epic open, and so do the `human` and `fleet:held` labels. So does any deeper descendant that is not closed (vap-j3gt). Work a worker discovers is filed beside its own bead, under the same parent, and blocked by that bead, so it starts only after the bead has merged and closed (vap-ga1b). The worker can also name other open beads it must wait for (`waits_for` in `.fleet-discoveries.json`); ids that are unknown or closed are ignored. A discovery that an open bead under the same parent already covers (the same title, or the same file with mostly the same title or the same quoted text, or a title that names a file and a code identifier or command-line option which the open bead's title all names too) is added to that bead as a note instead of filed again (vap-5som, vap-j0fp). A bead with no parent gets its discoveries as top-level beads, blocked by it in the same way; each carries the bead's own `fleet`, `agent:<id>` or `team:<name>` label and `usage:` override, so intake routes it as it routed the bead (vap-jwbi). Under a team epic, a discovery waits for the agent-pinned bead whose worker filed it: the team's job takes it only after that bead has closed. When a bead with open children merges, the scanner closes it with `--force`, because bd refuses to close a bead with open children. The discovered beads stay open, and they keep the epic open until they are done. If the close fails anyway, the Projects page shows the bead as merged, with bd's reason, and the scan log gives bd's own error. Epics that the closed one blocked become ready, and their children are claimed in the same scan. An epic with no fleet label is left for you to close.

Before it closes such an epic, the scanner walks the epic's user journeys (vap-c6o8). Tests that each bead's agent writes check one change at a time, against fakes. The Allstotle bugs only showed up when someone walked a whole journey: draft a course, read a lesson, take its quiz, review the cards. So when every child is closed, the scanner starts one fresh session on the local model, in a checkout of the repository's integration branch. That counts as one of the scan's launches. The session reads the epic and its pieces for the journeys they promise and starts the program, using `try_command` from `.fleet.json` when one is set. It walks each journey end to end with the Playwright MCP tools, eyesol8, `godot --headless` or the command line, then writes `.fleet-journeys.json`. The session is also given the open epics that wait for this one, and told that something one of them covers is not a bug here (vap-vi32). The epic stays open while the walk runs, and the Projects page says so under the epic. What happens next depends on the result:

- **A clean walk** closes the epic as described above. A walk that finds no user journeys, for example in a library epic, counts as clean if it says why.
- **Each bug found** becomes a child bead under the epic, labelled `bug` and `fleet`, and the fleet works it like any other. The epic is walked again once those bugs are closed.

A worker on a bead under an epic is given the epic's text below its own bead. For a bead the fleet filed itself, a walk bug or a discovery, it is also told that the epic wins where the bead contradicts it, shown the bead the discovery came from, and given the same list of later epics with the instruction not to build their work (vap-vi32).
- **After three walks that still find bugs**, or two walks that leave no readable result, the epic gets the `human` label and is handed to you with the findings.

Every walk is recorded as a note on the epic, and its one-line outcome is shown on the Projects page. A repository can skip the walk with `"journey_walk": false` in `.fleet.json`.

Two behaviours to expect. If a bead's tier is blocked (for example frontier over its usage gate), the scanner claims it and releases it again on every scan while it stays blocked; that is normal, not a stuck claim. To retry a bead the fleet gave up on, remove its `human` and `fleet:failed` labels (and reopen it if it is closed). That starts the work again. For a bead given up after its conflict resolution failed verification, you can keep its open pull request instead: push a fixed merge commit to `bead/<id>` and add `fleet:adopt-head` as you remove the two labels (see "A repo bead given up after a failed conflict resolution" in the runbook). Under a running project, choosing an agent for it on the Projects page does the same in one step: Vapula removes both labels with the new `agent:` pin, so the fleet's next scan claims it afresh on that agent. A bead that only waits on you (`human`, without `fleet:failed`) can be given to an agent the same way: Vapula swaps `human` for `fleet:ask` with the pin. That bead's run is told it may ask instead of building. If the bead still leaves a question only you can answer, the agent writes its questions to `.fleet-needs-owner.md`, and the bead comes back to you with `human` and a note, as any needs-owner hand-back does. Otherwise it builds the bead.

### Step 7 (owner): backups

Set `BEADS_BACKUP_GIT_URL` in the install configuration to a Git repository for the off-host copy, such as `git@gitea.example.net:example-owner/beads-backup.git`, and redeploy. `deploy.sh` enables `beads-backup.timer` only while that key is set; with it empty the timer is stopped and there is no nightly backup. Check it by hand: `ssh $HOST 'systemctl --user start beads-backup.service; journalctl --user -u beads-backup -n 20'` succeeds and `~/beads-backup/<database>` exists for each database.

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
