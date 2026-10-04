# Fleet Messenger: plan into beads, one Local worker per bead — design

Date: 2026-10-03
Status: approved in conversation, awaiting written-spec review
Builds on: `docs/superpowers/specs/2026-10-02-fleet-messenger-design.md`,
`docs/superpowers/specs/2026-10-02-messenger-new-repos-design.md`

## Purpose

Local direct tasks run as one long session for a small model (Nemotron 3.5
Lightning, about 3B active parameters). That works for small jobs and degrades
on larger ones. Instead, a task is first broken into a short ordered list of
beads, and each bead is done by a fresh Local worker with a small, focused
prompt, verified and committed before the next starts.

## Decisions

- **Scope:** direct tasks on the Local contact. Claude, Codex and Frontier
  contacts keep a single session. Scanner tickets are unchanged.
- **Planner:** a frontier model (Claude or Codex, whichever the usage gate
  allows, chosen as the Frontier contact chooses) writes the plan through the
  broker. When neither is available, a Local worker plans. When planning fails
  or yields an invalid plan, the thread runs as one bead holding the whole task,
  which is today's behaviour.
- **Beads are real beads** in a messenger-owned workspace,
  `~/agent-fleet/beads/messenger` (separate from the scanner's database, so the
  two never contend). One parent bead per thread, child beads chained by
  dependencies in plan order.
- **One fresh Local worker per bead, strictly in order,** each starting from the
  previous bead's verified commit.
- **One landing per thread** after the last bead: a new repository pushes to
  `main`; an existing repository pushes `direct/...` and opens the pull request
  into `integration`. The history has one commit per bead.

## Flow

### States

`queued` → `planning` → `running` (beads) → `publishing` → `merged` (new repo) or
`awaiting-ci` → `merged` (existing repo). `stalled` and `failed` as today.
While beads run, the thread records the current bead; `running` covers every
bead in turn.

### Planning

1. The engine prepares the checkout as today (repository creation included for
   new repositories) and launches a **planning worker** in the same isolated
   container setup, on that checkout.
2. Planner choice: `capacity.decide` for an umbrella frontier contact. When it
   returns a provider, the planner runs that provider's ACP agent with a broker
   grant of at most **200,000 tokens** and the normal deadline. Otherwise the
   planner runs on Local.
3. The planning prompt: read the repository and the task; do not change any
   project file; write `.fleet-plan.json` at the repository root and finish.
4. Plan file: `{"beads": [{"title": str, "description": str, "acceptance": str}, ...]}`.
   Read with the same untrusted-file rules as `.fleet-repo.json` (size limit
   1 MiB for the complete plan (16 KiB for a single bead note), no symlinks,
   regular file only, removed after reading, never
   committed). Valid when it holds one or more beads, each with a non-empty title
   (at most 80 characters), description (at most 2,000) and acceptance (at most
   1,000). Every valid bead within the file-size limit is kept. Control
   characters are stripped.
5. Invalid, missing, or planner error: a single bead with the owner's
   instruction as its description and "the project's verification command
   passes" as its acceptance. The thread notes why.
6. The plan is stored in the messenger store (per thread, in order) and mirrored
   to beads: a parent bead titled with the instruction's first line, one child
   per plan bead, each child depending on the previous one.
7. The planning worker's checkout changes are discarded; only the plan file is
   used.

### Beads

For each bead in order:

1. Launch a fresh Local worker on a checkout prepared from the previous bead's
   verified commit (the first bead starts from the thread's starting commit).
2. Prompt: the overall task in one line; this bead's description and
   acceptance; the titles of the beads already done; the existing rules
   (no questions, assumptions file, tests in `tests/`, run the verify command
   last); for a retry, the previous attempt's refusal reason.
3. When the worker finishes, apply today's gates: import into the trusted
   checkout, whitespace cleanup, generated-artifact check, isolated verifier.
4. Pass: commit `<bead title> (fleet <thread id>, bead n/N)` in the trusted
   checkout, close the child bead, record the commit, move to the next bead.
5. No change: if the worker wrote `.fleet-bead.json` with
   `{"done_already": true, "why": str}`, the bead is closed with that note and
   no commit. Otherwise no change is a failed attempt.
6. Fail: one automatic retry of the same bead with the reason in the prompt.
   A second failure stalls the thread at that bead.

### Landing

After the last bead, publishing starts at stage `committed` with the trusted
checkout already holding one commit per bead, and continues as today: push,
then merge (new repository) or pull request and CI (existing repository).

### Steering and follow-ups

- A message while a bead runs goes to that bead's worker (as today) and is
  appended to the prompts of the remaining beads.
- A follow-up after `merged` starts a new plan on top of the merged result,
  with its own beads under the same parent bead.
- Retry on a thread stalled at a bead resumes that bead with a fresh retry
  budget; completed beads are kept.

## Interfaces

- Store: new table `beads (thread_id, seq, bd_id, title, description,
  acceptance, state, commit_sha, note)`; thread gains `planner` (`claude`,
  `codex`, `local`, `fallback`) and `bead_seq` (current bead). Attempts gain
  `bead_seq` (0 = planning).
- `messenger/plan.py`: `read_plan(workspace) -> (beads, note)`,
  `fallback_plan(instruction) -> beads`, `planning_prompt(...)`.
- `messenger/beads_store.py`: thin wrapper over `fleet.beads`-style `bd` calls
  with its own `DB_DIR`: `create_parent`, `create_children`, `close`.
- Prompts: `bead_prompt(...)` in `messenger/prompts.py`.
- API: thread JSON gains `planner`, `beads: [{seq, title, state, note}]`,
  `bead_seq`. Events carry `bead_seq` so the UI can draw dividers.
- UI: bead checklist at the top of the thread, dividers between beads, thread
  list shows `running · n/N`.

## Failure handling

- Broker unavailable or frontier over the gate at planning time: Local plans.
- Planner times out, errors, or writes an invalid plan: single-bead fallback.
- `bd` fails: the thread waits with the reason; transient-error rules apply.
- Restart: resume at the first bead not done; never redo a verified bead.
- The messenger's orphan reaper treats planning and bead workers like any
  other `fleet-direct-*` worker.

## Testing

- Unit: plan validation (schema, limits, hostile files); planner choice and
  fallback (frontier, Local, single bead); bead order; restart resumes at the
  first unfinished bead; per-bead retry then stall at that bead; `done_already`;
  landing after the last bead for new and existing repositories; steering to the
  current bead and the remaining ones; follow-up starts a new plan; the `bd`
  wrapper against a temporary workspace.
- Live: "Make a calculator in python" on Local lands a multi-bead history on
  `main`; then one harder task chosen from the harness spike.

## Out of scope

- Beads for Claude, Codex, Frontier contacts and scanner tickets.
- Parallel beads.
- A frontier reviewer for Local's beads (the collaboration idea); this design
  makes it possible later.
