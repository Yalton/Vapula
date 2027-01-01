# Agent fleet design — many repos, many agents, no double work

This describes how the fleet decides what to work on, who may start work, and
what agents may do. How to run it is in [runbook.md](runbook.md); how to
install it is in the [controller guide](../controller/README.md).

## What this is for

Several coding agents, watching a set of Gitea repositories, picking up issues
as they are opened and working them without stepping on each other. When ten
repositories each have two open issues, the fleet should be able to work all
twenty, not have two agents fight over one while the rest wait.

Work goes to the cheapest tier that can do it: a local model for whatever is
worth doing but not worth paying for, and Claude or Codex subscriptions when the
local model fails or the work is labelled for them.

## The core problem: claiming

Everything else follows from one question: how does an agent say "this issue is
mine" in a way every other agent can see?

**The queue and the claim live in Beads.** Gitea stays where people file work
and declare dependencies (its native issue dependencies, which may cross
repositories). Each scan projects the `agent`-labelled issues of every tracked
repository into the fleet's Beads queue, one way, and then claims ready work
with `bd ready --claim`. That is a single transaction: it skips beads with open
blockers and takes the claim together, so dependency ordering and the claim
race are the queue's problem rather than the scanner's. Nothing in the scan
writes scheduling state back to Gitea; the issue gets comments and health
labels (`agent-stuck`, `agent-blocked`) so people can see what happened.

The scanner itself is deterministic Python; no language model decides who owns
which issue. It is a oneshot systemd service started by a timer, systemd never
starts a second instance while one is running, and the scan also holds a file
lock, so within one install only one scanner runs at a time.

## Partition by repository, not by issue

Gitea's assignee `PATCH` is last-writer-wins, not compare-and-set, so two
separate installs claiming through Gitea would race. Rather than engineer
around it, each install (each fleet bot) owns a disjoint set of repositories.

Ownership is expressed the same way access is: the bot account is a
collaborator with write access on the repositories it works. Adding a
repository to the fleet is adding a collaborator; there is no separate list to
maintain, and access and ownership cannot drift apart. The scanner tracks only
repositories the bot can push to; read access alone never makes a repository
tracked.

With the optional shared Beads server ([beads.md](beads.md#shared-server)), a
repository's beads live in one database that workstations and the fleet both
claim from atomically, so people and the fleet can share a repository's queue.

## Reusable modules

> vapulad does not read `module_tags` or `module_summary`; this section
> describes the Python controller (owner decision 2026-12-12).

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

### Try it before shipping (vap-i59i)

Tests a worker writes can run against fakes, so they can pass while the
program is broken. A fake model that echoes back the outcome it
was given is one example (Allstotle-4ta). Every worker prompt therefore carries
a try-it step from `fleet/try_it.py`. This covers direct, bead and goal runs on
every tier, scanner issue and bead runs, team builders, and both review-repair
prompts. When the change touches anything a user can reach (a page, route,
endpoint, screen, command or game scene), the worker starts the program and
uses the changed path the way a user would. It uses the Playwright MCP tools
for the web, eyesol8 or `godot --headless` for games and GUIs, and runs the
commands of a CLI. It records the steps and what happened in
`.fleet-evidence/tried-it.md`, which starts with `## Tried it`. A change with
nothing reachable gets one line instead: `Not user-reachable: <why>`.

A direct job's worker that finds its work already on the default branch and
changes nothing writes `.fleet-evidence/already-done.md` instead, starting
`Already done: <commit>` (vap-9jlf). Vapula checks that the commit is on the
default branch and ends the job done, so the order that asked for it closes. A
commit it cannot find there leaves the job blocked for the owner, as any other
direct job that changes nothing is, with what could not be found.

A repository may set `try_command` in `.fleet.json` to say how its program
starts, for example `"python -m tally summary examples/sample.csv"` or
`"npm run dev"`. Without it the worker works this out from README.md, AGENTS.md
or the code.

The controller keeps `tried-it.md` as a note beside `evidence.md`, so it never
takes one of the five attachment slots, and quotes it on the pull request under
**Worker evidence**. The fresh-context publication reviewer gets the record, or
"(none: the builder left no Tried it record)", together with a rule. It must
return `changes` when the diff changes something a user can reach and the
record is missing, falsely claims nothing is reachable, or shows the flow
failing. It must also flag a test whose fake echoes its input back. Whether a
change is user-reachable is the reviewer's call, made from the diff. A
`changes` verdict buys the usual single repair, and that repair prompt carries
the same try-it step.

Team runs do the same (vap-faqc). After a builder stops, the controller copies
its `.fleet-evidence/` beside the trusted checkout. The piece reviewer gets the
Tried it record and the same rule, and the piece's pull request quotes the
record under **Tried it**.

When an issue title or body mentions a tag (for example, `Godot 4`), the
controller was designed to prepare a clean credential-free checkout beside the
task and tell the worker where to inspect it. This is currently off: isolated
workers see only their own candidate checkout, so the scanner offers no module
references (`spawn()` in `agent-fleet-scan.py`).
Repositories without `module_tags` are never offered merely because the bot can
access them. Workers must treat references as read-only and respect their
license and interfaces before reusing code.

## Fan-out: one worker per issue

The scanner does not fix anything. It claims issues and starts one worker
container per claimed issue through `fleet/launch.py`, each with its own
checkout and branch under `~/vapula/projects/<owner>-<repo>-issue-<n>`. They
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

The verifier has no network, so before it runs the fleet installs what the
candidate's own files declare (vap-4vqk.8, `fleet/verify_env.py`). Nothing is
asked of the repository. In the same hardened container, with network and no
credentials, it installs:

- every requirement in `pyproject.toml` (`dependencies`, all
  `optional-dependencies`, `dependency-groups`) and `requirements*.txt`, with
  `pip install --target`. The project itself is not installed; the checkout
  provides it;
- `npm ci` (or `npm install` without a lockfile) for a root `package.json`,
  unless the project also declares Python requirements and the command names
  no Node tool (npm, npx, node, yarn, pnpm, jest, vitest, mocha, playwright);
- `go mod vendor` when the command runs `go test` and there is no `vendor/`;
- `dotnet restore` when the command runs `dotnet` and the image has the SDK.

Each repository keeps one environment on the host, under
`FLEET_VERIFY_ENV_ROOT` (default `~/agent-fleet/verify-env/<owner>--<repo>`):
`user/` is the verify's `HOME` (pip, npm and NuGet caches), `tmp/` is its
`/tmp`, `py/` holds the Python packages, and `record.json` records what the
repository needed. The verifier gets the environment read-only, with `py/`
first on `PYTHONPATH` and `PATH`, so the image's own packages stay visible and
no candidate can change what later candidates are verified with. Only after a
warm-up (below) are `user/` and `tmp/` mounted writable as its `HOME` and
`/tmp`. The Python install is redone only when the declared requirements or
the image change; `tmp/` entries untouched for a week are removed. Remote URLs
lose any `user:token@` before a container with network sees the checkout. A
verify of the same repository waits for another one's install to finish. A
step that fails does not stop the verify: it runs with what there is, and the
failure is reported only if the verify then fails. Such a verify does not go to
the compute pool, whose verifier has no environment.

When the offline run still fails for an environment reason (a missing module
or command, or a network error such as `EAI_AGAIN`), the fleet fixes the
environment and verifies once more, if the scan's deadline leaves room for
two more verifies. Otherwise the fix is recorded (`pending_fault`) and made by
the next verify's preparation, and the scan's deadline grants that verify the
900 seconds of a first preparation. A Python module the declarations left out is installed and
remembered in `record.json`, so later verifies of that repository have it. A
missing module that is part of the checkout (at any depth), or that PyPI says
it does not have, is the candidate's fault and is repaired as usual. An install
or warm-up that could not reach the network blames nobody. For anything else the command
runs once with network against the same `user/` and `tmp/`, so a test script
that downloads its own tools leaves them where the offline run finds them. The
verifier itself never gets network: a suite that still needs the network after
the warm-up fails as the candidate's. An environment failure that remains
(including a failed install) is handled like a timeout below: the next scan
tries again, and after three the bead is marked stuck for the owner.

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

(vapulad does not read `verify_timeout_seconds`; see the runbook's
"Keys vapulad does not read".)

A verify that runs out of time is not counted as a failed attempt: a loaded
host slows a correct candidate as often as the candidate hangs. The claim is
kept and the next scan verifies again, like a Docker or registry failure. The
fleet also learns each repository's verify time (vap-vel1): a timeout doubles
that repository's limit, up to 3600 seconds, in its verify environment's
`record.json` (`verify_timeout_seconds`), and every later verify of the
repository, and the scan's deadline arithmetic, use the larger of that and the
configured limit. A timeout that raised the limit is not counted at all. Once
the limit is at 3600 seconds, three timeouts in a row mark the bead stuck for
the owner instead of moving it to another tier.

A verify that fails is read for the tests that failed (vap-p82y,
`fleet/flaky.py`). The test run must be the command's last step: Go's `go
test`, or pytest. If the failing tests can be named, they are rerun once, alone,
in a fresh verifier. The rerun takes at most 10 minutes, and only as long as the
scan's deadline still allows. A pass there means the host failed them, not the
candidate: the verify counts as passed and the bead records `flaky_tests`. A
project with a beads database also gets one `flaky-test` bead per test, ever,
titled "Flaky test <name>" with the first run's failure (vap-mpk9). A
build, vet, collection or setup failure is never rerun, nor is any other kind
of command. Verifier containers get twice the default CPU shares, so when
agents and verifiers contend for the host, the verifiers that decide a bead's
fate run first.

The scanner runs this verify inline, inside a scan that is otherwise stopped
after `FLEET_SCAN_DEADLINE` seconds (default 600). Before each verify it checks
whether the time left in the scan covers both command limits (the project's, or
the fleet default) plus a 300-second margin, and 900 seconds more for a repository whose
environment has never been prepared. The margin covers the work around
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
600 + 2 × 3600 + 2 × 300 + 900 = 9300 seconds. The watchdog's scan-stale limit
is 10200 seconds, which is the 8400-second worst case of a prepared repository
plus two 900-second scan intervals, and still covers a first preparation. The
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

Each worker a ticket runs is mirrored into Vapula as its own read-only thread
(`t-<container>`), labelled with the fleet bead it worked and its stage: the
view registry's `attempt` (`normal` for the build, `repair` after failed
controller checks, `review`, `review-repair`, `ci`, `merge-conflict`,
`journey-walk`), how it ended (the worker's status, a review's verdict, broker
refusals, the controller's failed verdict) and the broker tokens it was charged.
The scanner records a reviewer's verdict on its registry entry as
`review_verdict` (`approve`, `changes`, or `invalid` when it could not be read
and the reviewer runs again; vap-1wpq). Entries from before stages and verdicts
were recorded are read from what is known: a `repair` started on the review
repair prompt was a review repair, and a review followed by a review repair
asked for changes. A contact's
thread list brings every run of each bead that contact worked, whichever agent
ran it, and shows them as one ticket: the newest run's state, the run count and
total tokens, with the stages listed oldest first, each opening its own run
(vap-z0az). Runs recorded before stages were kept have no bead and show alone.

While a retained repair, a review or a review repair runs, the scanner keeps
one `[fleet-progress:<bead>]` comment on the issue saying so (vap-25lg). When
the candidate is published, or the ticket stalls, it rewrites that comment to
say so; a ticket that never had one gets none (vap-5qk3).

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
contain the builder conversation. An absent or invalid verdict never counts
as approval. The reviewer is first relaunched once, in a fresh checkout,
with the problem added to its prompt (vap-6bsj). A second one holds the
candidate for attention.

An approval publishes that commit. A changes verdict gets one repair attempt
on the same tier, followed by controller verification and a second review of
the new commit. The final valid verdict, including remaining findings, is
recorded in the PR body. For a repo bead whose final verdict is still
changes, the scanner also files those findings as a follow-up bead before it
publishes (external ref `fleet-review-followup-<bead>-<commit>`). The
follow-up sits under the bead's epic, or under the bead when it has none,
and depends on the bead, so it starts once the pull request merges. A
follow-up's own leftover findings stay in its pull request and file no
further follow-up. Publication waits while the beads server cannot take the
follow-up. Maintenance repairs repeat their maintenance checks
and any required live proof before publication. Reviewer and repair launches
are retained across scanner restarts, so recovery does not silently skip the
review gate.

### Declared data contracts

Search-based context misses coupling through shared state: an order writer and
a nightly report can share a table with no code reference between them. A
repository can declare such resources in `.fleet.json`, and the publication
reviewer then checks the other side of each one the candidate touches:

```json
{
  "contracts": [
    {"resource": "orders", "kind": "table",
     "description": "order totals are stored net of discount",
     "paths": ["app/orders/writer.py", "reports/nightly/**"]}
  ]
}
```

- `resource` (required): the shared thing's name as code spells it, 1–100
  printable characters, unique (ignoring case) within the list.
- `paths` (required): 1–20 repository-relative patterns naming every file that
  reads or writes the resource. Matching is case-sensitive. `*`, `?` and `[...]`
  match within one path segment, dot files included; `**` as a whole segment
  matches zero or more segments (`**` inside a segment, such as `a/**.py`, is
  rejected). A pattern with no wildcard names a file or a directory and matches
  everything beneath it. At most 200 characters, no leading `/`, `\`, empty,
  `.` or `..` segments.
- `kind` (optional): `table`, `schema`, `file`, `queue`, `endpoint` or `other`
  (the default).
- `description` (optional): up to 300 characters the reviewer reads as the
  contract's meaning.

At most 20 contracts. Validation is all or nothing: one bad entry, an unknown
key, or a `.fleet.json` that is not a JSON object drops every contract. The
review still runs; the controller prints why, the reviewer prompt says the
contracts were ignored, and the PR verdict reads
`Data contracts ignored: invalid .fleet.json (...)`. A git error reading the
file is handled the same way (`Data contracts could not be read`).

When the candidate's diff changes a file under a contract's paths, the reviewer
prompt names the contract, its description and patterns, the changed files,
and up to 20 other files at the candidate commit matching the patterns, and
asks the reviewer to open those readers and writers and check they still hold.
The prompt lists paths only, never file contents, and the whole contract
section is capped at 6000 characters. The PR's **Fresh-context review**
section records `Data contracts checked: orders (table).` (or
`Data contracts: none touched.`); a repository without contracts gets no line.
The verdict file's shape and the risk rating are unchanged, so the risk label
gate is unaffected.

Design choices (vap-ec0r.8):

- **Trusted copy.** Contracts come from `.fleet.json` at the review's base
  commit (the commit the candidate started from), read from the controller's
  trusted checkout, never from the candidate. A candidate therefore cannot drop
  or narrow a contract to dodge its check. A candidate that changes the
  `contracts` value is reviewed against the base contracts, and both the prompt
  and the PR verdict say it edited them, so the reviewer judges whether the edit
  belongs to the task. Edits to other `.fleet.json` keys are not flagged. A
  scanner review with no recorded base commit skips contracts. The scanner
  computes the contract section once per reviewed commit, so a review waiting
  for a worker slot does not repeat it.
- **Undeclared mentions are flagged.** When a changed line (added or removed,
  within the reviewed diff excerpt) names a contract's resource as a whole
  token in a file outside that contract's paths, the reviewer is asked whether
  that file is an undeclared reader or writer, and the PR verdict lists up to
  ten such files per contract. Names shorter than three characters are not
  searched, and a longer identifier containing the name (`reorders`) does not
  count. This is advisory and best-effort: the controller does not change the
  declared paths.
- The controller, not the reviewer, decides which contracts were checked, so
  the PR line does not depend on the reviewer's output format.

Vapula team reviews apply the same contracts, with the same prompt section and
PR line (vap-vzse):

- **Piece review.** The base is the piece's `starting_sha`, the integration
  commit it branched from, read in the controller's own checkout of the piece;
  the diff runs from there to the verified commit. The piece's pull request
  carries the `Data contracts ...` line above the risk marker.
- **Final review.** The base is the merge base of the integration head and the
  default branch (the reviewer clone's `origin/HEAD`), the commit the review
  pull request merges onto, so a contract another fleet change added to
  integration but the owner has not merged does not count. The diff runs from
  there to the integration head, which is everything the review pull request
  merges, and can include earlier integration work the job did not make. Without
  a merge base the job's base commit stands in. Each repository of the job gets
  its own section (prefixed `In owner/repo:` when there are several), and the
  review pull request shows that repository's line from the final review whose
  commits it reviewed.
- The lines are kept on the review attempt (`attempts.review_contracts`, JSON
  by repository), so a restart or a republish shows the same line once and
  never computes it again for that attempt. A piece whose base commit is
  unknown skips contracts.

## Track record

Before auto-merge is widened, there has to be a record of how the owner
treats what the fleet opens. For every pull request the fleet or Vapula opens,
Vapula keeps one row (`fleet_pulls` in its SQLite store): repository, source
(`fleet-bead`, `fleet-issue`, `vapula-direct`, `vapula-team`,
`vapula-team-review`), review risk,
tier (`local` or `frontier`), model and agent, lines changed, whether evidence
was attached, the last commit the fleet pushed, and, once it closes, its
outcome and time to merge. The job API serves a read-only summary per risk,
tier and model (`GET /api/v1/track-record`, see `controller/docs/job-api.md`);
Settings shows it under Track record.

**In Go (vap-dqju.10).** The table is `vap_fleet_pulls`.
- **Noting:** when a job ends with a pull request, the scheduler notes it
  with its source, agent, model and tier, the lines changed against the
  base, and whether a try-it record was attached. It also notes the commit
  the fleet pushed last; a later run on the same PR updates that commit
  while the PR is open.
- **Settling:** on each owner-PR pass, the scheduler reads each open PR
  from the forge and settles it once:
  - merged at the fleet's last commit: `merged_unchanged`;
  - merged at another head: `merged_owner_commits`;
  - closed without merging: `closed_unmerged`.

  The time to merge counts from noting to the pass that saw the merge, so
  it is accurate to one pass.
- **Not detected yet:** Go reads no PR reviews and never closes its own PRs,
  so `changes_requested` and `withdrawn` stay at 0. Review risk is
  `unrated`. `GET /api/track-record` serves the summary.

**Where the records live: Vapula's store, not bead metadata.** Both producers
can reach it: Vapula writes in-process, the scanner through the job API it
already uses for team handoff. It aggregates with one query, and the summary
is served by the same process. Bead metadata exists only for scanner work, is
cleared or rewritten on requeue, and summarising it would mean listing every
bead on the Dolt server.

**How outcomes are collected: the scanner's merged-pull reconcile pass, not
webhooks.** That pass already lists each known repository's 50 newest closed
pull requests. After it, the scanner asks Vapula which of those are settled
and which Vapula opened and waits on, attributes the rest to its own beads
(the bead's candidate branch must be the pull request's head branch, and a
recorded completion PR must be this one), and reports each new one once. It
also lists repositories where only Vapula has open rows. Each pull request
costs one reviews request, plus the commits (paged, 50 a page) when it merged
and a timeline request when it closed unmerged, the first time only; a
settled row is never rewritten. At most 20 pull requests are looked up per
scan (one budget across repositories); the rest wait for the next scan.
Reporting waits at most 5 seconds on Vapula. Vapula down skips reporting
until the next scan and never fails one. Vapula refusing a request (no grant,
a repository it will not take) raises a controller alert, and the other
repositories still report. Each report is checked on its own: a report
Vapula rejects gets `rejected: <reason>` in its slot and a controller alert,
and the others are kept, so one bad report cannot hold back the rest scan
after scan. The scanner trims its text fields to what Vapula accepts first.

**A fleet merge is pinned to the checked commit and deletes the fleet branch
(vap-lh3p).** The scanner reads a pull request's checks on its head sha, then
merges with `head_commit_id` set to that sha, so Forgejo refuses the merge if
anything was pushed after the checks were read. For every branch except
Vapula's own `direct/` branches it also sends `delete_branch_after_merge`,
because this host's repositories keep merged branches by default. It then
looks the branch up, and the scan journal says so when it is still there.

**How "merged after owner commits" is detected: the pull request's commits
against every commit the fleet pushed.** The fleet auto-merges green pull
requests itself, so who pressed merge says nothing. Author identity is not
usable either: workers commit as whatever identity the worker image carries,
which Gitea may not map to the bot. So the fleet records the shas it pushed:
Vapula keeps `fleet_shas` on its row (every commit it noted for that pull
request: a direct job's verified commit, a piece's `commit_sha`), and the
scanner's bead keeps `fleet_shas`, extended each time `set_phase` stores a new
`candidate_commit` that is not an adopted head. At settle time the scanner
lists the pull request's commits: a non-merge commit outside the fleet's shas
is someone's change, merge commits only bring the base in (Gitea's
update-branch), and a pull request that no longer contains the fleet's last
commit was rewritten by someone else. A pull request's first noted Vapula
sha and its ancestors in the pull request are Vapula's: nobody else could have
pushed before it opened, and a multi-bead thread commits once per bead but
pushes only the last. The scanner needs no such rule: each candidate it pushes
is one controller commit over the worker's imported tree
(`recovery.import_candidate` flattens any commits a worker made), so its
`fleet_shas` already names every commit it made. Comparing only the head with the fleet's
last commit is not enough: fleet C1, owner X, then a CI fix C2 built on X
leaves the fleet's own commit at the head.

Some scanner paths take a head they did not push as the candidate (a paused CI
fix whose pull request turned green again, a verified refreshed maintenance
head, and a return to the head a merge conflict was found on when the fleet
did not push it). They record `adopted_head` and `adopted_from`, and set
`outside_head=yes`, which is never cleared: the pull request then counts as
`merged_owner_commits` whatever the fleet pushes on top later, without a
commits request. A bead from before `fleet_shas` starts the list with its
current candidate unless it had adopted it; where no list exists at all (the
first scan's backfill), the old rule applies: only commits after the fleet's
last one count, and a head equal to it settles without a request.

Known edge cases. Gitea's "update branch by rebase" rewrites the fleet's
commits to new shas, so the pull request counts as `merged_owner_commits`
although nobody changed the work; update-branch by merge is fine. A merge
commit counts as base refresh whoever made it, so an owner who resolves a
conflict by merging the base and edits files in that merge is not seen; the
fleet's own conflict merges are two-parent commits it records anyway.

Outcomes, first match wins: `merged_owner_commits`; `changes_requested`
(a REQUEST_CHANGES review by anyone but the bot or the pull request's author,
then merged, or withdrawn by the fleet); `merged_unchanged`; `closed_unmerged`
(the last close event in the timeline is not the fleet's); `withdrawn` (the
fleet closed its own pull request: a rebuild, a stuck piece, a lost claim).
Withdrawn ones are counted but left out of the unchanged rate, since the owner
did not decide them. "The fleet" is the scanner's bot and the pull request's
author, so a Vapula with its own Gitea account counts as fleet too. Risk comes
from the `risk:*` label at close, falling back to Vapula's note, else
`unrated`.

Writing reports needs the client grant `may_report_outcomes` (off by default):
an agent holding an ordinary job API token must not be able to inflate the
record. The owner grants it once to the scanner's client, by adding
`"may_report_outcomes": true` to that client in Vapula's `config.json` and
restarting Vapula. Until then the scanner logs one
line per scan and records nothing. Reading the summary needs no grant.

Compatibility: `fleet_pulls` is a new table and the grant a new optional key,
so an older controller ignores both. There is no backfill beyond what is
cheap: the first scan records whatever scanner work is still among each
repository's 50 newest closed pull requests and still attributable to its
bead (risk `unrated` before vap-ec0r.5, model unknown before this change).
Vapula's earlier pull requests have no row and are skipped.

**Team review pull requests (vap-71eu).** The pull request from a team job's
integration branch into the default branch is recorded with source
`vapula-team-review`, the job as `work_ref`, the final review's risk, and as
its fleet commits the integration commit that final review checked
(`reviewed_shas_json`). Tier, model and agent stay empty (several builders
made it), so it counts under `unknown` there. Only a pull request Vapula's own
Gitea account opened is recorded: the review pull request is reused whoever
opened it, and one the owner opened would make the owner part of "the fleet"
below. A job with no reviewed commit for a repository (from before
`reviewed_shas_json`) is not recorded: there is nothing to judge it against.
Noting it again on a retry or restart only adds a commit already there, and a
pull request two jobs share holds both jobs' reviewed commits.

Its head moves with every other fleet merge into integration, so the
comparison above does not hold. The fleet changes integration only by merging
pull requests into it, so the scanner, told the row's source, requires
integration's first-parent chain to hold only merges made by the fleet (the
bot or the pull request's author): from the head back to a reviewed commit,
and from each reviewed commit back to the default branch. What such a merge
brings in is another pull request, judged in its own row. A direct push to
integration before or after the review, a merge by anyone else (an owner's
merge, or the owner pressing update-branch), or a head whose chain never meets
a reviewed commit (integration rewritten) makes it `merged_owner_commits`.
So does a pull request with as many commits as the scanner lists (500): the
listing may be cut short, and the end of the chain cannot be told from the
cut, so it fails closed.

The scanner sends `"rules": 2` with every report. Vapula refuses
(`rejected: ...`, the row stays open) a report on a `vapula-team-review` row
without it: an older scanner ignores the source and would settle it by the
ordinary rule, which counts other jobs' merged pieces as owner commits, for
good. Once the scanner is upgraded, the next scan settles it.

Accepted gaps:

- The walk recognises fleet merges by the merge commit's `author.login` in
  Gitea's commits API. Gitea fills it by mapping the commit's author email to
  an account; if it does not map the bot's merge commits to the bot's login,
  every review pull request reports owner commits.
- A fleet merge of a pull request that has no track record row (opened by
  someone else, merged by the bot) hides any owner commits in that branch.
- An owner who presses merge on a fleet pull request into integration, instead
  of letting the fleet merge it, counts as an owner change.
- When the scanner and Vapula use different Gitea accounts, the merges of
  whichever did not open the review pull request count as owner changes.

## Review themes

A review comment the owner keeps writing on the fleet's pull requests is a
rule only a human enforces. The scanner turns each recurring one into a bead
in that repository: "Add a lint or CI check for <pattern>", with the quoted
comments and their pull requests (`controller/fleet/review_mining.py`,
vap-ec0r.7). It only reads Gitea and files beads; it never edits code.

**Where it runs: the last scan phase, rate limited, not a separate timer.**
It needs the scanner's Gitea token, bot login, `.fleet.json` reader and beads
server access, all of which a second unit would duplicate. To keep ordinary
scans fast it mines one repository per scan, each at most once a day, and
only when the scan has at least 180 seconds left before its deadline. When
each repository is next due is kept in `review-mining.json` in the scanner's
state directory; a lost file only means every repository is due again.
Failure (Gitea, the beads server, a `.fleet.json` that cannot be read) is
logged and that repository retried an hour later, while the others keep their
turn; nothing here fails a scan. An unreachable beads server skips the phase.
A repository is marked for that retry and saved *before* it is mined, so a
scan killed mid-mining by its deadline (`ScanTimeout`) moves on next time
instead of repeating the same repository forever. The scan's deadline is
passed in: Gitea reads stop and the repository is deferred when less than a
minute is left, and the model's timeout (at most 60 seconds) is cut to the
time left minus that minute.

**Scope: enrolled repositories only.** A repository is mined only when its
`.fleet.json` names a beads database on the shared server; others are checked
again a day later. Only pull requests the fleet opened count (the bot, plus
any logins in `FLEET_REVIEW_PULL_AUTHORS`, e.g. Vapula's own Gitea account),
the 30 most recently updated, and only the owner's comments on them: review
bodies, review line comments and plain conversation comments (vap-8s8q), not
the fleet's and not other reviewers'. A conversation comment under 20
characters, or made only of approval and merge words ("LGTM", "Approved,
merging once CI is green"), is boilerplate and skipped. The owner is a person, not the repository's path
(organisation repositories such as `artifactory/*` have none):
`FLEET_REVIEW_OWNER`, else the account behind the owner Gitea token
(`~/.config/agent-fleet/owner-gitea-token`). With neither, the phase logs "no
owner login" and mines nothing. At most 80 Gitea requests per repository.

**Grouping: the local model first, a phrase heuristic as the fallback.** The
comments (the newest 60 by pull request, each trimmed to 300 characters) go
to the local model at `FLEET_OPENCODE_BASE_URL` (the llama.cpp server on
llm-host; model `FLEET_OPENCODE_MODEL`), which answers JSON themes naming the
comment ids it groups; ids it invents are dropped. The endpoint is an
allow-list, so this never spends money: every address it resolves to must be
loopback or private, and it must not be the subscription broker
(`FLEET_BROKER_URL`) or its upstream (`FLEET_BROKER_UPSTREAM`, by default port
8787 on docker0), whatever the host name. Otherwise no model is called.

When llama-server's `/slots` shows every slot busy, the repository is not
grouped at all: nothing is filed and it is retried an hour later, so mining
never queues behind workers and never settles for the blunter heuristic just
because the model was busy. A free slot's id is sent as `id_slot`; the slot is
not reserved, so a worker may still take it first and the request then waits
for it (bounded by the timeout above, after which the heuristic groups). When
no local endpoint is configured, or the model fails or answers nonsense, a
deterministic heuristic groups instead: the two-word content phrase shared by
the most pull requests, repeatedly. Single words never make a theme, nor do
phrases made only of generic review words ("change code", "fix name"), and a
phrase needs four distinct pull requests; a model theme needs three.

**Never twice.** Each bead carries `review_theme` (its key, `model:<slug>` or
`phrase:<slug>`), `review_repo`, `review_method` and `review_comments` (the
comment ids it grouped) in its metadata, the label `review-theme`, and the
external ref `review-theme:<repo>:<key>`. Before grouping, every bead with
that label, open or closed, is read from the repository's database: their
comments are left out, and a theme whose slug matches one already filed is
skipped. Since covered comments never seed another theme, a theme the model
names differently on another day needs three new pull requests' worth of
comments to be filed again; that is the owner still repeating it, which is
worth a second look. At most three beads are filed per run.

**Filed for the owner, not straight to the fleet.** Beads carry
`plan:pending`, so the fleet does not claim them until the owner approves
them. They belong to no planning chat, so the Projects page lists them apart,
under "Waiting for approval": every open `plan:pending` bead in the
repository's database that no project still running owns (neither recorded in
its plan nor carrying its `vapula-project:` external ref). Approve takes the
label off and the fleet may take the bead; Dismiss closes it with the reason
"dismissed by owner". Both are owner-session routes
(`POST /api/projects/pending/approve|dismiss`, `vapula/projects.py`
`release_pending`), not part of the job API; each reads the bead fresh,
refuses one a planning chat owns, and writes one bd argv call as Vapula. A
beads server error is shown on the list. Owner text is quoted as single
neutral lines (no fences, tags or control characters) and passed to bd as an
argv list and stdin, never through a shell. The description ends with a test
command placeholder for whoever takes it to fill in.

## Concurrency is bounded by the backend, not the design

**A local model server serves a fixed number of requests at once.** A
llama.cpp server has a set number of slots; a single GPU serialises the rest.
More local workers than slots produce a queue, not throughput, while each holds
a workspace on disk. Size local concurrency to what the server can deliver.

**Frontier tiers have no such limit.** Their inference happens elsewhere, so
twenty agents is twenty concurrent conversations. Their real limits are
provider rate limits and subscription windows, which argue for a deliberate cap
rather than a surprise: a bad prompt across twenty repositories is twenty
expensive runs.

The caps that exist:

- There is no host-wide cap. `fleet.max_running_agents` (vap-emhw.1) was
  retired in vap-4vqk.3; a settings file that still sets it is accepted and
  the value ignored.
- `agents[].max_concurrent` in `settings.json` gives each contact its
  own limit for direct jobs, team attempts and publication reviews and repairs,
  and for the scanner's ticket workers, reviews and repairs of that agent. Each
  scan counts every agent's running jobs (the view registry's live workers and
  Vapula's store) and starts agents until each is at its limit. Reviews and
  repairs of work already built go first, then merge-conflict repairs and CI
  fixes, and only then new claims; a full agent's beads stay unclaimed while
  other agents keep claiming. Workers are detached and outlive the scan.
  `--max-spawn N` caps how many one scan starts.
  It defaults to 2 for local agents and 3 for frontier agents. During this
  release, the old `fleet.max_direct_workers` value fills missing per-agent
  limits when the controller upgrades the settings file. `GET /api/v1/agents`
  reports `free_workers` as a per-visible-agent hint summing remaining
  `max_concurrent` slots across the token's visible direct agents (ignoring
  capacity and usage gates).
- The usage gate (below) stops new frontier work as a subscription window
  fills.

## Backends

A bead carries a tier label: `tier:local` or `tier:frontier`. Frontier
resolves at launch to whichever subscription has more room (`fleet/usage.py`).
Workers file discoveries as `local` or `frontier` (the default). Vapula's
planner sets no tier. Unlabelled tickets start at the repository's
`.fleet.json` tier, which defaults to `local`.

The `local-small` tier is retired. Anything still naming it runs on `local`: an
issue labelled `tier:local-small` gets a `tier:local` bead (the Gitea label is
left alone but no longer created), a bead or discovery carrying it runs on
`local`, a `.fleet.json` `tier` or `ladder` entry reads as `local`, and a
settings file loses its `local_small_endpoint` and its local-small agents with
a warning (`upgrade()` in `fleet/settings.py`).
A tier label added after the scanner first synced the ticket is adopted only
while the bead has no `attempts_*` counters; after any attempt escalation owns
the tier and the label is ignored.
With two tier labels on one issue, the first one Gitea lists wins, and removing
a tier label does not revert the bead.

- **local**: OpenCode in a detached worker container, pointed at the
  OpenAI-compatible model server in vapulad's `VAPULA_MODEL_BASE_URL`, such
  as `http://model-host.example.net:8080/v1`. The settings page shows this
  endpoint and cannot change it. It takes everything that is not
  worth paying for, at no cost per token.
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

The Go scheduler reads tier names as agents (`local-small` and `local-coder`
are `local`; `claude`, `codex` and `antigravity` are `frontier`) and drops
repeats, so `["local-small", "local", "frontier"]` becomes `["local", "frontier"]`
and `["local-coder", "local"]` is `["local"]`. A repository with no `ladder`
has none: its failing bead is tried twice on its own agent and then stops.
Python's default was `["local", "frontier"]`; whether Go should default to it
again is the owner's call (vap-ygek.27). A bead pinned to an agent, by an
`agent:` label or an agent mark, never moves.

All tiers use one image, `fleet-worker:latest`, built from
`controller/worker-image/Dockerfile` (`python:3.13-slim-trixie`, Node 22,
`opencode-ai`, `@anthropic-ai/claude-code`).

Workers never hold a credential. The broker (`vapula-broker`, `go/internal/broker`) owns
the subscription logins, created with `vapula-broker login claude|codex`,
and gives each frontier worker a grant that is revoked when the worker stops.
Because the broker is the only holder, it is the only refresher, so OAuth
refresh never races between copies of a login.

**The catalog and pay-per-use providers.** Every job gets the read-only
Gitea catalog as `FLEET_CATALOG_URL` (docs/runbook.md, Gitea catalog), so its
agent can read the owner's repositories. That is fine while every provider is
the owner's own: the local model, or a subscription (Claude, Codex,
Antigravity). Rule for later: a job on a pay-per-use API provider, one that
bills per token and runs outside the owner's subscriptions, must get no
catalog, or one limited to the owner's allow list. No such provider exists
today. The scheduler decides the variable in one place,
`GitPipelineExecutor.jobCatalogURL(provider)`
(`go/internal/scheduler/stage_start.go`), which is where the rule goes when
one is added. The scheduler cannot see two cases: the broker serving Claude or
Codex with an API key in `token.json` in place of a login, and a
`VAPULA_MODEL_BASE_URL` that points at a paid endpoint. A provider added for
either must be named as pay-per-use so that function can tell.

## Trigger: polling, not webhooks

The scanner runs from the user timer `agent-fleet-scan.timer`, 5 minutes after
boot and then every 3 minutes. Polling costs a few minutes of latency, which
for issue triage is nothing, and needs no inbound route from Gitea to the host
and no webhook state to keep in step.

Most runs are light passes (vap-emhw.3). A full sweep of every tracked
repository runs when 14 minutes have passed since the last one began, or when
Vapula asked for one because the owner changed a project. Only a full sweep
grants bot access, syncs Gitea issues, acts on owner choices, runs maintenance
discovery, opens project review pulls, prunes workspaces, mines review themes
and refreshes the watchdog's heartbeat. A light pass covers only the
repositories with an open or claimed queue bead, or one closed in the last six
hours. In those it runs every step that moves work along: merges, reconcile,
reviews, CI checks and fixes, conflict repairs, publication, bead status,
dispatch, bead intake and team jobs. So a finished worker or a green CI run is
acted on within minutes, not after a sweep of every repository. Vapula also
starts a light pass when a worker container exits (vap-emhw.2). Its log is the `agent-fleet-scan` unit's
journal; Vapula shows the workers and their activity.

Agents on other machines skip the issue and the timer altogether. Vapula's
job API (`controller/docs/job-api.md`) takes a job straight away under a
per-client token, and the same API is an MCP server at `POST /mcp` on port
8800, so a Claude Code session can submit a job, wait for it, and read back
the branch, PR URL and merge state. Neither path claims issues, so they cannot
collide with the scanner.

## Usage gating: do not spend the last of the week on a cron

Autonomous pickup must not run a paid backend up to its limit while unattended.
The rule is a percentage: above a configured share of a subscription window,
the scanner claims no frontier work.

The broker is the only holder of the subscription logins, so it is what
measures them. Before claiming, the scanner reads each provider's windows from
the broker (`provider_usage()` in `agent-fleet-scan.py`):

- a provider is usable while its seven-day window is under
  the usage threshold (default 70%), which comes from `settings.json`
  (`fleet.usage_threshold`, editable on the settings page; the
  `FLEET_USAGE_THRESHOLD` env var is only a test fallback);
- Claude also needs its five-hour window under the threshold;
- a broker that is down, or a provider that needs login, gives that provider no
  capacity, so frontier work stays queued rather than running blind.
- Antigravity, signed in, needs its `quota` window (the worst model bucket)
  under the threshold; see [Antigravity](#antigravity).

Because the check runs before the claim, a closed gate leaves work untouched
for the next cycle rather than claimed but unworked. Each scan logs the
figures, for example `usage: claude 5h ..% / 7d ..%`. For API-key paths, which
have no utilisation window, a spending cap belongs in the model proxy.

## Antigravity

Google Antigravity is a third frontier provider beside Claude and Codex
(vap-ysdr). Its workers run Google's own `agy` CLI headless:
`agy -p "$prompt" --output-format stream-json --dangerously-skip-permissions
--print-timeout 0s --settings /fleet-agy/session-settings.json`, the container's
main process, read from `docker logs` like Claude Code
(`fleet/antigravity_worker.py`). `agy` has no timeout of its own; the scanner
stops the worker by its agent's quiet and time limits (`fleet/worker_limits.py`).

**No broker.** Antigravity's terms forbid third-party software from using or
refreshing its OAuth token or proxying its traffic. The broker therefore holds
no Antigravity login, mints no grant, rewrites nothing and forwards nothing.
`agy` alone touches the token:

- One interactive owner sign-in (`scripts/antigravity-login.sh login`) fills a
  master home, `~/agent-fleet/antigravity` (`FLEET_ANTIGRAVITY_HOME`). The
  sign-in container has no D-Bus, so `agy` keeps the token in its file storage
  under `.gemini/`.
- Later sign-ins can come from the page (Settings → Providers → **Sign in
  again**, vap-mcxm). The broker only starts a container from the worker image
  and passes it the code the owner pastes; it never reads, stores, refreshes or
  forwards the token. In the container, `agy login --no-browser` (the same
  pinned `agy` the jobs run) signs in to a scratch home and writes two files:
  `antigravity-oauth-token-unified` and an empty
  `antigravity-oauth-token-unified-session` marker; `agy` reads the token only
  when the marker is beside it, and then ignores the older
  `antigravity-oauth-token`. `agy` then reads the new sign-in with
  `/credits`; only if it can are both files moved into the master home, mode
  0600, the token first. Otherwise the old sign-in stays and the page says the
  new one could not be used. The older file is left in place, so an image
  with an older `agy` still has a sign-in.
- Every worker, and the credit and model reads, mount the master `.gemini`
  itself at `/tmp/.gemini` (`harnesses.AgyAuthDir`), read-write: a token `agy`
  refreshes in a job is written back to the master, so the next job starts
  with it.
- **Trade-off:** the agent inside an Antigravity worker can read that token
  (its refresh token included), and the container has internet egress. A Claude
  or Codex worker holds only a short-lived, budgeted broker grant. Pick
  Antigravity only for work you would trust with the account itself.

**Usage gate.** The broker's status runs `agy -p /usage --output-format json`
against the master home (`fleet/antigravity.usage_window`), under an exclusive
lock that worker copies wait on, at most once per two minutes. That command
starts no agent turn and spends no quota. Every object in its output that
carries `remainingFraction` (or `remaining_fraction`, or a remaining
percentage) is a quota bucket. Used percent is `100 * (1 - fraction)`, and the
worst bucket becomes one `quota` window, with its `resetTime` as the reset.
That window feeds the same 70% gate and the per-agent and per-project
overrides. No sign-in reads as `off`, an expired one as `needs-login`, and
output with no bucket is a poll error. All three are unknown usage, which is
gated. The `/usage` JSON is not documented. The parser was first written from
the `retrieveUserQuota` shape described by
[agy-quota](https://github.com/tingyi365/agy-quota), then checked against real
agy 1.4.12 replies on a Google AI Pro account (2026-11-03 and 2026-11-07,
vap-oq1a). Its buckets sit in `command.data.groups[].buckets[]`, each with
`remaining_fraction` and `reset_time`.

**Never paid credits** (the owner, 2026-12-28; vap-j235). Every `agy` the
fleet starts, worker or reviewer, gets `--settings {"useG1Credits":false}`
(`harnesses.AgyNoCreditsSettings`). That setting lives in the process's argv,
which the agent cannot edit; agy writes `useG1Credits` with omitempty, so a
false in `settings.json` never persists. agy 1.4.12 refuses an unknown setting
key, so a renamed key fails loudly. This guards against an accident, not an
agent: one holding the token can start its own `agy`. Only the account's own
setting is authoritative, so vapulad also reads the account's AI credit
balance with `agy -p /credits` in a throwaway worker container, at most every
10 minutes (`server/agy_credits_gate.go`). Antigravity takes work only while
that balance reads 0. Above 0, it is out: frontier agents leave it out of their
models, an agent pinned to it holds its jobs (they move to the next agent on
the fallback order where one exists), and no held PR is given to it. When the
balance cannot be read, a reading of 0 from the last 24 hours still counts; it
is kept in `agy-credits.json` in the state directory, so a restart does not lose
it. After that, Antigravity is out with the reason, and one bead labelled
`agy-credits-unreadable` is filed in Vapula's own beads for an agent to fix the
reading.

**Worker output.** Each stream-json line is `{"event": KIND, KIND: {...}}`, for
`init`, `step_update` and `result` (checked on real runs, vap-oq1a).
`step_update` carries `step_index`, `state` (`ACTIVE`, `DONE`, `ERROR`) and
`step_type`. A tool step adds `tool_name` and `tool_info.parameters`, plus
`tool_info.output` or `tool_info.error`. An agent response adds `text_delta`.
The `result` has `status` (`SUCCESS` or `ERROR`), `error`, `response` and
`usage`. A permission headless agy cannot ask for is denied with a plain
`... auto-denied ...` line, which Vapula shows as an error.

**Limits.** Antigravity is off by default: no default agent uses it, and an
agent must pick the Antigravity engine. Auto never picks it; only agents pinned
to it run on it. At most one Antigravity worker runs at a time
(`FLEET_ANTIGRAVITY_MAX_WORKERS`). `antigravity.claim_home` counts live copies
and makes the new one under one lock, so the scanner and Vapula cannot both
take the last slot; a full cap (`launch.ProviderBusy`) waits like a busy local
slot and is never a failed launch. `individual quota reached` and
`Your AI credits balance is too low to continue.` pause the job for usage, it
never falls back to local, and the broker's cached usage is dropped so the gate
sees the refusal at once. `MODEL_CAPACITY_EXHAUSTED` and a bare
`RESOURCE_EXHAUSTED` are Google's shared capacity or a rate limit, not the
account's quota: a direct job retries in place after 60 s, doubling to 30 min,
at most six times in a row; the scanner resumes the saved work at its next
scan. `Authentication expired. Please log back in.` stalls the job until the
owner signs in again. An `AGY_ERROR` line or exit code 3 ends the attempt as an
error.

**Every role.** Antigravity plans, reviews, leads teams and builds like any
other provider, and it may review its own builds (vap-cfs7). A read-only role
runs under deny rules for `command(*)`, `read_url(*)` and `execute_url(*)`, with
`read_file(/workspace)` allowed. Real headless runs kept those rules (vap-oq1a,
vap-cfs7): agy refused `run_command` and `write_file`, and a planner's allowed
`write_file(/workspace/PLAN.md)` both created and edited the plan. A denial
headless agy cannot ask about ends the turn with status `SUCCESS`, an empty
response and a `denied_actions` list.

A read-only team member gets the team endpoint and no other MCP server. Its
rules allow `mcp(team/send_to_agent)`, `mcp(team/read_inbox)` and
`mcp(team/list_team)` by name; any other MCP tool, even one on the team server,
is denied. A real run against a fake team server called `list_team` and
`send_to_agent` and was refused an unlisted `delete_everything` (vap-cfs7). A
read-only role without a team has `mcp(*)` denied outright.

**No token in a commit.** Every candidate is scanned before it commits
(`recovery.credential_leaks`): a Google access or refresh token in a changed
line, a Google sign-in file (`oauth_creds.json`, `google_accounts.json`,
`mcp-oauth-tokens.json`), `.gemini/antigravity*` or `fleet-agy/` rejects it by file name,
never printing the match. The worker's events are redacted
(`subscription.redact`) before they are stored or shown.

**Accounting.** No grant meters `agy`, so goal-job token budgets cannot either.
Like local workers, it is charged 0 and bounded only by the iteration and time
caps.

**Messages to a job that is not taking turns.** A message to a direct job
goes straight to its agent while a session runs. Otherwise it is added to the
`follow_ups` of the job's work item, and the next attempt's prompt carries it:
a queued job keeps waiting, one that ended (done, blocked, needs-you, failed or held)
is queued again, and one between agent turns runs again when its attempt ends,
unless the owner stopped it. A job whose pull request merged or closed refuses
the message, since a rerun would redo it. A rerun of a job that opened a pull
request continues from its branch on the forge, so the earlier work stays in
the pull request; with no new edit it verifies and publishes that work again
(vap-ygek.36).

**Work kept across a provider switch.** A job whose agent ran and that then
goes back to the queue (its provider ran out of usage, refused the model or
the sign-in, or the model server kept failing) keeps the agent's edits. Before
the job directory is removed, vapulad commits them with its own git directory
as a `WIP:` commit, after the same credential and tamper guards a publish
runs, and force-pushes it to the job's branch. The commit is recorded on the
work item (`saved_work` in its payload), so the next attempt, on any provider
or agent, continues from it even with no pull request and is told so. If the
branch no longer points at that commit, the attempt starts over from the base.
When a guard stops the edits or the push fails, nothing is pushed and the
work is held on the host as a git bundle under `held-work/` instead. The WIP commit
is squashed into the job's one commit when it publishes (vap-ozfn). The push
leaves out any file that holds a credential and the job's record names it. A
job a restart cut off, whose worker is gone, is saved the same way before it
is queued again. Either save replaces only a commit saved on the branch
earlier: a branch holding anything else, such as published work, is left as it
is and the work is held.

**Owner messages.** Headless `agy` takes no input mid-turn, so a message waits
for the turn to end. The finished turn then continues the same conversation
with `agy --conversation <id>`, as a Claude Code session resumes. A writing
worker keeps its conversation in `<checkout>.agy-state` beside the checkout,
mounted read-write: `conversations/` and `brain/` in the private home are
links into it, while the sign-in stays in the tmpfs home and dies with the
container. The id comes from the finished container's log, where every
stream-json event carries it. When no id is there, or the new container cannot
start, the turn publishes and the messages become a follow-up task, as before.
The state directory is removed when the attempt stops.

**MCP servers.** A writing `agy` worker gets the image's stdio servers (Serena,
Playwright, Eyesol8, as `FLEET_CLAUDE_MCP` selects them for Claude Code), the
team endpoint (for a team member) and its agent's remote servers (configured in `mcp.env`). A read-only one gets the team endpoint only. Entries use the
`mcp_config.json` shape `agy mcp add` writes: `command`, `args` and `disabled`
for a stdio server, `serverUrl`, `headers` and `disabled` for a remote one.
Serena starts in its `antigravity` context, which leaves out the file and shell
tools agy has itself. agy 1.4.12 sends a header exactly as written, with no `${VAR}`
expansion (checked against a fake MCP server), so the bearer tokens have to be
in the file. The file arrives in `FLEET_MCP_CONFIG`, and the container's shell
writes it into the private tmpfs home after copying the sign-in, with mode 600.
The variable is unset before agy starts. The tokens are never on the docker or
agy argv and never in the host copy of the home.

**Pin.** The worker image installs the official 1.6.5 tarball named by
Google's update manifest, checked by SHA-512, with
`AGY_CLI_DISABLE_AUTO_UPDATE=1`. It is the only `agy`: jobs, the credit and
model reads and the page's sign-in all run it, and each deploy removes the
host copy the retired Python broker used (`~/agent-fleet/bin/agy`). Until
2026-12-29 the jobs ran 1.4.12 and the sign-in a newer build, and a sign-in
made by one was one the other could not use (vap-mcxm). The layer is
optional: when the download or its check fails, the image is built without
`agy`, and the failing credit check keeps Antigravity gated. An install that never uses Antigravity does not
depend on Google being reachable.

## Routing: escalation, not prediction

There is no router that guesses a task's difficulty from its text. What the
fleet does is escalate across **cost tiers** when work fails:

```
local  --fails twice-->  frontier (Claude / Codex)
```

Attempts are counted per tier (`MAX_ATTEMPTS_PER_TIER`, 2). A worker that
ends without a usable candidate is a failed attempt (a bug report the worker
shows does not reproduce is not; see below); two on a tier move the bead to the next rung of its ladder.
Failing at the top of the ladder stops the bead and marks it `agent-stuck` for
a person. In Go (`go/internal/scheduler/ladder.go`) the label is
`fleet:failed`, which intake skips. What counts is the agent failing at the
work: the worker failing or going idle, or no usable change. Running out of
memory, an environment, forge, broker or git problem, and a PR whose CI
repair rounds ran out do not count. The usage threshold already stops escalation once a subscription
window is spent. Failure is a better signal than a prediction, and it is free
to collect.

A bead pinned to one agent (`agent:<id>`, or a direct task) never moves to
another tier's agent; it goes stuck on that agent instead. That holds for a
retained candidate's repairs too. A child bead a worker files as a discovery
inherits its epic's pin through the parent chain. Its `tier:` label is the
pinned agent's tier, not the tier the worker asked for, so the label never
suggests another tier.

## Failure handling

A claim must not outlive its worker, or one crashed agent locks an issue for
good.

- Each scan reads every running worker's outcome. A worker that died or ended
  without a usable candidate hands its bead back, counted as an attempt.
- Workers no in-progress bead owns (a bead closed while its worker ran, for
  example) are stopped and their broker grants revoked; stale verifier
  containers are removed.
- A worker that finishes without a pull request leaves a comment saying so.
  Silent failure is worse than a noisy one.
- Repeated failure stops rather than loops: after the ladder is exhausted the
  bead is `agent-stuck` and the issue gets that label. The runbook's
  [Resuming a stuck bead](runbook.md#resuming-a-stuck-bead) says which holds a
  person can release by removing the label.

### Pre-flight access check (CIT-227)

A job's worker starts in a container with no credentials of its own, so work
that needs a system outside the checkout — a push to the job's repository, an
SSH host, a Jenkins, a Cloudflare — either works from there or it does not;
finding out after hours of agent work wastes the run and ends it as done.
Before any agent work, Vapula therefore checks exactly the systems the job's
text names:

- the push every publishing job exists to make: a dry-run push of the fresh
  checkout to a probe ref under the job's own branch, with the credentials the
  job will publish with (bench and walk jobs never push and skip it);
- each SSH or SCP target on a line that names `ssh`/`scp` — a dotted name, an
  address or a single-label alias such as `deploy@mediabox` — each Jenkins
  endpoint whose own URL or hostname identifies Jenkins, and Cloudflare when
  the word appears: probed inside the job's own worker container, the network
  and credential-less environment the work would run in. A Jenkins check
  probes its API with the worker's own `JENKINS_USER`/`JENKINS_TOKEN`
  credential and only an authenticated JSON answer passes; a login page or an
  anonymous answer is the missing credential it reports, not access. The
  credential goes only to such an endpoint: a URL or host merely sitting
  beside a mention of Jenkins ("discussion at https://github.com/…") is no
  more verified as the named Jenkins than any other address task text can
  name, so it is never probed with the credential and never refuses the job.

Systems the text does not name are never probed: a job that would succeed by
another route is not refused for a system it never mentioned. A check that
fails refuses the job before its worker starts, with phase
`preflight_access`, and the thread carries the reason. The bead it stands for
gets the hands-on label (settings `fleet.hands_on_label`, default
`agent:hands-on`; `-` for none) and the missing access as a note; the job is
then `held` and the bead released for a session that has the access. A job
with no bead to label ends `blocked` for the owner. Missing access is work for
an agent with hands on the host, not an owner decision, so the bead is not
labelled `needs:owner`. Intake leaves beads with the hands-on label out of the
fleet, and a job queued for the hands-on agent before that is held without
starting a worker (vap-9m7t: such beads used to start on a worker with no
credentials and fail after a long run). A forge that is down requeues the job like any
other step; only a refusal that actually answers is refused. Whoever grants
the missing access (or rescopes the task) retries the thread.

### Bug reports: reproduce first (vap-ec0r.11)

Work labelled `bug` (a Gitea issue's live label, a repo bead's label, or a
bead of bd type `bug`; scoped names such as `type:bug` count) gets an extra
prompt step: reproduce the bug against the checkout before changing code,
end to end with the project's `e2e_command` where there is one, and record
the attempt in `.fleet-evidence/evidence.md`. Repo beads are marked at
intake (`bug_report` on the mirror); issues at launch.

When the bug does not reproduce, the worker changes nothing and writes
`.fleet-bug-outcome.json`:

```json
{"outcome": "already_fixed" | "not_reproducible",
 "reason": "20-500 characters",
 "evidence": [".fleet-evidence/evidence.md", "... up to 5 paths in .fleet-evidence/"]}
```

The file is untrusted worker output, handled like the other worker notes: a
copy the repository tracks is project content and is ignored; otherwise it is
read from the controller's clone without following a link, capped at 8 KiB,
parsed against exactly these keys, and always removed so it is never
committed. Evidence paths must name files the controller itself copies out of
the worker's `.fleet-evidence/` (no links, special or oversized files), and
`evidence.md` must hold at least 40 characters of reproduction. Its text only
ever reaches Gitea through the same inert rendering as worker evidence.

The controller acts on it only for a normal run of work labelled bug, not a
maintenance issue, with no other change. Then it closes the work and counts
no attempt toward the tier ladder or `agent-stuck`:

- An issue gets a comment with the reason and the reproduction, the
  `fleet:not-reproduced` label, and is closed. Its mirror closes.
- A repo bead's mirror closes; `project_bead_status` notes the reason and
  reproduction on the server bead, labels it `fleet:not-reproduced` and closes
  it with the reason.

The ordinary close path does the rest: the worker is stopped and revoked
before any outcome is read, the closed mirror's checkout is pruned after the
retention, and its hidden WIP refs are deleted (`bead_work_over`).

Design calls:

- **Close, don't hand to a human.** The owner's rule is that agents assume
  and completed work lands; a human gate would make every stale bug cost the
  owner a click. The close is cheap to undo: the label finds them, and
  reopening a repo bead requeues it (the label is not in
  `EXCLUDED_LABELS`), and so does reopening a Gitea issue (below).
- **A trusted reopen requeues an issue (vap-zzhl).** Sync otherwise leaves a
  closed mirror closed, since an open issue is no evidence of outstanding
  work. A mirror closed with `bug_outcome_closed` is the exception: when its
  issue is open again, sync reads the timeline and requeues it only if the
  latest `reopen` event is by a trusted labeler (the owner, the bot, or
  `fleet.trusted_labelers`), the same people whose agent label starts work;
  anyone else's reopen is logged and ignored, since issue text goes to a
  worker with a shell. An untrusted reopen is remembered by the issue's
  `updated_at` (`bug_reopen_judged`), so the timeline is not read again until
  the issue changes; an unreadable timeline is not remembered. A requeue
  removes `fleet:not-reproduced` from the issue, clears the bug-outcome
  fields and every attempt count (`FRESH_ATTEMPT_FIELDS`), sets the phase to
  `queued` (with a fresh `phase_started_at`), reopens the mirror, and clears
  `bug_outcome_closed` last. A failure part way resumes without a second
  reset: a closed mirror already queued is only reopened, and an open one,
  which may already be running, only loses the flag. The mirror keeps its snapshot: steps added in a comment
  reach the worker with the issue, but an edited title or body still holds
  the bead at launch until a trusted re-label, as for any edit.
- **Abuse costs an attempt.** A bad, unproven or misplaced outcome (work not
  labelled bug, a CI or repair run, code changes beside it) is dropped and
  logged; a run with nothing else to show is then an ordinary failed attempt.
- **Two outcomes, one label.** `already_fixed` (the worker can name the
  change) and `not_reproducible` differ in the comment only; the owner looks
  for one label.
- **Vapula engine threads are unchanged.** Their plan beads carry no bug
  labels, and they already have a no-change outcome: `.fleet-bead.json`
  `done_already`, which is not counted as a failure.

### Needs the owner inside a Vapula thread (vap-a8m5)

The scanner's `.fleet-needs-owner.md` handling (see [beads.md](beads.md)) also applies to the plan
beads of a beaded Vapula thread, under the owner's standing rule: agents assume rather than ask,
finished work always lands, and one bead that needs the owner never blocks the rest.

- **The bead is skipped, not the thread.** When a bead's worker leaves the note (and the
  repository does not track that file at the bead's starting commit), the engine records the
  hand-off on the bead's store row first: state `needs-owner`, the question as its note, with any
  assumptions the worker wrote before it stopped. Only then is the note removed from the
  controller's checkout. None of the bead's changes are verified or committed, since its work is
  not trusted as done.
- **Its work goes to a side branch, as the scanner's does.** The unfinished change is pushed,
  without the note, to `needs-owner/<bd id>-<attempt id>` (no pull request), and where it went is
  added to the bead's note before anything else happens, so a replay never pushes it twice. If the
  agent changed nothing, the note says so. If the push fails, or publication refuses the change
  (generated artifacts, `git diff --check`), the note says the work is in the worker's checkout on
  the Vapula host, which is deleted when the thread's checkouts are pruned. Vapula does not delete
  these branches; the owner merges or deletes them.
- **Same place as the scanner.** The bead's bd mirror gets the scanner's note ("The agent found no
  safe assumption and needs the owner: ...", then where the work is) and the `human` label, and
  stays open. Adding the label is the mirror's last write, so a replay sees it and adds nothing. A
  mirror failure is noted on the thread and never holds it.
- **The thread moves on.** The next bead runs on the thread repository without the skipped
  bead's work. Its prompt does not list the skipped bead as done. Instead it lists each skipped
  bead with its question under "Skipped, waiting for the owner", tells the worker not to make that
  decision itself, and to write its own `.fleet-needs-owner.md` if its bead depends on one.
- **Landing.** After the last bead the series lands what earlier beads committed. Its pull request
  lists the skipped bead as "handed to the owner, not built" and quotes the question and the branch
  under **Handed to the owner**. When the last bead was the skipped one, the landing is recorded on
  the builder of the last bead that committed, and the publication reviewer reads that builder's
  summary. The skipped attempt is never stamped with another bead's commit. A builder's summary
  comes only from its own bead's events.
- **Nothing built.** If no bead committed anything, the thread stalls (not `merged`, which reads as
  success in the job API and is pruned after the retention period). The reason names each skipped
  bead and its question. The thread's bead counter is past the plan, so a reply or a retry plans a
  new series, as for any stalled finished plan.
- **Restart safety.** A restart that finds the bead recorded as `needs-owner` resumes the hand-off
  from the store. It never imports, verifies or commits that bead again.
- **Elsewhere the question is surfaced, and the note dropped.** Direct single-session tasks, goal
  iterations, team pieces and publication repairs have no bead to hand off, and their prompts do
  not offer the note. If a worker writes one anyway, the gate (or a goal iteration's import)
  removes it before the commit. The question is posted on the thread as a controller message
  (`fleet.say`), and if the run is not published (no change, refused, failed verification) it is
  appended to the reason after "the agent asked the owner:". Otherwise the run is judged as if the
  note were never written, so a note alone is no change. The question is kept in memory only: a
  restart imports the candidate again and reads it again.

## Who may start work: trusted labelers

> **Retired 2026-12-12.** The owner retired the forge `agent` issue label:
> Vapula no longer turns labelled issues into work, and the trusted-labeler
> settings are not read. Work comes only from beads in a repository's
> enrolled Beads database. This section records the old Python scanner's
> design.

Issue text is untrusted input to the worker. The title and body go into the
prompt verbatim, and the worker has a shell, so whoever turns an issue into
work is in effect choosing the instructions that shell runs. Write access to a
tracked repository is not enough on its own: other bots and
collaborators can label issues too.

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
  human labeler** unless `fleet.org_owners` names one login as its owner
  (then that login counts as the owner, with no lookup, for labels and owner
  decisions alike); otherwise only users listed below can start work there;
- `fleet.trusted_labelers` in `settings.json`, for every repository;
- `fleet.repo_trusted_labelers` in `settings.json`, an object keyed
  `"owner/repo"` (matched without case) whose value is a list of logins
  trusted on that repository only. Both lists can only add users; nothing
  removes the owner or the bot. Each list is validated like the other: at most
  50 Gitea logins, and at most 100 repositories, or the settings file is
  refused at the offending field.

Both lists live only in the host's settings file. A repository's `.fleet.json` cannot add
labelers: anyone who can push to its default branch could otherwise add
themselves and start workers. A `.fleet.json` that still sets
`trusted_labelers` is ignored; the scan logs
`<repo>: .fleet.json trusted_labelers is ignored; set it as fleet.repo_trusted_labelers in ... settings.json instead`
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
it, and there is no sweep that re-checks them.

The shared beads server is a second way in, and this check does not cover it.
`intake_repo_beads` and `queue_repo_bead` claim ready beads from an enrolled
repository's database on the beads server and run them with the bead's title
and description as the task. There is no Gitea label and no labeler check on
that path. Its trust boundary is who can write that beads database: anyone who
can create or edit a bead there can start a worker on that repository.

### Owner approvals: questions from workstation sessions (vap-zm2c)

A third kind of item waits on the owner in the Inbox, beside the two above. It is neither a
`needs-owner` bead (a fleet worker's question, stored on the bead, answered in its thread) nor a
`plan:pending` bead ("Waiting for approval" on the Projects page). It comes from an agent session
on the owner's own machine, of any provider, that would otherwise stop and ask in chat.

- **Asking.** The session queues a batch of questions through the coordination API
  ([coordination-api.md](../controller/docs/coordination-api.md), "Owner approvals"): a title,
  paragraphs, options with at most one recommended, PNG screenshots, and a flag for things the
  owner must try himself. It then carries on with other work.
- **Answering.** `GET /api/inbox` returns the batches under `approvals`, and the Inbox shows them
  above the thread list, grouped by repository and session. Each option is a button that saves at
  once (`POST /api/approvals/items/{id}/answer`); a note can be saved with or without an option.
  The owner can change an answer until the agent records what it did with it.
- **Telling the agent.** Once every question in a batch is answered, the asking session is due a
  notice 60 seconds after the owner's last change, so one sitting produces one notice. The notice
  is mail that only says the batch is answered. The answers themselves are read through the API,
  because every client shows mail as untrusted text from another agent, and what the owner chose
  is his instruction. A later change to an answer makes the batch due again.
- **Storage.** `approval_batches`, `approval_items` and `approval_images` in the controller
  database (`controller/vapula/approvals.py`). Nothing expires; an agent withdraws a batch it no
  longer needs.

### Edits after the label: the snapshot

The label check says who accepted the issue, not who wrote it last, and anyone
with write access can edit an issue's title or body. So the fleet works the
text the trusted label approved, not the issue as it reads at launch.

How Gitea 1.27 behaves (checked on a live instance):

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

## Goal jobs

A goal job (vap-ec0r.9; API in [controller/docs/job-api.md](../controller/docs/job-api.md#goal-jobs))
is an instruction plus a measurable stop condition: a `stop_command` that exits 0, or a
`metric_command` whose last numeric output line reaches a `target` in a `direction`. Vapula runs
one worker iteration after another on one branch until the condition holds or a cap is reached,
then opens one pull request listing every iteration.

**Shape.** A goal job is a direct thread with a `goal_json` column; the iteration number is
`threads.bead_seq` and each iteration has one row in `goal_iterations` (thread, series, seq).
Iterations land in the controller's thread repository, the one beaded chats use, so Stop,
Release, Hand off and the publish path work unchanged.

**Baseline.** Before iteration 1 the engine runs the goal's check once on the thread
repository's head (the base) and stores it as iteration 0, outcome `baseline`, with that head's
sha. It is not an iteration: no cap but the wall clock counts it, and its row's creation starts
the wall clock, so the check's time counts. Iteration 1's prompt carries it (the best metric
starts there and its output is the last check's) and the pull request table shows it as
`0 (baseline)`, so a metric goal's improvement is visible. When the baseline already meets the
goal, the job ends at once with no worker and no pull request: state `merged` (Vapula's only
successful end state), `goal_outcome`
`already met`, and a thread message saying so. The job API and MCP report no branch for
it, because nothing was ever pushed. The check only reads the base, so a restart that
forgets a running baseline check simply runs it again; the row keeps its first creation time.
Series that started before baselines existed go on without one.

**Iteration context.** Each iteration is a fresh worker on the latest committed iteration. Its
prompt carries a controller-written log (each earlier iteration's outcome, commit, check result
and metric, the best metric so far), the last 2,000 characters of the last check's output, and
the owner's messages. No worker conversation is carried, so tokens per iteration stay bounded and
a restart rebuilds the prompt from the store.

**A failing check does not block a commit.** The check is the goal, not a gate. An iteration that
passes the project's `verify_command` is committed and pushed to the job's branch even when the
check fails; the next iteration is told what the check printed. A metric that got worse is still
committed and flagged, unless the goal says `keep: "best"`. An iteration that fails verification
or changes nothing is not committed but counts; three such in a row end the loop as stuck.

**`keep: "best"`** (vap-9es5; default `"all"`, the behavior above). For a metric goal, an
iteration whose metric is worse than the best so far (the baseline counts), or that printed no
metric once one was measured, is discarded instead of committed. The decision is made after
verification and the check, before the commit, so nothing needs resetting: the candidate is
never committed or pushed and the thread repository stays at the last kept commit, where the
next iteration starts. The iteration is recorded with outcome `discarded`, its check result and
metric, and shown as such in the prompt log and the pull request table. It counts as an
iteration and, like an uncommitted one, toward stuck. An equal metric is kept. The check
result, with the decision and the attempt id, is saved before acting on it, so a restart repeats
the decision without checking again. Stop goals have no metric to compare and keep every
iteration whatever `keep` says. Rebasing the pull request onto the best iteration afterwards was
the alternative; it would rewrite commits already pushed to the job's branch.

**The check runs isolated.** The stop or metric command comes from the submitter but runs against
code the worker wrote, so it runs like `verify_command`: `fleet.isolation.verify`, a fresh
network-less snapshot of the frozen candidate, never on the controller host, with the check
timeout and the 4 MiB output cap.

**"Goal met" is the candidate's own word.** The check runs the candidate's files, including any
benchmark, test or script the command names, and the iterations may have edited those files. A
loop can therefore "meet" a goal by changing the measurement instead of the code. The pull
request says so when the iterations changed a path the check command names. Automatic merge requires
green CI, approval of the pull request head in publication review, and `git_authority.merge: "agent"`
in the repository's default-branch `.fleet.json`. The owner can review the measurement and the
iterations in the pull request.

**Caps are hard.** Before each launch the engine checks the iteration count, the wall clock (from
the baseline check's start, including usage-gate waits) and the tokens charged. Each frontier
grant is held to the tokens and time left, so the broker refuses requests past them. A goal
sets no token limit unless its submitter gives `token_budget`; then only time bounds the grant
and there is no review reserve. A worker
still running when the wall clock runs out is stopped and not committed; verification and the
check get at most the time left, and none starts once it is spent; that includes the baseline
check, so a baseline whose verifier keeps erroring ends the job as not met at the wall clock. An iteration is charged the
input plus output tokens the broker reports at revoke, or its whole grant when there is no report
(a failed launch included).

**Review spend is goal spend.** The publication reviewer and its one repair run on the builder's
provider after the loop ends, and on a frontier provider they are charged to the same budget
(vap-me3k): their grant is what is left, and they are charged as an iteration is. So that a
review is not starved, the iterations leave a review reserve: 150,000 tokens (about one
read-only frontier review), held to a quarter of
budgets under 600,000. Each iteration's grant excludes the reserve, and the loop ends once less
than the 20,000-token floor plus the reserve is left. When less than the reserve is left at
publication (a whole-grant charge or overspend took it), no reviewer starts: the pull request
carries a "Fresh-context review" section saying it was skipped and why, and the owner reviews it
before merging. The same section replaces a stall when a reviewer ended unfinished and left less
than the reserve, since
a Retry would only start another reviewer the budget cannot pay for. A repair the budget cannot
pay for is skipped the same way and the section shows the reviewer's verdict with "Repair:
skipped". When a repair changed the commit and the re-review cannot be paid for, the section
keeps the first round's verdict and findings for the commit it reviewed and says the re-review
was skipped. The "charged" figure in the pull request's goal section
is the loop's, written before the review. Local workers (iterations, reviewer, repair) have no
broker grant and report no spend, so they are charged 0: a local model costs the subscription
nothing, and the iteration and wall-clock caps still bound a local loop.

**Usage gate.** A goal job's `past_gate` is fixed at `off`, so no iteration runs a subscription
past the usage threshold. A gate pause waits in `usage-wait` and resumes the same iteration,
which is not counted twice.

**Restart.** Iteration rows are upserted and the number lives in `bead_seq`, so a restart never
adds an iteration. A check result is saved beside the thread repository before its commit; after
a restart or an owner Retry the iteration is recorded from that file, never checked or committed
again. A Retry after the worker finished publishes that iteration instead of running it again,
and a Retry after the loop ended only finishes publishing it.

**Upgrades.** Goal jobs add columns and a table. Drain goal jobs (let them finish, or Stop them)
before deploying an older Vapula: an older engine does not know `goal_json` and would run a
goal job as a plain direct chat, one worker with no stop condition, and could merge its pull
request.

## What the agents may do

Agents do not merge and do not push to any shared branch. The controller pushes
their verified candidates and opens pull requests. It merges the bot's own green
pull requests into the repository's integration branch (`integration`, or
`.fleet.json` `integration_branch`), because merging is what closes the bead
and unblocks the work that depends on it. Nothing reaches the default branch
until the owner merges the review pull request from the integration branch.

"Tests are green" is not evidence that the work is right: an agent can pass a
suite by skipping the tests the issue asked for, or by rewriting them. That is
why the controller, not the candidate, decides the verify command, why
candidates get a fresh-context review before publication, and why the default
branch stays a human decision.

## Related

- [runbook.md](runbook.md) — operating the running install: services, commands
  and checks.
- [beads.md](beads.md) — the Beads queue and the shared server.
- [controller/README.md](../controller/README.md) — installation.
