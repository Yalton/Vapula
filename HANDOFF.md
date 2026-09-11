# LocalAIDevStack — handoff

## Current handoff — 2026-09-10 lifecycle reconciliation (resume here)

The user is testing an unattended staged issue chain in the private Gitea repository
`yalt/agent-integration-lab`: #1 carries `agent`; #2–#6 carry `staged` and declare
dependencies. Required behavior is: a worker claims #1, implements it, opens a PR,
then the scanner promotes an unblocked staged issue to `agent` and launches its worker
from the prerequisite PR branch. This must happen through the enabled Canvas cron,
not by manually launching the scanner.

### What was changed locally (not yet conclusively deployed)

`OpenHands/devhost/agent-fleet-scan.py` now has a durable
`worker-launches.json` mapping `{repo}#{issue}` to Canvas conversation ID. On each
non-dry scanner run it reconciles these entries:

- if an issue has an open PR, forget the completed launch record;
- if Canvas positively returns `FINISHED`, `STOPPED`, `ERROR`, or `FAILED` and the
  issue is still assigned only to `openhands-bot`, release the claim and add a retry
  comment;
- if Canvas is running, absent, or otherwise ambiguous, retain the claim;
- if the Gitea owner changed, never release the new owner's claim.

The ledger was hardened while doing this: corrupt/invalid JSON now fails closed
(claims are retained), new worker records refuse to overwrite bad state, and writes
use a temporary file plus `replace()` for atomic replacement. The stale-claim path
also skips any issue with a known worker launch record. A Canvas worker that was
created but could not be persisted remains claimed rather than being duplicated.

Focused tests were added to `OpenHands/devhost/test_agent_fleet_scan.py` for running,
terminal, reassigned, and corrupt-ledger cases. Last local verification passed:

```sh
python3 -m py_compile OpenHands/devhost/agent-fleet-scan.py OpenHands/devhost/test_agent_fleet_scan.py
python3 -m unittest -v OpenHands/devhost/test_agent_fleet_scan.py
# 9 tests, all OK
```

### Resume checklist

1. A final safety review agent was started for this lifecycle patch but its result was
   not collected before the chat stopped. Inspect/fix any blocker it reports.
2. Deploy exactly the scanner file to devhost, then compile and dry-run it. The prior
   combined `scp`/SSH command was interrupted after ~1.5 seconds, so do **not** assume
   whether the copy landed; compare checksums first.

   ```sh
   sha256sum OpenHands/devhost/agent-fleet-scan.py
   ssh yalt@192.168.1.154 'sha256sum ~/openhands/agent-fleet-scan.py'
   scp OpenHands/devhost/agent-fleet-scan.py yalt@192.168.1.154:~/openhands/agent-fleet-scan.py
   ssh yalt@192.168.1.154 'python3 -m py_compile ~/openhands/agent-fleet-scan.py && GITEA_TOKEN="$(cat ~/.config/agent-fleet/gitea-token)" python3 ~/openhands/agent-fleet-scan.py --dry-run --max-spawn 1'
   ```

3. Inspect real Gitea issues/PRs and Canvas automation state before mutating anything.
   The user previously authorized test resets (closing bot PRs/deleting `fix/issue-*`
   test branches/unassigning bot/resetting labels), but did not request another reset
   after this patch. Do not reset implicitly.
4. To prove the full requirement, observe an actual cron-triggered worker open a PR
   and then a later cron run promote its dependent staged issue. Clearly distinguish
   automated scans from manual scanner invocations in reporting.

### Related prior fixes

- Dependency resolution happens **before** claiming an issue; a staged dependent with
  no prerequisite PR remains unclaimed.
- A dependent worker checks out `origin/<prerequisite-head>` and targets its PR there.
- The scanner has `promote_ready_staged_issues()` that changes `staged` to `agent`
  after finding the prerequisite PR. It uses Gitea's label `PUT` endpoint with numeric
  label IDs.
- The worker prompt also tells it to promote directly dependent issues after opening a
  PR, but this agent-side promotion remains unproven; scanner-side promotion is the
  durable mechanism to test.

---

State as of 2026-09-10. Written to be enough to resume cold.

Read [README.md](README.md) for what the stack is,
[devhost-agents-runbook.md](devhost-agents-runbook.md) for operating it, and
[agent-fleet-design.md](agent-fleet-design.md) for why it is shaped this way.
This file is only the current position and what to do next.

## Hosts

| | |
|---|---|
| **devhost** `192.168.1.154` | Agents. OpenHands Canvas, Headroom proxy, the fleet scanner. SSH as `yalt`, passwordless sudo. |
| **mlbox** `192.168.1.210` | Inference. ollama, LocalAI, Open WebUI and other GPU services. Single RTX 4090, 24 GiB. SSH as `yalt`, **sudo needs a password** — anything needing root there has to be run by hand. |
| **Gitea** `gitea.example` | `yalt/agent-testbed`, `yalt/agent-testbed-2` (throwaway), `yalt/Weltbon` (real). |

## Running right now

- Canvas UI: <http://192.168.1.154:8000/canvas> — LAN-open, no authentication, by decision.
- Headroom proxy: `headroom-proxy` and `headroom-loopback.socket`, both active.
  **Compression is disabled** (`--no-optimize`); see the runbook for the A/B that
  decided it.
- Fleet scan: a Canvas automation named **Agent fleet scan**, cron `*/15 * * * *`,
  enabled. The old `agent-fleet-scan.timer` systemd unit is **disabled** on
  purpose — do not enable both.
- speaker-inference on mlbox: stopped, wakes on request through Sablier. Leave it
  that way; its 2.87 GB is what makes the current context settings fit.

## Model

The fleet runs **`hf.co/ggml-org/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF:Q4_0`**
via ollama, chosen on measurement against four alternatives. It was fastest, near
lowest in tokens, and holds 524,288 tokens of context fully resident where the
next best manages 131,072.

Ollama's own library has no q4 build of it — the smallest is 25.4 GB, too big for
this card. `ollama pull hf.co/<repo>:<quant>` fetches community GGUFs directly,
which is how it got here.

Contexts are still at ollama's default 32,768. Raising that needs
`OLLAMA_CONTEXT_LENGTH` in a systemd drop-in on mlbox, which needs root:

```sh
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/kv-cache.conf <<'EOF'
[Service]
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
Environment="OLLAMA_CONTEXT_LENGTH=49152"
EOF
sudo systemctl daemon-reload && sudo systemctl restart ollama
```

Do **not** build a larger-context variant with `ollama create`: it copies the
18 GB blob rather than referencing it, and took the disk from 49 GB free to 14 GB
before it was killed. mlbox is at 95% (49 GB free) and cannot absorb many more
models.

If the context is raised, raise `condenser.max_tokens` in `agent-fleet-scan.py`
from 22,000 to match. Setting it above the model's window silently truncates.

## Credentials

| What | Where |
|---|---|
| Canvas API key | `~/.openhands/agent-canvas/api-key.txt` on devhost, mode 600, needs `sudo` to read |
| Gitea bot token | Canvas secret `GITEA_TOKEN`; also `~/.config/agent-fleet/gitea-token` |
| Claude / Codex subscriptions | `~/agent-fleet/{claude,codex}-home` on devhost, mounted into the container |
| Your own Gitea token | `~/.config/tea/config.yml` on the workstation |

The agent acts as the Gitea account **`openhands-bot`**, a collaborator on the
three repositories above. Removing it from a repository removes that repository
from the fleet. Its subscription credentials are copied OAuth tokens and will go
stale; that shows up as an auth failure, and the fix is to copy them again.

## In flight

**Weltbon PR #61** — the fleet's first change to a real project, fixing issue #58
(non-admin users could not see the API tokens nav). One file, +5/-1, verified by
hand as matching the issue's prescribed fix. The agent did **not** typecheck it
and said so in the PR body. Gitea Actions `ci / unit` was still pending when this
was written. **Nobody has merged it, and nothing should merge it automatically.**

`master` on Weltbon now has a branch-protection rule whose push whitelist is only
`yalt`, added so the bot cannot push there even if instructed badly. Remove it if
it gets in the way.

**CI remediation is built and deployed, but automation remains disabled.** The
scanner examines bot-authored open PRs before new issue work. It only remediates
a red head commit when the target branch is not also red, records a durable
pre-launch marker comment, caps attempts at two, and pages all comments so a
Gitea page-size cap cannot hide markers. The agent is told never to edit tests,
merge, or push the target branch. Focused regression coverage is in
`OpenHands/devhost/test_agent_fleet_scan.py`; run
`python3 -m unittest -v OpenHands/devhost/test_agent_fleet_scan.py`. Status API
confirmed: `GET /repos/{owner}/{repo}/commits/{sha}/status` returns state plus a
`target_url` for the job log.

## Things that fail silently here

Every one of these was found the hard way; all cost more than the fix.

- **ollama offloads to CPU without saying so.** `size_vram < size` in `/api/ps`
  is the only signal. The fleet ran for hours with 1.40 GB of the model on the
  CPU.
- **ollama truncates over-long requests without erroring.** A 43,945-token
  request against a 32K window simply lost its beginning.
- **Headroom's token-mode compression rewrote file contents** the agent had read,
  and cost 2.9x more tokens than passthrough by causing retry loops.
- **Secrets reach a command only if the command names them.** `python3 script.py`
  gets none; `GITEA_TOKEN="$GITEA_TOKEN" python3 script.py` gets it.
- **`GET /api/conversations/search?limit=200`** returns zero items rather than an
  error. 100 works.
- **A weak model writing memory poisons it.** One recorded pytest's output as the
  test command. `FLEET_MEMORY_WRITES` defaults to `off` for this reason.
- **`qwen3.8:27b` cannot run this agent loop.** Its own chat template raises
  `System message must be at the beginning`, and OpenHands sends system reminders
  mid-conversation. Both ollama and LocalAI honour it. LocalAI could override the
  template; ollama cannot.

## Incident, 2026-09-10: the fleet claimed a real issue

Adding `openhands-bot` to Weltbon put every open issue in that repository into
scope, and the cron scan claimed **Weltbon #60** before anyone noticed.

Cause: `GET /issues?state=open&labels=agent` returns **every** open issue when the
repository does not define an `agent` label. Gitea ignores an unknown label
filter rather than rejecting it or returning nothing. Weltbon has no `agent`
label, so all 10 open issues looked eligible.

Contained with no damage: no branch, no commit, no comment, `master` untouched at
`ccb6207a`. The claim on #60 was released and the automation disabled.

Fixed by never trusting the server-side filter: `open_issues()` now checks that
the repository defines the label at all, then checks each issue's own label list.
The API filter is an optimisation, not the guarantee.

**The automation is currently disabled.** Re-enable it with a PATCH to
`/api/automation/v1/427816ee-7f48-40cd-a5c7-a283780d7661` setting
`{"enabled": true}` once you are satisfied with the scope.

Note that CI remediation, unlike issue work, is **not label-gated**: it acts on
any open pull request authored by the bot in any tracked repository, which
includes Weltbon PR #61. That is deliberate — it is the bot's own pull request —
but it means enabling the automation permits autonomous pushes to bot-authored
branches on a real project. `master` is protected; the branches are not.

## Open items, roughly in order

0. `yalt/agent-integration-lab` is a private staged fleet test: README-only Pulseboard brief and six issues. Only #1 was labeled `agent`; it produced bot-authored PR #7 (`fix/issue-1`). Issues #2–#6 remain `staged`; review #7 before promoting #2. Scanner now releases a claim if Canvas worker creation throws, rather than leaving it stranded.
1. Keep the automation limited to this staged test until the claim-to-spawn gap is resolved; it can push bot-authored branches through CI remediation.
2. Watch Weltbon PR #61's CI result; typecheck before merging anything.
3. More samples on Nemotron. The model comparison rests on one small issue plus
   one real one. Nothing has tested whether it uses long context well.
4. Wire the Claude and Codex fleets to repositories. Both are configured and
   verified but track nothing; they need their own bot accounts and a disjoint
   repository partition.
5. The usage gate has never read a real percentage, because no subscription
   traffic has gone through Headroom yet.
6. Escalation: a failed local attempt should retry on a paid tier. The signal
   (`agent-stuck`), the tiers and the budget brake all exist already.
7. Neither devhost nor mlbox has been rebooted since any of this was set up.
8. Disk on mlbox is at 95%. `qwen3:14b` and `qwen3.8:27b` are both effectively
   unusable and could be removed.

## Quick commands

```sh
# devhost
systemctl --user status headroom-proxy
docker logs -f openhands-agent-canvas
K=$(sudo cat ~/.openhands/agent-canvas/api-key.txt)
curl -s -H "X-Session-API-Key: $K" http://127.0.0.1:8000/api/automation/v1        # automations
python3 ~/openhands/agent-fleet-scan.py --dry-run                                  # decide nothing

# mlbox
curl -s http://127.0.0.1:11434/api/ps | python3 -m json.tool    # check size_vram vs size
tea issues --login bot --repo yalt/agent-testbed
```
