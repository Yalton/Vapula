# Shared beads server: one pool for every machine and the fleet — design

Date: 2026-10-06
Status: approved in conversation, awaiting written-spec review
Bead: vap-y6j.6 (epic vap-y6j)

## Purpose

Beads are filed on more than one workstation (the laptop and the main computer)
and worked both locally, by `run-beads`, and by the fleet on devhost. Today each
machine has its own embedded Dolt database with no remote, the fleet keeps
separate per-repo memory databases, and nothing moves between them.

Three outcomes are wanted:

1. **Laptop and desktop beads become fleet work.** Every ready bead in an
   enrolled repo is a candidate for the fleet, competing with local
   `run-beads` sessions for the same pool.
2. **Shared memories.** `bd remember` on any machine reaches fleet worker
   prompts, and what the fleet learns flows back.
3. **Fleet progress is visible locally.** `bd list` on any machine shows what
   the fleet has claimed, opened a PR for, finished, or given up on.

## Decisions

- **One Dolt SQL server on devhost** holds every enrolled repo's beads. Every
  machine and the scanner connect to it in bd's external-server mode. There is
  no replication and no sync loop; claims are atomic because there is one
  database.
- **Always-online is accepted.** Every machine that uses beads can reach devhost
  (LAN or VPN). When devhost is down, bd fails everywhere; no offline fallback.
- **Intake is every ready bead** in an enrolled repo, not an opt-in label. The
  fleet and `run-beads` race through atomic claims.
- **Rejected:** per-machine copies synced through Gitea `refs/dolt/data` (claims
  race between syncs, and offline is not needed), and turning beads into Gitea
  issues for the existing scanner (beads must never be synced into remote
  trackers).
- **Out of scope:** Messenger threads for bead-sourced work, cross-repo blocking
  rules (vap-y6j.7), and the Messenger bd mirror, which keeps its own workspace.

## 1. Server and enrollment

### Server

- `dolt sql-server` runs on devhost as a systemd unit, `beads-dolt.service`, with
  its data under `~/beads-server`.
- It listens on `192.168.1.154:3307` (LAN address only) for SQL, and on port
  50051 for the Dolt remotes API, used only for migration (section 4).
- One SQL user, `beads`, with a password. No TLS; LAN only.
- One database per repo, named after the repo's bead prefix (for example `vap`
  for LocalAIDevStack).

### Machines

- Each machine stores the password in `~/.config/beads/credentials`:

  ```ini
  [192.168.1.154:3307]
  password = <secret>
  ```

  bd reads this file itself (password resolution: `BEADS_DOLT_PASSWORD`, then
  the credentials file).
- A clone is enrolled once with a small script, `beads-enroll <prefix>`, which
  runs:

  ```sh
  bd init --server --external --server-host 192.168.1.154 \
    --server-port 3307 --server-user beads --database <prefix>
  ```

  and then `bd dolt test` to prove the connection.

### Fleet enrollment

- A repo opts into fleet bead intake through its `.fleet.json`:

  ```json
  { "beads": { "database": "vap" } }
  ```

  The scanner already loads `.fleet.json` through `fleet/project.py`; the new
  key is validated there (a string matching `^[a-z][a-z0-9_-]*$`, otherwise
  ignored with a logged warning).
- For each enrolled repo, the scanner keeps a server-mode `.beads` stub at the
  path it already uses for memories, `BEADS_ROOT/<owner>-<repo>`
  (`agent-fleet-scan.py`, `BEADS_ROOT`). The stub is created on first use with
  the same `bd init --server --external ...` command.

### Security

- Fleet worker containers never receive the password: it lives only in the
  scanner's credentials file on the host, which is not mounted into workers.
- `deploy.sh` installs a `DOCKER-USER` iptables rule dropping traffic from the
  `fleet-workers` network to port 3307 and 50051, so a worker cannot reach the
  server even without a password.

## 2. Scanner intake

### Claiming

- Each scan cycle, after Gitea-issue intake, for each repo with
  `beads.database` set, the scanner runs
  `bd ready --claim --assignee fleet --json` against that repo's stub, one
  claim at a time, while the cycle's spawn budget (`MAX_SPAWN_PER_CYCLE`) and
  worker capacity allow.
- Gitea-issue intake is unchanged and keeps priority within a cycle.
- Beads labelled `fleet:failed`, or flagged with `bd human`, are skipped (they
  are left out of the ready query).

### Tier choice

In order:

1. A `tier:<name>` label, when `<name>` is in the project's ladder.
2. `size:l` starts at the top of the project's ladder.
3. Otherwise the bottom of the ladder.

### Agent pins (vap-nwzg.2, 2026-10-16)

A bead can name the agent that must work it, so the owner can say "give this
to Forge" instead of leaving the choice to the ladder.

- **Marker.** A label `agent:<id>`, where `<id>` is the fleet settings agent
  id (the id `vapula agents` and the `list_agents` MCP tool show). It is a label
  rather than metadata so that `bd show`, `bd list -l` and server-side filters
  can see it.
- **Epics.** A bead without its own pin takes the pin of its nearest ancestor
  (`fleet.server_beads.pinned_agent`, following `parent` up to 8 levels). The
  bead's own label wins. Epics are still never claimed. Each ready child is
  claimed and run on its own, in the order bd's dependencies allow.
- **Intake.** A pinned bead skips the tier choice above. It is queued on the
  agent's tier: `local` for a local agent, otherwise `frontier`. The mirror
  carries both `tier:<tier>` and `agent:<id>`. The ladder and `size:l` do not
  apply, and neither does the project's ladder.
- **The agent.** Every launch of the mirror (normal run, CI repair, conflict
  repair, retained-candidate repair) runs on the pinned agent's engine, never
  on the tier's default ticket agent. The pinned agent does not need the
  `tickets` mode. A pin to an auto agent resolves claude or codex through the
  usage gate as usual. A pin to a claude or codex agent waits for that provider
  only.
- **Unknown or archived agent.** At intake, the server bead gets a note and
  `fleet:failed` plus `human`, and the claim is handed back. It never runs on
  another agent in the pinned agent's place. If the agent is archived after
  intake, the queued mirror keeps its claim and waits visibly
  (`agent_wait_reason`, a note and an alert), the same way an unpinned ticket
  waits for its ticket agent.
- **At capacity.** A pinned bead is queued even when its agent's provider has
  no usage left. The claim is held, and dispatch excludes `agent:<id>` for every
  claude or codex agent whose provider is out of usage, so the mirror waits
  without blocking other work.
- **Lookup failures.** If the pin cannot be read (bd fails on the bead or a
  parent, or the chain is deeper than 8), the claim is handed back for a later
  scan. It is never queued as unpinned.
- **Stuck mirrors keep the pin.** Every stuck path keeps the `agent:<id>` label,
  so when a human removes `agent-stuck` the bead resumes on the same agent.
- **No escalation.** A pinned bead that fails `MAX_ATTEMPTS_PER_TIER` times
  is marked stuck for a human ("failed N times at pinned agent `<id>`"). It is
  never promoted to another tier's agent.
- **Known gap.** Dispatch still leaves a tier unclaimed when no default ticket
  agent takes it (`tiers_without_agent`). In that case a bead pinned to an
  agent on that tier also waits, until some agent takes that tier's tickets.

### Marked-only intake (vap-nwzg.3, 2026-10-16)

`.fleet.json` `beads.intake` chooses which ready beads the scanner claims:

- `"all"` (the default) claims every ready bead, as before.
- `"marked"` claims only handed-off beads: those labelled `fleet`,
  `agent:<id>` or `team:<name>` (matched with `MARK_REGEX`
  `^(fleet|agent:.+|team:.+)$`, so a lookalike
  such as `fleetish` does not count), and the ready descendants of an open bead
  so labelled. bd copies a parent's labels to children filed later. A child
  filed before its epic was marked has no label of its own, so it is claimed
  through the epic: `ready --claim --parent <marked id>`.

Every attempt is still one atomic `bd ready --claim`. The scanner first tries the
label filter, then each marked open parent in turn. Validation is strict: an
unknown key under `beads`, or an `intake` other than `all` or `marked`, turns
intake off with a journal line. It never falls back to `all`, because a typo
must not hand the fleet beads the owner meant to keep. `team:<name>` became a
mark with team handoff (vap-nwzg.6, `2026-10-16-team-handoff-design.md`): a
team bead goes to a Messenger team job, never to a single-agent run.

### Worker task

- The task text is the bead's title, description, acceptance criteria and
  design notes, rendered the same way an issue body is today, plus the
  repository memories (section 3).
- The branch is `bead/<bead-id>`. The PR body starts with `Bead: <bead-id>`.

### Status flow

| Event | Scanner action on the bead |
|---|---|
| Claimed | `in_progress`, assignee `fleet` (done by `--claim`) |
| PR opened | note with the PR URL; stays `in_progress` |
| PR merged | `bd close <id> --reason "<PR URL>"`, then memory write-back (section 3) |
| Run failed, ladder not exhausted | note with the failure; re-run at the next tier, as for issues today |
| Ladder exhausted | unclaim, add label `fleet:failed`, note with the last failure, `bd human <id>` |
| PR closed without merge | same as ladder exhausted |

Merge detection reuses the scanner's existing PR tracking (`fleet/merge.py`); a
bead-sourced run records its bead id and database alongside the PR.

### Blockers in another database

A bd dependency cannot cross databases, so a bead names foreign blockers in
metadata, each as `<database>/<bead-id>` (the server database, which need not
match the id prefix):

```bash
bd update vap-5 --set-metadata fleet_blocked_by=wel/wel-3,cat/cat-9
```

- When the scanner claims a bead whose blockers are not all closed, it parks
  it: a note naming the open blockers, the label `fleet:waiting`, and the
  claim handed back. `fleet:waiting` is excluded from the ready query, so a
  parked bead never starves the rest of its repo.
- Every intake starts with a wake pass: a `fleet:waiting` bead whose blockers
  have all closed loses the label and is claimable in the same scan.
- Only databases some project enrolls are queried. A blocker anywhere else,
  or one that does not exist, counts as open; the bead stays parked and its
  note says so.
- A malformed `fleet_blocked_by`, or a cycle of beads waiting on each other,
  gets the `human` label and a note instead. Fix the metadata or break the
  cycle, then remove `human`.
- To unpark by hand, clear the blockers and drop the label:
  `bd update <id> --set-metadata fleet_blocked_by= --remove-label fleet:waiting`.
  Removing only the label gets the bead parked again on its next claim.
- A blocker reopened after its dependent was woken does not stop work already
  running, as with native bd blocking.
- The wake pass, like every other query, walks only enrolled databases. A
  bead parked in a database that is later un-enrolled, or whose project's
  `beads.database` changes, keeps `fleet:waiting` with no further note, and no
  scan reports it. Before un-enrolling a database, list its parked beads with
  `bd list --label fleet:waiting` and unpark them by hand.

### Coexistence with run-beads

`run-beads` on any machine claims through the same server, so a bead is never
worked by both. Nothing in run-beads changes beyond enrolling its clones.

## 3. Memories

### Reading

`repository_memories(repo)` keeps running `bd memories` with a 2000-character
cap, but against the server-backed stub, so it returns the repo's shared
memories. Repos not enrolled keep their current embedded memory directory.

### Write-back

- The worker prompt asks for an optional `## Learned` section in the final
  report: at most 3 lines, each a durable fact about the repository.
- Only after the PR merges, the scanner parses that section and writes each
  line with `bd remember --key fleet-<bead-id>-<n> "<line>"`. Lines over 300
  characters are dropped.
- The `fleet-` key prefix keeps them reviewable (`bd memories fleet`) and
  removable (`bd forget`).
- Failed or unmerged runs write nothing.

## 4. Migration, failure handling, backups

### Migration (per repo)

1. On the machine holding the authoritative copy:
   `bd dolt remote add devhost http://192.168.1.154:50051/<prefix>` and
   `bd dolt push devhost`, preserving history.
2. Fallback when the push fails: export to JSONL and create the server database
   with `bd init --server --external ... --from-jsonl`.
3. On every other machine with a copy of the same repo, run
   `beads-migrate --compare <prefix>`. It lists bead ids and memory keys present
   locally but not on the server, and imports only the ones the user selects.
   `--dry-run` prints the plan without writing.
4. Re-enroll the clone with `beads-enroll <prefix>`. The old embedded
   `.beads/dolt` directory is renamed, not deleted, until the user removes it.

### Failure handling

- **Server unreachable from the scanner:** log once per cycle, skip bead intake
  and bead status updates for that cycle (they retry next cycle, since the
  scanner derives them from PR state), keep Gitea intake running.
- **Server unreachable from a workstation:** bd fails with its connection
  error. Accepted.
- **Dead fleet worker:** existing recovery (`fleet/recovery.py`) handles the run;
  the bead's claim is released by the same path as a failed run. `bd reclaim`
  covers abandoned claims from any client.

### Backups

- A nightly systemd timer, `beads-backup.timer`, runs `dolt backup sync` for
  each database to `~/beads-backup` on devhost.
- The same job pushes each database to a Gitea Dolt remote
  (`refs/dolt/data` on a private `yalt/beads-backup` repo) as an off-box copy.

## Testing

- **Unit (fake bd):** `.fleet.json` validation of `beads.database`; tier choice
  from labels; task rendering; every row of the status-flow table; `## Learned`
  parsing and the merge-only write rule; server-unreachable cycle behaviour.
- **Integration (real bd and Dolt):** start `dolt sql-server` in a temporary
  directory, enroll two stubs against it, and prove that two concurrent
  `bd ready --claim` calls never claim the same bead, and that a memory written
  through one stub is read through the other. Skipped when `dolt` is not
  installed.
- **Migration:** `beads-migrate --compare --dry-run` against two temporary
  embedded databases with overlapping and distinct beads.
- Run from `OpenHands/devhost`: `python3 -m unittest discover -p 'test_*.py'`.

## Revisions after verification

Checking against bd 1.3.0 while planning changed ten details of this design: the
flag for beads that need a person, how the fleet claims, the push and fallback
commands, the scanner stub path, how `## Learned` reaches the scanner, the
firewall chain, `run-beads` claiming, the bd version on devhost, and Dolt
auto-start. Each is listed with its evidence under "Deviations from the spec"
in `docs/superpowers/plans/2026-10-06-beads-server-sync.md`, which wins where
the two differ.
