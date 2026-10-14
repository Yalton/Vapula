# Fleet Messenger: team jobs with a lead, builders and reviewers — design

Date: 2026-10-07
Status: approved in conversation, awaiting written-spec review
Bead: `vap-y6j.8`
Replaces: the 2026-10-06 draft `fleet-lead-orchestration-design.md`
Builds on: `docs/superpowers/specs/2026-10-02-fleet-messenger-design.md`,
`docs/superpowers/specs/2026-10-02-messenger-new-repos-design.md`,
`docs/superpowers/specs/2026-10-03-messenger-beads-design.md`

## Purpose

A Messenger chat today is one agent working through a short serial list of
steps in one repository. Big jobs need more: work split into pieces that run
side by side, pieces in more than one repository, a review before anything
merges, and a way to see the whole job at once. OpenRig (`mvschwarz/openrig`)
gets this with a persistent team of role agents. We take the idea, not the
tool: OpenRig has no OpenCode support, bypasses the claim flow, and rewrites the
owner's agent configuration.

A **team job** is a new kind of Messenger conversation. The owner gives it a
task, the repositories it may change, and a team: a lead, a set of builders, a
piece reviewer and a final reviewer. The lead splits the task into pieces with
dependencies, the engine runs ready pieces in parallel, each piece is reviewed
and merged, and the whole job gets a final review against the request. The
conversation shows the pieces as a dependency graph.

Single-agent chats and Gitea-issue tickets are unchanged.

## Decisions

- **Team jobs sit beside single-agent chats.** A chat with Forge or Nova works as
  today. Team jobs are started from their own form and listed under their own
  sidebar entry.
- **The team is chosen per job, from a saved default.** Settings holds the
  default team; the new-job form shows it filled in and every slot can be
  changed for that job.
- **Each slot holds existing agents.** Lead, piece reviewer and final reviewer
  each hold one agent; builders hold a set. The lead gives each piece to the
  cheapest builder that can do it.
- **Two reviewers.** A piece reviewer checks every piece before its pull request
  opens; a final reviewer checks the finished job against the request. No model
  reviews its own work.
- **The lead is event-driven, not a long-running session.** It is a fresh agent
  run at each checkpoint, given the job's whole state, that writes a list of
  actions to a file. The engine validates and applies them. A crashed or
  invalid lead run costs one checkpoint, never the job's state.
- **Pieces run in parallel up to a per-job cap**, default 3, set on the form.
- **Pieces may only change the repositories listed on the job.** The lead may
  read any of the owner's repositories through the catalog, and asks the owner
  when it wants another one added.
- **The owner's model choices are honoured.** When a chosen agent is
  unavailable the job waits and says why; it never switches model silently.
- **Lead and reviewers never touch git or Gitea.** Only the engine pushes, opens
  pull requests and merges, exactly as for today's workers.

## The team

```json
{"lead": "nova", "builders": ["pip", "forge", "clio"],
 "piece_reviewer": "vector", "final_reviewer": "nova", "max_parallel": 3}
```

- Values are agent ids from fleet settings (`fleet/settings.py`). Every agent
  must exist, be active, and take direct tasks. `builders` holds 1 to 8 agents;
  `max_parallel` is 1 to 8 and never above the fleet's `max_direct_workers`.
- The default team is a new `team` section of the fleet settings file, edited
  in Settings. On a fresh install it is filled from the existing agents: the
  umbrella frontier agent as lead and final reviewer, every Local agent as a
  builder, and the first Local agent not on the most common builder model as
  piece reviewer.
- A job stores its own copy of the team when it starts, so editing the default
  never changes a running job.
- **Change team** on a running job replaces its copy. The new lead and
  reviewers take effect from the next run of each; a new builder set applies to
  pieces that have not started. A started piece keeps its builder.
- **Builder order.** The lead sees the builders sorted cheapest first by tier:
  `local-small`, then `local`, then frontier, keeping the owner's order within a
  tier. It is told to pick the cheapest builder that can do each piece and to
  move a stuck piece to a stronger one. There is no automatic escalation beyond
  the team.
- **Reviewer substitution.** If a piece's builder runs the same model as the
  piece reviewer, that piece is reviewed by another fleet agent: an
  unarchived local agent that takes direct tasks and runs a model no builder
  of the piece used. The review runs as that agent, and the piece's note
  names it. (The `messenger.json` `"review_models"` map this first used was
  removed on 2026-10-13: every model the fleet runs must be a visible agent.) Another model is preferred, not required: with none
  available, the builder's model reviews the piece and the thread says it was
  a same-model review. The final reviewer is not substituted: it reviews the
  whole job, not one builder's work.
- **Unavailable agent.** When `capacity.decide` returns no provider for a
  role's agent (frontier usage gate closed, local endpoint down), the job waits
  with the reason, as a direct chat waits today.
- **Agent removed mid-job.** A builder that is archived or deleted loses its
  unstarted pieces, which go to the lead at the next checkpoint for
  reassignment. A removed lead or reviewer puts the job in `needs-you` until the
  owner changes the team.

## Flow

### Job states

`queued` → `leading` ⇄ `running` → `final-review` → `leading` → `merged`.

- `leading`: a lead run is in progress.
- `running`: one or more pieces are in flight; the lead is idle until the next
  checkpoint.
- `final-review`: the final reviewer is running.
- `merged`: the lead declared `done` after an approving final review.
- `needs-you`: the job cannot progress without the owner (limits, removed
  role, or a stuck piece the lead left in place with nothing else to run).
  Retry, a new message, and Change team each resume it.
- `failed` as for direct chats.

### Checkpoints

The engine runs the lead when any of these happens, coalescing events that
arrive while a lead run is in progress into the next run:

1. The job arrives (first run).
2. A piece merges.
3. A piece becomes `stuck`.
4. A builder is removed, leaving unstarted pieces unassigned.
5. A final review finishes.
6. The owner posts a message or changes the team.
7. Repositories the lead asked to read have been checked out.

### The lead's workspace and input

The lead runs in the same isolated container setup as today's planner, with a
read-only checkout of each of the job's repositories at `integration` under
`.fleet-repos/<owner>__<name>/` (the main repository also at the workspace
root), plus a shallow checkout of each repository it asked to read with
`read_repos`. `FLEET_CATALOG_URL` is set, so it can search the owner's other
repositories.

The engine writes `.fleet-lead-state.json` at the workspace root:

```json
{
  "request": "the owner's original instruction",
  "messages": ["owner messages since the job began, oldest first"],
  "repos": ["owner/main", "owner/extra"],
  "builders": [{"agent": "pip", "name": "Pip", "tier": "local-small", "model": "..."}],
  "pieces": [{
    "id": "p1", "repo": "owner/main", "title": "...", "description": "...",
    "acceptance": "...", "builder": "forge", "depends_on": [],
    "state": "merged", "pr_url": "...", "review_notes": ["..."], "note": "..."
  }],
  "final_reviews": [{"verdict": "gaps", "gaps": ["..."]}],
  "checkpoint": "piece-merged:p1",
  "limits": {"pieces_left": 9, "lead_runs_left": 21, "final_reviews_left": 1}
}
```

The prompt tells the lead to read the state and the code, change no project
file, write `.fleet-lead.json`, and finish.

### Lead actions

`.fleet-lead.json`:

```json
{"actions": [
  {"say": "text for the conversation"},
  {"read_repos": ["owner/other"]},
  {"ask_repo": "owner/other", "why": "..."},
  {"add_pieces": [{"id": "p3", "repo": "owner/main", "title": "...",
                    "description": "...", "acceptance": "...",
                    "builder": "forge", "depends_on": ["p1"]}]},
  {"reassign": {"p2": "clio"}},
  {"cancel_pieces": ["p4"], "why": "..."},
  {"final_review": true},
  {"done": "summary for the owner"}
]}
```

The file is read with the planner's untrusted-file rules (regular file, no
symlinks, 1 MiB limit, removed after reading, control characters stripped).
Field limits follow the plan schema: title 80, description 2,000,
acceptance 1,000 characters. The whole batch is rejected, and the lead rerun
once with the reasons, when any of these hold:

- a piece id is reused, or `depends_on` names an unknown or cancelled piece;
- the dependencies form a cycle;
- a piece's repository is not one of the job's repositories;
- a builder is not in the job's team;
- `reassign` names a piece that has started, merged or been cancelled;
- adding the pieces exceeds the piece limit;
- `done` is given without an approving final review since the last merge.

`read_repos` takes repositories the catalog serves; it stops the batch at that
point, the engine checks them out read-only, and reruns the lead. `ask_repo`
posts a Lead message asking the owner to add the repository; the job form's
repository list is editable on a running job for that purpose (the same
**Change team** dialog). `cancel_pieces` may only cancel pieces that have not
merged; a running piece's worker is stopped and its branch deleted.

A batch with no actions while no piece is in flight and no final review is due
puts the job in `needs-you`.

### Pieces

A piece's states: `pending` → `building` → `reviewing` → `publishing` →
`awaiting-ci` → `merged`, or `stuck`, or `cancelled`.

1. **Ready:** a `pending` piece is ready when every piece it depends on has
   merged. Ready pieces start in creation order while the job's
   `max_parallel`, the fleet's `max_direct_workers` and the builder's capacity
   allow.
2. **Build:** a fresh worker of the piece's builder agent on a checkout of the
   piece's repository at current `integration`, branch `team/<job>-<piece>`.
   Prompt: the request in one line, the piece's description and acceptance,
   the titles and pull requests of merged pieces, and for a resumed attempt the
   reviewer's notes. Today's gates apply when it finishes: import, whitespace
   cleanup, generated-artifact check, isolated verifier, and `.fleet-bead.json`
   `done_already`.
3. **Review:** the piece reviewer gets the diff against the starting commit,
   the piece's acceptance, the request, and the lead's latest `say`. It runs in
   a disposable copy of the workspace; it may read and run commands, and
   anything it writes except its verdict file is discarded. The tamper check
   confirms the candidate commit did not move. It writes `.fleet-review.json`:
   `{"verdict": "approve" | "changes", "notes": ["..."]}`. A missing or invalid
   verdict counts as one failed review attempt and the reviewer is rerun once;
   a second failure approves with a conversation note that review was
   unavailable, so a broken reviewer never stalls the job.
4. **Changes:** the builder's session resumes (a fresh worker on the same
   branch if the session is gone) with the notes; back to step 2's gates.
   After 2 review rounds that end in `changes`, the piece is `stuck`.
5. **Publish:** push, open the pull request into the repository's
   `integration` branch, wait for CI and merge, as for direct chats. A pull
   request that conflicts because another piece merged first gets one rebase
   attempt by the builder (reviewed again); a second conflict makes the piece
   `stuck`. The merge names the head whose checks were read, so a push in
   between makes Gitea refuse it and the next tick checks the new head.

   A repository with no CI workflow (no `.yml` or `.yaml` file anywhere under
   `.gitea/workflows` or `.github/workflows`, subdirectories included as Gitea
   lists them recursively, on its integration branch or in the pull request
   head), such as one the New team job dialog just created, reports no checks.
   For it the controller posts its own `fleet/verify` commit status on the
   head. It posts `success` when the head is the commit whose tree its
   verify_command passed in step 2; the publish step pushes that exact SHA.
   Any other head changed outside the fleet (a person's push or Update
   branch): it gets `failure`, the piece note says the branch changed outside
   the fleet and was not verified, and the job goes to `needs-you`; a retry
   closes the pull request and rebuilds the piece from `integration`. It posts
   nothing where real CI exists or has reported, a refused post is retried
   after five minutes, and the piece's builder timeline shows one notice per
   head. A repository with a workflow file that runs nothing for the commit
   (Actions disabled, dispatch-only, a paths filter) still sticks after 30
   minutes, with a note saying so.

   Limitations: CI that reports by webhook from outside Gitea Actions (Jenkins
   and the like) is not detected, so if it has not reported yet the fleet may
   post `fleet/verify` first and merge; only a red or pending status from it that arrives before the merge blocks it. The
   no-CI answer for the integration branch is cached for up to ten minutes, so
   a workflow someone adds to that branch outside the fleet is seen only after
   that (a piece merge clears the cache at once).
6. **Failure:** a builder attempt that fails the gates gets today's one
   automatic retry, then the piece is `stuck`.

A `stuck` piece triggers a checkpoint. The lead may reassign it, cancel it,
replace it with smaller pieces, or leave it; pieces that depend on it stay
`pending` until the lead cancels or replaces them.

### Final review

Runs when every non-cancelled piece has merged and nothing is pending, or when
the lead asks with `final_review`. The final reviewer gets the request, the
owner's messages, the piece list with merged pull requests, and a checkout of
each of the job's repositories at current `integration` with the job's
combined diff per repository. It writes `.fleet-final-review.json`:
`{"verdict": "approve" | "gaps", "gaps": ["..."]}`. The verdict goes to the
next lead checkpoint, where the lead adds fix-up pieces or declares `done`.

## Limits

| Limit | Value | When reached |
|-------|-------|--------------|
| Pieces per job, all rounds | 12 | further `add_pieces` rejected; lead told |
| Pieces running per job | `max_parallel` (default 3) | others wait |
| Lead runs per job | 25 | `needs-you` |
| Invalid lead batches in a row | 2 | `needs-you` |
| Review rounds per piece | 2 | piece `stuck` |
| Final-review rounds | 2 | `needs-you`, listing the remaining gaps |
| Frontier lead or final-review run | 200,000 tokens of broker grant | the run ends; counts as an invalid batch or failed review |

Values live in `messenger.json` under `team` with these defaults.

## UI

- **Sidebar:** a **Team** entry under the agents, with its own conversation
  list. Its **+** button opens the new-job form.
- **New-job form:** task; main repository (existing or new, as for direct
  chats); extra repositories; team as role rows (Lead, Piece reviewer and Final
  reviewer as agent dropdowns; Builders as a row of agent chips toggled on and
  off, cheapest first); `max_parallel`; **Reset to default**; **Start job**.
- **Settings:** a **Default team** section with the same role rows.
- **Job conversation:**
  - header: job title, team chips, **Change team** (team and repositories),
    and **Stop** (from `vap-9ci`, stopping every running worker of the job);
  - a collapsible graph strip above the timeline: pieces laid out left to right
    by dependency depth, each node showing title, repository, builder avatar,
    state colour and pull-request link, with edges for dependencies; drawn in
    plain SVG (at most 12 nodes, no graph library); scrolls sideways on narrow
    screens;
  - clicking a node filters the timeline to that piece; a "p3 ✕" chip clears
    the filter;
  - timeline messages labelled by role and piece: "Lead · Nova",
    "Clio · p4", "Reviewer · Vector · p4", "Final review · Nova";
  - a `needs-you` banner with the reason and **Retry**.

## Interfaces

- **Fleet settings:** a `team` section with the default team; validated like
  the other sections; `GET`/`PUT` settings carry it.
- **Store:** threads gain kind `team` and columns `team_json`, `repos_json`,
  `lead_runs`, `invalid_batches`, `final_rounds`, `readable_repos_json`. New
  table `pieces (thread_id, piece_id, repo, title, description, acceptance,
  builder, depends_on_json, state, branch, starting_sha, commit_sha,
  pr_number, pr_url, review_rounds, rebases, note, created_seq)`; new table
  `reviews (thread_id, piece_id, kind ('piece'|'final'), round, agent, model,
  verdict, notes_json, created_at)`. Attempts gain `piece_id` and `role`
  (`lead`, `builder`, `reviewer`, `final-reviewer`). The existing `pulls`
  table keys pull requests by piece through `series`.
- **`messenger/team.py`:** team validation, default team, builder order,
  reviewer substitution.
- **`messenger/lead.py`:** `lead_state(thread) -> dict`,
  `read_actions(workspace) -> (actions, errors)`, `validate(actions, thread)`,
  `lead_prompt(...)`.
- **`messenger/review.py`:** `read_verdict(workspace, kind)`,
  `review_prompt(...)`, `final_review_prompt(...)`.
- **`messenger/pieces.py`:** readiness (`ready_pieces(thread)`), state
  transitions, cancellation, reassignment.
- **Engine:** `_on_leading`, `_on_piece_*` and `_on_final_review` handlers and
  checkpoint coalescing for `team` threads; the direct and ticket paths are
  untouched.
- **API:** `POST /api/threads` accepts `kind: "team"` with `repos`, `team` and
  `max_parallel`; thread JSON gains `team`, `repos`, `pieces` (`id, repo,
  title, builder, depends_on, state, pr_url, review_rounds`) and
  `final_reviews`; events and messages carry `role` and `piece_id`;
  `PUT /api/threads/<id>/team` changes a running job's team and repositories.
  The job API (`/api/jobs`) accepts the same team fields.
- **bd mirror (when enabled):** a parent bead per job, one child per piece,
  with `bd dep add` links matching `depends_on`. Cancelled pieces close with
  the reason.

## Migration

None. `team` is a new conversation kind; single-agent chats keep their serial
step path and ticket conversations their scanner path.

## Failure handling

- Lead run errors, times out, or writes an invalid batch: rerun once with the
  reasons; a second invalid batch in a row puts the job in `needs-you`.
- A role's agent unavailable: the job waits with the reason (see The team).
- Reviewer unavailable: see Pieces step 3.
- `bd` fails: the job waits with the reason; transient-error rules apply.
- Restart: pieces resume from their recorded state; a merged piece is never
  redone; a lead run in progress is rerun from the stored state.
- The orphan reaper treats lead and reviewer containers like any other
  `fleet-direct-*` worker.

## Testing

- **Unit:**
  - team validation and the default team; builder order; reviewer
    substitution;
  - lead state contents; action parsing and every rejection rule (cycle,
    unknown dependency, repository not on the job, builder not in the team,
    illegal reassign, piece limit, `done` without approval, hostile files);
  - readiness: dependencies, per-job cap, fleet cap, builder capacity;
  - piece flow: build, review approve, review changes, two-round `stuck`,
    reviewer failure degrading to approve-with-note, rebase then `stuck`;
  - Change team mid-job; builder, lead and reviewer removal mid-job;
  - checkpoint coalescing; `read_repos` rerun; `ask_repo`; cancellation of a
    running piece;
  - limits ending in `needs-you`; Retry, a message and Change team resuming it;
  - restart recovery at each piece state; the bd mirror's dependency links.
- **API:** the new thread kind, fields and routes; the job API's team fields.
- **UI (Playwright):** form defaults from Settings; builder chips; a 5-node
  dependency graph rendered in the strip; filtering the timeline by piece;
  Change team; the `needs-you` banner.
- **Live:** on the fleet test repositories, a job across
  `yalt/agent-integration-lab` and one extra repository with a dependency
  between them lands two reviewed pull requests in order, followed by an
  approving final review.

## Out of scope

- A team that keeps context across jobs (`vap-y6j.16`).
- Ticket conversations from Gitea issues using teams.
- Live agent-to-agent conversation; roles communicate only through the job
  state and the conversation.
- Leads that create new repositories other than the job's own main repository.
- Stopping and deleting conversations (`vap-9ci`, its own change; team jobs use
  its Stop).
