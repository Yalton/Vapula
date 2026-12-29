# Pages and outcome posts

vapulad can tell the owner what the fleet did without anyone having to remember to report it (vap-yk2y.3). It sends two kinds of signal:

- **Pages** go to the owner's phone, for severe problems only:
  - a job that ends needing the owner (`needs_owner`). Two kinds of phase are left out:
    - phases listed as quiet (by default `stopped`, the operator's own stop);
    - phases that are Vapula's own trouble rather than an owner decision. Today that is `review_failed`, a review that could not finish. vapulad files a bead for an agent about it in Vapula's fault database (config.json `canary.fault_database`), labelled `agent-fault` and `agent-fault:<phase>`, one bead per pull request; a repeat adds a note to it;
  - a priority-0 or priority-1 bead whose job failed;
  - an owner alert vapulad raises outside a job:
    - its state disk over 92% full (the alert itself appears at 80%; only 92% pages);
    - a provider whose sign-in ran out (the broker reports it `needs-login`). This page goes out once per sign-out, naming the agents whose jobs wait and the ones that switch to another provider. Its link opens Settings on the Providers tab (`/settings?tab=providers`), where the provider is signed in again. vapulad checks every 2 minutes. Once the provider is signed in again, a later sign-out pages again. A restart forgets what was sent, so only the dedup window holds a repeat back then.

  A page is written for the phone. It says what happened, what that means for the work and what to do, in that order, as three whole sentences. It carries no bead or job ids, no phase codes and no raw error text; the job and the feed post keep those. Only the job's title is shortened, at a word. The page links the pull request, or else the job's page when `VAPULA_PUBLIC_URL` is set.
- **Posts** go to the outcome feed, one per outcome worth reporting:
  - a pull request opened;
  - a pull request merged;
  - a job that failed;
  - a job handed to the owner.

  Retries, holds, jobs that changed nothing and progress are never posted.

Both are off until configured. A signal that fails to send is logged (`notify: page not sent: ...`) and never changes a job's result. Log lines name the service and the HTTP status only, never a URL or a token.

## Limits

Every page and post is recorded in the database (`vap_notices`, kept a week) before it is sent. A restart, or a job that ends the same way twice, therefore never sends it again.

- **Dedup.** The same page is not sent again within `dedup_hours` (default 12). An owner alert is "the same" while its condition is, however its numbers change. For a job, "the same page" means the same work item and phase. A cause outside the work hits every job at once: the forge, the model server, the credential broker or provider usage kept failing (any `*_exhausted` phase), or a credential or setting is missing (`credential_check`, `env_blocked`). That cause pages once per window, however many jobs it stops.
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
  "test_on_start": false
}
```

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
