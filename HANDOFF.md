# LocalAIDevStack — handoff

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
