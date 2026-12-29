# Go team engine: legacy baseline check (CIT-60 leg 1)

The reviewer of pull request #874 (Vapula job `d-7fa6448f9759`) asked for the
design in [go-team-engine.md](go-team-engine.md) to be checked against the
legacy Python team engine before starting the build beads under `vap-dqju.12`:
retrieve the deleted `controller/vapula/team_engine.py` from a pre-deletion
revision, compare its transitions and recovery rules with the design, resolve
the runbook's conflicting descriptions of reviewer failure, and document
intentional differences. This file records the documented-baseline part of that
check; the source comparison is still **pending** and gates the build beads'
implementation (see below).

## The deleted source could not be retrieved from this environment

`controller/vapula/team_engine.py` was removed at the Python controller cutover
(`vap-gtqq`), before the single commit in this job's depth-1 shallow checkout
(`controller/vapula/` is absent from the tree). Fetching deeper history from
`origin` (`https://repo.billbert.co/agents/Vapula.git`) requires Forgejo
authentication that this sandboxed worker environment does not hold, so no
pre-deletion revision is reachable from here.

So **no statement below was verified against the Python source**: the legacy
side recorded here is only what the repository's own documentation and
contracts say about the deleted engine, and the comparison stays **pending**
until that gap closes. No build bead under `vap-dqju.12` may start
implementation before the source comparison is complete — preparing and filing
the beads on this documented baseline may proceed, but implementation waits.
Complete it from a full checkout or an environment with authenticated Forgejo
access by retrieving `controller/vapula/team_engine.py` (and its sibling
modules listed in [`controller.c4`](../architecture/controller.c4):
`pieces.py`, `lead.py`, `plan.py`, `review.py`, `team.py`,
`workflow_lifecycle.py`) from a revision before `vap-gtqq` and comparing their
transitions and recovery rules against `docs/go-team-engine.md`. Owner rulings
are reserved for deciding which differences to keep once the comparison is
done, not for skipping it. Claims that still need the Python source to verify
are marked **needs source**; choices over which differences Go should keep are
marked **owner decision**.

## What stands in for the source

- [`runbook.md`](runbook.md#team-jobs) "Team jobs" — the operator baseline the
  design itself names ("Legacy baseline").
- [`api.ts`](../controller/vapula-ui/src/api.ts) and
  [`timeline.ts`](../controller/vapula-ui/src/timeline.ts) — the UI contract the
  design's storage tables must match field-for-field: `PieceState`, `Piece`
  (including `review_attempts` and `state_changed_at`), `Review` (`kind`:
  `piece`/`publication`/`epic`/`final`), `Epic.approved`, `TeamAttempt`,
  role- and piece-tagged `CachedEvent`s, and `pieceOpen` (which treats `done`,
  `merged` and `cancelled` as closed).
- Today's Go tree: `internal/teams/engine.go` (the `EnqueuePieces` stub the
  design extends), `server.buildTeamUI` (the inferred defaults the design
  replaces; it already maps work-item state to piece states `building`, `done`
  and `stuck`), and `scheduler/stage_review.go` + `review_test.go` (the Go PR
  gate the design's verdict rule follows).
- [`design.md`](design.md) — the scanner's escalation ladder and failure
  handling, the fleet-wide precedent for what a repeated worker failure means,
  and the team `.fleet-evidence/tried-it.md` handoff to piece reviewers
  (`vap-faqc`).
- [`job-api.md`](../controller/docs/job-api.md) — the cutover note: the Python
  controller was removed at `vap-gtqq`; team jobs are not served by its bearer
  routes.

## Transitions

**Job states.** The runbook lists `queued`, `leading`, `running`,
`final-review`, `needs-you`, `merged`, and `failed` ("accepted by the store but
not set by the team engine today"). The UI (`ThreadView.tsx`, `TeamJobs.tsx`)
also handles `stopping`, `stopped` and `usage-wait`, and the design's final
build bead includes `retry and stop` (even though the runbook's Known gaps
still says there is no Stop). The design keeps the job's phase, revision,
stall counters and publication links on `vap_threads` and adds no new job
state: stage 1 parks in `needs-you` on exhausted budgets or no possible
progress. Whether that park covers every runbook needs-you trigger —
unavailable roles and the 30-minute error stall (see the recovery table below)
— stays unresolved. Whether the Go engine should ever set `failed`, and the
exact transitions into `stopping`/`stopped`/`usage-wait`, stay open (**needs
source** / owner decision).

**Piece states.** The design's piece transition list (`pending`, `building`,
`reviewing`, `publishing`, `awaiting-ci`, `merged`, `stuck`, `cancelled`, plus
"retain legacy `done`") matches the API contract, whose `PieceState` includes
`done`. The runbook's States paragraph did not mention `done` even though the
UI types it, `timeline.ts`'s `pieceOpen` excludes it alongside `merged` and
`cancelled`, and today's `buildTeamUI` emits it — but `buildTeamUI` takes every
done work item to `done` without checking merge status, so this establishes
only that the value must survive migration as a closed state. `done` is
therefore recorded as a retained compatibility value whose legacy semantics are
unverified; the design's stage 4 handoff rule (`done` + `pr_opened` stays
blocked until merge confirmation) is a separate queue guarantee, not evidence
for that meaning. The runbook now describes `done` that way. What made a legacy
piece enter or leave `done` exactly (**needs source**) should be pinned by the
"Persist team graph and attempts" bead's old-DB migration test rather than
guessed.

## Recovery rules, compared

| Event | Legacy, as documented (runbook unless noted) | Go design (go-team-engine.md) | Verdict |
|---|---|---|---|
| Builder run fails | retried once; a second failure sticks the piece (States) | stage 2 runs builders through `GitPipelineExecutor` with `stage_start/agent/check` (which owns verify repair and launch/infra requeue limits) | same shape; the exact builder failure retry count before sticking a piece is not stated in the design — **needs source** to confirm "once" before the builder bead fixes it |
| Piece reviewer run fails | another fleet agent may replace it; failing that, one fallback to the builder's own local agent unless the failed review already ran on its model (The team) | stage 3: reuse `stage_review` runtime and grants, "prefer a different model"; every invocation including swaps is recorded; exhaustion sticks the piece and wakes the lead | resolved rule agrees with the design; the legacy fallback-to-builder-agent order is not carried into the design text — keep it as a recorded swap or drop it deliberately when the reviewer bead is filed (**owner decision**) |
| Reviewer leaves no usable verdict | runbook conflicted (see below); verdict files "fail only for structural errors" with truncation rules (`vap-vu7x`) | stage 3: "repeated invalid output sticks the piece and wakes the lead"; approval bound to candidate tree and base | intentional difference D1/D2; `stage_review.go` gives one extra turn (`AfterTurn`) for an unusable verdict before failing, so whether piece review matches that single-retry limit and whether legacy truncated notes the same way are open (**needs source**) |
| Reviewer asks for changes | `changes` notes go back; `review_rounds` (default 2) before the piece sticks (Limits) | stage 3: "`changes` returns notes to the builder for repair, verify and another review"; exhaustion sticks and wakes the lead | same |
| PR merge conflict | close the PR, rebuild once on the new integration branch; a second conflict sticks (Pieces and pull requests) | stage 4: "allow one conflict retry"; repair and rebase pushes go through the candidate gate; `rebases` counter persisted | same count; the design additionally re-reviews after a rebase (D2) |
| Restart / crash mid-flight | merged pieces kept, workers reattached, an interrupted lead run is run again (Known gaps) | keep `job.json` reattachment and cleanup; reconcile an already-merged PR on restart; persist the PR before waiting; commit each outcome and its next wakeup once, guarded by the active run ID and revision; reject stale revisions | intentional difference D3: legacy's plain re-run had no documented exactly-once guard |
| Owner resume (message / Retry / Change team) | resets `lead_runs`, `invalid_batches`, `final_rounds` to zero; a removed builder's pending pieces get a note and wait for reassignment | "Retry or team change resets stall counters, not history"; stage 1 applies reassignments atomically with queue changes | **gap, unresolved:** the design specifies counter resets only for Retry and team change, while the runbook also resets them when a message resumes the job; only the "not history" half is confirmed by the persisted attempt/review records. Carry the message reset into the design or record dropping it deliberately |
| Lead batch (`.fleet-lead.json`) | validated whole and removed; actions `say`, `read_repos`, `ask_repo`, `add_pieces`, `reassign`, `cancel_pieces`, `final_review`, `done`; invalid batch refused whole with the reason back to the lead; `done` refused unless a final review approved after the last merge | stage 1: validate the whole batch (membership, unique IDs, acyclic dependencies, limits), apply additions, cancellations and reassignments atomically with queue changes, reject stale revisions, errors back to the lead; stage 5: current final approval bound to plan revision and head SHAs for `done` | same plus D3/D4 strengthening (atomicity, staleness, SHA binding); **gap, unresolved:** the design does not say whether `say`, `read_repos` and `ask_repo` carry over or are dropped |
| Piece sticks | the lead wakes on it and decides (reassign, cancel, add around it); a stuck piece has its open PR closed with the reason (triggers also include CI failed, no CI checks after 30 minutes, PR closed unmerged); the job parks in `needs-you` once nothing else can run (Reading a stuck piece) | stage 1: stuck pieces and review results wake the lead; park in `needs-you` on no possible progress; stage 4 reuses `stage_ci` and `stage_merge` | same wakeup/park shape; **gap, unresolved:** the design does not state whether sticking a piece closes its open PR with the reason or how CI failure, closed-unmerged PRs and the 30-minute no-CI timeout map to `stuck` |
| Final review | `.fleet-final-review.json` `approve`/`gaps`; too many gap rounds (`final_rounds`, default 2) parks the job in `needs-you`; at completion a per-repo integration → default PR is opened or reused, never merged by the fleet; Gitea failures retried every minute | stage 5: same artifacts and roles; `approve` applies only to that scope's plan revision and head SHAs; epic mode requires current epic approvals; missing PR links retried after restart; all links reported on completion; only the owner merges | D4 tightening (freshness binding, epic scoping) and post-restart link retry; **gap, unresolved:** the runbook retries failed integration → default PR creation every minute until it opens, while stage 5 specifies retrying missing links only after restart — without live retry, a transient forge failure with no restart could leave the job waiting indefinitely. Specify how Go retries failed PR creation while running and document any intentional difference from the one-minute rule |
| Lead or reviewer archived / deleted / cannot take direct tasks | job goes `needs-you` ("change the team to continue") | stage 1 validates repo and builder membership on every batch and parks when no progress is possible | **gap, unresolved:** batch validation checks repos and builders only, so it cannot catch an unavailable lead or reviewer while other pieces can still run; this does not establish the runbook's park-the-job outcome. Decide whether an unavailable role parks the job, and when that is detected, and write the rule into the design |
| Limits and budgets | `pieces`, `lead_runs`, `invalid_batches`, `review_rounds`, `final_rounds`, `worker_budget`, `final_review_budget` in `config.json`; the lead sees `pieces_left` and `lead_runs_left` (Limits / What the workers see) | stage 1 gives the lead "feedback and limits"; claims stay within `max_parallel`, agent slots, usage and resource locks | **gap, unresolved:** `max_parallel` and the slot/usage locks are concurrency controls only; they do not establish the runbook's stall counters (`lead_runs`, `invalid_batches`, `review_rounds`, `final_rounds`), the 30-minute error threshold or `worker_budget`/`final_review_budget`. No defaults carry over until the design says which of these limits and defaults apply |
| Workspaces and sweeps | `<job>-lead<n>`, `-build<n>`, `-review<n>`, `-final<n>` directories; hourly sweep of ended jobs older than 7 days (`engine.WORKSPACE_RETENTION`) | "Keep `git_pipeline.go` stage dispatch, `job.json` reattachment and cleanup"; events keyed by work item and run | same intent; the design replaces directory names with work-item keys (D6) |
| Beads mirror | each job gets an epic and each piece a child bead in Vapula's bd workspace, view-only (Beads mirror) | not mentioned | open item: port or drop when the beads are filed |

## The reviewer-failure conflict, resolved

The runbook described two different outcomes for the same event — a piece
reviewer failing twice in a round:

> States (before this check): "A builder or reviewer that fails once is retried
> once; a second failure sticks the piece. **If the piece reviewer fails twice
> in a round, the piece is approved without review and its note says so.**"

> The team (before this check): "...the retry falls back once to the builder's
> own local agent, unless the failed review already ran on its model; **a
> second failure waits for you**."

The design flagged exactly this ("the runbook describes both waiting and
approving after reviewer failure. This design requires a verdict, as the Go PR
gate does") and decided it: **a verdict is required.** No path approves a piece
without a recorded, valid review verdict. A reviewer that exhausts its retries
and fallbacks, or keeps writing verdicts the job cannot use, sticks the piece
with a note and wakes the lead; the job then parks in `needs-you` when nothing
else can run — so "waiting for you" survives only as that terminal park, never
as an approval.

The decision rests on more than the design's say-so:

- The Go PR gate this repository already runs does exactly this: a reviewer
  stopped by a provider failure (usage limit, refused model, expired sign-in,
  or an outage outlasting `frontier_retry_window`) reviews again on another
  allowed provider and then on local, an unusable verdict gets one extra turn
  to fix it, and "a reviewer that fails otherwise, or leaves no valid verdict,
  never counts as approval: the PR goes to the owner" (`stage_review.go`); its
  tests pin that "a verdict file the author planted, or none at all, is not an
  approval" (`review_test.go`).
- The fleet-wide failure philosophy escalates to a person instead of passing
  work through: two failed attempts move a bead up the tier ladder, and failing
  at the top "stops the bead and marks it `agent-stuck` for a person"
  (`design.md`, "Routing: escalation, not prediction").
- Nothing else in the repository corroborates approve-without-review: the rest
  of the runbook (needs-you cases, stuck-piece reasons, `review_rounds`) routes
  every reviewer problem to the lead or the owner, and no code in today's Go
  tree implements or references it.

Caveat, stated plainly: whether the deleted Python engine actually approved
without review **cannot be confirmed from this environment** (see above). What
can be said is that no other artifact here supports that sentence, that it contradicted the runbook's own adjacent text, and that the Go
engine will not carry it regardless. The runbook now states one rule in both
places, and the design's stage 3 ("exhaustion or repeated invalid output sticks
the piece and wakes the lead") is the behavior the build beads must implement
and test (`scheduler/team_review_test.go`: swap, changes, repair, stale
approval, conflict limit).

## Intentional differences to carry into the build

- **D1 — Verdict required.** A failed reviewer or a missing/invalid verdict is
  never an approval; exhaustion sticks the piece and wakes the lead. Legacy's
  documented approve-without-review path is dropped (see above).
- **D2 — Approvals are bound and re-earned.** A piece approval binds to the
  candidate tree and base and is invalidated by edits or a rebase; repair and
  rebase pushes pass the candidate gate again. The legacy runbook describes
  approve-then-push with no stated rebinding, and a conflict rebuild without a
  stated re-review; the PR gate precedent binds verdicts to the reviewed SHA
  with a nonce against planted files (`reviewState.SHA`, `Nonce`).
- **D3 — Exactly-once outcomes.** Each outcome and its next wakeup is committed
  once, guarded by the active run ID and revision; stale revisions are refused.
  Legacy recovery re-ran an interrupted lead run with no documented guard.
- **D4 — Approval freshness for completion.** Lead `done` needs a current final
  approval bound to that scope's plan revision and head SHAs; epic mode needs
  current epic approvals. This tightens the legacy "final review approved after
  the last merge" rule with revision and SHA binding.
- **D5 — Real storage replaces inferred UI.** `vap_team_pieces`,
  `vap_team_reviews`, `vap_team_epics` and the `vap_attempts` role/`piece_id`
  extension replace `buildTeamUI`'s synthesized values; team writes go to the
  piece or role result instead of overwriting the parent thread. The API
  contract is kept field-for-field (`api.ts` names), arrays default to `[]`, and
  the legacy `done` piece state is retained so old databases migrate.
- **D6 — Work-item keying.** Presence and event IDs are keyed by work item and
  run, tagged with role and piece; the UI already consumes role- and
  piece-tagged events, so this extends rather than breaks the contract. Legacy
  workspace directory names (`<job>-lead<n>` etc.) have no design counterpart.
- **D7 — Non-default integration base.** Pieces claim only against a configured
  branch or `integration`, never the repository's default branch; legacy simply
  cut piece branches from the per-repo integration branch, and the Go pipeline's
  direct-only `itemBaseBranch` needs extending (`switchToIntegrationBranch`).
- **D8 — Handoff blocking.** A `done` + `pr_opened` handoff stays blocked in
  the team queue until the merge is confirmed, so `allDone` cannot release
  dependents early. The runbook says nothing about this; it is a guarantee the
  unified scheduler's dependency semantics require (and legacy's "the scanner
  may get there first" merge race motivates).

## Open items for the beads and the owner

1. Exact legacy retry counts (including builder retries and the retry count for
   "repeated invalid output" in piece review), fallback order and the conditions
   for entering or leaving the `done` state in code (**needs source**: a
   pre-`vap-gtqq` revision of `team_engine.py` and its sibling modules).
2. Whether legacy re-reviewed a piece after a conflict rebuild (D2 assumes it
   should).
3. Whether the reviewer fallback-to-builder's-own-agent order is kept as a
   recorded swap in the Go engine or dropped deliberately.
4. Which limits and defaults apply to the Go engine: mapping of the runbook's
   "repeated errors for 30 minutes" stall and its Limits keys (`pieces`,
   `lead_runs`, `invalid_batches`, `review_rounds`, `final_rounds`,
   `worker_budget`, `final_review_budget`) to the design's stall counters, and
   retention of the `vap-vu7x` verdict truncation rules in the team parser.
5. Whether workspace naming/retention sweeps (`engine.WORKSPACE_RETENTION`) and
   the beads mirror carry over, or are replaced by the work-item storage.
6. Whether the job state `failed` remains store-only and never set, and how
   `stopping`, `stopped` and `usage-wait` (handled by the UI and tested in the
   controls bead) transition on team threads.
7. Whether a message that resumes a parked job resets the stall counters as the
   runbook says; the design specifies resets only for Retry and team change.
8. Whether an unavailable lead, piece reviewer or final reviewer (archived,
   deleted or unable to take direct tasks) parks the whole job in `needs-you`
   even while other pieces can still run, as the runbook describes; stage 1's
   batch validation checks only repo and builder membership.
9. Whether legacy lead actions `say`, `read_repos` and `ask_repo` carry over or
   are dropped, and whether sticking a piece closes its open PR with the reason
   (including CI failure, closed-unmerged PRs and the 30-minute no-CI timeout).
10. Live publication retry for final integration → default PR creation: the
    runbook retries failed Gitea PR creation every minute until it opens, while
    stage 5 specifies retrying missing links only after restart, leaving
    transient forge failures without a restart unspecified. Define how Go
    retries failed PR creation while running (e.g. periodic retry or a bounded
    publish retry window) and document any intentional difference from the
    one-minute rule.
