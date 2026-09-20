# Agent fleet design — many repos, many agents, no double work

Status: design. The local-model fleet is being built now; the Codex and Claude
Code fleets are deliberately **not** implemented yet. This document exists so the
shape is not lost between sessions.

## What this is for

Several coding agents, each watching a set of Gitea repositories, picking up
issues as they are opened and working them without stepping on each other. When
ten repositories each have two open issues, twenty agents should be working
twenty issues — not two agents fighting over the same one while eighteen sit idle.

The local model (`qwen3-coder:30b` on mlbox, through devhost) is the test vehicle
and the eventual home for low-priority work. Codex and Claude Code are intended
for the repositories that matter, once the mechanism is proven for free.

## The core problem: claiming

Everything else follows from one question — how does an agent say "this issue is
mine" in a way every other agent can see?

**The claim lives in Gitea, not in the agent platform.** An issue is claimed by
assigning it to the bot account that will work it. This is the only piece of
state that every agent can read regardless of which automation, which machine, or
which backend it runs on, and it survives restarts.

The alternative was rejected on evidence. OpenHands' automation KV store is
scoped *per automation* and authenticated with a per-run JWT, so two automations
cannot see each other's keys. It cannot coordinate a fleet.

The claim protocol, run by a scanner before any work starts:

1. List open issues labelled `agent` with no assignee.
2. `PATCH` the issue, setting `assignees` to this fleet's bot account.
3. Re-read the issue. If the assignee is not this bot, another scanner won the
   race — skip it.
4. Only then spawn a worker for that issue.

The worker re-checks the assignment when it starts, and aborts if it changed.
Two cheap checks beat one clever lock.

## Partition by repository, not by issue

Gitea's `PATCH` on assignees is last-writer-wins, not compare-and-set, so step 2
above has a real race window. Rather than engineer around it, remove it:

**Each fleet owns a disjoint set of repositories.** Codex watches its set, Claude
Code watches its set, the local model watches its own. Two fleets never see the
same issue, so cross-fleet collision is structurally impossible, not merely
unlikely.

Ownership is expressed the same way access is: a fleet's bot account is a
collaborator on the repositories that fleet owns. Adding a repository to a fleet
is adding a collaborator; there is no separate list to maintain, and access and
ownership cannot drift apart.

## Reusable modules

A repository can also opt in as a read-only module reference for other fleet
tasks. Give the fleet bot access, then commit this metadata to that source
repository's `.fleet.json`:

```json
{
  "module_tags": ["godot", "godot-4", "ui"],
  "module_summary": "Reusable Godot scene, input, and UI helpers"
}
```

When an issue title or body mentions a tag (for example, `Godot 4`), the
controller prepares a clean credential-free checkout beneath that task's
`/projects/...-references/` directory and tells the worker where to inspect it.
Repositories without `module_tags` are never offered merely because the bot can
access them. Workers must treat references as read-only and respect their
license and interfaces before reusing code.

Within one fleet the race is contained by running a single scanner at a time. The
scanner's cron interval is set longer than a scan takes, and the automation's own
KV store holds a run-lock — sufficient here precisely because the lock never
needs to be seen outside that one automation.

## Fan-out: one conversation per issue

The scanner does not fix anything. It claims issues and spawns one Canvas
conversation per claimed issue, each with its own workspace directory
(`/projects/<owner>-<repo>-issue-<n>`), its own clone, and its own branch. They
share nothing, so nothing needs to be coordinated between them.

Twenty claimed issues means twenty conversations. Whether twenty conversations
*run* at once is a different question, answered below.

## Concurrency is bounded by the backend, not the design

This is the part that matters when choosing what to point at which repositories.

**The local fleet cannot really run twenty agents.** mlbox has a single RTX 4090.
`qwen3-coder:30b` occupies 20.7 GiB of its 24 GiB at a 32K context, leaving no
room for a second resident model or a meaningfully larger KV cache. Ollama will
serialize the requests. Twenty local agents is twenty agents queueing on one GPU,
finishing no faster than a handful would, while each holds a conversation open
and a workspace on disk.

So the local fleet gets a spawn cap of two or three per cycle. It is for
low-priority work and for testing the mechanism, and it should be sized to what
one GPU can actually deliver.

**Codex and Claude Code fleets have no such limit.** Their inference happens
elsewhere, so twenty concurrent agents is twenty concurrent API conversations.
Their real limits are provider rate limits and money, and both argue for a spawn
cap that is deliberate rather than a per-cycle surprise: a bad prompt across
twenty repositories is twenty bills.

The practical split: serious repositories go to the API-backed fleets where
concurrency is real, and the local fleet takes whatever is worth doing but not
worth paying for.

## Backends

Canvas models agents in two variants, and both are usable here:

- `openhands` — the native agent, model chosen by an LLM profile. This is the
  local fleet: profile `qwen3-coder`, pointed at the devhost proxy, zero cost per
  token.
- `acp` — spawns a vendor CLI as a subprocess: `claude-code`, `codex`,
  `gemini-cli`, `kimi-code`, `pi`, `opencode`. This is how the Codex and Claude
  Code fleets will run.

A fleet is therefore a triple: a bot account, a set of repositories that account
collaborates on, and an agent configuration. Nothing else distinguishes them, so
adding a fleet is a configuration exercise rather than new machinery.

Both ACP backends are now configured and verified on devhost (2026-09-10):
`claude-fleet` (claude-code, sonnet) and `codex-fleet` (codex), each answering a
trivial prompt on its subscription.

One correction to an earlier assumption: ACP never launches the `claude` or
`codex` CLIs. It `npx`-launches adapter packages
(`@agentclientprotocol/claude-agent-acp`, `@agentclientprotocol/codex-acp`), so
what matters is where those adapters look for credentials, not which CLI is
installed. Subscription credentials are mounted into the container at
`~/.claude` and `~/.codex`; see the runbook.

The credentials are OAuth tokens that refresh, so a copied credential goes stale
eventually and shows up as an auth failure. That is the maintenance cost of this
approach, and the argument for eventually minting them on devhost instead.

## Trigger: cron, and why not webhooks

Runs are triggered on a schedule. The alternative was investigated in detail and
set aside deliberately.

Event triggers do exist. `EventTrigger.source` accepts "'github' or custom
webhook source name", the `custom_webhooks` table carries a per-source signature
header and HMAC scheme, and Gitea signs webhooks with HMAC-SHA256 hex — the same
scheme, just under `X-Gitea-Signature`. A working configuration would use
`event_key_expr` of `issue && join('.', ['issues', action])` so Gitea's payload
yields `issues.opened` for issue events only, matched by an `on: "issues.opened"`
trigger.

It was rejected on provisioning, not on capability: there is no API to register a
custom webhook source. It requires inserting a row into `custom_webhooks`
directly, which is exactly the kind of undocumented state that breaks on an
upgrade. On this build no source is registered at all — even `github` returns
`Unknown webhook source`, because built-in sources are forwarded by their cloud,
which a self-hosted instance is not part of.

Polling costs latency measured in minutes, which for issue triage is nothing.
Revisit if a supported provisioning path appears.

## Where the scanner runs

The scan is a Canvas automation on a cron trigger, whose prompt does nothing but
run one command. The claiming logic stays deterministic Python; the automation
exists so the schedule, run history and failures are visible on the Automations
dashboard rather than buried in a host journal.

This matters for the ACP fleets too: each fleet is one automation running the
same script with a different bot token and Canvas configuration, so all fleets
appear side by side with their run histories, and none of them has a language
model deciding who owns which issue.

Two facts about that environment, both verified rather than assumed:

- Automation runs execute **inside the Canvas container**, so `127.0.0.1:8000`
  reaches Canvas and anything under `~/.openhands` is readable directly. No
  tarball fetch or repository clone is needed to deliver the script.
- Secrets are injected only into commands that **name them**. The registry scans
  each bash command for secret keys and exports only those it finds, so the
  command must be written as `GITEA_TOKEN="$GITEA_TOKEN" ... python3 script.py`.

## Usage gating: do not spend the last of the week on a cron

Autonomous pickup must not run a paid backend up to its limit while unattended.
The rule is a percentage: above a configured share of the subscription window,
the scanner claims nothing and spawns nothing.

The figures are already available, and they are the vendors' own numbers rather
than anything estimated locally. Headroom polls both and surfaces the result at
`GET /stats` under `subscription_window.latest`:

| Backend | Source | Field |
|---|---|---|
| Claude | `GET https://api.anthropic.com/api/oauth/usage` | `seven_day.utilization_pct`, 0-100, plus `five_hour`, and per-model `seven_day_opus` / `seven_day_sonnet` |
| Codex | `GET https://chatgpt.com/backend-api/wham/usage` | `rate_limit.primary_window.used_percent`, 0-100, plus `secondary_window` and credit balance |

Both carry a reset timestamp, so the gate can say *when* it will lift rather than
only that it is closed. Anthropic documents `utilization_pct` as "the
authoritative 0-100 % figure from the API", so no arithmetic on token counts is
needed. The Claude windows are also per-model, which means an Opus fleet can be
gated separately from a Sonnet one.

The gate is a preflight in `agent-fleet-scan.py`: read the percentage for this
fleet's backend, and if it is at or above the threshold, log the figure and the
reset time and exit before claiming anything. Because it runs before the claim,
a closed gate leaves issues untouched for the next cycle rather than parking them
as assigned-but-unworked.

Three things this depends on, none of them free:

- **The fleet must route through Headroom.** The poller uses the client's own
  bearer token and account id, taken from proxied traffic. This is already the
  intended path, but it means the gate and the proxy are the same dependency.
- **There is a bootstrap gap.** `poll_count` is 0 and `latest` is null until
  traffic has flowed, so the very first run has no figure to read. The gate has
  to decide what an unknown percentage means, and the two answers have real
  costs: failing closed never starts, failing open spends once blind.
- **It only applies to subscriptions.** An API key has no utilization window.
  There the equivalent is Headroom's own `--budget` with `--budget-period`
  (hourly, daily, monthly), which rejects requests with a 429 once the limit is
  reached. That is enforcement at the proxy rather than a check in the scanner,
  and it holds even if something bypasses the scanner entirely.

The proxy-level budget and the scanner-level percentage are worth having
together. The scanner check is polite — it declines to start work. The budget is
a backstop that cannot be talked around by an agent already running.

Freshness is not a concern at this cadence. Anthropic's poll interval defaults to
300 seconds against a 15-minute scan, and the Codex poll is throttled similarly.

## Routing: narrowed to escalation only

Raised 2026-09-10, then cut down the same day by measurement.

The original idea was a router choosing between local models by task difficulty.
That is now mostly dead. Five local models were given the same issue and
`nemotron-3.5-lightning` was fastest (59s), near-lowest in prompt tokens, wrote
the cleanest code, and holds four times the resident context of the next best. A
router that picks between local models is a mechanism for choosing a worse model,
because one of them dominates the rest.

What survives is escalation across **cost tiers**, which was always the valuable
half:

```
Nemotron (free, local)  --fails-->  Claude / Codex (subscription)
```

A 30B model quantised to 4 bits will not solve everything, and when it fails the
next attempt should be made by a stronger model rather than by the same one
again. The pieces already exist: a run ending without a pull request, or reaching
`agent-stuck` after `MAX_ATTEMPTS`, is the escalation signal; the ACP fleets are
the higher tier; and `FLEET_USAGE_THRESHOLD` already stops escalation once a
subscription window is spent. No difficulty classifier is needed, because failure
is a better signal than a prediction — and it is free to collect.

Three narrow cases still call for a different local model, none of them about
difficulty:

- **VRAM contention.** Nemotron needs 22.40 GB for its 512K window, which leaves
  the card nearly full. If the speaker-inference container or anything else wakes
  onto the GPU, that no longer fits. `gpt-oss:20b` reaches 131,072 in 13.11 GB
  and coexists comfortably. This is a routing decision on *available memory*, not
  on the task.
- **Vision.** Nemotron is text-only. An issue carrying a screenshot needs
  `muse-glimmer` or `qwen3-vl`.
- **One sample.** The comparison rests on a single small bug fix. If Nemotron
  turns out to lose on harder or longer work, this section is wrong and the
  alternatives are still installed.

## Failure handling

Claims must expire, or one crashed agent locks an issue forever.

- The scanner treats an assigned issue with no linked pull request, unchanged for
  longer than the stale threshold (45 minutes is a reasonable start, comfortably
  more than a slow local run), as abandoned: it unassigns and lets the issue be
  claimed again.
- A worker that finishes without a pull request leaves a comment saying so. Silent
  failure is worse than a noisy one.
- Repeated failure on the same issue should stop, not loop. After two failed
  attempts the scanner applies an `agent-stuck` label and skips it. An agent
  retrying the same impossible task on a cron is a treadmill that burns a GPU.

## What the agents may do

Agents open pull requests. They do not merge and they do not push to the default
branch. Every change waits for a human.

This is not paranoia about autonomy in the abstract; it is the measured result
from this hardware. The first successful local run wrote a correct fix but also
committed `__pycache__`, and an earlier run silently rewrote docstrings and
skipped the tests the issue explicitly required — while its test suite passed,
because it had written no tests. "Tests are green" is not evidence that the work
is right.

Revisit auto-merge only with a track record to point at.

## Ordering of the work

1. Local fleet across two or more repositories, proving claim, fan-out and
   non-collision with free tokens. **In progress.**
2. Stale-claim reaping and the `agent-stuck` path, which only show up under
   failure and are easiest to test while the model is weak.
3. Credential handling and authentication in front of the Canvas UI. This gates
   everything after it.
4. One ACP fleet — Codex or Claude Code — on a single real repository.
5. Second ACP fleet, with the repository partition made explicit.

Frontier tiers are claimable only while weekly usage is under 70%; Claude also
requires its five-hour usage below 70%. The scanner measures these directly
from the fleet OAuth homes; Claude Code ACP runs Opus.

## Related

- `devhost-agents-runbook.md` — the running deployment, its gotchas and commands.
- `docs/superpowers/specs/2026-09-09-devhost-openhands-headroom-design.md` — why
  the stack is shaped the way it is.
