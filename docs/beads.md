# Beads

Persistent task state for coding agents. **Installed on devhost 2026-09-10** and
verified; not yet wired into the issue fleet.

## What it is

`bd` is a dependency-aware issue tracker built for agents rather than people. It
replaces the markdown plan files agents accumulate — `TODO.md`, `PLAN.md`,
scratch notes — with a task graph that can answer "what work is unblocked right
now" without reconstructing project state from prose.

Verified against the GitHub API on 2026-09-10:

| | |
|---|---|
| Repo | <https://github.com/gastownhall/beads> |
| License | MIT |
| Stars / forks | 27,025 / 1,838 |
| Language | Go |
| Created | 2025-10-12 |
| Activity | pushed the same day it was reviewed |
| Docs | <https://beads.gascity.com/> |

Storage is [Dolt](https://github.com/dolthub/dolt), a version-controlled SQL
database with cell-level merge and native branching, synced through Dolt remotes.
It is a single Go binary and runs entirely locally — unlike Context7, this one is
genuinely self-hosted.

## Why this matters more than the working notes suggest

The notes file it under "persistent task state", which undersells it. Beads
solves a problem this stack already hit and worked around.

**`bd update <id> --claim` is an atomic claim** — it sets assignee and
in-progress in one operation. The fleet scanner currently claims work by PATCHing
a Gitea issue's assignee and then reading it back, because Gitea's PATCH is
last-writer-wins with no compare-and-set. That read-back is a mitigation, not a
fix, and `design.md` avoids the residual race by giving each fleet a
disjoint set of repositories. An atomic claim would make that partition an
optimisation rather than a correctness requirement, and would let several fleets
work one repository safely.

Two other features land directly on problems already documented here:

- **`bd ready`** lists tasks with no open blockers. The scanner currently has no
  concept of a blocked issue; it takes the oldest unclaimed one and hopes.
- **Compaction** summarises old closed tasks to save context window. On a 32K
  local window that is not a nicety.

Hash-based IDs (`bd-a1b2`) are designed for multi-agent and multi-branch work
without merge collisions, which is the same problem the repository partition
exists to sidestep.

## What deploying it would give us

A shared project state that outlives any one conversation, that several agents
can read and write at once, and that records *why* work exists — dependencies,
blockers, discoveries — rather than only what changed. It also brings its own
agent integrations: `bd setup claude` and `bd setup codex` install hooks and
guidance for the two backends already configured on devhost.

## The decision it forces

**Two trackers, one source of truth.** Gitea issues are the current source of
truth: the scanner reads them, the claim lives there as an assignee, and pull
requests close them. Beads would be a second graph over the same work, and one of
them has to be authoritative.

The plausible split is that Gitea stays the human-facing surface — where issues
are filed and pull requests get reviewed — while Beads holds the agent-facing
graph: dependencies, discoveries, claims, and memory. That implies a sync path
between them, which nothing here has built yet, and which is where this stops
being a drop-in.

The cheaper first move is to use Beads inside a single agent's working session
for task decomposition and memory, without touching the Gitea-driven claim
protocol at all, and see whether the graph earns its place before wiring it into
the fleet.

## What is installed, and what was verified

`bd` 1.2.2 from the release tarball (not the piped install script), in two places
because agents need it as much as the host does:

| Path | Used by |
|---|---|
| `~/.local/bin/bd` on devhost | shell use on the host |
| `~/.openhands/agent-tools/bd` | the Canvas container (retired 2026-10-04), via the mounted volume |

A trial graph lives in `~/beads-trial`, created with `bd init --stealth` so
nothing was written into a real repository.

The two claims that matter were tested rather than taken from the README:

**Dependencies gate the ready list.** With `B` blocked by `A`, `bd ready` returns
only `A`. The current fleet scanner has no notion of a blocked issue; it takes the
oldest unclaimed one and hopes.

**The claim is genuinely atomic.** Two different actors racing for one issue:

```
$ BEADS_ACTOR=fleet-a bd update beads-trial-4ty --claim
✓ Updated issue: beads-trial-4ty — Second unblocked task
$ BEADS_ACTOR=fleet-b bd update beads-trial-4ty --claim
Error claiming beads-trial-4ty: issue already claimed by fleet-a
```

The second claim is refused, by name. Gitea cannot do this: its assignee PATCH is
last-writer-wins, so the scanner claims and then re-reads, and the design avoids
the residual race by giving each fleet a disjoint set of repositories. Here the
race is closed at the data layer.

The actor comes from `--actor`, else `$BEADS_ACTOR`, else git `user.name`, else
`$USER`. A fleet must set it deliberately — the first trial claim recorded
"Your Name" from an unset git identity, which is useless in an audit trail.

## Telemetry is on by default

`bd` sends anonymous usage metrics — which commands run, plus version and
platform — on first use. Never issue content, paths or identity, per its own
notice, but it is on until turned off, which is worth knowing in a stack whose
premise is that nothing leaves the network:

```sh
bd metrics off
```

Done on devhost.

## How it is wired in: option A, memory only

Chosen 2026-09-10. Gitea remains the only tracker and the only place a claim is
recorded. Beads gives each repository a small persistent memory and nothing else.

The worker prompt gets one step:

- **Step 0** — what earlier agents learned about this repository, framed as
  hints rather than instructions. The controller runs `bd memories` on the host
  and inlines the output (capped at 2,000 characters): an isolated worker sees
  only its checkout, so a host path or `bd` command in its prompt is unusable.

The memory lives at `~/.openhands/beads/<owner>-<repo>/`, deliberately outside
the agent's clone: every run begins by deleting and re-cloning its workspace, so
a graph stored there would be memory that forgets itself.

`bd memories` costs about 130 characters. `bd prime` costs about 4,900 and
carries the full session-close workflow, which belongs to options B and C. On a
32K window that is roughly 1,200 tokens of boilerplate buying nothing option A
needs, so `memories` is the right call here.

## Agents read memory; they do not write it

Agents never write memory, and the reason is a measured result rather than
caution.

The first local agent given a write step produced correct code — `median`
implemented and exported, five tests passing, pull request opened — and then
recorded this:

```
To run tests in this repository, use
no tests ran in 0.00s from the repo root.
```

It captured pytest's own output as though it were the test command, while a
correct memory saying `python -m pytest -q` was already in the store and had been
read at step 0. The bad entry was deleted with `bd forget`.

That is the failure mode worth taking seriously. A wrong memory is not a wasted
line; it is a plausible-looking instruction that every later agent reads first,
and nobody is watching when it is written. The value of memory depends entirely
on what is allowed to enter it.

So: memories are seeded and curated by hand, and agents read them. Isolated
workers cannot reach the host store at all, so `FLEET_MEMORY_WRITES` was
retired with the write step.

## If we deploy it further

```sh
curl -fsSL https://raw.githubusercontent.com/gastownhall/beads/main/scripts/install.sh | bash
cd <project> && bd init
bd setup claude     # or: bd setup codex
```

`bd init` writes to `AGENTS.md` and installs project integrations by default;
`--stealth` keeps it out of the repository entirely, which is the right mode for
a first trial on a repository we do not want to alter.

Note the install is a piped shell script from a URL. Read it first, or take the
release binary or `npm i -g @beads/bd` instead.

## Shared server (2026-10)

One Dolt server on devhost (192.168.1.154, SQL on 3307, remotesapi on 50051) now holds the beads for every enrolled repo, so the laptop, the workstations and the fleet all see the same queue. The runbook below is for the owner: every devhost and workstation step needs the owner's go-ahead, and each step lists the check that proves it. Stop and report on any failure. Record the pinned dolt version here once it is installed: `dolt version` = ____.

Claims and leases (verified with bd 1.3.0 against a scratch server, vap-ek2):

- Every claim carries a 5-minute lease. The TTL is fixed: no `bd config` key, env var or flag changes it. Only the holder (same `--actor`) can renew it, with `bd heartbeat <id>`.
- The lease row lives in the server's `leases` table (in `dolt_ignore`, so no commits), so it is shared by every client of the server. Any fleet stub can renew a claim another stub took.
- An expired lease changes nothing by itself. `bd ready --claim` and `bd update --claim` from another actor still refuse the bead, and a heartbeat revives the lease. Only `bd reclaim` acts on it. A bare `bd reclaim` reverts every bead whose lease expired more than 10 minutes ago (its default `--older-than`) to open and unassigned. After that, the old holder's heartbeat and `unclaim --if-assignee` both fail.
- The fleet watchdog (every 5 minutes) heartbeats the server bead behind every open fleet mirror. A fleet lease is therefore at most about a minute stale, and a bare `bd reclaim` with the default grace never touches it. If a heartbeat fails, the ops issue names the bead: the fleet has lost that claim.
- Never run `bd reclaim --older-than` below `6m` (the watchdog interval plus slack). To reap only your own dead workers, use `bd reclaim --assignee <you>`.

### Starting beads in a new repo: `beads-init`

Every repo whose origin is the owner's Gitea (`VAPULA_GITEA_HOST`, owner `BEADS_OWNER`) keeps its beads on the shared server; other people's repos and GitHub repos never do. A plain `bd init` makes an embedded database instead, and the agents page then shows "No shared Beads database" for the repo. So start beads with `bin/beads-init PREFIX` rather than `bd init`, anywhere in the clone:

- Origin `git@HOST:OWNER/...`, `ssh://git@HOST/OWNER/...` or `https://HOST/OWNER/...`: it runs `beads-enroll PREFIX` from the clone root, so the workspace starts in server mode (`.beads/metadata.json` has `"dolt_mode": "server"`). `--database NAME` is passed on to `beads-enroll`; any other argument is refused, because enrollment takes no `bd init` arguments.
- Anything else, including no origin: it runs `bd init --prefix PREFIX` with any extra arguments (for example `--stealth`) and never contacts the server.

`VAPULA_GITEA_HOST` and `BEADS_OWNER` name the host and owner it matches; they come from the environment or `~/.config/vapula/client.env` (see [Client settings](../adapters/coordination-bridge/README.md#client-settings)). With either unset, no repo counts as the owner's and it runs plain `bd init`. It finds `beads-enroll` next to its own real path, so a symlink works: `ln -s /path/to/Vapula/bin/beads-init /path/to/Vapula/bin/beads-enroll ~/.local/bin/`. Agent instructions that say `bd init --stealth` should say `beads-init PREFIX --stealth`, which keeps the stealth mode for non-owner repos.

PREFIX follows the same rule as `beads-enroll`: `^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$`, kept as typed, so mixed case such as `Lads` works on both paths. In an owner repo the server database is `--database NAME` if given, else the prefix with `-` turned into `_`, and an existing database with that name is attached, not replaced. Pick one no other repo uses.

Repos that already have an embedded workspace are flagged. The presence hook (`adapters/coordination-bridge/hook.py`) shows a warning at session start (Claude Code, Codex and Antigravity; Antigravity's agent relays it) when the checkout's origin is an owner repo and its `.beads/metadata.json` is not in server mode. It names the `beads-enroll` command to run; after that, bring the kept copy over with `beads-migrate` as in Step 4.

### Step 1: suite and docs

`cd controller && python3 -m unittest discover -q -s tests` must report OK.

### Step 2 (owner): devhost prerequisites

- Install a pinned dolt to `/usr/local/bin/dolt` (official release tarball; record the version above). Check: `ssh yalt@192.168.1.154 /usr/local/bin/dolt version`.
- Upgrade `~/.local/bin/bd` on devhost to 1.3.0. Check: `ssh yalt@192.168.1.154 '~/.local/bin/bd --version'` prints `bd version 1.3.0`; then run one scan by hand (`systemctl --user start agent-fleet-scan.service`, `journalctl --user -u agent-fleet-scan -n 50`) and confirm the queue still dispatches (the fleet and messenger embedded databases migrate on first use).
- `mkdir -p ~/beads-server && cd ~/beads-server && dolt config --global --add user.name fleet && dolt config --global --add user.email fleet@devhost`; start once by hand on 127.0.0.1 and create the user: `dolt sql -q "CREATE USER 'beads'@'%' IDENTIFIED BY '<secret>'; GRANT ALL ON *.* TO 'beads'@'%';"`.
- Write `~/.config/beads/credentials` (mode 0600) on devhost and on each workstation with the `[192.168.1.154:3307]` / `password = <secret>` block. `BEADS_CREDENTIALS_FILE` overrides the path. bd 1.3.0 reads this file for every command except `bd init --server`, which only takes `BEADS_DOLT_PASSWORD`. So `beads-enroll` reads the password from this file and gives it to `bd init` alone, through its environment, never its arguments. A `BEADS_DOLT_PASSWORD` already set wins. With neither, init runs without a password (fine for a passwordless test server; on devhost it fails with "Access denied for user 'beads'"). A hand-run `bd init --server` needs `BEADS_DOLT_PASSWORD=<secret>` in front of it.
- Check two things the units rely on but cannot verify themselves. The firewall unit's `ExecStartPre` runs `sudo -n /usr/local/sbin/beads-firewall`, so the devhost user needs passwordless sudo for exactly that path. The server is a user unit, so `loginctl enable-linger yalt` must be on or it will not start at boot.

### Step 3 (owner): deploy

`cd controller && ./deploy.sh` prints `beads-server: enabled`. Checks:

- `nc -zv 192.168.1.154 3307` from a workstation succeeds.
- `ssh yalt@192.168.1.154 "docker run --rm --network fleet-workers busybox nc -zv -w 3 192.168.1.154 3307"` fails (and the same for 50051 and `--network bridge`).
- `ssh yalt@192.168.1.154 'sudo iptables -S INPUT'` shows both DROP rules.

### Step 4 (owner): migrate `vap` (LocalAIDevStack) from the machine holding the authoritative copy

- Verify remotesapi push first (unverified at plan time, because dolt was not installed locally): `bd dolt remote add devhost http://192.168.1.154:50051/vap && DOLT_REMOTE_PASSWORD=<secret> bd dolt push --remote devhost`. Success check: `beads-enroll vap` in a scratch clone, then `bd list --all | wc -l` equals the local count.
- Fallback when the push fails (auth, missing database, or unsupported from embedded mode): `bd export --include-memories -o /tmp/vap.jsonl`, then `beads-enroll vap` in the clone, then `bd import -i /tmp/vap.jsonl`. Check the same counts plus `bd memories | wc -l`.
- On every other machine with a copy, the order is enroll first, then migrate. `beads-enroll vap` moves the embedded `.beads` aside to `.beads.embedded-<stamp>` and points the clone at the server. Then run `beads-migrate --compare vap --local <the kept .beads.embedded-* copy, or the clone holding it> --dry-run`, then the same command without `--dry-run`, and pick what to import. `beads-enroll` attaches to the existing `vap` database without writing to it (see below), is idempotent (a second run prints "already enrolled"), and restores the original `.beads` if it fails partway.
- Fleet's old per-repo memory dirs on devhost (`~/agent-fleet/beads/<owner>-<repo>`): for each repo being enrolled, `beads-migrate --compare <prefix> --local ~/agent-fleet/beads/<owner>-<repo> --dry-run`, then import. These are embedded copies, so the same rule applies: enroll the repo first, and point `--local` at the old copy.

Issue prefix and database name. `beads-enroll PREFIX [--database NAME]` takes the repo's issue prefix as it is, capitals and hyphens included, so existing issue IDs do not change. The server database is a separate name: by default the prefix with each `-` turned into `_` (`beads-enroll Ancilla-Suite` keeps IDs like `Ancilla-Suite-abc` in database `Ancilla_Suite`; `beads-enroll AlephNought` uses database `AlephNought`; `beads-enroll vap` is unchanged). `--database NAME` (or `--database=NAME`) names it outright; it must match `^[A-Za-z][A-Za-z0-9_]*$`, and the prefix must match `^[A-Za-z]([A-Za-z0-9_-]*[A-Za-z0-9_])?$`. A clone already enrolled on this server keeps the database its `.beads/metadata.json` names, so a rerun with just the prefix still prints "already enrolled". An embedded `.beads/metadata.json` whose `dolt_database` differs from the default is reported, not reused unasked, because an embedded name need not be the server's (this repository's embedded copy says `lads`; its server database is `vap`); pass `--database <that name>` to reuse it. `beads-migrate --compare PREFIX` picks the same default database and takes the same `--database NAME`; `beads-enroll` prints the matching command. bd keeps a database's issue prefix in the database itself, so the `issue-prefix` written to `.beads/config.yaml` only matters when `bd init` creates the database.

How enrollment attaches to the server. `bd init --server --external` against a database that already exists writes to it: it adds a dolt commit and rewrites the metadata `repo_id` and `clone_id`. In a git worktree of an enrolled clone (or with `BEADS_DIR` set) it refuses outright with "Found existing Dolt database ... Aborting.", because it checks the main clone's `.beads` instead. So `beads-enroll`, the scanner's stubs and `beads-migrate` never run `bd init` against an existing database. They share one implementation, `controller/fleet/server_stub.py`. `beads-enroll` runs it like this:

1. Write the workspace by hand: `.beads/metadata.json` (server mode, host, user, database), `.beads/dolt-server.port` and `.beads/config.yaml` (`dolt.auto-start: false`, `issue-prefix`).
2. Probe it with `bd count --json`, which only reads. If the count succeeds, the database exists and the workspace is done; the server was not written to, unless its init had been cut off (below).
3. If bd reports `database "<database>" not found on Dolt server`, or a database with no beads tables, remove the hand-written workspace and run `bd init --prefix <prefix> --database <database>`, which creates the database. Only this step gets the password (through its environment). Any other probe failure, such as a wrong password, stops without running init.

The scanner's stubs (`server_beads.stub`) and the coordination API's (`server_beads.existing_stub`) do steps 1 and 2 only: the fleet never creates a database (vap-uusz). Every database name it reaches comes from a repository's `.fleet.json` or a bead's `fleet_blocked_by`, so creating on demand turned a typo into a new, empty database the fleet then worked from. A database the probe reports missing, without beads tables, or (in the scanner) without an `issue_prefix` is refused as not enrolled and nothing is written; the probe's workspace is removed again. Enroll the repository with `beads-enroll` (or `fleet-handoff`), which alone creates or repairs a database.

`bd init` gets 300 seconds (or `BEADS_INIT_TIMEOUT`, a whole number of seconds above 0); every other bd call gets the caller's limit. On timeout its whole process group is killed. A cut-off init can leave a database with the full schema but no `issue_prefix` in its `config` table and no `_project_id` in its `metadata` table: bd counts and lists it but refuses every write and import ("issue_prefix config is missing"). When `beads-enroll`'s probe finds such a database, it counts its `issues` rows. With none, it finishes the init as bd would have and `beads-enroll` prints "finished an interrupted init": it stores `issue_prefix` = the requested prefix and, if missing, a fresh uuid4 `_project_id`, each with an `INSERT ... WHERE NOT EXISTS` (never `REPLACE`, so a concurrent enroll's row is never overwritten; a different prefix found afterwards fails the enroll, and a rerun attaches as it is). With any issues it refuses and changes nothing, since they were written under some other prefix: look at their ids and store that prefix by hand with `bd sql "INSERT INTO config ..."`.

Every attached or finished stub then copies the database's `_project_id` into `.beads/metadata.json` as `project_id`, as `bd init` does in the clone that creates a database. With it, bd refuses to open any other database through that workspace ("PROJECT IDENTITY MISMATCH — refusing to connect"), so a stale port file or a wrong server fails instead of touching another project's issues. Without it bd skips the check and `bd doctor` warns "Missing project_id ... cross-project data leakage cannot be detected"; nothing else changes, so stubs and clones attached before this keep working. A database that has an `issue_prefix` but no `_project_id` is attached unchanged and its stub gets no `project_id`: a made-up one would exist in that stub alone. Never edit a `project_id` by hand to a value the database does not hold; every bd command in that workspace then fails with the mismatch error.

So the first enroll of a prefix creates its database, and every later enroll and every scanner stub, in any clone, worktree or stub directory, attaches without a commit. `beads-enroll` finds `server_stub.py` relative to its own path (through symlinks), so run it from a repository checkout or point `BEADS_SERVER_STUB` at the file. In a git clone, an attached enrollment also does what `bd init --stealth` would have: it adds `.beads/` to `.git/info/exclude` unless git already ignores it, and sets `git config beads.role maintainer` if no role is set. A stub outside any git repository, such as the scanner's, makes bd print "warning: beads.role not configured" on stderr for `list` and `ready`. That warning is harmless: no bd config key sets the role (only `git config beads.role`), and with no git remote bd falls back to maintainer. Clones enrolled before this change keep working; `bd doctor` may show a cosmetic "Repo Fingerprint differs" warning on them.

`bd init --server` also writes `dolt_server_port` into `.beads/metadata.json`. For a non-loopback host such as devhost, bd then prints "dolt_server_port in metadata.json is deprecated" on every command. `beads-enroll`, the scanner's stubs and `beads-migrate` therefore keep the port in `.beads/dolt-server.port` and remove the key from the metadata. Clones and stubs made before that change are fixed the next time they are used: rerun `beads-enroll <prefix>` in the clone (it still prints "already enrolled"), and the scanner moves the port out of its stubs on their next call. To fix a clone by hand, put the port on its own line in `.beads/dolt-server.port` and delete the `dolt_server_port` line from the metadata.

### Step 5 (owner): make run-beads claim atomically

This edits `~/.local/bin/run-beads`, outside the repo. Replace

```bash
while bead=$(bd ready --json | jq -c '.[0] // empty'); [ -n "$bead" ]; do
```

with

```bash
while bead=$(bd ready --claim --json | jq -c 'if type == "array" then .[0] // empty else . end'); [ -n "$bead" ]; do
```

Check: with the fleet idle, `run-beads` on a test bead shows assignee = your actor in `bd show`.

### Step 6 (owner): enroll a repo for fleet intake

The quick way is `bin/fleet-handoff`, run from the repo's clone on its clean, pushed default branch. It checks the agents against Vapula (it needs a job API token in `$VAPULA_TOKEN` or `~/.config/vapula/token`), enrolls the clone and offers its local beads with `beads-enroll` and `beads-migrate` if needed, labels the beads, and asks before it commits and pushes `.fleet.json`:

```bash
fleet-handoff --agent forge --epic vap-12 --verify "make test"   # one agent
fleet-handoff --team reporting --lead nova --builder forge --builder vector \
    --reviewer clio --bead vap-3 --bead vap-7                     # a standing team
fleet-handoff --all --verify "go test ./..."                     # every ready bead
```

Add `--dry-run` to see what would change. A coding agent can do the same through `bin/fleet-handoff-mcp`, a local stdio MCP server with the tools `list_agents` and `handoff_project`. `handoff_project` always runs the dry run and returns the plan; it changes things only when called again with `confirm: true`. It runs without a terminal, so `beads-migrate` cannot ask about local beads: enroll a new clone by hand first. Register it on the machine that holds the clone:

```bash
claude mcp add fleet-handoff -- /path/to/Vapula/bin/fleet-handoff-mcp
```

`fleet-handoff` keeps the issue prefix and the server database apart, as `beads-enroll` does. In an enrolled clone it writes the database `.beads/metadata.json` names (`Ancilla_Suite` for a clone with prefix `Ancilla-Suite`), and refuses a `--prefix` that differs from `.beads/config.yaml`'s `issue-prefix` or a `--database` that differs from the enrolled one. In a clone not yet enrolled it takes the prefix from `--prefix` or `issue-prefix`, runs `beads-enroll PREFIX` (adding `--database NAME` when given), then `beads-migrate --compare PREFIX --database <the database the clone was enrolled in>`. `--prefix` follows `beads-enroll`'s prefix rule and `--database` its database rule.

By hand: add `"beads": {"database": "<database>"}` to that repo's `.fleet.json` on its default branch, naming the server database the clone's `.beads/metadata.json` gives as `dolt_database` (not the issue prefix, when the two differ). The fleet accepts a name that is a letter followed by up to 63 letters, digits and `_` (every name `beads-enroll` makes, such as `AlephNought` or `Ancilla_Suite`), or an older all-lowercase name that may also hold `-` (`my_repo-2`): `^(?:[A-Za-z][A-Za-z0-9_]{0,63}|[a-z][a-z0-9_-]{0,63})$`. Anything else turns bead intake off with a printed warning. A well-formed name the server does not have, such as a typo or a repository not yet enrolled, is never created: each scan skips that repository's intake, prints `bead intake skipped (Beads database '<name>' is not enrolled ...)` and records a `<repo>: .fleet.json beads database not enrolled` alert, until `.fleet.json` names the enrolled database or `beads-enroll` creates it. The same rule applies to the `beadsDatabase` that coordination sessions report (`controller/docs/coordination-api.md`). Write the database's exact spelling: Dolt may find `alephnought` for `AlephNought`, but Vapula compares names exactly, so a different spelling gets its own scanner stub directory (`server-<database>` under `BEADS_ROOT`), does not match `fleet_blocked_by` entries or coordination claim records written with the other spelling, and on a case-insensitive filesystem shares that spelling's stub, which the coordination API then refuses as not matching. Check, end to end on a throwaway bead: `bd create "Fleet smoke: add a comment to README" -p 3` on a laptop, then the next scan journal shows `claimed from the beads server`, then `bd show <id>` on the laptop shows assignee `fleet`, a "Fleet opened pull request" note, and after merge `closed` with the PR URL as reason. Then label a second bead `tier:local-small` with an impossible task, wait for give-up, and confirm the `fleet:failed` and `human` labels and the note.

While the smoke bead runs, check the watchdog keeps its claim alive. `journalctl --user -u agent-fleet-watchdog -n 20` on devhost shows the watchdog runs succeeding, the fleet ops issue (`vapula-bot/agent-fleet-ops`) names no "fleet no longer holds" or "not heartbeated" problem, and 10 minutes after the claim `bd reclaim --older-than 6m --id <id>` on the laptop reports nothing to reclaim.

By default the fleet takes every ready bead in the database. To hand off only some beads and keep working the rest yourself with run-beads, use `"beads": {"database": "<database>", "intake": "marked"}`. The fleet then claims only beads that carry one of these labels, or that sit under an open bead or epic that carries one:

- `fleet`: hand off, and let the fleet choose the tier.
- `agent:<id>`: hand off to that agent only. `bin/vapula agents` lists the ids.

- `team:<name>`: hand off to a standing team. The team's roster is kept in the database's key-value store, for example `bd kv set team.reporting '{"lead":"nova","builders":["forge","vector"],"piece_reviewer":"clio","final_reviewer":"nova","max_parallel":2}'`. Each scan, the fleet gives the team's beads for one repository to a single Vapula team job, in epic mode. Beads that become ready while that job runs are sent to its lead to add to the plan. When the job merges, its beads are closed. If it fails or is stopped, they are handed back with `fleet:failed` and `human`. This needs the scanner's Vapula token, step 5 of "Deploying" in `controller/docs/job-api.md`.

A bead labelled both `agent:<id>` and `team:<name>` is handed to a human rather than guessed at.

A misspelled key or value under `beads` turns intake off for the repo, and the scan journal says why. It never falls back to taking every bead.

Two behaviours to expect. If a bead's tier is blocked (for example frontier over its usage gate), the scanner claims it and releases it again on every scan while it stays blocked; that is normal, not a stuck claim. To retry a bead the fleet gave up on, remove its `human` and `fleet:failed` labels (and reopen it if it is closed).

### Step 7 (owner): backups

`ssh yalt@192.168.1.154 'systemctl --user start beads-backup.service; journalctl --user -u beads-backup -n 20'` succeeds and `~/beads-backup/vap` exists.

Off-box copy: every database pushes to one Gitea repo, `yalt/beads-backup`, each under its own ref, `refs/dolt/<db>` (so `refs/dolt/ail`, `refs/dolt/vap`). The nightly script adds the `gitea` remote itself when a database has none: `CALL dolt_remote('add','gitea','git@gitea.example:yalt/beads-backup.git','--ref','refs/dolt/<db>')`, then pushes `main`. Override the URL with `BEADS_BACKUP_GIT_URL`; set it to empty to skip the off-box push. The Gitea repo needs an initial commit before Dolt can push refs to it; it has one now.

Restore from the off-box copy:

```bash
dolt clone --ref refs/dolt/<db> git@gitea.example:yalt/beads-backup.git <db>
```

A failed add or push makes the unit exit nonzero but the remaining databases still run.

### Step 8

`bd close vap-y6j.6 --reason "<merge commit or PR URL>"` once Steps 1 to 7 pass.

## Links

- Repo: <https://github.com/gastownhall/beads>
- Docs: <https://beads.gascity.com/>
- Dolt: <https://github.com/dolthub/dolt>
