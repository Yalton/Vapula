# Fleet handoff — 2026-10-03 — Fleet Messenger live; beads plan mid-execution — read this first

This section replaces everything below it. Older sections are history.

## Where things are

- **Work branch:** `feat/fleet-messenger`, worktree `.claude/worktrees/fleet-messenger`
  (pushed to origin up to `468f052`+; later commits are local only until the next
  deploy). The main checkout is on `wip/deployed-2026-09-29` (also pushed).
- **Deployed on devhost (192.168.1.154):** Fleet Messenger at
  **http://192.168.1.154:8800** (`fleet-messenger.service`, user unit). Deployed
  commit `3202251` (Local on `nemotron-lightning:128k`, CodeAct). Login: the
  owner's password (set via `python3 -m messenger.passwd`).
- **Canvas** still runs (`openhands-agent-canvas`). Removing it is plan Task 15 of
  the first messenger plan and needs the owner's explicit go-ahead.
- **Gitea:** `gitea.example` (webbox 192.168.1.112, container `gitea`, admin CLI
  via `docker exec -u git gitea gitea admin ...`). Private org `fleet` holds
  messenger-created repos. The messenger uses its own bot token
  `~/.config/agent-fleet/messenger-gitea-token` (scopes: write:organization,
  write:repository, write:issue, read:user); the scanner keeps `gitea-token`.
- **Model:** Nemotron 3.5 Lightning 30B-A3B Q4_0, Ollama on mlbox
  (192.168.1.210:11434), via Headroom on devhost (`172.17.0.1:8787`). Tag
  `nemotron-lightning:128k` (num_ctx 131072, fully resident on the 4090).

## Specs and plans (all on the branch, under docs/superpowers/)

| Feature | Spec | Plan | State |
|---|---|---|---|
| Fleet Messenger | specs/2026-10-02-fleet-messenger-design.md | plans/2026-10-02-fleet-messenger.md | done, deployed (Tasks 14 live check partial, 15 Canvas removal not started) |
| New repos + open access | specs/2026-10-02-messenger-new-repos-design.md | plans/2026-10-02-messenger-new-repos.md | done, deployed, live-tested (`fleet/calc` landed) |
| Beads (plan → one Local worker per bead) | specs/2026-10-03-messenger-beads-design.md | plans/2026-10-03-messenger-beads.md | **mid-execution** (below) |

## Beads plan — exact progress (bead `vap-u8s`)

Executed subagent-driven (owner's choice). Ledger with every ruling, deferred
minor, brief, report and review package:
`.superpowers/sdd/2026-10-03-messenger-beads/progress.md` (git-ignored).
**Read the ledger first; trust it and `git log` over memory.**

| Task | State |
|---|---|
| 0 Local runs on OpenCode (ACP) | complete `26b8bee` — image built and smoke-tested on devhost (`opencode 1.18.23`), **not deployed** |
| 1 Store: beads, planner, bead_seq | complete `fe5a9f0` |
| 2 Plan reading + prompts | complete `7a508a7..c1dd3e8` (1 fix round) |
| 3 bd mirror | complete `f05b39b` (real `bd` verified) |
| 4 Engine planning + thread repo | complete `eb5a407` |
| 5 One worker per bead | **implemented, not yet reviewed** — `d211f47` (665 tests OK). Next step: build the review package `review-package <plan> eb5a407 d211f47` and dispatch the Task 5 review (opus). Implementer notes: stops at publishing/committed with bead_seq = N+1; landing already pushes from the thread repo; added `store.attempt_count`; a queued thread with bead_seq > N errors until Task 6. Report: `task-5-report.md`. |
| 6 Landing, retry, follow-up, restart | not started |
| 7 Server, service, UI | not started |
| 8 Deploy + live check | not started — **ask the owner before pushing/deploying** |

Rulings so far (also in the ledger):
- `worker_events.poll_once` takes `(thread_id, worker, bead_seq)` triples.
- `Engine(beads=False)` flag; production `__main__` passes `beads=True` (keeps old
  single-session engine tests valid). Tasks 5/6 tests pass `beads=True`.
- Task 5 must make `_ensure_thread_repo` atomic (prepare into `.tmp`, rename).
- Tasks 5/6 test bodies are written by implementers to the plan's listed
  assertions; reviewers check each exists.
After Task 7: final whole-branch review (opus) over `3928d47..HEAD`, one fix
wave, then Task 8 with the owner.

## Owner decisions this session (do not re-ask)

- Replace OpenHands Canvas with Fleet Messenger; keep agent-server headless in
  workers. Threads Slack-style; direct tasks steerable; agents never ask questions.
- Direct tasks: no Gitea issue, event-driven (no 15-min timer), PR into
  `integration` for existing repos.
- Empty repo field → new private repo in Gitea org `fleet`, verified work pushed
  straight to `main`. Any bot-writable repo allowed. Gitea only (GitHub later).
- Local switches to **OpenCode over ACP** (spike: OpenCode 3/3 vs CodeAct 1/3 on
  Allstotle #4). Local uses `nemotron-lightning:128k`.
- Beads: frontier (Claude/Codex via broker, ≤200k tokens) plans, falling back to
  Local, then a single bead; one fresh Local worker per bead; one landing per
  thread. Scope: Local contact only.

## Known follow-ups (beads)

`vap-y49` always-failing launch loops · `vap-dfd` Gitea outage during import
burns an attempt · `vap-2av` retry after push rejection gets empty-repo wording ·
`vap-tc4` non-string instruction → 500 · `vap-27m` steering message shown
twice · flaky `test_recovery ... does_not_follow_worker_symlinks` (~1 in 4 full
runs) · `vap-805` (messenger umbrella), `vap-186` (new repos), `vap-u8s`
(beads).

## Gotchas learned

- **Never `pkill -f`/`pgrep -f` over ssh with a pattern that appears in your own
  command line** — it kills the ssh session. Match with `ps -eo args | grep "[x]yz"`.
- The messenger's orphan reaper stops, within a minute, only `fleet-direct-*`
  containers its own store recorded for a finished attempt (names are recorded
  before `docker run`). Containers it never named, from another controller or a
  manual debug run, are left alone and must be stopped by hand.
- Firefox closes an EventSource after ~15 s of silence; the server keepalive is 5 s.
- `fleet-worker:latest` is the pinned image; `worker-image.env` stores its bare
  digest, which `docker build FROM` cannot resolve — build from the tag.
- Live messenger DB: `~/.local/state/fleet-messenger/messenger.db` on devhost.
- Spike leftovers on devhost: `/tmp/oc-spike` and image
  `fleet-worker-opencode-spike:latest` (throwaway, safe to delete).

---

# Fleet handoff — 2026-09-26 — Canvas Fleet page, mid-build — read this first

## What is being built (bead `vap-mcj`)

The user wants to watch fleet agents in the OpenHands Canvas UI, **watch only**
(no pausing or messaging workers from Canvas). The design was agreed section by
section, and the spec and plan are approved:

- Spec: `docs/superpowers/specs/2026-09-26-fleet-canvas-view-design.md`
- Plan: `docs/superpowers/plans/2026-09-26-fleet-canvas-view.md`

Both files are committed on the feature branch. Copies also sit untracked in
this checkout. In short:

- The scanner records each worker in a controller-only registry
  (`~/agent-fleet/view/registry.json`, 0600).
- A new host service, `fleet-view`, polls each worker's API and writes
  redacted JSON to `~/openhands/projects/.fleet-view/`, which Canvas sees as
  `/projects/.fleet-view`.
- A Canvas extension "Fleet" page reads that JSON through Canvas's file API.

A spike on 2026-09-26 proved that Canvas 1.17 renders extension pages and can
read files this way. The spike extension was uninstalled afterwards.

## Where the work is

- Worktree: `.claude/worktrees/fleet-canvas-view`, branch
  `feat/fleet-canvas-view`, based on master `4eb6255`. The branch is local only.
- The user authorized commits **on this branch only**. No push, merge or PR
  without asking.
- `.claude/worktrees/` is ignored via `.git/info/exclude`.
- Execution method: **subagent-driven development** (the superpowers skill),
  which the user chose. The ledger, with every ruling, deferred minor finding,
  task brief, report and review diff, is in the worktree at
  `.superpowers/sdd/2026-09-26-fleet-canvas-view/progress.md` (git-ignored).
  **Read the ledger first.**

| Task | State |
|---|---|
| 0 Branch and baseline | done (358 tests) |
| 1 `fleet/view_registry.py` | done, reviewed clean (`b1a4f75`) |
| 2 `fleet/view_events.py` (steps + redaction) | done, 1 fix round, reviewed clean (`61c86d1..f0fa3d4`) |
| 3 `fleet/view.py` (fleet-view loop) | committed `49c6a86`; **fix round 1 interrupted** |
| 4 Scanner wiring (`start_isolated` / `stop_and_revoke`) | not started |
| 5 Canvas extension `canvas-extension/fleet/` | not started |
| 6 `fleet-view.service` + `deploy.sh` | not started |
| 7 Deploy + Playwright live check | not started; **ask the user before deploying** |

## Exactly where it stopped

The Task 3 review found three operational bugs. All three were in the plan
itself, and I ruled they get fixed:

- A Docker failure falsely marks live workers stopped.
- One hung worker stalls the whole page.
- One malformed response aborts the cycle for every worker.

Nine fix items went to the implementer. They are recorded as the Task 3
`Ruling:` lines in the ledger:

1. A strict `docker_running()`. When Docker's state is unknown, stop nobody.
2. A 4 s request timeout for view polls. Status is read via `_request`.
3. Per-worker `except Exception`, `.get()` on registry entries, and hardening
   against non-dict responses and unhashable ids.
4. Tests that honour paging, `timestamp__gte` and the event trim.
5. One final poll when `stopped_at` is first seen.
6. Fetch status before appending events.
7. Unlink pruned stream files after `index.json` is written.
8. Set the view dir and `workers/` to 0755.
9. Clamp the poll interval to at least 1 s.

Both the implementer and the reviewer then hit the API session limit. The
worktree has **uncommitted** partial work:

- `fleet/isolation.py`: optional `timeout` kwarg on `_request` (done).
- `test_fleet_isolation.py`: a test for that.
- `test_fleet_view.py`: the new tests are written and **RED** (4 fail,
  3 error, as expected). `fleet/view.py` has **not** been changed yet.

To resume:

1. Dispatch a fresh implementer to finish fix round 1: make those tests pass
   in `fleet/view.py`, run the full suite, and commit as
   `fix: keep fleet-view accurate when Docker or a worker misbehaves`.
2. Run a scoped re-review over `49c6a86..HEAD`.
3. Continue Tasks 4–7.

For each task, run the skill's `scripts/task-brief` and `scripts/review-package`
against the plan in the worktree.

Checked live: Canvas agent-server 1.46 `events/search` accepts
`sort_order=TIMESTAMP` with a naive `timestamp__gte`, returns events oldest
first, and pages with `next_page_id`.

## Beads filed this session

- `vap-1vw`: the worker prompt leaks host paths and `bd` commands. The source
  is likely `spawn()`, which builds `memory_step`.
- `vap-6va`: worker conversation state lives inside the candidate checkout.
- `vap-wcp`: show live broker token use per running worker.

## Still waiting on the user

`vap-jug` (P0), the old Canvas "Agent fleet scan" automation, is still running
every 15 minutes. It showed failures in the Canvas sidebar on 2026-09-26.
Details are in the section below.

---

# Fleet handoff — 2026-09-25 (evening)

## Stop points needing a decision (do these before anything else)

1. **Old Canvas automation is still a second scheduler** — bead `vap-jug` (P0).
   Canvas automation "Agent fleet scan" (cron every 15 min) still runs the
   pre-migration scanner `~/.openhands/agent-fleet-scan.py` (dated 2026-09-21)
   with its own Beads queue under `~/.openhands/beads`. Since 2026-09-22 it ran
   356 times (313 completed), started Canvas conversations on 2026-09-24, and
   its latest runs time out. It can double-claim issues the real host controller
   works (Allstotle included). **Not yet disabled — waiting on the user.**
   - Disable in the Canvas UI: Automate → "Agent fleet scan" → off. Or set
     `enabled = 0` for id `427816ee7f4840cda5c7a283780d7661` in
     `~/.openhands/automation/automations.db` and restart Canvas.
   - Then check: no new "Agent fleet scan" conversations; Allstotle issues have
     no duplicate claims or PRs (Gitea issue comments, open PRs).

2. **Fleet work is not visible in the Canvas UI** — bead `vap-mcj` (P1).
   The user expected to watch agents in Canvas. Since the isolation work
   (2026-09-21/22), each worker is a standalone `openhands-agent-server`
   container started by the host controller — still OpenHands, but not a Canvas
   conversation, so Canvas shows nothing. This consequence was never called out
   to the user when the isolation direction was agreed; that was a miss.
   Decide with the user how they want to see work, e.g.:
   - register/mirror worker conversations into Canvas (read-only view),
   - a `fleet status` command or small page (issues, workers, phase, usage),
   - phase comments on the Gitea issue.

## How to see what the fleet is doing today (until vap-mcj is done)

```sh
# Scanner decisions (claims, publishes, merges, capacity):
ssh yalt@192.168.1.154 'journalctl --user -u agent-fleet-scan.service --since "-2h" -o cat | grep -vE "^\[phase\]"'
# Live worker containers:
ssh yalt@192.168.1.154 'docker ps --filter name=fleet-worker-'
# One worker's agent log:
ssh yalt@192.168.1.154 'docker logs --tail 50 fleet-worker-XXXX'
# Claude/Codex traffic per worker (tokens, status):
ssh yalt@192.168.1.154 'journalctl --user -u fleet-broker.service --since "-2h" -o cat'
# Subscription windows:
ssh yalt@192.168.1.154 'cd ~/agent-fleet/controller && python3 -c "from fleet import broker_client as b; print(b.status())"'
```
Results also land in Gitea: PRs into `integration`, then one review PR to
`master` when a chain completes.

## Allstotle (the real project) — in progress

- Repo: `yalt/Allstotle` (private), local clone
  `/home/user/Documents/Projects/Tech/web/Allstotle`. Spec:
  `learning_os_spec_v2.md`. Scaffold commit `da8881e` (package `learning_os`,
  CI, `.fleet.json`, ladder local → local-coder → frontier).
- 14 issues (#1–#14) published with Gitea dependencies and tier labels
  (M1 loop + M2 FSRS; 9 are `tier:claude`). User accepted that this builds M1
  before the spec's own M-1/M0 manual validation.
- State at 14:52 CDT: #7 (LLM adapter, Claude) verified and merged as PR #15.
  #1 (storage, local) returned unchanged once and is re-running on the local
  tier. Claude's 5-hour window hit 100% (weekly 14%), so Claude issues wait for
  the window to fall under 70%; Codex weekly 98%.

## Credential broker — done and merged

Merged to master as PR #2 (`7b4d11a`) and deployed. Canvas no longer mounts the
old Claude/Codex homes (PR #3, `4eb6255`; backup
`~/openhands/compose.yaml.bak-20260925` on devhost). The old home directories
still exist on disk. Details, operating commands, and proof are in the
2026-09-25 section below. Parked: budget-cap E2E (`vap-ia4`).

## Open beads (local stealth workspace, `bd list --status open`)

`vap-jug` (P0) old Canvas automation · `vap-mcj` (P1) Canvas visibility ·
`vap-ia4` cap E2E · `vap-dna` broker→Headroom path · smaller hardening:
`vap-ni0 vap-746 vap-1nm vap-6gw vap-8kq vap-9i3 vap-9ng vap-qcz
vap-e4d vap-ehx`.

## Working-tree notes

- Vapula is on `master`, in sync with origin; only `.claude/`
  headroom markers and `.serena/` are dirty (unrelated, never commit).
- SDD ledger for the broker plan (rulings, reviews):
  `.superpowers/sdd/2026-09-23-fleet-credential-broker/progress.md`
  (git-ignored; delete once vap-ia4 is done).

---

# Fleet handoff — 2026-09-25 — credential broker deployed; frontier tiers enabled

## Current status

The fleet credential broker is built, reviewed, and running on devhost. Claude
and Codex workers now reach their subscriptions only through it: each attempt
gets a random per-worker token with a token budget and deadline, the real OAuth
token stays in the broker, and the scanner revokes the grant whenever a worker
stops. Spec: `docs/superpowers/specs/2026-09-23-fleet-credential-broker-design.md`;
plan: `docs/superpowers/plans/2026-09-23-fleet-credential-broker.md`.

### What is running on devhost

- `fleet-broker.service` (user unit): worker listener `172.17.0.1:8790`, admin
  socket `~/agent-fleet/broker/admin.sock` (0600), logins in
  `~/agent-fleet/broker/credentials/{claude,codex}/` (0600 files, 0700 dirs).
- Workers run the pinned image recorded in `~/.config/agent-fleet/worker-image.env`
  on the `fleet-workers` network (`enable_icc=false`), with their agent server
  keyed by `OH_SESSION_API_KEYS_0`.
- The scanner reads subscription usage from the broker; the Canvas-owned
  `~/agent-fleet/claude-home` and `codex-home` are no longer read by fleet code.

### Proven live (2026-09-24)

- Worker container cannot see the broker home or admin socket; unknown token
  401; real grant 200; revoked grant 401; worker-to-worker traffic blocked;
  unkeyed agent-server call 401.
- Claude E2E: `yalt/agent-integration-lab#39` → PR #40 verified, CI green,
  merged; bead usage recorded (5 requests, 42,500 in / 831 out).
- Broker journal holds no token strings.

### Operating it

- Re-login a provider: `ssh -t yalt@192.168.1.154 'cd ~/agent-fleet/controller && set -a && . ~/.config/agent-fleet/worker-image.env && set +a && python3 -m broker.login claude'` (or `codex`).
- Status: `ssh yalt@192.168.1.154 'cd ~/agent-fleet/controller && python3 -c "from fleet import broker_client as b; print(b.status())"'`.
- Deploy: `bash controller/deploy.sh` (restarts the broker only when its
  files changed and no fleet worker is running; refuses a `fleet-workers`
  network that allows inter-container traffic).
- Per-project caps: `.fleet.json` `broker_budget` (default 3,000,000 tokens)
  and `broker_deadline_seconds` (default 7,200); `verify_timeout_seconds`
  (60 to 3,600; default `FLEET_VERIFY_TIMEOUT`, 300) for a slow verify command.

### Open follow-ups (local Beads, prefix `lads`)

- `vap-ia4` run the budget-cap E2E once Claude is back under the 70% gate
  (parked 2026-09-25: Claude weekly 75%, Codex weekly 97%).
- `vap-dna` point the broker at a loopback-only Headroom or the vendors.
- `vap-ni0`, `vap-746`, `vap-1nm`, `vap-6gw`, `vap-8kq`, `vap-9i3`,
  `vap-9ng`, `vap-qcz`, `vap-e4d`, `vap-ehx`: smaller hardening items.
- Not done, needs a decision: `OpenHands/devhost/compose.yaml` (since removed with Canvas) still mounts the
  old Claude/Codex login homes into the Canvas container.

---

# Fleet handoff — 2026-09-23 (afternoon) — security fixes deployed and proven

## Current status

Both blocking review findings from this morning are fixed, reviewed,
deployed to the host controller, and proven by a fresh E2E. Nothing is
committed yet.

- Worker `.git` code execution: `recovery.import_candidate(worker_dir, ...)`
  reads the stopped worker checkout as plain files only (rejects symlinks,
  special files, and unreadable directories), copies into a fresh controller
  clone at `starting_sha`, and runs Git only there (`inspect_trusted()`).
  `recovery.inspect()` is removed. Regression:
  `test_worker_git_configuration_is_never_executed_by_the_controller`.
- Runtime exclusion: agent-server state lives at candidate-relative
  `workspace/conversations/` (not a top-level `conversations/`). Defined once as
  `isolation.RUNTIME_STATE`; recovery and verifier both use
  `isolation.is_runtime_path()`. `src/conversations/` and a top-level
  `conversations/` are source.
- Local suite: 206 passed. Two focused reviews: no blocking findings.
- E2E: Gitea `yalt/agent-integration-lab#35` → worker → controller verified and
  published `943718b702e3` → PR #36, CI green, merged into `integration`.
  The first finalize attempt failed with EACCES on
  `workspace/conversations/...`; that exposed the wrong runtime path and was
  fixed before the successful retry.

### Follow-ups (resolved 2026-09-23 evening, commit 5f59dfe)

Tracked in the local stealth Beads workspace (prefix `lads`); all closed.

- Unused `_terminate_process_group()` removed.
- agent-integration-lab tests use temporary data files; `.pulseboard.json` is
  untracked and ignored (PR #37).
- Worker symlinks: in-checkout links import as links, ignored escaping links
  are dropped, tracked escaping links are refused; writes refuse symlinked
  ancestors; discovery intake uses `O_NOFOLLOW`.
- Gitea 405 merge retries: unmergeable green bot PRs are skipped; orphans are
  closed; live candidates go stuck after two scans on the same head. Stale PRs
  #26/#29 closed.
- Review PR #32 conflict resolved by PR #38 (master merged into integration);
  #32 is mergeable and awaits human review.

---

# Fleet handoff — 2026-09-23 (morning) — superseded by the section above

## Current status

The host controller migration, controlled E2E, and baseline tests succeeded,
but the final security review found two blocking defects. **Do not describe
this isolation work as complete or deploy further changes until they are
fixed and reviewed.**

### Proven completed evidence

- Dedicated Gitea issue `yalt/agent-integration-lab#33` produced PR #34.
  The controller verified and published commit `3c339523e9d6`; CI went green
  and the controller merged it into `integration`.
- The project verifier configuration was published to the *default branch*
  (`master`), because `project_settings()` fetches `.fleet.json` without a
  ref. The working command is:

  ```sh
  PYTHONPATH=src python -m unittest discover -s tests -v
  ```

- The real disposable network-isolated verifier passed all 28 Pulseboard
  tests. Full local devhost regression suite passed: **199 tests**.
- Host Beads `fleet-7i4` (verifier config) and `fleet-2rl` (#33 E2E) are
  closed. #34 is closed/merged.

### Blocking review findings

1. **Controller code execution through worker `.git` (critical security).**
   `fleet/recovery.py:inspect()` executes `git rev-parse`, `git status`,
   `git rev-list`, and `git diff` inside a worker-writable checkout. A worker
   can set `core.fsmonitor` or another executable Git setting and cause the
   host controller to execute worker-controlled code before trusted import.

   Required fix: never invoke Git in a worker checkout. Stop the worker, make
   a filesystem-only safe snapshot (reject symlinks; exclude `.git` and only
   root runtime state), import it into a freshly cloned controller checkout,
   then use Git **only on that trusted clone** to derive changes/deletions and
   run `diff --check`. Preserve no-worker-change behavior without calling Git
   on the candidate. Add a malicious `.git/config`/fsmonitor regression that
   proves controller import does not execute it.

2. **Over-broad `conversations` exclusion (critical data integrity).**
   The verifier previously used `shutil.ignore_patterns("conversations")`,
   which would omit a legitimate `src/conversations/` subtree. A local,
   unverified correction was just made in `fleet/isolation.py`: a root-aware
   `ignore_runtime()` callback excludes only `workspace/conversations`.

   Required test: root `conversations/` runtime data is excluded, while a
   tracked/nested `src/conversations/...` file is copied, verified, and
   imported. Confirm recovery import uses the same root-only rule.

### Important current local state

- `OpenHands/devhost/fleet/isolation.py` has the root-aware verifier callback
  edit, but it has not received regression coverage or a post-fix review.
- An attempted broad rewrite of `recovery.inspect()`/`import_candidate()` to
  eliminate worker Git reads did **not** apply. The dangerous code is still
  present; start from the review finding above rather than assuming it is
  fixed.
- Preserve unrelated dirty worktree changes. Do not reset/checkout/clean.

### Safe continuation order

1. Read `recovery.inspect`, `recovery.import_candidate`, `recovery.prepare`,
   and `agent-fleet-scan.finalize_terminal_candidate` together.
2. Replace worker-side Git inspection with controller-side comparison after a
   safe filesystem import; add malicious-Git and deletion regressions.
3. Add the nested `src/conversations` import/verifier regression.
4. Run focused recovery/isolation/scanner tests, then the full devhost suite.
5. Request a focused security re-review. Only then deploy host source and run
   a controlled fresh E2E (do not reuse #33 as proof of the security fix).

### Remote details

- Host: `yalt@192.168.1.154`
- Controller source: `/home/user/agent-fleet/controller`
- Candidate workspaces: `/home/user/openhands/projects`
- Host Beads: `/home/user/agent-fleet/beads/fleet`
- Controller token: `/home/user/.config/agent-fleet/gitea-token` (never print)
- Deploy command: `bash controller/deploy.sh`
- Do not query host `bd` while `agent-fleet-scan.service` is active; embedded
  Dolt access contends with the controller.

---

# Fleet handoff — 2026-09-22

## 2026-09-22 pickup state — isolation migration incomplete; do not deploy

The existing 2026-09-21 hardening work remains unreviewed/un-deployed. Today
added the first controller-isolation foundations, but **did not complete the
worker lifecycle migration**. Do not deploy or enable the changed service yet.

### What changed and is locally checked

- Added `OpenHands/devhost/fleet/isolation.py`:
  - `start_worker()` defines a disposable agent-server container with only the
    candidate checkout bind-mounted at `/workspace`, no Docker socket, dropped
    capabilities, no-new-privileges, PID/CPU/memory limits, an empty tmpfs
    home, and loopback-only API publication.
  - `verify()` copies the candidate to a fresh snapshot, runs it in a
    disposable container with `--network none`, and discards all mutations.
- `fleet/recovery.py` now invokes that isolated verifier. Its focused tests and
  the new `test_fleet_isolation.py` passed (17 tests); full local fleet suite
  passed earlier with **187 tests**.
- The real verifier probe passed: a no-network container saw its copied
  candidate, had UID 10001, and did not see `.claude`.
- `agent-fleet-scan.service` was changed toward host-controller execution and
  `deploy.sh` toward `/home/user/agent-fleet/controller`; neither has been
  deployed after these changes.
- `WORKSPACE_ROOT` was added to the scanner. Its correct remote value is
  `/home/user/openhands/projects`, not `/home/user/agent-fleet/projects`.

### Remote facts established

- Canvas currently mounts `/home/user/openhands/projects` as `/projects`.
- `/home/user/.openhands` is mode `0700` and owned by the Canvas UID, so `yalt`
  cannot run controller source from there.
- Created the dedicated trusted controller directory:
  `/home/user/agent-fleet/controller` (`0750`, `yalt:yalt`).
- Existing `/home/user/agent-fleet` is Canvas-owned; do not change its OAuth
  homes. Candidate workspaces stay at `/home/user/openhands/projects`.

### Critical review findings still open

1. The scanner still launches normal, CI-repair, and retained-candidate work
   through credential-bearing Canvas calls. `isolation.start_worker()` is not
   wired into a complete persistent lifecycle.
2. The scanner must persist controller-only worker metadata in Beads:
   `worker_container`, `worker_endpoint`, `worker_key`, and `conversation_id`.
   Reconcile/finalize must reconstruct the handle, query `worker_status()`,
   stop the container on terminal state, then retain the existing verify/
   commit/push flow. Crash cleanup must fail visible/recoverable, never silently
   reopen a running worker.
3. Apply the same runtime abstraction to `spawn_ci_fix()` and
   `repair_retained_candidate()`; remove their Canvas calls and old
   `run_conversation()` assumptions.
4. Fail closed `claude`, `codex`, and `frontier` before launch until a real
   credential broker exists. Do not mount OAuth homes into any worker.
5. Only after all paths use the runtime: deploy host-controller source,
   run host-context `--max-spawn 0`, then one controlled local-tier E2E issue,
   full suite, and a focused security/correctness re-review.

### Important failed/partial attempt

An attempted normal-dispatch substitution was reverted because it changed
`spawn()` to return `Worker` while dispatch/reconcile still expected a Canvas
conversation ID. The scanner compiles now. Keep the lifecycle conversion as
one coherent patch; do not partially switch `spawn()` alone.

### Safe pickup sequence

1. Read `spawn`, `spawn_ci_fix`, `repair_retained_candidate`, `reconcile`, and
   `finalize_terminal_candidate` together.
2. Introduce helper(s) to serialize/deserialize `isolation.Worker` metadata and
   obtain terminal status; add focused tests before switching any call site.
3. Convert normal dispatch, then CI repair, then retained repair. Remove Canvas
   lifecycle calls only after their replacement is tested.
4. Update deploy service/source location consistently and prove host service
   can read source, use Docker, use Beads, and access the existing workspace.

### Worktree and tracking note

`bd where` reports no active local Beads workspace; do not run `bd init`
without explicit direction. Preserve all pre-existing unrelated changes listed
below. No destructive Git cleanup was performed.

---

# Fleet handoff — 2026-09-21

## State at pause

The fleet is operational, but the next authorized hardening work is deliberately
paused for a reboot. Do not deploy the current local worktree as-is: it contains
an incomplete larger hardening batch and unrelated user changes.

The user agreed to the security direction: isolate workers and verifiers, and
fail closed for frontier ACP work until a credential broker exists. Do not retain
the current OAuth-mounted frontier-worker arrangement merely for convenience.

## What is deployed and proven

- Gitea fleet controller scans via `agent-fleet-scan.timer` on devhost
  (`yalt@192.168.1.154`), using `openhands-agent-canvas`.
- The scanner handles labeled Gitea issues, Beads dependencies,
  controller-owned verification/publication, integration-branch PRs, and one
  human-facing integration-to-default review PR.
- Tier labels are semantic: `tier:local`, `tier:frontier`, etc. `frontier` is
  resolved at dispatch from direct Claude/Codex usage polling.
- Claude was reauthenticated successfully on 2026-09-21. A real no-spawn scan
  reported `claude 5h 40% / 7d 85%; codex 7d 35%`. Claude is currently excluded
  only because 85% weekly use is above the capacity threshold, not because auth
  is broken.
- Current deployed scanner hardening:
  - `ScanTimeout` bypasses ordinary operational-error handlers.
  - verifier commands have a 300s timeout and terminate/reap their full process
    group.
  - local focused tests: 131 passed; complete suite: 186 passed.
  - remote checksum/in-memory compile and real `--max-spawn 0` controller scan
    passed.

## Security finding and approved direction

Current Canvas design is *not* a true worker security boundary:

- `OpenHands/devhost/compose.yaml` mounts Canvas state, all `/projects`, and both
  OAuth homes into `openhands-agent-canvas`.
- Normal, CI-repair, and retained-candidate conversations use
  `LocalWorkspace("/projects")` inside that credential-bearing container.
- `fleet/recovery.py` verifies candidate-controlled code in the controller
  process.
- Controller Git operations currently run against worker-writable repositories.

Required target design:

1. Move the trusted controller/launcher to the host. It owns Gitea token, Beads,
   source, clean Git checkouts, Docker control, and publication.
2. Launch one disposable container per worker attempt with only that candidate
   directory mounted, optional module references read-only, empty home, no Docker
   socket, dropped capabilities, resource limits, and allowlisted environment.
3. Launch a separate fresh verifier container against a frozen candidate copy;
   it has no network by default and its mutations are discarded.
4. Stop each worker completely before collection. Import only safe candidate
   files into a clean controller checkout; never trust worker `.git`, hooks,
   config, symlinks, or background processes.
5. Until an OAuth credential broker is designed and proven, reject
   `tier:claude`, `tier:codex`, and `tier:frontier` dispatches rather than mount
   `.claude` / `.codex` in worker containers. Local workers remain supported.

The broker is future scope. Docker mount changes alone do not protect OAuth
credentials because ACP agents can read credentials made available to them.

## Un-deployed local work

`OpenHands/devhost/agent-fleet-scan.py` and
`OpenHands/devhost/test_agent_fleet_scan.py` contain discovery intake hardening.
It is local only and has not been reviewed or deployed as part of isolation.

It adds:

- Pagination of all open `agent` issues (up to 100 pages) before discovery-marker
  replay detection.
- In-memory marker registration after a successful create, so duplicate rows in
  one `.fleet-discoveries.json` do not create duplicate Gitea issues.
- Tests for a duplicate row and a marker found on page two.

Focused check already run successfully:

```bash
python3 -m unittest OpenHands/devhost/test_agent_fleet_scan.py
# 119 OK at handoff time
```

Do not deploy this patch independently without review and the full suite.

## Remaining approved hardening work

1. Implement and prove the worker/verifier isolation target above.
2. Pin merge eligibility to the PR's exact candidate SHA and an explicit,
   project-configured list of required CI contexts. Enable matching Gitea branch
   protection; absent configuration must fail closed.
3. Finish discovery intake replay safety, including ambiguous POST retry and
   pagination proof, then deploy it with the isolation batch.
4. Run fault injection: restart Canvas/Gitea/Beads mid-run; stale CI/head
   movement; rejected OAuth refresh; worker/verifier timeout; malicious Git
   config/hooks/symlinks/background processes. Each must leave visible,
   recoverable controller state.
5. Request one focused security/correctness review after implementation, then
   deploy and run a no-spawn production scan plus one controlled local-tier
   end-to-end issue.

## Reboot/resume checklist

On devhost after reboot:

```bash
ssh yalt@192.168.1.154 '
  docker ps --format "table {{.Names}}\t{{.Status}}"
  systemctl --user is-active agent-fleet-scan.timer
  systemctl --user is-enabled agent-fleet-scan.timer
'
```

Expected: `openhands-agent-canvas` is running and the scanner timer is active
and enabled. Do not run a normal scan until reviewing active Beads/workflows;
it may claim work. A safe controller health check is:

```bash
ssh yalt@192.168.1.154 \
  'cat /home/user/.config/agent-fleet/gitea-token | \
   docker exec -i openhands-agent-canvas python3 -u \
   /home/openhands/.openhands/agent-fleet-scan.py --token-stdin --max-spawn 0'
```

## Useful paths

- Local project: `/opt/vapula/OpenHands/devhost`
- Deployed controller source: `/home/user/.openhands/` on devhost, mounted in
  Canvas at `/home/openhands/.openhands`.
- Deploy after review/tests only: `bash OpenHands/devhost/deploy.sh`
- Host-only fleet Gitea token: `/home/user/.config/agent-fleet/gitea-token`.
  Never print it or expose it to workers.
- Gitea API on devhost: `http://127.0.0.1:3003/api/v1`.
- Remote Beads controller database:
  `/home/openhands/.openhands/agent-tools/bd -C /home/openhands/.openhands/beads/fleet`
- Claude and Codex persistent homes are controller-only in the target design:
  `/home/openhands/.claude`, `/home/openhands/.codex`.

## Worktree caution

Preserve unrelated user changes:

- `.claude/.headroom_wrap_marker.json` and
  `.claude/.headroom_wrap_owners.json` are deleted.
- `.claude/settings.local.json` is modified.
- `.serena/` is untracked.

Relevant fleet changes are also uncommitted. Do not use destructive Git cleanup
commands.
# Fleet handoff — 2026-09-29 — paused at user request — read first

The user explicitly paused work because context was filling. Do not resume implementation, deployment, or external writes until they ask. This section supersedes older entries below. The workflow ledger is session `01a0dfae-1576-7201-82b2-e4e021198113`, epoch 28; its pending work must be reconciled on resume. Durable local tasks are Beads `vap-4wy` (permanent fleet stalls) and `vap-0ck` (independent watchdog). The user explicitly approved (a) progress mirrored into **normal Canvas conversations** for isolated per-ticket workers and (b) creation of a private `openhands-bot/agent-fleet-ops` repository for one watchdog issue. Neither has been implemented yet.

## What is live and proven

- Allstotle #9 recovered after a failed first local merge-conflict attempt. The first Canvas worker hit `MaxIterationsReached` and damaged `storage.py`; no candidate was published. After a read-only Astra diagnosis, a coordinated shared-Canvas restart fenced that worker: all 104 conversations were non-running beforehand, old container PID exited, Canvas restarted with history intact. A stale live-worker pointer was cleared in Beads, while the old conversation ID stayed in notes.
- One expert-guided bounded retry ran in fresh workspace `/home/user/openhands/projects/yalt-Allstotle-pr-25-conflict-2`, Canvas conversation `efa0b794-00df-475e-a03e-9daf33f72b17`. It finished naturally. Controller imported into a trusted checkout, ran the actual isolated verifier, and pushed PR #25 head `02b793cd781a5f5526a2bee72848ccb39fb075c9`, a two-parent commit of PR head `cdc1239913731491aa85b33778a45a84196b9266` and integration base `b26934e798e6e8e3540672e2dcb0675654b6f6d3`. Both current-head CI contexts passed; PR #25 merged; Gitea #9 and Bead `fleet-x2y` closed.
- #10 is now ready but unclaimed due the configured **frontier capacity** gate. #12 is still `quiescence-blocked` after `MaxIterationsReached`; #13 is blocked by #12. Do not silently retry #12 in shared Canvas. Scanner timer remains active, last observed scanner service success. No per-ticket isolation is live yet.
- Deployed scanner has successful-run heartbeat at `/home/user/.local/state/agent-fleet/last-successful-scan` and the one bounded conflict retry/prompt. Production source `/home/user/agent-fleet/controller/agent-fleet-scan.py`. Backups `agent-fleet-scan.py.pre-heartbeat-20260929` and `.pre-conflict-retry-20260929` in that directory.

## Local work not yet complete

- Worktree: `.claude/worktrees/fleet-canvas-view/OpenHands/devhost` (many pre-existing dirty files; preserve them). `agent-fleet-watchdog.py`, `.service`, `.timer`, and `test_agent_fleet_watchdog.py` are new. The watchdog script was copied to the host for `--dry-run` only; its systemd timer/service were **not installed or enabled**, and no ops repo or issue was created. Latest local watchdog edits after the last host copy are not deployed.
- Host dry-run, before the latest fixes, correctly named #10 ready/unclaimed, #12 stalled, #13 blocked, plus old tetris-lab and agent-testbed stalls. Focused tests most recently passed: 20 tests from `test_agent_fleet_scan.IssueHealthTests` plus `test_agent_fleet_watchdog.py`. `systemd-analyze verify` passed for new units. `bd list --limit 0` and `bd ready --limit 0` were tested against installed host CLI.
- Astra high-risk review identified four watchdog defects: incomplete Gitea issue pagination could duplicate the ops issue; Beads reads silently truncated at defaults; deep blocked descendants were missed; repeated retry metadata updates could mask a stall. Local patches now add persisted issue identity plus fail-closed search, `--limit 0`, transitive blockers, `agent-stuck` recognition, and `phase_started_at` tracked by scanner. Added focused tests. These corrections have **not had scoped Astra re-review or deployment**.
- A full `python3 -m unittest discover -q` returned exit 1 after the corrections. A rerun filtered for failures also exited 1, but tool output was compressed before the failure details could be read. The next step is to isolate and fix those failures; do not claim the full suite passes. No command is currently known to be running.

## Resume sequence

1. Inspect the workflow ledger and `bd show vap-4wy vap-0ck`; honor the pause until user explicitly resumes. Read this section, then inspect the actual local diff and failing full-suite cases without rewriting unrelated dirty files. Fix the full-suite regression, rerun focused/combined checks, and request a **scoped re-review** of Astra's four findings.
2. Implement per-ticket process isolation with a normal Canvas-list conversation that **mirrors progress** (user's explicit choice). Keep one ticket's tools out of the shared Canvas process. Establish a production-path fixture, then safely fence/retry #12; prove timeout cannot become a permanent silent stall. Do not promise full native tool-by-tool Canvas interaction: user chose a progress mirror.
3. Create the explicitly approved private `openhands-bot/agent-fleet-ops` Gitea repo. Install/enable the independent watchdog service/timer, use one ongoing ops issue, and prove stopped-scanner alert, stale/blocked chain, idempotence, and healthy recovery through the real service/API. Keep its messages stable across repeated checks (no five-minute comment spam).
4. Run combined checks, one coherent high-risk review of the isolation/live batch, fix required findings, deploy safely, verify timer/scanner/Canvas/Gitea states, and close only actually completed Beads. Update workflow ledger at transitions, not just at final.

No git commits, pushes, or merges of this local controller work were done in this turn. `bd prime` says stealth/no git operations. The Gitea PR merge above is the controller's authorized Allstotle ticket publication, not a controller repo commit.

---
