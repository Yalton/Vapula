# Pages and outcome posts

vapulad can tell the owner what the fleet did without anyone having to remember to report it (vap-yk2y.3). It sends two kinds of signal:

- **Pages** go to the owner's phone only when the owner is really needed: agents have tried and cannot go on, and only the owner can act or decide (vap-i6ch). The last sentence of every page says what only the owner can do. A page goes out for:
  - a reviewer that still asks for changes after every repair round (`review_changes_requested`). Only the owner decides whether to merge it as it is, close it, or say what to change;
  - an owner alert vapulad raises outside a job:
    - its state disk over 92% full (the alert itself appears at 80%; only 92% pages);
    - a provider an agent uses whose sign-in ran out (the broker reports it `needs-login`). This page goes out once per sign-out. Its link opens Settings on the Providers tab (`/settings?tab=providers`), where the provider is signed in again. vapulad checks every 2 minutes. Once the provider is signed in again, a later sign-out pages again. A restart forgets what was sent, so only the dedup window holds a repeat back then. A provider no agent uses does not page. For a provider with no Sign in again button yet, the page names who helps instead: `signals.sign_in_helper` in config.json.

  Everything else goes to an agent, not the owner's phone. That covers every other job that ends needing the owner, such as failing tests or checks, a review that could not finish, the forge or the model server being down, and a priority-0 or priority-1 bead whose job failed. vapulad files a bead for an agent about it in Vapula's fault database (config.json `canary.fault_database`), labelled `agent-fault` and `agent-fault:<phase>`. There is one bead per pull request or job, and one per cause outside the job (any `*_exhausted` phase, or `env_blocked`), whatever the repository. A repeat while the bead is open adds a note to it. Two kinds of phase neither page nor file a bead: the quiet phases (by default `stopped`, the operator's own stop), and `pr_closed`, a pull request someone closed.

  A job whose every provider is out of usage or signed out does not end: it waits in the queue and starts by itself once a provider is back. Its queue reason says why it waits. When the reason is a sign-in, the sign-in page is the only page.

  A page is written for the phone. It says what happened, what that means for the work and what only the owner can do, in that order, as three whole sentences. It carries no bead or job ids, no phase codes and no raw error text; the job and the feed post keep those. Only the job's title is shortened, at a word. The page links the pull request, or else the job's page when `VAPULA_PUBLIC_URL` is set.
- **Posts** go to the outcome feed, one per outcome worth reporting:
  - a pull request opened;
  - a pull request merged;
  - a job that failed;
  - a job handed to the owner.

  Retries, holds, jobs that changed nothing and progress are never posted.

Both are off until configured. A signal that fails to send is logged (`notify: page not sent: ...`) and never changes a job's result. Log lines name the service and the HTTP status only, never a URL or a token.

## Limits

Every page and post is recorded in the database (`vap_notices`, kept a week) before it is sent. A restart, or a job that ends the same way twice, therefore never sends it again.

- **Dedup.** The same page is not sent again within `dedup_hours` (default 12). An owner alert is "the same" while its condition is, however its numbers change. For a job, "the same page" means the same work item and phase.
- **Hourly limit.** At most `max_per_hour` pages (default 6) go out in any hour. Pages over the limit are held back and counted, and the next page sent says how many were held back. Everything is still in the Vapula Inbox.
- **Posts** are sent once per outcome. A pull request is posted once when it is opened and once when it is merged. Posts have no hourly limit.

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
  "sign_in_helper": "your agent session"
}
```

- `sign_in_helper` names who helps the owner sign a provider in again when it has no Sign in again button yet. The sign-in page then ends "There is no button for Gemini yet. Ask <sign_in_helper> to help you sign in." Unset, it says "your agent session".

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
