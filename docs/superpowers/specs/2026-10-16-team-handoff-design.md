# Team handoff from the beads server (vap-nwzg.6)

Date: 2026-10-16. Parent epic: vap-nwzg (one-command project handoff).

## Goal

The owner hands beads to a team of agents, not just one. A team is built on
the command line (`fleet-handoff --team reporting --lead nova --builder forge
--builder vector --reviewer clio`, vap-nwzg.4). The scanner gives the team
whatever it was handed, in one Messenger team job: whole epics, worked one
child at a time in dependency order, and loose beads, which the lead fits into
its plan as well as it can.

## Pieces that already exist

- Messenger team jobs (`POST /api/v1/jobs` with `kind: team`). They take a
  roster, `epic_mode`, a `standing_team_id` that carries context from one job
  to the next, and a `client_ref` for idempotent creation.
- The lead's `add_pieces` action can extend the plan of a running job. An owner
  or API message (`POST /api/v1/jobs/<id>/messages`) reaches the lead's inbox.
  A finished job (merged, failed, stopping, stopped) refuses messages, so later
  work needs a new job.
- Mirror beads with `source_bead` and `source_database` metadata. The watchdog
  heartbeats the server claim behind every open one.
- Marked-only intake (vap-nwzg.3) and agent pins (vap-nwzg.2), which already
  walk a bead's parents to find its mark.

## Design

### The mark and the roster

- The label `team:<name>` on a bead, or on its nearest ancestor, hands it to
  team `<name>`. `<name>` matches `^[a-z][a-z0-9-]{0,31}$`, the same pattern as
  Messenger's `standing_team_id`.
- The roster lives with the beads, in the key-value store of the repository's
  beads database: `bd kv set team.<name> '<json>'`. The JSON has the same shape
  as Messenger's team input: `lead`, `builders`, `piece_reviewer`,
  `final_reviewer` and `max_parallel`. `fleet-handoff` writes it. Anyone who can
  write the beads database can already label beads for the fleet, so the trust
  boundary does not change.
- `team:` joins `MARK_REGEX`, so marked-only intake takes team beads.
- A bead with both a `team:` mark and an `agent:` pin, after the nearest-wins
  walk, is a conflict. It is refused with `fleet:failed` and `human`, the same
  as an unknown agent.

### Intake

Intake claims beads as it does today. After the claim,
`server_beads.handoff_mark` walks up from the bead to find its mark.

- No team mark: the bead takes the existing single-agent path.
- Otherwise `queue_team_bead` makes a local team mirror for the bead and claims
  it at once, so it never reads as ready work.
  - The mirror's labels are `fleet:team` and `team:<name>`.
  - Its metadata holds `phase: team`, `source_bead`, `source_database`, `repo`,
    `team` and `bead_parent`. Once a job exists it also holds `messenger_job`.
  - Dispatch excludes `fleet:team`.
  - The watchdog keeps the server claim alive, because the mirror carries
    source metadata. The watchdog's stale-phase check ignores the `team` phase.
  - A team bead takes none of the scan's spawn budget, because no worker of the
    fleet runs it.

The roster is read when a job is created, not at intake, so a roster fixed
between scans is picked up.

When the claimed bead's parent epic is itself handed to the same team, intake
also claims the epic's other open children up front, blocked ones included
(`server_beads.claim_team_children`, vap-nwzg.6.4), once per epic per scan. The
lead then plans the whole epic in one job. A child is taken only when each of
its blockers is closed, taken in the same pass, or already held by the fleet.
A child waiting on open work outside the epic, and everything after it, waits
for an ordinary ready claim on a later scan. A child with its own `agent:` or
other `team:` mark, a parked one, or one someone else holds is left alone. Each
mirror records what it waits on among the epic's children (`bead_blocked_by`),
and the instruction tells the lead (`after vap-e.1, vap-e.2`). These mirrors
carry source metadata like any other, so the watchdog keeps their server
claims alive while they wait.

### The team job

Once per scan, after intake, the scanner groups open team mirrors by (repo,
team).

- **Mirrors without a job, and the team has no open job:** the scanner reads
  the roster. If it is missing or invalid, the beads are refused with a note,
  `fleet:failed` and `human`. Otherwise it creates one team job through the
  Messenger job API. The request carries:
  - `kind: team` and `epic_mode: true`;
  - the roster read from bd, and `standing_team_id: <name>`;
  - `client_ref: fleet-<database>-<name>-<hash>`, where the hash covers each
    bead's id and intake time. The scanner writes the ref into the batch's
    mirrors (`team_ref`) before it sends the request. If the answer is lost,
    the next scan resends the same batch with the same ref and finds the job it
    made, even if more beads arrived in the meantime. The same beads taken
    again after a failure get a new ref;
  - an instruction listing each bead (id, title, description, and its epic and
    dependencies). It tells the lead to plan the epics' children in dependency
    order and to fit the loose beads into that plan. Each bead's text is cut to
    fit Messenger's 20,000-character limit. If the batch still does not fit,
    it is cut, and the remaining beads join the job as a message on the next
    scan.

  It then writes the job id into each mirror's `messenger_job` and notes the
  job on each server bead. If Messenger refuses the job with a 4xx other than
  401 or 403, the beads are refused.
- **Mirrors without a job, and the team's job is still open:** the scanner
  posts one message to the lead listing the new beads and asking it to add them
  to the plan with `add_pieces`. It then writes the job id into those mirrors.
  If the job refuses the message with 409 (it finished in the meantime), a new
  job starts in the same scan. Any other refusal makes the beads wait. A
  `stalled` job counts as open, because a message restarts it.
- **Mirrors with a job:** the scanner reads `GET /api/v1/jobs/<id>`.
  - `merged`: close each mirror and its server bead, with the job's PR URLs in
    the reason.
  - `failed`, `stopped` or `stopping`, or a job Messenger no longer knows: note
    the reason on each server bead, hand back the claim with `fleet:failed` and
    `human`, and close the mirror. Flags on the mirror (`bead_closed`,
    `bead_released`) keep a retry from writing the server twice.
  - `stalled` or `needs-you`: the job is waiting on the owner. Each server
    bead gets one note per episode, with the reason and the job's link.
  - Any other state: nothing to do. A message posted after the lead's final
    review may be too late for that job. In that case the job still merges
    without those beads, and they are closed with it, so the owner is told in
    the note to reopen anything the PRs did not cover. Splitting the beads out
    into the next job when that happens is a follow-up, not part of this design.

### How the scanner reaches Messenger

- The scanner and Messenger both run on devhost. The scanner calls the job API
  at `http://127.0.0.1:8800` with its own API client token, created with
  `messenger.apitoken` and stored in `~/agent-fleet/messenger-token` (mode 600).
- The client's `contacts` list sets which agents a team may use. If the roster
  names an agent outside it, Messenger answers 4xx, and the beads are refused
  with Messenger's message in the note.
- If the token is missing, Messenger is unreachable, or Messenger refuses the
  scanner's own access (401 or 403), the mirrors keep their claims and wait.
  The scan journal says why each scan, and nothing is refused. Only a 404 for
  a known job counts as that job having failed.
- Only claimed (`in_progress`) team mirrors are advanced. A mirror whose claim
  failed after it was created is claimed again at the next intake.

### Known limits

- An epic child blocked by open work outside the epic still waits for that
  work, and then joins the team's open job as a message or starts the next job.
- A merged job closes every bead it held, including any the lead did not plan.
  The close note tells the owner to reopen a bead the PRs did not cover.

## Work split

1. `server_beads`: team marks, `MARK_REGEX`, the roster read from `bd kv`
   (validated by `fleet.settings` team rules), and the team/agent conflict
   check.
2. `fleet/messenger_client.py`: a small stdlib job API client (create a team
   job, read a job, post a message) with token and URL configuration. Tested
   against a served Messenger App.
3. Scanner: team mirrors at intake, the per-scan team job step, completion
   handling, and the dispatch exclusion. Also the token setup on devhost and
   the docs.

`fleet-handoff --team` (vap-nwzg.4) writes the roster and the labels.
