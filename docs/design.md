# Agent fleet design — many repos, many agents, no double work

Status: built. The local, codex and claude tiers all run on devhost (the opt-in
`local-small` Nemotron tier was retired on 2026-10-12). This began
as a design written around OpenHands Agent Canvas; Canvas was retired on
2026-10-04 (PRs #8, #9 and #19), and the sections below say where the design
changed. The running deployment is in `runbook.md`.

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

A repository may also set `e2e_command` and `e2e_timeout_seconds` (the same
60–3600 second range). After normal verification passes, the controller runs
the E2E command in a second fresh networkless snapshot. Its failure or timeout
blocks publication. The E2E command must do its own setup because changes made
by the first verifier are absent. The controller retains up to 20 regular files,
1 MB each and 4 MB total, that it writes under `.fleet-evidence/`. Those files
and a manifest are committed to the candidate branch; the PR body lists their
paths, sizes and hashes and the last 4000 characters of command output under
**Evidence**. Worker-supplied files in that directory are excluded. When an
existing PR head is refreshed outside the controller, verification must keep
that exact head: the controller instead retains that run under its state
directory, keyed by repository, PR and verified commit, and labels its host
path in the updated PR body. Verifier output on the host is capped at 4 MB.

Ticket and direct workers are asked to write `.fleet-evidence/evidence.md`
with the commands they ran and what they observed, plus up to five useful
screenshots or short logs. After the worker stops, the controller copies only
bounded regular files into a private archive beside its trusted checkout;
worker files never enter the code commit. It quotes the text as inert PR body
content and uploads retained artifacts as Forgejo issue attachments on the PR,
then links them in the body. Each file is at most 1 MB, the archive at most
4 MB. The attachment step is idempotent across publication retries by naming
files from their content hash; a failed upload holds publication for retry.

When an issue title or body mentions a tag (for example, `Godot 4`), the
controller was designed to prepare a clean credential-free checkout beside the
task and tell the worker where to inspect it. This is currently off: isolated
workers see only their own candidate checkout, so the scanner offers no module
references (`spawn()` in `agent-fleet-scan.py`).
Repositories without `module_tags` are never offered merely because the bot can
access them. Workers must treat references as read-only and respect their
license and interfaces before reusing code.

Within one fleet the race is contained by running a single scanner at a time.
The scanner is a oneshot systemd service started by a timer, and systemd never
starts a second instance while one is still running.

## Fan-out: one worker per issue

The scanner does not fix anything. It claims issues and starts one worker
container per claimed issue through `fleet/launch.py`, each with its own
checkout and branch under `~/openhands/projects/<owner>-<repo>-issue-<n>`. They
share nothing, so nothing needs to be coordinated between them. Workers are
detached, so they outlive the scan that started them; later scans read their
outcome, verify the result in a networkless verifier container and open the
pull request. Vapula launches direct tasks through the same contract.

The verifier runs the repository's `.fleet.json` `verify_command` (default
`python -m unittest discover -s tests -v`) in the worker image with no network.
Repositories may also keep `.fleet/feature-map.md`: a short map of each
user-facing feature, how to reach it, its sub-features, and the commands, URLs
or selectors needed to exercise it. When that file exists in a worker checkout,
direct, bead and team builder prompts tell the worker to read it before
reproducing or verifying behavior and update it when a feature is added or
moved. The file is optional; the controller does not create or validate it.

It is stopped after `FLEET_VERIFY_TIMEOUT` seconds (default 300). A project
whose suite is slower than that sets its own limit, a whole number of seconds
from 60 to 3600. Any other value is ignored with a warning, and the fleet
default applies:

```json
{
  "verify_command": "python -m pytest -n 4 --dist loadfile -q -p no:cacheprovider",
  "verify_timeout_seconds": 1200
}
```

The scanner runs this verify inline, inside a scan that is otherwise stopped
after `FLEET_SCAN_DEADLINE` seconds (default 600). Before each verify it checks
whether the time left in the scan covers both command limits (the project's, or
the fleet default) plus a 300-second margin. The margin covers the work around
the checks that their limits do not: copying snapshots, creating and removing
containers, and the commit, push and PR afterwards. A verify that fits runs
as it is. One that does not fit moves the scan deadline out to its limit plus
the margin. Afterwards the scan gets whatever is left of its original deadline,
or 300 seconds if none is left. Each scan extends its deadline at most once,
whether for a long verify or for a short one that came late in the scan. Any
other bead whose verify does not fit in the same scan is skipped untouched, in
its current phase, and the next scan finalizes it. A scan that extends its
deadline holds the scanner lock for that whole time, up to 140 minutes, and no
other scan runs until it finishes. This is accepted. Such a scan lasts at most
600 + 2 × 3600 + 2 × 300 = 8400 seconds. The watchdog's scan-stale limit is 10200
seconds, which is that worst case plus two 900-second scan intervals. The
watchdog reads the same `FLEET_SCAN_DEADLINE`, so a different deadline must be
set on both units. When an extended deadline expires, the scan's timeout error
states the limit it exceeded.

The image includes pytest-xdist, so `pytest -n` can run a suite in parallel.
When Vapula verifies a repository it created (in its gate and in its
per-bead publish), it uses the fleet default limit. That repository's
`.fleet.json` was written by an agent, so Vapula ignores its verify command
and limit, as well as E2E settings. The scanner does not do this reset. Scanner tickets use the
repository's own `.fleet.json`, including its `verify_command`.

Twenty claimed issues means twenty workers. Whether twenty workers *run* at
once is a different question, answered below.

## Publication review

Ticket and direct candidates receive a fresh-context review after the
controller verifies their exact commit and before it pushes or opens a PR.
This is enabled by default; a repository may set `"publication_review": false`
in `.fleet.json` to opt out. Repositories created by Vapula keep review enabled
even if their agent-written `.fleet.json` asks otherwise.

The reviewer uses the builder's selected tier and its configured agent model,
subject to the same capacity and usage checks as other workers. Review does not silently upgrade a
local candidate to a paid frontier tier. It runs in a separate clean checkout
with read-only source access and can write only its verdict file. The prompt
contains the approved task, the builder's final summary and assumptions, the
controller's verification result, and the controller's diff. It does not
contain the builder conversation. An absent or invalid verdict holds the
candidate for attention; it never counts as approval.

An approval publishes that commit. A changes verdict gets one repair attempt
on the same tier, followed by controller verification and a second review of
the new commit. The final valid verdict, including remaining findings, is
recorded in the PR body. Maintenance repairs repeat their maintenance checks
and any required live proof before publication. Reviewer and repair launches
are retained across scanner restarts, so recovery does not silently skip the
review gate.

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

A bead carries a tier label: `tier:local` or `tier:frontier`. Frontier
resolves at launch to whichever subscription has more room (`fleet/usage.py`).
Workers file discoveries as `local` or `frontier` (the default). Vapula's
planner sets no tier. Unlabelled tickets start at the repository's
`.fleet.json` tier, which defaults to `local`.

The `local-small` tier (Nemotron on mlbox through Headroom, ticket agent Pip)
was retired on 2026-10-12. Anything still naming it runs on `local`: an issue
labelled `tier:local-small` gets a `tier:local` bead (the Gitea label is left
alone but no longer created), a bead or discovery carrying it runs on `local`,
a `.fleet.json` `tier` or `ladder` entry reads as `local`, and a settings file
loses its `local_small_endpoint` and its local-small agents with a warning
(`upgrade()` in `fleet/settings.py`).
A tier label added after the scanner first synced the ticket is adopted only
while the bead has no `attempts_*` counters; after any attempt escalation owns
the tier and the label is ignored.
With two tier labels on one issue, the first one Gitea lists wins, and removing
a tier label does not revert the bead.

- **local**: OpenCode in a detached worker container, pointed at the llama.cpp
  server on llmhost (`fleet.local_endpoint`, `http://192.168.1.174:8080/v1`).
  It takes everything that is not worth paying for. Zero cost per token. The
  default local model is `ornith-1.5-q4` (35B-A3B, 12 slots of 128K context
  each). The server also serves `qwen3.8-27b-q4` (slower, kept for computer
  use) and `openjev-q4`, and answers HTTP 400 for any other model id. Sending
  `chat_template_kwargs: {"enable_thinking": false}` in a chat request turns
  thinking off for fast turns; the fleet does not send it yet.
- **codex**: the same OpenCode runtime, reaching the ChatGPT subscription
  through the credential broker.
- **claude**: the Claude Code CLI run headless (`claude -p`) in the worker
  container, through the broker. The Claude subscription serves only Claude
  Code, so this tier cannot share OpenCode.

A repository's `.fleet.json` may set the tier its new tickets start at and the
ladder failures climb:

```json
{
  "tier": "local",
  "ladder": ["local", "frontier"]
}
```

That is also the default. A ladder that still lists `local-small` reads it as
`local`, so `["local-small", "local", "frontier"]` becomes `["local", "frontier"]`.

All three use one image, `fleet-worker:latest`, built from
`controller/worker-image/Dockerfile` (`python:3.13-slim-trixie`, Node 22,
`opencode-ai`, `@anthropic-ai/claude-code`).

Workers never hold a credential. The broker (`controller/broker/`) owns
the subscription logins, created with `python3 -m broker.login claude|codex`,
and gives each frontier worker a grant that is revoked when the worker stops.
Because the broker is the only refresher, OAuth refresh no longer races between
copies of a login.

History: under Canvas the local fleet was the native `openhands` agent and the
frontier fleets were `acp` profiles that `npx`-launched
`@agentclientprotocol/claude-agent-acp` and `codex-acp`, with credentials
mounted into the Canvas container. Copied OAuth credentials went stale; the
broker replaced them.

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
(This investigation was of the OpenHands Automation Server, retired with
Canvas.)

Agents on other machines skip the issue and the timer altogether. Vapula's
job API (`controller/docs/job-api.md`) takes a job straight away under a
per-client token, and the same API is an MCP server at `POST /mcp` on port
8800, so a Claude Code session can submit a job, wait for it, and read back
the branch, PR URL and merge state. Neither path claims issues, so they cannot
collide with the scanner.

## Where the scanner runs

The scanner runs on the devhost host from the user timer `agent-fleet-scan.timer`
every 15 minutes, as deterministic Python; no language model decides who owns
which issue. Its log is the `agent-fleet-scan` unit's journal, and Fleet
Vapula at devhost:8800 shows workers and their activity.

History: from 2026-09-10 until the Canvas retirement the scan ran as a Canvas
automation whose prompt ran one command, so its runs appeared on the Canvas
Automations dashboard. Secrets reached it only when the command named them.

## Usage gating: do not spend the last of the week on a cron

Autonomous pickup must not run a paid backend up to its limit while unattended.
The rule is a percentage: above a configured share of a subscription window,
the scanner claims no frontier work.

The broker is the only holder of the subscription logins, so it is what
measures them. Before claiming, the scanner reads each provider's windows from
the broker (`provider_usage()` in `agent-fleet-scan.py`):

- a provider is usable while its seven-day window is under
  the usage threshold (default 70%), which comes from `fleet-settings.json`
  (`fleet.usage_threshold`, editable on the settings page; the
  `FLEET_USAGE_THRESHOLD` env var is only a test fallback);
- Claude also needs its five-hour window under the threshold;
- a broker that is down, or a provider that needs login, gives that provider no
  capacity, so frontier work stays queued rather than running blind.

Because the check runs before the claim, a closed gate leaves issues untouched
for the next cycle rather than parking them as assigned-but-unworked. Each
scan logs the figures, for example `usage: claude 5h ..% / 7d ..%`.

History: the first gate read the vendors' figures from Headroom's `/stats`
(`subscription_window.latest`: Claude `seven_day.utilization_pct`, Codex
`rate_limit.primary_window.used_percent`), configured per fleet with
`FLEET_BACKEND`, `FLEET_ON_UNKNOWN_USAGE` and `HEADROOM_STATS_URL`, and spent
one blind run to prime the poller. Broker measurement replaced it and the code
was removed. Headroom's `--budget` remains an option as a proxy-side backstop
for API-key paths, which have no utilization window.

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
ornith-1.5 (local)  --fails twice-->  Claude / Codex (frontier)
```

Nemotron, the pick measured above, ran below `local` as the opt-in
`local-small` rung until it was retired on 2026-10-12.

A 30B model quantised to 4 bits will not solve everything, and when it fails the
next attempt should be made by a stronger model rather than by the same one
again. The pieces already exist: a run ending without a pull request, or reaching
`agent-stuck` after `MAX_ATTEMPTS`, is the escalation signal; `tier:frontier` is
the higher tier; and the usage threshold (`fleet.usage_threshold` in `fleet-settings.json`; the env var `FLEET_USAGE_THRESHOLD` is only a test fallback) already stops escalation once a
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

## Who may start work: trusted labelers

Issue text is untrusted input to the worker. The title and body go into the
prompt verbatim, and the worker has a shell, so whoever turns an issue into
work is in effect choosing the instructions that shell runs. Write access to a
tracked repository is not enough on its own: other bots (PurpleTeam, Ancilla)
and collaborators can label issues too.

So a new issue is picked up only if the user who **most recently added** the
`agent` label is trusted. The scanner reads that from the issue timeline
(`GET /repos/{owner}/{repo}/issues/{index}/timeline`, Gitea 1.27): the event
with `type: "label"`, `label.name` = `agent` and `body` = `"1"` (an add; a
removal has `body` = `""`), the highest `id` winning, and `user.login` as the
labeler. Labels set when an issue is created are recorded the same way, as
added by the poster, which is how issues the bot files itself (discoveries)
stay eligible.

Trusted, as logins compared without case:

- the bot itself, and the repository's owner when the owner is a user. The
  scanner's token cannot read `/orgs` (403), so it asks Gitea's user search,
  which lists users and never organisations. If that lookup fails, the owner
  counts as an organisation. **An organisation repository has no default
  human labeler**: only users listed below can start work there;
- `fleet.trusted_labelers` in `fleet-settings.json`, for every repository;
- `fleet.repo_trusted_labelers` in `fleet-settings.json`, an object keyed
  `"owner/repo"` (matched without case) whose value is a list of logins
  trusted on that repository only. Both lists can only add users; nothing
  removes the owner or the bot. Each list is validated like the other: at most
  50 Gitea logins, and at most 100 repositories, or the settings file is
  refused at the offending field.

Both lists live only on devhost. A repository's `.fleet.json` cannot add
labelers: anyone who can push to its default branch could otherwise add
themselves and start workers (vap-7nvb). A `.fleet.json` that still sets
`trusted_labelers` is ignored; the scan logs
`<repo>: .fleet.json trusted_labelers is ignored; set it as fleet.repo_trusted_labelers in devhost's fleet-settings.json instead`
once per run for that repository and carries on.

An untrusted issue is skipped before it is projected into Beads, so it is never
queued, claimed or assigned. The scanner posts one comment saying who applied
the label and how to fix it: a trusted user removes and re-applies the label,
or the owner adds that user to `fleet.trusted_labelers`, or to the
repository's entry in `fleet.repo_trusted_labelers`. On an organisation
repository the comment names only a listed trusted labeler, never "the
repository owner". The comment carries a hidden marker,
`<!-- fleet-untrusted-labeler:<event id> -->`. It is not posted again while a
comment by the bot with that marker is in the timeline. Separately, at most one
such notice is posted per issue per 24 hours, checked through the comments API
(`?since=`, which Gitea honours there although it ignores `?page`), so a
re-label war or a marker that fell outside the timeline read cannot become a
comment flood. If that check cannot be read, nothing is posted.

The timeline read fails closed. It stops only on an empty or short page. A full
page that brings no event id not already seen (Gitea ignoring `?page`, as the
comments endpoint does) or a history past 20 pages of 50 raises, as does a
timeline with no add event for the label. Each of those skips the issue for that
scan, with a log line and no comment.

The issue list itself is read to its last page too (`open_issues`, at most 20
pages of 50, failing on a page that repeats earlier ones), because sync closes
the bead of any issue missing from the list as descoped. If the list cannot be
read in full, that repository's sync is skipped for the scan and its beads are
left exactly as they were.

Only new pickups are gated. An issue that already has a bead (queued, claimed,
in progress or finished) is left to run, without a timeline read. Dropping such
an issue from the projection would make sync close its bead mid-flight. This
grandfathers every issue projected before the check existed, whoever labelled
it: none was open when the check shipped (2026-10-12), and there is no sweep
that re-checks them.

The shared beads server is a second way in, and this check does not cover it.
`intake_repo_beads` and `queue_repo_bead` claim ready beads from an enrolled
repository's database on the beads server and run them with the bead's title
and description as the task. There is no Gitea label and no labeler check on
that path. Its trust boundary is who can write that beads database: anyone who
can create or edit a bead there can start a worker on that repository.

### Edits after the label: the snapshot

The label check says who accepted the issue, not who wrote it last, and anyone
with write access can edit an issue's title or body. So the fleet works the
text the trusted label approved, not the issue as it reads at launch
(vap-s9iz).

How Gitea 1.27 behaves (checked live on 2026-10-13, on a throwaway issue in
yalt/agent-testbed):

- Adding a label sets the issue's `updated_at` to the label event's
  `created_at`, to the second.
- A body edit, a title edit, a new comment, and any other label change all
  move `updated_at` as well. Editing an existing comment does not.
- A body edit leaves no timeline event, and there is no content-history API.
  A title edit leaves a `change_title` event.
- The list endpoint `open_issues` uses and the single-issue endpoint return the
  same title and body, CRLF included.
- Gitea trims surrounding whitespace from titles when it saves them.

So `updated_at` cannot say *what* changed, but it can say whether anything
changed after the label. Within a 2-second tolerance (`LABEL_TOUCH_TOLERANCE`),
`updated_at` no later than the label event's `created_at` means the label was
the last change. The fleet requires that wherever it trusts text:

- **New pickup.** A trusted issue is projected only if nothing has changed
  since its trusted label. Otherwise it is skipped, and gets one comment per
  label event asking for a re-label (`<!-- fleet-changed-after-label:<event id>
  -->`). That comment also moves `updated_at`, but it comes before the
  re-label it asks for, so it does not block that re-label.
- **Snapshot.** When sync projects a trusted issue, the bead's title and
  description are the issue's title and body as listed in that scan. Sync
  never refreshes them. Metadata `issue_snapshot` is a SHA-256 of the stripped
  title and the exact body. `issue_snapshot_event` is the id of the trusted
  label event. Only the title is normalised: Gitea and `bd update --title` both
  trim it, while `bd create` does not. A real-bd test checks that the body
  round-trips byte for byte through bd: CRLF, trailing whitespace and
  newlines, unicode, an empty body, and text starting with `-`.
- **Launch.** Dispatch builds the worker's prompt from the bead's copy. Before
  it launches, it reads the live issue. If the live title or body differs from
  the snapshot, or the bead's own copy no longer matches its digest, nothing
  launches. The bead goes back unclaimed with the label `hold:issue-edited`,
  which dispatch excludes, and metadata `issue_edit_hold` saying why. The issue
  gets one comment per snapshot asking a trusted labeler to remove and re-apply
  `agent` (`<!-- fleet-issue-edited:<digest> -->`). Metadata `issue_edit_floor`
  records the highest timeline event id at that moment, the comment included.
- **Re-snapshot.** Each scan reads a held bead's timeline. Three things must
  all hold:
  - the user who last added `agent` is trusted;
  - that event's id is above the floor;
  - nothing has changed on the issue since that event.

  When they do, the bead takes the issue's current title and body as its new
  snapshot, and the hold is released. A label event at or below the floor
  might predate the edit, so it does not count. If the hold could not read the
  timeline, the next sync sets the floor instead, and only a label after that
  counts. If a scan ran while the label was off, sync closed the bead as
  descoped. A held bead closed that way (no `completion_pr`) is reopened by the
  re-snapshot.
- **Repairs** of a retained candidate use the bead's copy and do not read the
  issue. They continue work already launched on the snapshot.
- **Beads projected before snapshots existed** have no digest. Their text is
  adopted as the snapshot only on the new-pickup rule: the live issue reads
  the same as the bead's copy, a trusted user last added `agent`, and nothing
  has changed since. Otherwise the bead is held as above, and a trusted
  re-label releases it.

Fleet activity cannot make a re-label impossible to satisfy. The fleet's
comments on an issue (the hold and changed-after-label notices, stall notices,
work reports) come before the re-label they lead to. Sync runs first in each
scan, before `project_issue_health` changes any health label, so a re-label
is judged before the fleet touches the issue again in that scan. The one way a
re-label can fail is a change made after it and before the next scan: a
comment, an edit, or a health label applied in a scan that ran in between,
for example because an upstream issue went `agent-stuck`. The log line then
says `still held; the issue changed after <user> re-applied the agent label`,
and the fix is to re-apply the label again. Editing an existing comment does
not count as a change.

What is left: this is over-strict, not exact. A comment after a trusted label
holds work back the same way an edit does. Legacy beads with fleet comments
after their label (earlier attempts' reports) are held at their next launch
and need a re-label. An edit that lands in the same second as the trusted
label, or up to 2 seconds after it, is not detected.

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
   non-collision with free tokens. Done.
2. Stale-claim reaping and the `agent-stuck` path. Done.
3. Credential handling: the broker. Done; Vapula, behind a password,
   replaced the Canvas UI.
4. Frontier tiers (codex through OpenCode, claude through the Claude Code CLI).
   Running.

## Related

- `runbook.md` — the running deployment, its gotchas and commands.
- `docs/superpowers/specs/2026-09-09-devhost-openhands-headroom-design.md` — why
  the stack is shaped the way it is.
