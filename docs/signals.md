# Pages and outcome posts

vapulad can tell the owner what the fleet did without anyone having to remember to report it (vap-yk2y.3). It sends two kinds of signal:

- **Pages** go to the owner's phone only when the owner is really needed (vap-i6ch). The last sentence of every page says what only the owner can do. No job end pages. A page goes out only for an owner alert vapulad raises outside a job:
  - a provider an agent uses whose sign-in ran out (the broker reports it `needs-login`). This page goes out once per sign-out. Its link opens Settings on the Providers tab (`/settings?tab=providers`), where the provider is signed in again. vapulad checks every 2 minutes. Once the provider is signed in again, a later sign-out pages again. A restart forgets what was sent, so only the dedup window holds a repeat back then. A provider no agent uses does not page. For a provider with no Sign in again button yet, the page tells the owner to ask `signals.owner_helper` for help;
  - its state disk 97% full or more, because a full disk can stop the agents that should free it. This page goes out once, and again only after the disk has dropped below 92%. It tells the owner to ask `signals.owner_helper` to free space. At 92% an agent gets a bead to free space instead (the alert itself appears in the Inbox at 80%);
  - a fault bead (label `agent-fault` or `canary-fault`) that is still open and unclaimed 3 hours after it was filed. A claimed bead counts as unclaimed again once it has gone 12 hours without an update; a closed or deferred bead never pages. Notifications are held per cause, not per bead: a cause the owner was already told about within the dedup window (`pager.dedup_hours`, default 12) is not told again however its beads come due — one reviewer refusal that stalls two pull requests is one trouble on the phone — while causes newly due in one check share one page, and these pages go out at most once an hour. Once the notice window has passed with a trouble still waiting, it pages again. The page reads "Vapula: a problem is waiting", one plain line per bead (what failed, in which project — never a pull request number or the job's words), after a review that could not finish one more sentence saying what that means ("The pull request cannot be merged until the review succeeds."), then "No agent has picked it up for 3 hours." and "Ask `signals.owner_helper` to look at it." Its link opens the pull request, or when none does a job page, that the beads' fault data sections name — the small block of addresses Vapula itself writes at the head of a bead's description, and all the watch reads: a line in a canary's error output shaped like an address is no link. Only an address on Vapula's own forge or web site (`forge_url`, `public_url`) is trusted as the owner's click target. A batch too long for the pager lists as many faults as fit and sums the rest in one sentence, so those last two sentences always arrive. vapulad checks every 10 minutes. Picking these beads up is the coordinator's job; `bin/vapula-faults-waiting` tells it whether any are waiting;
  - a fault that could not be filed as a bead (for example because the beads server is down). The page reads "Vapula: a problem needs a look", the same plain line, after a review that could not finish the same sentence about the merge being blocked until the review succeeds, "Vapula could not hand it to an agent, so no one is looking at it yet." and "Ask `signals.owner_helper` to look at it."; its link opens the pull request, or the job's page when the trouble has no pull request. Its pages are deduplicated by cause, not by bead title: several failures with one cause — two pull requests one reviewer refusal stopped, say — page once across any project. A review that could not finish is one cause per its stable category — every provider refused (with the provider it last ended on), Vapula's own machinery stopping the review, or no usable verdict left — so two categories never hold each other back;
  - the test page, when `test_on_start` is set. It says it is a test and that nothing needs doing.

  Everything else goes to an agent, not the owner's phone. That covers every job that ends needing the owner and a priority-0 or priority-1 bead whose job failed, such as failing tests or checks, a review that could not finish, a reviewer who still asks for changes after every repair round, or the forge or the model server being down. vapulad files a bead for an agent about it in Vapula's fault database (config.json `canary.fault_database`), labelled `agent-fault` and `agent-fault:<phase>`. There is one bead per pull request or job, and one per cause outside the job (any `*_exhausted` phase, or `env_blocked`), whatever the repository. A repeat while the bead is open adds a note to it. A review that could not finish also carries its stable cause — every provider refused and the provider it last ended on, Vapula's own machinery, or no usable verdict left — in its fault data section, so one trouble outside can be told as one however many repositories and pull requests it stops. vapulad also watches the head of the default branch of every repository listed on the Fleet limits tab, through the forge, every 10 minutes: when a required check fails or errors there it files a `default_branch_red` bead with the failing checks, the head commit and their run links, which pages only through the waiting-fault page above. Contexts listed in `signals.not_required_contexts` (for example `deploy/*`) never make a branch red, and a head with a required check still pending is neither red nor green. A new red head adds a note to the open bead; a head where every required check has run and none fails adds "green again at `<sha>`" to it, and the bead stays open for whoever fixed the branch to close. When the repository, its head or its checks cannot be read three passes in a row (30 minutes), one `default_branch_unread` bead is filed for that repository; a good read resets the count. With a repair agent set there, a branch that stays red also gets one repair job (below). The bead for a reviewer who still asks for changes carries the open review points, for a fresh session on another provider where possible. Every bead tells the agent to claim it first and, when only the owner can decide, to tell whoever dispatched it; only when no one did does the agent ask the owner in the Vapula Inbox (`ask_owner`). New Inbox questions do not page. Two kinds of phase neither page nor file a bead: the quiet phases (by default `stopped`, the operator's own stop), and `pr_closed`, a pull request someone closed.

  A job that ends blocked (it made no commit and opened no pull request) goes first to whoever can act on it, and the owner's Inbox shows it only when no one else can (vap-wulp). vapulad decides who from the job's report, in this order:
  - A stop that asks for an approval or the owner's decision stays with the owner, whoever sent the job. A report counts as missing a token or a host only when it says so plainly (a missing token, a 401, a host it cannot reach); one that only mentions a token or a host stays with the owner.
  - A job another program sent through the job API with a scoped API client (shown "via <client>" on the job) goes back to that program. It reads the job's state and reason through the API (`job_status`, `GET /api/v1/jobs`) as before, and when its `api_clients` entry holds a standing mailbox, vapulad also mails the first one it holds about the stop, once per end of a run. A client that acts as the owner (`owner: true`), or one no longer configured, is not sent anything: its jobs stay with the owner.
  - A job missing a token or login, or access to a host or repository (a refusal before the worker started always counts as missing access), goes to an agent as an `agent-fault` bead titled "In <repo>, <job> is missing <what>", the same path and dedup as other faults. The bead names what is missing and asks the agent to provide it, or to ask the owner in the Inbox when only the owner can grant it.
  - Anything else stays with the owner.

  The job's thread records where its stop went (the `vap_thread_stop_routes` table) only once the hand-off worked, and the Inbox leaves out a routed thread while it is still in the state it was routed at; a later end that is the owner's clears the record. A bead that could not be filed, for one because no `canary.fault_database` is set, leaves the job in the Inbox, whose entry starts "Vapula could not hand this to an agent, so no one else is on it" and names what is missing; it does not page, since the Inbox already shows it. With no fault filer at all the job is simply the owner's, as before. The job page says in plain words where the stop went after "No action needed." ("The job lacks a token or login, and a helper agent will try to supply it", "<client>, the program that sent this job, has the outcome and handles it"), with the job's report behind a closed section and no request to act.

  A job whose every provider is out of usage or signed out does not end: it waits in the queue and starts by itself once a provider is back. Its queue reason says why it waits. When the reason is a sign-in, the sign-in page is the only page.

  A page is written for the phone. It says what happened, what that means for the work and what only the owner can do, in that order, as three whole sentences. It carries no ids, codes or raw error text. A sentence is never cut off: a page too long for the pager ends at its last whole line — or, when no whole line fits, at its last whole sentence — and says so with "…". A first sentence longer than the whole page is replaced by a short complete one rather than cut off.
- **Posts** go to the outcome feed, one per outcome worth reporting:
  - a pull request opened;
  - a pull request merged;
  - a job that failed;
  - a job handed to the owner.

  Retries, holds, jobs that changed nothing and progress are never posted.

  A post about a job that failed or was handed to the owner leads with the owner's plain summary (vap-xw46). The summary starts with a cue, "Needs you:" or, for a job that needs nothing from the owner, "For your information:". After the cue come one or two short sentences: what happened, and what the owner should do, named with the job page's own controls (Retry, Stop, Delete, or a reply). A summary of a job that needs the owner never says there is nothing to do. When the agent changed nothing and says no change is needed, the summary says Vapula stopped the job for the owner to check, so a Blocked job never reads as finished. It carries no ids, hashes, commands, file names or process numbers, and the raw detail stays in the post's body. The fleet's own model server (`VAPULA_MODEL_BASE_URL`, never a paid provider) drafts it, and code checks every draft against those rules. A draft that breaks a rule, or one not ready within 10 seconds, is replaced by a fixed sentence for that kind of stop. The fixed sentence is chosen from the job's state and phase. When a job changed nothing, it is also chosen from the report: a report that says the agent was blocked gives a sentence naming what was missing (an approval, a token or login, or access to a host or repository), not one saying no change was needed. The Inbox and the job page lead with the same summary, and the job page keeps the full report behind a closed Details section. A job waiting for provider usage starts again by itself, so it does not appear in the owner's Inbox.

Both are off until configured. A signal that fails to send is logged (`notify: page not sent: ...`) and never changes a job's result. Log lines name the service and the HTTP status only, never a URL or a token.

## Limits

Every page and post is recorded in the database (`vap_notices`, kept a week) before it is sent. A restart, or a job that ends the same way twice, therefore never sends it again.

- **Dedup.** The same page is not sent again within `dedup_hours` (default 12). An owner alert is "the same" while its condition is, however its numbers change. For a job, "the same page" means the same work item and phase.
- **Hourly limit.** At most `max_per_hour` pages (default 6) go out in any hour. Pages over the limit are held back and counted, and the next page sent says how many were held back. Everything is still in the Vapula Inbox.
- **Posts** are sent once per outcome. A pull request is posted once when it is opened and once when it is merged. Posts have no hourly limit.
- **Length.** ntfy turns a message longer than 4000 bytes into an attachment, so vapulad cuts one back to its last whole line before the limit — or, when no whole line fits, to its last whole sentence — and marks the cut with "…". A first sentence too long for the page is replaced by a short complete one. No sentence is ever cut off.

## Configuration

The settings go in `~/.config/vapula/config.json` on the vapulad host. vapulad reads them when it starts, so restart it after a change (`systemctl --user restart vapula`):

```json
"signals": {
  "pager": {
    "kind": "ntfy",
    "url": "https://NTFY-HOST/TOPIC",
    "token_file": "/home/USER/.config/vapula/ntfy-token",
    "priority": "high",
    "max_per_hour": 6,
    "dedup_hours": 12,
    "quiet_phases": ["stopped"]
  },
  "feed": {
    "kind": "agora",
    "url": "http://AGORA-HOST:PORT",
    "token_file": "/home/USER/.config/vapula/agora-token"
  },
  "test_on_start": false,
  "owner_helper": "your agent session",
  "not_required_contexts": ["deploy/*"],
  "watch_mailboxes": { "agent-supervisor": 1.5 }
}
```

- `owner_helper` names who the owner asks for help with what a page says to do: signing in a provider that has no button yet, or freeing disk space ("Ask <owner_helper> to free space."). Unset, pages say "your agent session".

- **Repair a red main branch in these repositories** (the Fleet limits tab, saved in `settings.json` as `fleet.watch_default_branch`) lists the repositories whose default-branch head vapulad watches for failing checks, one `owner/name` (or `github.com/owner/repo`) per line, read every 10 minutes, so a save needs no restart. A save refuses a repository vapulad cannot read. An empty list, the default, is off. A head where a required check fails or errors files an `agent-fault:default_branch_red` bead with the failing checks, the head commit and their run links; a new red head adds a note, and a head where every required check has run and none fails adds "green again at `<sha>`" for whoever fixed it to close the bead (a head with a required check still pending is neither). `signals.not_required_contexts` lists check contexts that never make a branch red: an exact name or a pattern whose `*` matches any run of characters (`deploy/*`).
- **Agent that repairs it** (same tab, `fleet.repair_contact`) repairs a watched branch that stays red; a save refuses an archived agent or one that takes no direct jobs. Unset, no repair starts. With it set, a head that has been red for `signals.repair_after_minutes` (default 20, so that an ordinary fix comes first) starts one direct job in that repository, under the normal limits, and Vapula claims the red branch's bead for it. The job's instruction carries the failing lines of the check logs, read and cut as for a pull request's CI repair, because the job cannot open the run links. No job starts while a pull request into the default branch is open (dependency bots' `renovate/` and `dependabot/` branches do not count), or while someone else holds the bead. A listed repository is repaired whether it is public or private: naming it is the permission. One repair job runs at a time over all repositories, at most four start in 24 hours, and none starts while the repository has an unfinished job. Every red branch that gets no job is logged with the reason. There is one job per red spell: a repair that fails or leaves the branch red is not tried again until the branch has been green. A repair that ends without a pull request (nothing to change, a runner or network fault, a failure) files no bead of its own: Vapula puts the job's answer on the red branch's bead, with addresses and credentials removed, releases its claim and labels the bead `fleet:held`, so intake leaves it alone and it waits for someone like any unclaimed fault. A job that left a pull request, also one that failed review or its checks, keeps the claim. When the branch is green again Vapula closes the bead, if nobody else claimed it. Whether the repair merges by itself follows the repository's `.fleet.json` `git_authority`. In a repository with an `integration_branch` the repair's pull request goes there, as every job's does, so the default branch stays red until that branch is promoted. A private repository that is mirrored to a public one counts as private here; leave it out of the list if its merges must wait for you.

- `watch_mailboxes` maps a standing mailbox (one an `api_clients` entry holds) to the hours it may go unread. Set it for a mailbox whose holder reads it on a schedule: for an hourly check, 1.5 files after one missed run, and 2 only after two. A run that reads the mailbox and then fails still counts as a read. vapulad checks every 10 minutes. A mailbox silent past its limit files one `agent-fault:mailbox_unread` bead for an agent other than the holder, and the next read adds "Read again at `<time>`" to it; whoever fixes the schedule closes it. The bead pages only through the waiting-fault page above. Only the holder's `inbox` call on `POST /mail-mcp` counts as a read. The last read is stored, so a restart does not reset the clock; a mailbox never read counts from the first check. After vapulad has been down for longer than the limit, the first check files a bead even though the holder may only have been unable to reach it; the next read notes that. Nothing is watched unless it is listed. If vapulad itself is down, nothing here notices.

- `pager.url` is the full ntfy topic URL. The owner's phone must be subscribed to that topic, or the page is delivered and never rings. `token_file` is optional; an open topic needs none.
- `feed.url` is the Agora server's base URL. vapulad posts to `/api/posts` with the bearer token in `token_file`. Create the account once on the Agora host with `agora account add vapula --name Vapula --json`. It prints the token once: write it to the token file (mode 0600) and nowhere else.
- Token files hold the token alone. vapulad reads them only at start, and a missing file stops vapulad from starting the signals, with the reason logged (`vapulad: signals off: ...`).
- A post's tag is `order-<slug>` for a bead labelled `order:<slug>`. Otherwise it is `broken` when Vapula's own tooling kept the job from running, and `job` for anything else.

### Seeing it work

To check a new set-up, set `"test_on_start": true` and restart vapulad. It sends one test page and one test post, tagged `test`. It sends them at most once a day, however often vapulad restarts. Then set the flag back to `false` (or remove it) and restart again.

Check the post with `GET <feed url>/api/posts?account=vapula&limit=1`, and check the page on the phone.

## Another provider

The pager and the feed are interfaces in `go/internal/notify`: `Pager` (`Page(ctx, Page) error`) and `Feed` (`Post(ctx, Post) error`). To add a provider:

1. Write its client in `go/internal/adapters`.
2. Add a small type that implements the interface.
3. Add a `kind` name to the switch in `notify.New`.

The rules for what is sent, and the dedup and hourly limits, stay in `notify.Signals` and apply to every provider.
