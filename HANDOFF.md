# LocalAIDevStack — handoff

## Current handoff — 2026-09-20 frontier tiers gated on real usage

The scanner measures Claude and Codex usage directly from the mounted OAuth
homes, refreshes tokens atomically, and admits work only below 70% weekly (and
below 70% five-hour for Claude). Claude ACP uses Opus. New beads receive a
project default tier and each enrolled repository gets the three `tier:*`
labels. Unknown usage excludes that provider; blind-run and Headroom `/stats`
gate dependencies are removed.

Deployment completed on 2026-09-20 and remote checksums matched. The first
dry-run completed, but both providers were safely unknown: Claude refresh
returned 403 (the mounted CLI must be logged in again) and Codex returned a
usage payload without the expected rate-limit window. Do not start the live
`tier:claude` proof until those two OAuth/response issues are resolved.

Claude was reauthenticated successfully at 15:10 CDT. A follow-up dry-run
measured Claude at 5h 93% / 7d 61%, so the five-hour gate correctly blocks the
live proof until it falls below 70%. Codex remains unknown because its usage
payload does not match the expected rate-limit-window shape.

Codex lab: created `yalt/agent-testbed#14`, "Add a --version flag to the CLI",
with `agent` and `tier:codex`; added `.gitea/workflows/ci.yml`, and the scanner
created its `integration` branch. The scan left it unclaimed as intended because
Codex is still unknown. A requested fresh local Tetris lab could not be created:
the fleet token receives Gitea `403` from `POST /user/repos`. Create a private
`yalt/tetris-lab` repository (or grant that token repository-create permission),
then add `openhands-bot` with write access and the scanner can enroll it.

Local lab: `openhands-bot/tetris-lab` was created with `.fleet.json`, CI, and
issue #1 tagged `agent`/`tier:local`. The scanner enrolled it and created its
integration branch, but its 600-second watchdog left bead `fleet-fih` in
`in_progress`/`preparing` without a conversation. This reproduces the known
swallowed-`ScanTimeout` defect; follow-up `fleet-cj8` now blocks that bead.

2026-09-20 recovery: `b4f7512` lets `ScanTimeout` propagate out of
reconciliation; its focused regression and the 175-test suite passed, then it
was deployed. `fleet-cj8` is closed and `fleet-fih` is now running in a Canvas
conversation. Canvas also required recovery: two malformed lease-only
conversation directories (no `meta.json`, mode 0200) were moved intact to
`agent-canvas/conversations-quarantine/20260920-2334/`, then the container was
restarted and its port-18000 health endpoint returned `{"status":"ok"}`.

Frontier proof — 2026-09-21: Claude was measured at 5h 33% / 7d 66% (eligible;
Codex remains unknown). Preserve failed local #1 as `agent-stuck`; fresh issues
#2–#6 form the Tetris chain with native Gitea dependencies (#3→#2 through
#6→#5), all labelled `agent` and `tier:claude`. #2 (`fleet-csq`) is now running
as Claude Code ACP, model `opus`, conversation
`3c043dd7-5bf2-4ae7-9785-adb574ffa66c`. Follow-ups cannot dispatch until their
predecessor closes.

## Current handoff — 2026-09-20 frontier usage gate: designed and planned, not built (resume here)

### Start here

1. Read `docs/superpowers/specs/2026-09-20-frontier-tiers-usage-gate-design.md`
   (approved design) and
   `docs/superpowers/plans/2026-09-20-frontier-tiers-usage-gate.md` (eleven
   tasks, TDD, one commit each).
2. Execute the plan from Task 1. Recommended: `superpowers:subagent-driven-development`
   or `superpowers:executing-plans`. Nothing from it has been written yet.
3. Do not deploy until Task 11; do not push without asking.

### What the plan delivers

Claude (Opus) and Codex can take hand-tagged or project-defaulted issues, but
only while weekly usage is under 70% for either, and five-hour usage under 70%
for Claude as well. The scanner measures both vendors itself from the fleet's
mounted OAuth homes and owns token refresh; Headroom's `/stats` dependency and
the blind-run bootstrap go away. OAuth endpoints and client ids in the spec were
read out of the vendored `claude` and `codex` binaries on devhost on 2026-09-20.

Operator decisions recorded in the spec: tag by hand or by `.fleet.json`
default, never infer from issue text; Opus for the Claude tier; Codex's
five-hour window not gated.

### Repository and remote

`yalt/LocalAIDevStack` now exists on Gitea (private,
`git@gitea.example:yalt/LocalAIDevStack.git`), created 2026-09-19. `master`
and `feat/beads-scheduling-phase-1` are pushed. Since then, unpushed on the
branch: the spec and plan commits (`8c5c0b2`, `a53cbe7`). Nothing is on
`master` beyond the baseline; the branch is the working line.

### Fleet state

- `openhands-bot/tetris-godot`: all five issues done unattended on
  2026-09-18; PR #11 `integration → master` merged by hand on 2026-09-19.
  Project finished. Its beads are all closed.
- `yalt/agent-integration-lab`: done since 2026-09-14; PR #32
  `integration → master` still open for human review. Do not auto-merge.
- No project has open work. The fleet is idle by design until a new project
  is enrolled. `yalt/agent-testbed` is the intended target for the live proof
  in plan Task 11.
- Deployed scanner == git `76f080a` plus nothing (the docs commits touch no
  code). Contains the awaiting-ci watchdog and dispatch precheck from
  2026-09-18.

### Machines — pending reboot

Neither devhost nor mlbox has been rebooted since the stack was set up. The
operator intends to reboot now. After reboot, verify:

- devhost: `openhands-agent-canvas` and `gitea-runner` containers up; the
  Canvas automation `427816ee-7f48-40cd-a5c7-a283780d7661` still enabled;
  Headroom proxy running (`pgrep -f "headroom proxy"`) — it is a user
  process, not a unit, so it may not come back on its own.
- mlbox: `ollama-ollama-1` up; nothing else holding VRAM
  (`nvidia-smi --query-compute-apps=pid,used_memory,process_name --format=csv`).
- A `--dry-run` scan ends `[phase] done` in about five seconds.

### GPU contention on mlbox — operator decision made, not yet acted on

`localai-compat` and ollama share the one RTX 4090. Twice on 2026-09-18 it
evicted Nemotron to CPU and every completion took 15 minutes; the fleet scan,
itself a Nemotron conversation, timed out along with it. The operator has
ruled out `OLLAMA_KEEP_ALIVE` (no keepalive, ever). Remaining options, both
still open: move the scan to the LLM-free `agent-fleet-scan.timer` systemd
unit (exists, disabled) and disable the Canvas automation; or a scanner
precheck on ollama `/api/ps` that refuses dispatch when `size_vram < size`.
Neither is in the current plan; raise it after the usage gate lands.

### Follow-ups still open (from 2026-09-18)

- A verifier test failure sets `worker-failed`, which is discarded and
  retried; only whitespace/inspect failures get the in-place repair.
- `ScanTimeout` subclasses `RuntimeError` and is swallowed by the
  `except Exception` guards in `reconcile()` and the integration phase.
- Workers commit `__pycache__/*.pyc`; `tetris-godot` has no `.gitignore`.
- Dependency-aware merge order (from 2026-09-14) still not done.

## Current handoff — 2026-09-18 fleet idled three days on a repo with no CI

A second project, `openhands-bot/tetris-godot` (five chained issues, a Godot 4
Tetris clone, `.fleet.json` pinned to `["local", "local-coder"]`), was enrolled
on 2026-09-15.  Issue #1 was worked, verified by the controller, and published
as PR #6.  It then sat at `awaiting-ci` from 2026-09-15 until 2026-09-18 with
issues #2–#5 blocked behind it and every scan ending `[phase] done` in five
seconds.

Cause: the repository had no `.gitea/workflows/`, so Gitea never posted a
commit status, `merge.check_state()` returned `none`, and the merge gate stayed
closed by design.  Nothing in the scanner watched `awaiting-ci`, so nothing
made it visible.  This is the same silent-failure class already listed below.

### What was done

- `.gitea/workflows/ci.yml` (the lab's unittest workflow, verbatim) was pushed
  to `integration`, `master`, and `fix/issue-1` on `tetris-godot` via the
  Gitea contents API.  PR #6's head moved from `af07785` to `b3c9ca8`;
  bead `fleet-l74`'s `candidate_commit`/`candidate_head` were pointed at the
  new head so `ci_phase_allows_retry` still recognises the candidate.
- Scanner: an **awaiting-ci watchdog** in `merge_ready_pulls`.  A bead at
  `awaiting-ci` whose pull has checks `none` and whose head defines no
  workflow under `.gitea/workflows` or `.github/workflows` is marked
  `agent-stuck` at once; one that has been waiting with `none`/`pending`
  longer than `CI_RESULT_DEADLINE_SECONDS` (2 h) is marked stuck too.  Both
  post a Gitea comment naming the reason and how to resume.
- Scanner: a **dispatch precheck** (`refuse_unmergeable_work`).  Ready beads
  in a repository whose integration branch has no workflow are marked stuck
  before a worker is spent on them.  It fails open — a broken precheck logs
  and dispatch continues — because the watchdog above is the guarantee.
- Deployed via `deploy.sh`; 176 tests pass locally; dry run healthy.

### Rule that follows

**A repository is not fleet-ready until it has a CI workflow.**  The merge
gate never opens without green checks, and the scanner now refuses to work
such a repository rather than waiting on it.  When enrolling a project, add
the workflow before the `agent` label.

### Chain result — 2026-09-18 12:00

All five `tetris-godot` issues completed unattended after the fix: PRs
#6–#10 merged into `integration`, all beads closed, and the scanner opened
PR #11 `integration → master` for human review.  Do not merge #11
automatically.

Issue #3 took two local attempts: the first candidate failed one of 41
controller-verified tests and was discarded (`worker-failed`); the second
failed `git diff --check` on trailing whitespace, got the one in-place
repair conversation, and published on the first repair.  That is the first
live proof of the retained-candidate repair path.

### GPU contention on mlbox — recurred twice today, not yet fixed

`localai-compat` (built 2026-09-18 07:26, port 11435) shares the single
RTX 4090 with ollama.  Twice it loaded `qwen3.6:27b` / `gpt-oss:20b` while
Nemotron was idle-unloaded (`OLLAMA_KEEP_ALIVE=3m`); ollama then reloaded
Nemotron into ~10 GiB free with `CUDA0 8730 MiB` and the rest on CPU, and
every completion took exactly 15 min and returned 500.  Because the fleet
scan is itself a Nemotron conversation, scans timed out at 17 min and the
fleet stopped while runs showed `RUNNING`.  Recovered both times with
`docker restart ollama-ollama-1`; Nemotron is pinned with `keep_alive: -1`
for now, which does not survive an ollama restart.

Options, all open: `OLLAMA_KEEP_ALIVE=-1` in
`~/Documents/Docker/Ollama/docker-compose.yml`; move the scan to the
LLM-free `agent-fleet-scan.timer`; a scanner precheck on ollama `/api/ps`
that refuses dispatch when `size_vram < size`.

### Follow-ups found, not fixed

- A verifier test failure sets `worker-failed`, which is discarded and
  retried; only whitespace/inspect failures get the in-place repair.  The
  repair prompt reads as if it were written for the verifier case.
- `ScanTimeout` subclasses `RuntimeError` and is caught by the
  `except Exception` guards in `reconcile()` and the integration phase, so
  the 600 s deadline does not abandon a scan.
- Workers commit `__pycache__/*.pyc`; `tetris-godot` has no `.gitignore`.

### Open

- PR #6 went green (`ci / unit` push and pull_request both success) and a
  manual scan merged it into `integration`, closed `fleet-l74`, and dispatched
  issue #2 as bead `fleet-3ra`, conversation
  `0d4dc707-2105-4635-99c5-3d30ef8676b5`.  The chain is moving again; #3–#5
  follow on their own.
- The `agent-stuck` label is the resume switch for both new stuck paths:
  fix CI, remove the label, and the bead is claimable again.  There is no
  automatic un-stick on purpose.

## Current handoff — 2026-09-14 autonomous lab run completed

`yalt/agent-integration-lab` completed its six-issue autonomous dependency
chain.  All issues #1–#6 are closed and there are no active lab Beads.  The
remaining open bot PRs are historical/integration artifacts, not failed work:

| PR | Branch → base | CI |
|---|---|---|
| #26 | `fix/issue-2` → `integration` | push and PR checks success |
| #29 | `fix/issue-3` → `integration` | push and PR checks success |
| #32 | `integration` → `master` | push and PR checks success; open for human review |

Do **not** merge #32 automatically.  It is the intended human review point.
Before making further scheduler changes, preserve this completed run as the
end-to-end acceptance baseline.

### Controller changes deployed during this run

All changes are deployed through `OpenHands/devhost/deploy.sh`; the local suite
passed (`python3 -m pytest -q OpenHands/devhost`, 157 tests) after the final
deployment.

- Workers get controller-prepared credential-free workspaces; controller owns
  verification, commit, push, and PR creation.
- Git auth is process-scoped to the exact Gitea HTTPS origin, never written to
  a workspace remote/config.
- A normal worker is registered before Canvas execution starts; interrupted
  pre-start attempts clear their Beads assignee before reopening.
- Terminal candidate recovery is limited to active attempt phases; closed and
  `awaiting-ci` Beads are not re-finalized.
- Failed inspection/verification retains its candidate instead of re-cloning
  over it.  A `verification-failed` candidate now gets one controller-tracked
  in-place repair conversation, then returns through verify/publish/PR.
- Canvas `409 already running` is idempotent success, not a queue failure.
- Merge failures for one green PR are deferred without aborting other merges.
  Gitea may return `405 Please try again later` when a PR is out of merge
  order; this was observed for #26/#29 while #28 merged successfully.
- Lab verification default is `python -m unittest discover -s tests -v`.
  Do not switch it to pytest: bootstrap issue #1 intentionally has zero tests
  and pytest's zero-collection exit caused a candidate publication failure.

### Important caveats / next work

1. Add focused regression tests for the retained-candidate repair state
   machine: whitespace gate failure, one repair launch only, repair success
   publishes exactly one PR, and bounded repair exhaustion remains visible.
2. Make merge selection dependency-aware rather than relying on Gitea's
   listing order plus deferred 405 retries.  The current defer-and-continue
   behavior unblocks work but is not optimal.
3. Review/merge PR #32 manually when ready; it is green and is the final
   `integration → master` review surface.
4. Treat old open PRs #26/#29 as historical artifacts when inspecting the
   completed run; both CI statuses are green.  Investigate cleanup policy only
   if it can be done without losing audit history.


## Current handoff — 2026-09-13 controller-only publication refactor (paused)

### Deployed and proven

The scanner deployment on devhost is healthy. Its controller lifecycle recovery
was proved live on `yalt/agent-integration-lab` PR #23: the local agent ended
in error with a dirty workspace, controller verification passed (`pytest -q`,
35 tests), controller committed/pushed `d5c8658f`, both Gitea checks passed,
the scanner merged into `integration`, closed `fleet-vad`, and dispatched issue
#5. The #5 Canvas conversation is
`115dab0c-cdfe-4e2e-9b39-fd8097103cf3`. Do not roll back the deployed scanner.

Deployed source is the prior, tested recovery implementation. Local workspace
now contains **un-deployed partial changes** attempting the next hardening:
controller-only clone/commit/push credentials. These changes currently fail
focused tests and must not be deployed.

### Local partial refactor — do not deploy

Modified files include `OpenHands/devhost/agent-fleet-scan.py` and
`OpenHands/devhost/fleet/recovery.py`. Partial changes added
`recovery.prepare()`, controller URL helpers, and altered prompts/spawn paths.
They are structurally incomplete; the last focused run had seven failures and
three errors. The changes were never deployed after this work began.

Fresh Astra diagnosis (`/root/credential_boundary_diagnosis`) says replace the
partial approach with one shared terminal-candidate finalizer:

1. Persist one attempt record: kind, conversation, workspace, destination
   branch, starting SHA, base, publication state, and candidate commit.
2. For both normal and CI workers: inspect → credential-sanitized verify →
   commit → push → ensure issue PR exists → await CI. Legacy beads continue on
   the legacy path until migrated.
3. Normal `reconcile()` currently reopens terminal workers without PR; with
   the new prompt that forbids pushing, this deletes a successful candidate on
   next launch. Add normal finalization before the legacy reopen/escalate path.
4. CI preparation must start from the PR **head SHA**, not its base branch.
   Normal work starts from confirmed `integration`.
5. Include issue title/body and configured verifier in normal worker context.
6. Keep the git remote clean at all times. Authenticate only individual
   controller git operations (not a temporary token-bearing remote); scrub
   `GITEA_TOKEN` and controller secrets from verifier environment/errors.
7. After commit/push/PR partial failures, replay by comparing persisted
   candidate SHA with remote branch/PR, not only `git status`.

Required proof before deployment: local bare-Git-remote tests for normal branch
ancestry/publication/one PR; CI work starting from PR-only content; crash
replay after commit, push, and PR creation; and assertions that worker Canvas
payload, git config, verifier environment, and persisted errors contain no
Gitea token. Mock Canvas/Gitea only around that real Git fixture.

### Important operational note

The workflow ledger was paused at the user's request. Resume by reading this
file, inspecting `git diff` (which contains the incomplete local refactor),
and keeping deployment blocked until all focused tests and review pass.

## Current handoff — 2026-09-12 Beads scheduling (resume here)

The fleet scheduler was rebuilt on a Beads work queue. It runs unattended: it
projects Gitea issues into Beads, claims ready work atomically, launches a
worker, merges the worker's pull request when CI is green, and unblocks the next
issue in the dependency chain. Three of the six issues in the test project have
been completed this way with no human action.

Work is on the branch **`feat/beads-scheduling-phase-1`**, 37 commits, 136 tests
passing. Nothing is merged to `master`; the repository had no git history before
this, so `master` holds only the baseline commit.

### One decision is waiting

`yalt/agent-integration-lab` issue #4 is blocked on pull request #23, whose CI is
red. The only remaining defect is that its test file uses `StringIO` without
importing it. The product code is correct — every acceptance criterion in issue
#4 passes when exercised through the installed `pulseboard` console script.

CI remediation is exhausted (2 of 2 attempts). Both attempts diagnosed their bug
correctly and ran out of iteration budget before applying it; the second wrote
out the exact correct fix and then stopped. The proposed change, not yet made:

1. raise `MAX_CI_FIXES` from 2 to 3 — remediation costs GPU time, not money
2. raise the CI-fix `max_iterations` (currently 120) so an agent that has found
   a bug has room to apply and verify it
3. delete the two `<!-- agent-ci-fix -->` marker comments on PR #23 so the branch
   gets a fresh attempt under the larger budget

Point 3 erases a durable attempt record whose purpose is to stop infinite retry
loops, so it is a one-off intervention rather than a habit. If a third attempt
with more room still fails on a missing import, that is real evidence the local
models cannot close this issue unaided — which is a useful result, because this
project exists to test exactly that.

**The operator's standing instruction: this lab stays on local models.** It is a
test of whether they can work a project autonomously. Do not escalate it to
Claude or Codex.

### How the scheduler works now

One scan, every 15 minutes, as a Canvas automation. Phases in order, each
announced in the log as `[phase] <name>`:

1. **prune-workspaces** — delete the workspaces of older automation runs
2. **usage-gate** — subscription spend check
3. **sync** — project Gitea issues into Beads, one way
4. **reconcile** — hand back beads whose worker died without a pull request
5. **integration-merge** — merge green bot pull requests, close their beads
6. **ci-remediation** — spawn a fix agent for a red bot pull request
7. **dispatch** — claim ready work and launch a worker
8. **review-pull** — open one `integration → master` pull request per finished project

Gitea owns issue text, state, labels and the dependency graph. Beads owns every
runtime fact: what is ready, who claimed it, attempt counts, tier, and the Canvas
conversation working it. Nothing writes scheduling state back to Gitea, so no
field has two writers.

Deploy **only** with `./OpenHands/devhost/deploy.sh`. It derives its file list from
the filesystem and verifies checksums.

### Tiers

A bead's tier decides which agent runs it. The ladder is per project, in
`.fleet.json` at the repository root:

| Tier | Agent |
|---|---|
| `local` | Nemotron 3.5 Lightning |
| `local-coder` | `qwen3-coder:30b` |
| `claude` / `codex` | ACP agents, pinned |
| `frontier` | whichever of Claude or Codex has more subscription window left |

Two failures at a tier escalate to the next. At the top of the ladder the bead is
marked `agent-stuck` and left for a human. `agent-integration-lab` is pinned to
`["local", "local-coder"]`, so it can never reach a paid tier.

`qwen3-coder:30b` completed issue #3 after Nemotron failed it four times. The
second local rung earned its place on the first issue it saw.

### Things that fail silently here — every one cost hours

This is the dominant failure mode of this system. Nothing throws, everything
reports healthy, and work quietly stops.

- **The scanner is executed from `~/.openhands/` (dotted), not `~/openhands/`.**
  Deploying to the wrong one changes nothing and looks like a broken feature.
- **Canvas reports `execution_status` in lowercase.** Comparing it against
  uppercase made reconcile inert while its tests passed.
- **`bd ready --claim` skips any bead that already has an assignee**, even an
  open one. Reopening without clearing the assignee strands the work forever:
  `ready` lists it, `claim` refuses it.
- **`bd` rejects metadata keys that do not match `[a-zA-Z_][a-zA-Z0-9_.]*`.**
  The tier `local-coder` produced `attempts_local-coder`, every reconcile raised,
  and because a retained claim is the safe outcome it failed quietly for 7 hours.
- **Gitea ignores `?page` on the issue-comments endpoint** — page 99 returns page
  1. A loop that stopped only on an empty page ran forever. It sat before
  dispatch, so the whole fleet did nothing for 15 hours while reporting scans as
  successful.
- **Never run `bd` as root on devhost.** It writes `.dolt/noms/manifest` as the
  invoking user and locks out uid 10001. Use
  `docker exec openhands-agent-canvas ...` for every host-side `bd` call.
- **`python -m pulseboard` does nothing** — `__main__.py` has no
  `if __name__ == "__main__"` block. Use the installed `pulseboard` script. Two
  wrong diagnoses came from reading that silence as broken code.
- **Canvas materialises a ~500 MB virtualenv per automation run** and never
  removes it. At a 15-minute cron that is ~50 GB/day; it filled the 93 GB disk.

Defences now in place for that class: a `SIGALRM` scan deadline (600s, below the
cron interval) that prints `SCAN ABANDONED` and exits non-zero, timeouts on every
`bd` call, `[phase]` logging, a `QUEUE UNAVAILABLE` message when the queue is
unreachable, and a line naming beads that are ready but not claimable.

### Verify the fleet is alive

```sh
# a healthy scan takes about 5 seconds and ends with [phase] done
ssh yalt@192.168.1.154
docker exec -e GITEA_TOKEN="$(cat ~/.config/agent-fleet/gitea-token)" \
  -e CANVAS_API_KEY="$(sudo cat ~/.openhands/agent-canvas/api-key.txt)" \
  openhands-agent-canvas python3 -u /home/openhands/.openhands/agent-fleet-scan.py --dry-run

# the queue
docker exec openhands-agent-canvas /home/openhands/.openhands/agent-tools/bd \
  -C /home/openhands/.openhands/beads/fleet list --all --json
```

A dry run is read-only and claims nothing.

### Test project state

`yalt/agent-integration-lab` — six chained issues building "Pulseboard", a CLI
task tracker. Dependencies are declared with Gitea's native issue dependencies,
not prose.

- #1, #2, #3 merged into `integration`, which is 12 commits ahead of `master` and green
- #4 blocked on red PR #23 (see the decision above)
- #5, #6 blocked behind #4
- CI is a Gitea Actions workflow; it must `pip install -e .` before running tests
  because the project uses a `src/` layout

**A Gitea Actions runner now exists**: `gitea/act_runner` v0.6.1, container
`gitea-runner` on devhost, registered instance-wide, label `ubuntu-latest` mapped
to `catthehacker/ubuntu:act-latest`. Before it, jobs queued forever and every
merge gate read "no checks". The other runner on that box, `godelve-runner-01`,
is a GitHub runner for an unrelated project and will never serve Gitea.

### Not done

- **ACP has never run a real issue.** Both adapters are configured and were
  verified on a trivial prompt, but no fleet work has gone through them.
- **No subscription usage figure exists.** Headroom's `poll_count` is 0 because
  ACP traffic has never reached it. The scanner now injects `ANTHROPIC_BASE_URL`
  and `OPENAI_BASE_URL` as conversation secrets to route it through Headroom,
  which is untested. Until a figure exists, frontier tiers are claimable only via
  the one-blind-run-per-provider bootstrap.
- **`integration → master` has never been reviewed.** No project has finished.
- Spec: `docs/superpowers/specs/2026-09-10-fleet-scheduling-design.md`. Its claim
  that merging into `integration` will not close the Gitea issue is **wrong** —
  Gitea honours `Closes #N` on merge into any branch, unlike GitHub. The
  never-reopen invariant still holds.

---

State as of 2026-09-12. Written to be enough to resume cold.

Read [README.md](README.md) for what the stack is,
[devhost-agents-runbook.md](devhost-agents-runbook.md) for operating it, and
[agent-fleet-design.md](agent-fleet-design.md) for why it is shaped this way —
noting that its "partition by repository" and "escalation only" sections are
superseded by the spec above.

## Hosts

| | |
|---|---|
| **devhost** `192.168.1.154` | Agents. OpenHands Canvas, Headroom proxy, the fleet scanner, the Gitea Actions runner. SSH as `yalt`, passwordless sudo. |
| **mlbox** `192.168.1.210` | Inference. ollama and other GPU services. Single RTX 4090, 24 GiB. SSH as `yalt`, **sudo needs a password**. Disk at 95%. |
| **Gitea** `gitea.example` | `yalt/agent-integration-lab` (the live test), `yalt/agent-testbed`, `yalt/agent-testbed-2` (descoped), `yalt/Weltbon` (real, not enrolled). |

## Running right now

- Canvas UI: <http://192.168.1.154:8000/canvas> — LAN-open, no authentication, by decision.
- Fleet scan: Canvas automation `427816ee-7f48-40cd-a5c7-a283780d7661`, cron
  `*/15 * * * *`, **enabled**. The `agent-fleet-scan.timer` systemd unit is
  disabled on purpose — do not enable both.
- `gitea-runner` container, `--restart always`.
- Headroom proxy with compression disabled (`--no-optimize`).
- Disk on devhost: ~43 GB free. It was at 100% on 2026-09-11; workspace pruning
  now keeps the newest three automation runs.

## Credentials

| What | Where |
|---|---|
| Canvas API key | `~/.openhands/agent-canvas/api-key.txt` on devhost, mode 600, needs `sudo` |
| Gitea bot token | Canvas secret `GITEA_TOKEN`; also `~/.config/agent-fleet/gitea-token` |
| Claude / Codex subscriptions | `~/agent-fleet/{claude,codex}-home` on devhost, mounted into the container |
| Your own Gitea token | `~/.config/tea/config.yml` on the workstation — needed for runner registration, which the bot token cannot do |

The agent acts as the Gitea account **`openhands-bot`**. A repository is enrolled
when that account is a collaborator **and** the repository defines an `agent`
label. Weltbon defines no such label and is therefore never worked.

## Weltbon

Not enrolled, and left alone. Two bugs in this work reached toward it — a loop
over every tracked repository created an `integration` branch there, and a
"finished project" check nearly opened a pull request on it. Both are fixed and
gated on repositories that have beads. The stray branch was deleted.

PR #61 is still open and unmerged from earlier work. Nothing should merge it
automatically.

## PR #23 recovery proof — 2026-09-13

The third local remediation conversation
`177a8a1b-4b6c-4cba-836b-ece0d41fd19d` ended `error` after leaving a passing,
uncommitted test-only workspace. The controller lifecycle recovered that exact
candidate from `/projects/yalt-agent-integration-lab-pr-23-cifix`, verified it
with `python -m pytest -q` (35 passed), committed/pushed `d5c8658f`, and waited
for both Gitea Actions checks to pass. It then merged PR #23 into `integration`
and closed bead `fleet-vad`; issue #5 was atomically claimed and is running as
conversation `115dab0c-cdfe-4e2e-9b39-fd8097103cf3`.

The scanner now records an additive Beads lifecycle, recovers terminal
`ci-running`/`verifying` candidates, uses unique CI workspaces, honors the
bead's local tier and Gitea's `status` field, serializes controller scans with a
host lock, reconciles interrupted merge/close sequences, and marks exhausted
remediation explicitly stuck. A dry-run mutation bug found during rollout was
fixed and its one accidental label/comment was removed before recovery.

## Open items

1. Decide the three CI-remediation changes above and unblock issue #4.
2. Watch #5 and #6 complete, then review the `integration → master` pull request.
   That is the end-to-end proof the project has never yet produced.
3. Wire and prove one ACP fleet on a real issue, which is also what produces the
   first Headroom usage figure.
4. More samples on Nemotron. It has now failed issues #3 and #4 repeatedly, which
   is evidence against the single-issue benchmark that selected it.
5. Neither devhost nor mlbox has been rebooted since any of this was set up.
6. mlbox disk at 95%. `qwen3:14b` and `qwen3.8:27b` are unusable and removable —
   `qwen3.8:27b` cannot run this agent loop at all, because its chat template
   rejects the mid-conversation system messages OpenHands sends.
