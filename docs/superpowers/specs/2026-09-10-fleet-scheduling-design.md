# Fleet scheduling redesign — Beads as the work queue

Status: approved design, not yet implemented
Date: 2026-09-10
Supersedes: parts of [agent-fleet-design.md](../../../agent-fleet-design.md) — see
"Decisions this overturns"

## Why

The fleet works, but its scheduling is spread across five stores with no
transaction between them: Gitea assignment is the lease, `agent-attempt-N`
labels are the attempt count, an `agent-stuck` label is the verdict,
`<!-- agent-ci-fix -->` comments are the CI attempt count, and
`worker-launches.json` on disk maps issues to Canvas conversations. Readiness is
simulated with a `staged` label that two different actors promote.

Three failures on 2026-09-10 trace directly to that split:

- The scanner was deployed to `~/openhands/agent-fleet-scan.py` while the cron
  automation executes `/home/openhands/.openhands/agent-fleet-scan.py`. The
  version with dependency resolution and staged promotion had never run. The
  `staged` to `agent` flips that appeared to prove it were coming from the worker
  prompt's step 8b instead — two actors writing one field, and no way to tell
  which one acted.
- A worker launched by the stale scanner was never recorded in the ledger, so
  when it died there was no way to notice. Recovery waited 45 minutes for a
  wall-clock timeout.
- Dependent issues branched from the prerequisite's unmerged PR branch, building
  a three-deep stack (#13 to #14 to #15) in which CI remediation could rewrite a
  base branch underneath work already built on it.

A fourth, unrelated to scheduling but fatal to reliability: each Canvas
automation run materialises a workspace with a 523 MB virtualenv and never
removes it. At a 15-minute cron that is roughly 50 GB per day, and it filled
devhost's 93 GB disk. This is fixed already (see "Already landed") but it informs
where the scheduler runs.

## Goals

- Multiple projects, each with multiple open issues, worked without collision.
- Issues picked up in dependency order: if A blocks B, A is implemented first.
- An issue can be routed to the local model, Claude, or Codex, chosen by project
  default, per-issue override, or escalation after failure.
- One source of truth for every runtime fact.
- Humans continue to file work as Gitea issues.

## Non-goals

- Auto-merging to a default branch. Every change to `master` still waits for a
  human.
- A difficulty classifier. Tier is declared or learned from failure, never
  predicted from issue text.
- Replacing Gitea. It remains the issue tracker, the code host and the CI.

## Architecture

| Component | Owns | Runs as |
|---|---|---|
| Gitea | Issue text, open/closed, labels, dependency graph, PRs, CI | Existing server |
| Sync adapter | Nothing; a one-way projection of Gitea into Beads | Step 1 of each scan |
| Beads | All runtime state: ready set, claims, assignee, attempts, tier, worker mapping | One central DB on devhost |
| Scheduler | What runs next, and on which backend | Canvas automation, cron `*/15` |
| Workers | The code change only | Canvas conversations, `bd --readonly` |

The scheduler stays a Canvas automation because its run history has to be visible
in the Canvas UI. The workspace leak that made that expensive is fixed
separately.

Beads is a single central database on devhost rather than a `.beads/` directory
committed to each project. The queue is derived from Gitea, so it is rebuildable
rather than precious, and a central database avoids agents committing queue state
into the repositories they are working in.

Multiple projects therefore live in one database, distinguished by the `repo`
field in each bead's metadata and by the repository prefix in its
`--external-ref`. Beads' multi-repo hydration (`bd repo add`) is for federating
several Beads databases and is deliberately **not** used here; one database with
tagged beads is simpler and keeps `bd ready` a single query across all projects.

### One scheduler, one bot account

There is a single scheduler automation, and its dispatch phase loops over tiers
rather than there being one automation per fleet. All tiers act as the same Gitea
account, `openhands-bot`.

This is a change from the current design, where each fleet was to have its own
bot account so that repository ownership could be expressed as collaborator
access. That reason disappears with per-issue routing: enrollment is now one bot
being a collaborator plus the repository defining the `agent` label, and which
backend does the work is a label on the bead rather than a property of the
account.

The cost is that every PR is authored by `openhands-bot` regardless of which
model wrote it, so the executing tier is recorded in the bead's assignee and
stated in the PR body. The benefit is one enrollment mechanism, one token to
rotate, and no possibility of two fleets' accounts drifting out of sync on a
repository.

### Why Gitea to Beads, rather than Gitea alone

Beads already ships adapters for GitHub, GitLab, Jira, Linear, Notion and Azure
DevOps. A Gitea adapter is one more of a shape that exists, not a bespoke
integration, and adding GitHub later becomes a second adapter feeding the same
queue with no change to the scheduler.

Gitea cannot be driven by Beads' existing GitHub adapter: Gitea serves only its
own `/api/v1`, and `/api/v3` — the GitHub Enterprise shape `bd github --url`
expects — returns 404. This was tested, not assumed.

## Data model

One bead per agent-labelled Gitea issue.

- `--external-ref` holds `gitea-<owner>/<repo>#<number>`. This makes the sync
  idempotent: re-running updates rather than duplicates, and "which Gitea issue is
  this" is a field rather than an inference.
- `--metadata` holds JSON: `repo`, `base`, `conversation_id`, and `attempts` keyed
  by tier (`{"local": 2, "claude": 0, "ci": 1}`).
- `--labels` carry the tier (`tier:local`, `tier:claude`, `tier:codex`) so that
  dispatch routing is a property of the claim query rather than scheduler logic.
- Dependencies are Beads links created from Gitea's native issue dependencies.

## The scan cycle

Three phases, in order, every run.

### 1. Sync (Gitea to Beads, one way)

For each enrolled repository:

- Pull open issues carrying the `agent` label; upsert beads by `--external-ref`.
- Mirror Gitea's native issue dependencies as Beads links.
- Close beads whose Gitea issue has closed.

**Invariant: the sync closes beads and never reopens them.** Merging a PR into
`integration` does not close the Gitea issue (Gitea auto-closes only on merge to
the default branch), so a bead is routinely closed while its Gitea issue is still
open. A sync that reopened from Gitea state would resurrect finished work on the
next scan.

### 2. Reconcile

For each `in_progress` bead, read its worker's Canvas status:

| Canvas says | PR exists | Action |
|---|---|---|
| terminal (`FINISHED`/`ERROR`/`STOPPED`/`FAILED`) | yes | leave; the PR is the unit of work now |
| terminal | no | reopen the bead, increment `attempts.<tier>`, comment on the Gitea issue |
| running, missing, or unreachable | either | leave alone |

The third row is deliberate and carries over unchanged from the current scanner:
ambiguity always retains the claim. Releasing a claim whose worker is still
running duplicates work; retaining one whose worker died costs a single scan
interval.

**Canvas reports `execution_status` in lowercase** (`"error"`, `"finished"`,
`"running"`). The current scanner compared it against an uppercase set, so the
terminal branch never matched and no claim was ever released — the worker died,
the ledger kept its entry, and the stale-claim path skips anything the ledger
knows about, stranding the issue permanently. Fixed on 2026-09-10. The
implementation must normalise case, and its tests must assert against a real
recorded response rather than an assumed one: the original tests passed because
they mocked the uppercase values the code expected.

### 3. Dispatch

For each fleet tier, while under that tier's concurrency cap:

```
bd ready --claim --label tier:<t> --actor <fleet>
```

then spawn the matching Canvas agent — an `openhands` profile for the local
fleet, an `acp` agent for Claude or Codex — on the issue's base branch, and write
the conversation id into the bead's metadata.

`bd ready` already excludes anything with an open blocker, so dependency ordering
needs no scheduler logic at all.

## Tier routing

Three inputs, resolved in order, all expressed as labels:

1. **Project default** — each repository declares its normal tier in fleet config.
2. **Issue label override** — `tier:claude` on the Gitea issue beats the default.
3. **Escalation** — a bead that fails at its tier is relabelled upward.

An explicit label sets the **starting** tier; it does not pin it. An issue filed
as `tier:local` that fails twice still escalates to `tier:claude`. Escalation is
therefore always allowed to move a bead up the ladder and never down, and a
human relabelling an issue mid-flight resets only where the next attempt starts,
not the attempt counts already recorded.

Because dispatch is a filtered query rather than a repository partition, one
project's issues can be split across backends. The current design cannot do this;
see "Decisions this overturns".

## Escalation

`attempts` is per tier, not global:

```
tier:local  × 2 failures  ->  relabel tier:claude
tier:claude × 2 failures  ->  label agent-stuck, stop, comment for a human
```

The ladder is per-project config, default `local -> claude`, with codex as an
alternative top rung. Escalation is a relabel, so the stronger fleet picks the
work up on its next claim query with no handoff machinery.

This is what the evidence asks for. Issues #3 and #4 in the lab both died on max
iterations — Canvas `error`, a local-model capacity failure rather than a bad
issue. Retrying the same 4-bit 30B model is the one response guaranteed not to
help.

When a paid tier's usage window is spent, the existing usage gate leaves the bead
ready-but-unclaimed rather than failing it. The queue waits, which is correct for
a subscription that refills.

## Writes back to Gitea

Comments only, never state. A failed attempt and an `agent-stuck` verdict each
post a comment, because humans watch Gitea and a silent failure is worse than a
noisy one. The sync never reads comments back, so they cannot become a second
source of truth — which is exactly what the `<!-- agent-ci-fix -->` marker
comments are today.

## Integration branch

Each enrolled project gets a long-lived `integration` branch, cut from the
default branch at enrollment.

- Workers branch `fix/issue-N` from `origin/integration` and target `integration`.
- An agent may merge its **own** PR into `integration` once CI is green.
- `master` stays protected; only a human merges into it.
- Concurrent merges serialise through `bd merge-slot`. A merge that conflicts
  returns the bead to open with an incremented attempt rather than leaving a
  half-merged branch.
- When a project has no open agent issues left, the scheduler opens a single
  `integration -> master` PR. Nothing merges it automatically.

A dependent bead is not ready until its blocker is closed, and a bead closes when
its PR merges into `integration`. So by the time a dependent starts, the
prerequisite's code is already in the branch it clones. The base is always
`integration`, which deletes branch archaeology entirely.

## Safety invariants

1. A repository is enrolled only if the bot is a collaborator **and** the
   repository defines the `agent` label. `repo_has_label()` survives unchanged:
   Gitea's `?labels=` filter silently ignores an undefined label and returns every
   open issue, which once put a real project's whole backlog in scope.
2. Agents never push to a default branch and never merge to one.
3. CI remediation becomes enrollment-gated. It is currently not label-gated and
   acts on any bot-authored PR in any visible repository, which today includes
   Weltbon PR #61.
4. The sync only closes beads, never reopens them.
5. Ambiguous worker status always retains the claim.

## What gets deleted

| Deleted | Replaced by |
|---|---|
| `promote_ready_staged_issues()`, `STAGED_LABEL` | `bd ready` computes readiness from the graph |
| `dependency_branch()` | base is always `integration` |
| `WORKER_PROMPT` step 8b | nothing promotes anything |
| `claim()`, `release()` | `bd ready --claim`, one atomic transaction |
| `is_stale()`, `STALE_CLAIM_MINUTES` | conversation id in metadata, status read from Canvas |
| `attempt_count()`, `agent-attempt-N` labels | `attempts.<tier>` in metadata |
| `_worker_launches()`, `record_worker_launch()`, `reconcile_worker_launches()` | the bead is the ledger |
| `ci_fix_attempts()`, `record_ci_fix_attempt()`, `CI_MARKER` | `attempts.ci` in metadata |

Surviving: `repo_has_label()`, `has_open_pr()`, `failing_bot_prs()`, the usage
gate, conversation self-deletion, and `prune_automation_workspaces()`.

## Decisions this overturns

- **"Partition by repository, not by issue."** Disjoint repository sets per fleet
  are what currently make cross-fleet collision structurally impossible. Per-issue
  tier routing requires abandoning that. The replacement guarantee is a single
  scheduler holding an atomic claim primitive, which is stronger: it also removes
  the within-fleet race that the repository partition never addressed.
- **"Routing: narrowed to escalation only."** Difficulty-based routing was cut on
  2026-09-10 on the argument that failure is a better signal than prediction. That
  argument stands and escalation is retained — but a declared tier is not a
  prediction, and a project whose issues are known to be hard should not have to
  fail twice to get there.
- **Beads "deliberately scoped to memory only; claiming stays in Gitea."** Beads
  is now the claim store.

## Evidence

Validated against `bd` 1.2.2 on devhost, 2026-09-11, in a throwaway database since
removed:

- `bd dep add` built the chain `abm <- tnz <- elb`; `bd ready` returned only
  `abm`, `bd blocked` returned the other two.
- `bd ready --claim --json` claimed `abm`, setting `in_progress` and the actor as
  assignee. An immediate second `--claim` returned `[]` rather than double-
  assigning.
- Closing `abm` made `tnz` ready with no other action.
- `bd create -l tier:claude --external-ref gitea-yalt/agent-integration-lab#9
  --metadata '{"repo": ..., "base": ...}'` round-tripped all three fields.
- `bd ready --claim --exclude-label tier:claude` skipped the tiered bead;
  `bd --actor claude-fleet ready --claim --label tier:claude` took it and recorded
  `claude-fleet` as assignee.

## Already landed (2026-09-10, before this spec)

- Scanner deployed to the path the cron actually executes. This alone made the
  existing dependency and promotion logic run for the first time: at 03:00Z a
  cron-launched worker branched from `origin/fix/issue-2` and opened PR #15, and
  at 03:15Z the scanner promoted #4 and recorded its worker in the ledger.
- `reconcile_worker_launches()` hardened so one unreachable repository or
  malformed ledger key cannot abort an entire scan.
- `prune_automation_workspaces()` keeps the newest three automation workspaces and
  deletes the rest, ordered by mtime so the executing run cannot delete itself.
  47 GB was reclaimed by hand; this stops it recurring.
- Worker status comparison normalised for case, which is what made
  `reconcile_worker_launches()` actually do anything. Before this it was inert in
  production despite passing its tests.

## Migration

Each step is independently verifiable, and nothing starts until the previous step
has run clean on `yalt/agent-integration-lab`.

1. Central Beads database, multi-repo hydration, and the sync adapter, read-only.
   Dispatch still uses the existing path. Verify the bead graph matches Gitea's.
   No behaviour change.
2. Dispatch through `bd ready --claim`, local tier only. Delete claim, release,
   stale and ledger code.
3. Integration branch: cut it, retarget workers, add merge-on-green through
   `bd merge-slot`. Delete `dependency_branch()`.
4. Tier routing and escalation; wire the Claude fleet.
5. CI remediation onto beads; retire marker comments; add the enrollment gate.
6. Codex fleet.

### Lab reset (step 0)

The lab holds a three-deep PR stack (#13, #14, #15) — the exact shape this design
exists to prevent — plus #4 failed and #5 and #6 still `staged`. Decision: **reset
it.** Close the PRs, delete the `fix/issue-*` branches, unassign the bot, and
restore #1 through #6 to their starting labels. The six-issue Pulseboard chain
then serves as the end-to-end acceptance test for the redesign, which is what it
was built to be.

Weltbon is untouched throughout. It defines no `agent` label, so it never enters
the sync, and step 5 closes the one path that can currently reach it. PR #61 stays
where it is.

## Acceptance test

On a reset `yalt/agent-integration-lab`, with only the cron automation running and
no manual scanner invocation:

1. #1 is claimed, implemented, and its PR merges into `integration`.
2. #2 becomes ready only after #1's bead closes, and branches from `integration`
   rather than from #1's branch.
3. The chain continues unattended through #6.
4. An issue that fails twice at `tier:local` is relabelled `tier:claude` and
   retried by the Claude fleet.
5. No issue is ever claimed by two fleets, and no bead is reopened after closing.
