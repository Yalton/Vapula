# Fleet Messenger: a lead agent with reviewed pieces across repositories — design

Date: 2026-10-06
Status: approved in conversation, awaiting written-spec review
Bead: `vap-y6j.8`
Builds on: `docs/superpowers/specs/2026-10-02-fleet-messenger-design.md`,
`docs/superpowers/specs/2026-10-02-messenger-new-repos-design.md`,
`docs/superpowers/specs/2026-10-03-messenger-beads-design.md`

## Purpose

A direct task today runs as one session, or as a short serial list of beads in
one repository that lands as a single pull request. Big tasks need more: work
split across several repositories, pieces that run side by side, and a second
pair of eyes before anything merges. OpenRig (`mvschwarz/openrig`) gets this
with a persistent team of role agents. We take the idea, not the tool: OpenRig
has no OpenCode support, bypasses the claim flow, and rewrites the owner's
agent configuration.

The priorities, in order, are big tasks and quality. A standing team that keeps
context across tasks is wanted later and is out of scope here.

## Decisions

- **Every direct task goes through a lead.** The lead decides on its own
  whether and how to split. A lead that does not split produces one piece, which
  behaves like today's single-session task. The owner never approves a plan;
  steering stays optional, as everywhere in Messenger.
- **The lead is event-driven, not a long-running session.** It is a fresh agent
  run at each checkpoint, given the task's whole state, that writes a list of
  actions to a file. The engine validates and applies them. A crashed or
  invalid lead run costs one checkpoint, never the task's state.
- **Pieces replace the serial bead list.** A piece has a repository, a tier, and
  dependencies on other pieces of the same task. Each piece gets its own branch,
  pull request, verifier run, CI wait and merge into its repository's
  `integration` branch. Independent pieces run concurrently.
- **Pieces merge as they pass.** A piece merges when its review, the verifier
  and CI pass. A dependent piece starts only after everything it depends on has
  merged, from the merged result.
- **Every piece is reviewed before its pull request opens,** by a local reviewer
  on a different model from the piece's builder.
- **The whole task gets a final review** against the owner's original request
  once every piece has merged: frontier when the usage gate allows, otherwise a
  local reviewer on a model none of the builders used.
- **Roles are visible.** The lead's decisions and the reviewers' verdicts appear
  in the thread as messages from Lead and Reviewer; builders appear as today.
- **Lead and reviewers never touch git or Gitea.** Only the engine pushes,
  opens pull requests and merges, exactly as for today's workers.

## Roles and models

| Role | Runs | Model |
|------|------|-------|
| Lead | at each checkpoint | as today's planner: the contact's provider for a pinned contact; otherwise `capacity.decide` for the umbrella frontier contact, falling back to Local. Frontier runs get a broker grant of at most 200,000 tokens. |
| Builder | once per piece attempt | the piece's tier (below) |
| Piece reviewer | after each verified builder attempt | Local, paired against the builder's model |
| Final reviewer | once all pieces merged, or on request | frontier when `capacity.decide` for the umbrella frontier contact returns a provider (broker grant of at most 200,000 tokens), otherwise Local on an unused model |

**Piece tiers.** The lead picks each piece's tier from the tiers at or below the
contact's tier: a Local contact may use `local-small` and `local`; a frontier
contact may also use its own provider. A piece never escalates above its
contact's tier (direct tasks never escalate, as before). The existing
`local-small` to contact-tier step after a failure is kept.

**Reviewer pairing.** `messenger.json` gains
`"review_models": {"qwen3.6-35b-a3b": "gpt-oss-120b", "gpt-oss-120b": "qwen3.6-35b-a3b"}`,
mapping a builder model to its reviewer model. A builder model missing from the
map is reviewed by the first model in the map that differs from it. The final
reviewer on Local takes the first model in the map that no builder of the task
used, and otherwise the pairing for the most recent builder.

## Flow

### Thread states

`queued` → `leading` ⇄ `running` → `final-review` → `leading` → `merged`.

- `leading`: a lead run is in progress.
- `running`: one or more pieces are in flight; the lead is idle until the next
  checkpoint.
- `final-review`: the final reviewer is running.
- `merged`: the lead declared `done` after an approving final review.
- `needs-you`: the task cannot progress without the owner (limits below). It
  replaces `stalled` for lead threads; Retry and a new message both resume it.
- `failed` as today.

### Checkpoints

The engine runs the lead when any of these happens, coalescing events that
arrive while a lead run is in progress into the next run:

1. The task arrives (first run).
2. A piece merges.
3. A piece becomes `stuck`.
4. A final review finishes.
5. The owner posts a message.
6. The lead asked to read more repositories (`read_repos`).

### The lead's workspace and input

The lead runs in the same isolated container setup as today's planner, on a
read-only checkout of the thread's repository at `integration` (created first
for a new-repository task, as today), plus a shallow read-only checkout of each
repository it has asked to read under `.fleet-repos/<owner>__<name>/`.

The engine writes `.fleet-lead-state.json` at the workspace root:

```json
{
  "request": "the owner's original instruction",
  "messages": ["owner messages since the task began, oldest first"],
  "home_repo": "owner/name",
  "readable_repos": ["owner/name"],
  "allowed_tiers": ["local-small", "local"],
  "pieces": [{
    "id": "p1", "repo": "owner/name", "title": "...", "description": "...",
    "acceptance": "...", "tier": "local", "depends_on": [],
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
  {"say": "text for the thread"},
  {"read_repos": ["owner/other"]},
  {"add_pieces": [{"id": "p3", "repo": "owner/name", "title": "...",
                    "description": "...", "acceptance": "...",
                    "tier": "local", "depends_on": ["p1"]}]},
  {"cancel_pieces": ["p2"], "why": "..."},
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
- a repository is not one the bot can push to, or is outside a job-API
  client's allowed repositories;
- a tier is not in `allowed_tiers`;
- adding the pieces exceeds the piece limit;
- `done` is given without an approving final review since the last merge.

`read_repos` stops the batch at that point: the engine clones the repositories
and reruns the lead. `cancel_pieces` may only cancel pieces that have not
merged; a running piece's worker is stopped and its branch deleted.

A batch with no actions while no piece is in flight, and no final review is
due, is treated as invalid.

### Pieces

A piece's states: `pending` → `building` → `reviewing` → `publishing` →
`awaiting-ci` → `merged`, or `stuck`, or `cancelled`.

1. **Ready:** a `pending` piece is ready when every piece it depends on has
   merged. Ready pieces start in creation order while the messenger's
   `max_direct_workers` and the piece's tier capacity allow, at most 3 per
   thread at a time.
2. **Build:** a fresh worker on a checkout of the piece's repository at current
   `integration`, branch `direct/<thread>-<piece>`. Prompt: the request in one
   line, the piece's description and acceptance, the titles and pull requests
   of merged pieces, and for a resumed attempt the reviewer's notes. Today's
   gates apply when it finishes: import, whitespace cleanup, generated-artifact
   check, isolated verifier, and `.fleet-bead.json` `done_already`.
3. **Review:** the piece reviewer gets the diff against the starting commit,
   the piece's acceptance, the request, and the lead's latest `say`. It runs in a
   disposable copy of the workspace; it may read and run commands, and anything
   it writes except its verdict file is discarded. The tamper check confirms the
   candidate commit did not move. It writes `.fleet-review.json`:
   `{"verdict": "approve" | "changes", "notes": ["..."]}`. A missing or invalid
   verdict counts as one failed review attempt and the reviewer is rerun once;
   a second failure approves with a thread note that review was unavailable,
   so a broken reviewer degrades to today's behaviour rather than idling work.
4. **Changes:** the builder's session resumes (a fresh worker on the same
   branch if the session is gone) with the notes; back to step 2's gates.
   After 2 review rounds that end in `changes`, the piece is `stuck`.
5. **Publish:** push, open the pull request into `integration`, wait for CI and
   merge, as today. A new repository's pieces push to `main` with no pull
   request, as today. A pull request that conflicts because a sibling merged
   first gets one rebase attempt by the builder (reviewed again); a second
   conflict makes the piece `stuck`.
6. **Failure:** a builder attempt that fails the gates gets today's one
   automatic retry; then the `local-small` step to the contact's tier if it
   applies; then the piece is `stuck`.

A `stuck` piece triggers a checkpoint. The lead may cancel it, replace it with
smaller pieces, or leave it; pieces that depend on it stay `pending` until the
lead cancels or replaces them.

### Final review

Runs when every non-cancelled piece has merged and nothing is pending, or when
the lead asks with `final_review`. The final reviewer gets the request, the
owner's messages, the piece list with merged pull requests, and a checkout of
each touched repository at current `integration` with the task's combined diff
per repository. It writes `.fleet-final-review.json`:
`{"verdict": "approve" | "gaps", "gaps": ["..."]}`. The verdict goes to the
next lead checkpoint, where the lead adds fix-up pieces or declares `done`.

## Limits

| Limit | Value | When reached |
|-------|-------|--------------|
| Pieces per task, all rounds | 12 | further `add_pieces` rejected; lead told |
| Pieces running per thread | 3 | others wait |
| Lead runs per task | 25 | `needs-you` |
| Invalid lead batches in a row | 2 | `needs-you` |
| Review rounds per piece | 2 | piece `stuck` |
| Final-review rounds | 2 | `needs-you`, listing the remaining gaps |
| Lead frontier grant | 200,000 tokens per run | the run ends; counts as an invalid batch |

Values live in `messenger.json` under `lead` with these defaults.

## Interfaces

- **Store:** new table `pieces (thread_id, piece_id, repo, title,
  description, acceptance, tier, depends_on_json, state, branch,
  starting_sha, commit_sha, pr_number, pr_url, review_rounds, rebases,
  note, created_seq)`; new table `reviews (thread_id, piece_id, kind
  ('piece'|'final'), round, model, verdict, notes_json, created_at)`; threads
  gain `lead_runs`, `invalid_batches`, `final_rounds`, `readable_repos_json`.
  Attempts gain `piece_id` and `role` (`lead`, `builder`, `reviewer`,
  `final-reviewer`). The existing `pulls (thread_id, series, ...)` table keys
  pull requests by piece through `series`.
- **`messenger/lead.py`** (grows out of `plan.py`): `lead_state(thread) -> dict`,
  `read_actions(workspace) -> (actions, errors)`, `validate(actions, thread)`,
  `lead_prompt(...)`.
- **`messenger/review.py`:** `read_verdict(workspace, kind)`,
  `reviewer_model(builder_model, used_models, config)`, `review_prompt(...)`,
  `final_review_prompt(...)`.
- **`messenger/pieces.py`:** readiness (`ready_pieces(thread)`), state
  transitions, cancellation.
- **Engine:** `_on_leading`, `_on_piece_*` handlers, and checkpoint coalescing,
  replacing `_on_planning` and the serial bead path for new threads.
- **bd mirror:** the parent bead per thread stays; one child per piece, with
  `bd dep add` links matching `depends_on` instead of a chain. Cancelled pieces
  close with the reason.
- **API:** thread JSON gains `pieces: [{id, repo, title, tier, depends_on,
  state, pr_url, review_rounds}]` and `final_reviews`. Events and messages carry
  `piece_id` and `role`.
- **UI:** a piece list at the top of the thread (state, repository, pull request
  link), grouped by dependency depth; messages labelled Lead, Builder, Reviewer.

## Migration

Threads created before this ships finish on the serial bead path, which stays
until no thread uses it and is then removed in its own change. New threads use
the lead. The job API's request shape is unchanged; its responses gain the
`pieces` field.

## Failure handling

- Lead run errors, times out, or writes an invalid batch: rerun once with the
  reasons; a second invalid batch in a row puts the thread in `needs-you`.
- Frontier over the gate for the lead or the final review: fall back to Local
  as described; never wait.
- Reviewer unavailable: see Pieces step 3.
- `bd` fails: the thread waits with the reason; transient-error rules apply.
- Restart: pieces resume from their recorded state; a merged piece is never
  redone; a lead run in progress is rerun from the stored state.
- The orphan reaper treats lead and reviewer containers like any other
  `fleet-direct-*` worker.

## Testing

- **Unit:**
  - lead state contents; action parsing and every rejection rule (cycle, unknown
    dependency, unknown repository, tier above contact, piece limit, `done`
    without approval, hostile files);
  - readiness: dependencies, per-thread and global caps, tier capacity;
  - piece flow: build, review approve, review changes, two-round `stuck`,
    reviewer failure degrading to approve-with-note, rebase then `stuck`;
  - reviewer model pairing and final-reviewer choice with `capacity.decide`
    mocked both ways;
  - checkpoint coalescing; `read_repos` rerun; cancellation of a running piece;
  - limits ending in `needs-you`; Retry and a message resuming it;
  - restart recovery at each piece state; the bd mirror's dependency links;
  - old serial-bead threads still finish.
- **Live:** on the fleet test repositories, a task touching
  `yalt/agent-integration-lab` and one other repository with a dependency
  between them lands two pull requests in order, each reviewed, followed by an
  approving final review.

## Out of scope

- A standing team that keeps context across tasks (to be filed as its own bead).
- Ticket threads from Gitea issues; the scanner's path is unchanged.
- Live agent-to-agent conversation; roles communicate only through the task
  state and the thread.
- Leads that create new repositories other than the thread's own.
