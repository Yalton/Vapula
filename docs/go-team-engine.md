# Go team engine (CIT-61 · vap-dqju.12.1)

**Proposal:** `teams.Engine` owns the team thread and decides what can run.
The scheduler owns workers, leases and Git. A piece is one resumable job;
its PR is not the team's result. Only the engine may complete the thread.

Legacy baseline: [Team jobs](runbook.md#team-jobs) and the
[baseline check](go-team-engine-legacy-baseline.md). The deleted
`team_engine.py` could not be retrieved from the reviewing job's environment,
so the comparison against the Python source is still **pending**: that document
covers only the documented legacy behavior so far. Retrieve the Python source
and complete the transition and recovery comparison before any build bead under
`vap-dqju.12` starts implementation; owner rulings are reserved for deciding
which differences to keep, not for skipping the source comparison. Preparing
and filing the beads on the documented baseline may proceed. That document also
records the resolution of the runbook's reviewer-failure conflict: the runbook
no longer describes approving after reviewer failure. A verdict is required, as
the Go PR gate does; an exhausted or invalid reviewer sticks the piece and
wakes the lead.

## Stages and recovery

1. **Lead.** On creation, message, merge, stuck piece or review result,
   coalesce wakeups into one lead work item per thread revision. Give it
   `.fleet-lead-state.json` (request, roster, repos, graph, feedback and limits).
   Like `stage_walk.go`, use scheduler startup and agent execution but judge
   `.fleet-lead.json` instead of verifying or publishing. Validate the whole
   batch, including repo and builder membership, unique IDs, acyclic dependencies
   and limits. Apply additions, cancellations and reassignments atomically with
   queue changes; reject stale revisions. Return errors to the lead. Park in
   `needs-you` on exhausted budgets or no possible progress.
2. **Build.** Extend `teams.Engine.EnqueuePieces`: retain `team:<thread>:<piece>`
   work IDs and translate dependency IDs to those keys. Claim only after
   prerequisites merge, within `max_parallel`, agent slots, usage and resource
   locks. Use `GitPipelineExecutor.ExecuteWorkItem` and `stage_start`, `stage_agent`,
   `stage_check` for checkout, runtime, build and verify/repair. Require a
   non-default integration base (configured branch or `integration`); extend
   `switchToIntegrationBranch` since `itemBaseBranch` is direct-only.
3. **Piece review.** Insert a resumable gate before `stage_publish` pushes.
   Review the verified candidate in isolation against the piece's acceptance
   criteria. Reuse `stage_review` reviewer runtime, grants and checkout restoration;
   parse the team `.fleet-review.json` separately. Prefer a different model.
   `changes` returns notes to the builder for repair, verify and another review;
   exhaustion or repeated invalid output sticks the piece and wakes the lead.
   Bind approval to the candidate tree and base; invalidate on edits or rebase.
4. **Publish a piece.** Reuse `stage_publish` guards, squash, push, PR and smoke,
   `stage_ci` repairs and `stage_merge` CI, authority and merge checks. The
   existing post-CI PR review is `publication`, distinct from piece acceptance.
   Route repair and rebase pushes through the candidate gate too. Persist the
   PR before waiting; reconcile an already merged PR on restart. Allow one
   conflict retry. A handoff (`done` + `pr_opened`) must stay blocked in the
   team queue until merge confirmation, or `allDone` would release dependents.
5. **Final review and team publish.** Once the requested scope has settled,
   run the final reviewer like the lead over read-only integration snapshots
   across repos. Record `.fleet-final-review.json` for an epic or the whole job.
   `gaps` wakes the lead; `approve` applies only to that scope's plan revision
   and head SHAs. Require current epic approvals in epic mode and current final
   approval for lead `done`. For each ahead repo open or update the integration
   → default PR by head/base, retry missing links after restart, and report all
   links on completion. Only the owner merges these PRs.

Keep `git_pipeline.go` stage dispatch, `job.json` reattachment and cleanup.
Route team start, progress and `finish` writes to the piece or role result
instead of overwriting the parent via `updateThread`. Key presence and event
IDs by work item and run; tag events with role and piece. Commit each outcome
and its next wakeup once, guarded by the active run ID and revision. Retry or
team change resets stall counters, not history.

## Storage and UI contract

Keep the roster, repos, phase, revision, stall counters and publication links on
`vap_threads`. Add the following thread-owned tables in `store/schema.go`;
delete with the thread. Replace `server.buildTeamUI`'s inferred defaults with
a consistent snapshot. Field names below match
[`api.ts`](../controller/vapula-ui/src/api.ts); arrays default to `[]`.

| Type / source | Fields and origin |
|---|---|
| Piece · `vap_team_pieces` keyed by thread and piece | `id`, `repo`, `title`, `description`, `acceptance`, `depends_on` (local IDs), optional `epic_id` from the accepted plan; `builder` from its latest assignment. |
| Piece · transitions | `state` from the engine (`pending`, `building`, `reviewing`, `publishing`, `awaiting-ci`, `merged`, `stuck`, `cancelled`; retain legacy `done`); `state_changed_at` from transition time, `note` from outcome or reassignment. |
| Piece · execution | `branch` from saved job state, `pr_number` and `pr_url` from the forge (`null` and `""` before opening), `review_rounds` and `rebases` from persisted piece review and conflict counters. |
| Piece · attempt history | `builder_agent` from latest started builder, `""` if absent. `review_attempts` lists started piece reviews in attempt ID order: `event_seq` is the thread event high-water mark captured just before that run's events; `agent` is its actual reviewer. |
| Review · `vap_team_reviews` | Unique by thread, `kind`, `piece_id`, `round`. Scope supplies `kind` and `piece_id`: piece ID for `piece` or `publication`, epic ID for `epic`, `""` for `final`. Allocate `round` monotonically per scope; return in insertion order. |
| Review · result | `agent`, `model` from linked attempt; `verdict`, `notes`, optional `risk` and `risk_reasons` from validated verdict (map PR findings to notes). Save reviewed revision and SHAs for freshness. |
| Epic · `vap_team_epics` keyed by thread and epic | `epic_id`, `title`, `description`, `acceptance`, `ordinal` from accepted plan and order; `state` from scope progress; `approved` from latest matching, still-current epic verdict. |
| TeamAttempt · extend `vap_attempts` (vap-dqju.11) | Add `role` (`lead`, `builder`, `piece-review`, `final-review`), `piece_id` (`""` for job-wide runs) and event boundary. Use piece-review for publication and final-review for epic. `agent`, `provider`, `model` from resolved runtime, `status` from attempt lifecycle, `created_at` from `started_at`. |

Keep non-team attempt defaults empty. Record each role invocation, including
reviewer swaps, separately; checkpoint its attempt ID for resume. A failed
attempt stays visible without fabricating a review.

## Build beads for parent `vap-dqju.12`

Proposed filing order (paths relative to `go/internal` unless noted). Each
row gives the child title, files and acceptance tests.

| Child | Files | Tests |
|---|---|---|
| Persist team graph and attempts | `store/{schema,teams,attempts}.go`, repo `.arch/registry.yaml` | `store/teams_test.go`: migrate old DB, isolate identical piece IDs, rollback batch, replay attempt. |
| Schedule lead and DAG | `teams/engine.go`, `store/workitems.go`, `scheduler/stage_team.go` | `teams/teams_test.go`: reject cycles atomically, deduplicate wakeups, reassign and cancel; `store/workitems_test.go`: concurrent cap and dependency claims. |
| Run builders on integration | `scheduler/{git_pipeline,stage_start,stage_agent,stage_check,attempts,job_state}.go` | `scheduler/team_test.go`: parallel siblings keep separate events, restart mid-verify, refuse default base. |
| Gate pieces and publish PRs | `scheduler/stage_{review,publish,ci,merge}.go` | `scheduler/team_review_test.go`: swap, changes, repair, stale approval, conflict limit, owner handoff and merge replay. |
| Review epics and publish team result | `teams/{engine,final}.go`, `scheduler/stage_team.go` | `teams/final_test.go`: gaps, stale heads, premature done, retry second repo without duplicate PR or default merge. |
| Serve team detail and controls | `server/feature_routes.go`, `store/thread_controls.go` | `server/team_test.go`: full four-type JSON, empty history, retry and stop; run UI `team.spec.ts` and `team-graph.spec.ts` against a live job. |
