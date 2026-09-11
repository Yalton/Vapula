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
fix, and `agent-fleet-design.md` avoids the residual race by giving each fleet a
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
| `~/.openhands/agent-tools/bd` | the Canvas container, via the mounted volume, so it survives a recreate |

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

Two lines were added to the worker prompt:

- **Step 0** — `bd memories` for what earlier agents learned about this
  repository, framed as hints rather than instructions.
- **Step 9b** — record one line if something durable was learned. **Off by
  default**; see below.

The memory lives at `~/.openhands/beads/<owner>-<repo>/`, deliberately outside
the agent's clone: every run begins by deleting and re-cloning its workspace, so
a graph stored there would be memory that forgets itself.

`bd memories` costs about 130 characters. `bd prime` costs about 4,900 and
carries the full session-close workflow, which belongs to options B and C. On a
32K window that is roughly 1,200 tokens of boilerplate buying nothing option A
needs, so `memories` is the right call here.

## Agents read memory; they do not write it

`FLEET_MEMORY_WRITES` defaults to `off`, and the reason is a measured result
rather than caution.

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

So: memories are seeded and curated by hand, and agents read them. Writes can be
enabled per fleet with `FLEET_MEMORY_WRITES=on`, which is far more defensible for
the Claude and Codex fleets than for a Q4 30B. The prompt in that mode now also
says to record only a command actually run successfully, and never a command's
output.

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

## Links

- Repo: <https://github.com/gastownhall/beads>
- Docs: <https://beads.gascity.com/>
- Dolt: <https://github.com/dolthub/dolt>
