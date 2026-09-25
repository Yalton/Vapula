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
- Deploy: `bash OpenHands/devhost/deploy.sh` (restarts the broker only when its
  files changed and no fleet worker is running; refuses a `fleet-workers`
  network that allows inter-container traffic).
- Per-project caps: `.fleet.json` `broker_budget` (default 3,000,000 tokens)
  and `broker_deadline_seconds` (default 7,200).

### Open follow-ups (local Beads, prefix `lads`)

- `lads-ia4` run the budget-cap E2E once Claude is back under the 70% gate
  (parked 2026-09-25: Claude weekly 75%, Codex weekly 97%).
- `lads-dna` point the broker at a loopback-only Headroom or the vendors.
- `lads-ni0`, `lads-746`, `lads-1nm`, `lads-6gw`, `lads-8kq`, `lads-9i3`,
  `lads-9ng`, `lads-qcz`, `lads-e4d`, `lads-ehx`: smaller hardening items.
- Not done, needs a decision: `OpenHands/devhost/compose.yaml` still mounts the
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
- Deploy command: `bash OpenHands/devhost/deploy.sh`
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

- Local project: `/data/projects/Projects/Tech/Homelab/LocalAIDevStack/OpenHands/devhost`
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
