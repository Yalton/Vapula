# Vapula job API

Fleet Messenger takes coding jobs from other services over HTTP and reports back when they finish. A job is an ordinary direct thread. It shows in the Messenger UI under its contact, marked "via <client>", and the owner can steer or retry it like any other thread.

Code: `messenger/server.py` (routes), `messenger/jobs.py` (the job body), `messenger/callbacks.py` (signed delivery), `messenger/apitoken.py` (tokens). Tests: `test_messenger_jobapi.py`, `test_messenger_callbacks.py`.

## Clients and tokens

Each client is an entry in `~/.config/agent-fleet/messenger.json` under `api_clients`:

```json
{
  "public_url": "http://devhost:8800",
  "api_clients": [
    {
      "name": "ancilla",
      "token_sha256": "<sha256 hex of the bearer token>",
      "callback_secret": "<64 hex chars>",
      "contacts": ["local", "claude"],
      "repos": ["yalt/*", "fleet/agent-integration-lab"],
      "may_create_repo": false,
      "callback_hosts": ["ancilla.lan", "hooks.lan:9000"],
      "max_open_jobs": 10
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `name` | 1-40 of `a-z`, `0-9`, `-`. Shown on the thread in the UI. |
| `token_sha256` | SHA-256 of the bearer token. The token itself is never stored. |
| `callback_secret` | HMAC key for callbacks. Stored as-is because Messenger signs with it, so the file stays 0600. A client without one cannot name a `callback_url`. |
| `contacts` | Agent ids the client may submit to, from `~/.config/agent-fleet/fleet-settings.json` (the Settings page shows each agent; its id is fixed when the agent is created). Any other id reads as 404. Messenger refuses to start when a client names an id the settings do not have. |
| `repos` | `owner/name` globs (`fnmatch`, case-sensitive) the client may work in. |
| `may_create_repo` | Whether `new_repo: true` is allowed. Default false. |
| `callback_hosts` | Required for callbacks. A callback URL's host must be one of these: either a bare `host` (any port) or `host:port`. When empty, the client cannot use `callback_url`; this allowlist is the SSRF control. |
| `max_open_jobs` | Optional positive integer, default 10. How many of the client's jobs may be not done (any state but `merged`, `stalled` or `failed`) at once. A POST past the cap gets 429. This bounds what a leaked or looping token can queue. |
| `public_url` | Top-level and optional. The Messenger address used to build each job's `url`. Without it, `url` is a relative path. |

Mint, rotate and revoke tokens with the CLI. Run it on the controller host from the controller directory:

```bash
cd ~/agent-fleet/controller
# new client: needs --contact and --repo (or --may-create-repo)
python3 -m messenger.apitoken ancilla --contact local --contact claude \
    --repo 'yalt/*' --callback-host ancilla.lan
# change the open-job cap (kept across rotations like the other scopes)
python3 -m messenger.apitoken ancilla --max-open-jobs 20
# rotate the token (scopes are kept unless you pass new ones)
python3 -m messenger.apitoken ancilla
# rotate the callback secret as well
python3 -m messenger.apitoken ancilla --rotate-secret
# remove the client
python3 -m messenger.apitoken ancilla --revoke
systemctl --user restart fleet-messenger.service   # config is read at startup
```

The CLI prints the token once, and also the callback secret when it mints one, which happens on the client's first mint or with `--rotate-secret`. It refuses, and changes nothing, when the result would not load. Tokens look like `vap_<43 url-safe chars>`.

## Authentication

Send `Authorization: Bearer <token>` on every request.

- The bearer token works only on `/api/v1/` routes. The browser routes (`/api/contacts`, `/api/threads/...`) ignore it and still require the owner's session cookie. `/api/v1/` in turn ignores the cookie.
- Bearer requests skip the browser cross-site checks, because a browser never sends a bearer token on its own. POST bodies must still be `Content-Type: application/json`.
- Each token is compared in constant time against every client. Neither the token nor its hash is ever logged.
- A client sees and steers only its own jobs. Any other thread id, including the owner's threads, reads as 404.

Errors are JSON `{"error": "..."}`:

| Status | When |
| --- | --- |
| 401 | Token missing or wrong (with `WWW-Authenticate: Bearer`) |
| 403 | Repo outside `repos`, `new_repo` without `may_create_repo`, an agent that only works tickets, an archived agent, or the bot cannot write to the repo |
| 404 | Unknown route, a contact outside `contacts`, or a job that is not yours |
| 400 | Invalid body |
| 415 | POST without a JSON content type |
| 429 | POST /api/v1/jobs when the client already has `max_open_jobs` jobs that are not done, with `Retry-After: 60` |

## Routes

### POST /api/v1/jobs

```bash
curl -sS -X POST http://devhost:8800/api/v1/jobs \
  -H "Authorization: Bearer $VAPULA_TOKEN" -H 'Content-Type: application/json' \
  -d '{"contact": "local", "repo": "yalt/agent-integration-lab",
       "instruction": "Add a --version flag to the CLI",
       "client_ref": "ancilla-task-42",
       "callback_url": "https://ancilla.lan/hooks/vapula"}'
```

| Field | Required | Notes |
| --- | --- | --- |
| `contact` | yes | An agent id in the client's `contacts` that takes direct tasks and is not archived |
| `repo` | one of | `owner/name`, matching `repos`. The bot must be able to write to it. |
| `new_repo` | one of | `true` creates a repository under `new_repo_org`. Needs `may_create_repo`. |
| `instruction` | yes | 1-8000 characters |
| `client_ref` | no | Your own id, up to 200 printable characters. Resubmitting the same `client_ref` returns the existing job with 200 instead of 201, so a retried POST is safe. |
| `callback_url` | no | An http(s) URL with no credentials, inside `callback_hosts` |

Validation is the same as the owner's New task form. Scope checks run before the Gitea write check, so a client cannot use the API to probe repositories outside its scope.

For a long-running team job, submit `kind: "team"` with `repos` (one to five writable `owner/name` repositories), `instruction`, and optionally `team`. Set `epic_mode: true` to have the lead plan ordered epics, assign pieces within the current epic, review each epic, and run a whole-job final review. `standing_team_id` is an optional lowercase workspace name (up to 32 characters); jobs with the same name reuse the saved roster and receive a bounded snapshot of successful earlier job summaries. Jobs without a name share no team context. Existing jobs keep their original workflow.

```json
{"kind":"team","instruction":"Build the reporting suite","repos":["yalt/service","yalt/docs"],
 "epic_mode":true,"standing_team_id":"reporting","client_ref":"reporting-v1"}
```

The owner's New team job form starts with epic mode enabled and a `main` team workspace. The thread detail includes ordered epics, their state, scoped pieces, and reviews. The job API response includes the team and repositories; the browser thread route has the detailed graph.

The response is `201 Created` with the job body (below). A repeated `client_ref` gets `200 OK` instead.

When the client already has `max_open_jobs` jobs that are not done, the response is `429 Too Many Requests` with `Retry-After: 60` and nothing is created. Stalled jobs count as done, so they do not hold a slot. A stalled or merged job that gets a follow-up message is open again and counts toward the cap. However, the cap never refuses a follow-up message itself. Resending a `client_ref` the client already used still returns that job with 200, even at the cap. The `client_ref` lookup, the count, and the insert run in one database write transaction, so concurrent submissions cannot exceed the cap.

### GET /api/v1/jobs/{id}

```bash
curl -sS http://devhost:8800/api/v1/jobs/d-3f2a9c1b7e04 -H "Authorization: Bearer $VAPULA_TOKEN"
```

```json
{
  "id": "d-3f2a9c1b7e04",
  "state": "awaiting-ci",
  "reason": "",
  "held": false,
  "contact": "local",
  "repo": "yalt/agent-integration-lab",
  "repo_url": "https://gitea.example/yalt/agent-integration-lab",
  "pr_number": 12,
  "pr_url": "https://gitea.example/yalt/agent-integration-lab/pulls/12",
  "prs": [
    {"series": 0, "pr_number": 11, "pr_url": "https://gitea.example/yalt/agent-integration-lab/pulls/11", "state": "merged"},
    {"series": 1, "pr_number": 12, "pr_url": "https://gitea.example/yalt/agent-integration-lab/pulls/12", "state": "open"}
  ],
  "client_ref": "ancilla-task-42",
  "created_at": "2026-10-04T10:00:00+00:00",
  "updated_at": "2026-10-04T10:21:13+00:00",
  "done": false,
  "outcome": null,
  "url": "http://devhost:8800/?contact=local&thread=d-3f2a9c1b7e04"
}
```

`repo` is null until a `new_repo` job has created its repository. `url` opens the thread in the Messenger UI (after login).

Each run of a job is a series: the first is series 0, and every follow-up message or retry that needs a fresh branch starts the next one.

- `pr_number` and `pr_url` belong to the current series only. They go back to null when a follow-up starts and stay null until that series opens its own pull request. A series that stalls before opening one leaves them null.
- `prs` lists every pull request the job has opened, oldest series first, so earlier PRs stay linkable after a follow-up. Each entry has `series`, `pr_number`, `pr_url` (null if Gitea gave no link), and `state`:
  - `open`: not merged or closed yet, as far as Messenger knows.
  - `merged`: merged into the integration branch.
  - `closed`: closed unmerged, either on Gitea or because a retry replaced it with a new series. Messenger closes the replaced PR on Gitea on a best-effort basis.
- A job on a repository it created itself pushes straight to main and opens no pull requests, so its `prs` stays empty.

Jobs from before PR history was kept list only the PR they had at upgrade time.

### POST /api/v1/jobs/{id}/messages

Steers a job exactly as the owner's message box does. A running worker gets the message on the next engine tick. A finished or stalled job takes it as a follow-up and runs again.

```bash
curl -sS -X POST http://devhost:8800/api/v1/jobs/d-3f2a9c1b7e04/messages \
  -H "Authorization: Bearer $VAPULA_TOKEN" -H 'Content-Type: application/json' \
  -d '{"text": "Also document the flag in the README"}'
# 202 {"ok": true, "result": "delivered" | "queued"}
```

`text` must be 1-8000 characters.

### POST /api/v1/jobs/{id}/stop

Stops a job owned by this client. A team job first records a durable `stopping` state, quiesces workers, closes unmerged piece pull requests, and then becomes `stopped`. Repeating Stop is safe. If cleanup is temporarily unavailable, the route returns 503 while the controller retries it after restart. The response on success is the updated job body. The owner's thread view has the same Stop control.

## States

`state` is the engine's own thread state:

| state | done | outcome | Meaning |
| --- | --- | --- | --- |
| `queued` | false | null | Waiting to start. `held: true` means it is waiting for room, and `reason` says why: the frontier usage gate, an unknown usage window, the broker being down, the direct worker limit, or a previous worker still being cleaned up. A held job is not failed. It starts once there is room. |
| `planning` | false | null | A frontier planner is splitting the task into steps (local contacts) |
| `starting` | false | null | Launching a worker |
| `running` | false | null | The agent is working |
| `publishing` | false | null | Verifying, pushing, and opening or merging the PR |
| `awaiting-ci` | false | null | The PR is open and waiting for checks or the merge |
| `merged` | true | `merged` | Done. The work is on main. |
| `stalled` | true | `stalled` | Stopped and needs help. `reason` says why. A message or a retry from the UI starts it again, so `done` goes back to false. |
| `failed` | true | `failed` | Cannot run at all, for example because the contact no longer takes direct tasks or the repository was deleted |

Direct jobs and team jobs can enter `stopped` after Stop. Team jobs may temporarily show `stopping` while cleanup is retried; neither state accepts further work.

## Callbacks

When a job with a `callback_url` enters `merged` or `failed` (event `job.finished`) or `stalled` (event `job.stalled`), Messenger POSTs:

```json
{"event": "job.finished", "job": { ...the GET body, as of that change... }, "delivered_at": "2026-10-04T10:30:02+00:00"}
```

Headers:

| Header | Value |
| --- | --- |
| `X-Vapula-Event` | `job.finished` or `job.stalled` |
| `X-Vapula-Event-Id` | `<job id>.<n>`. Unique per state change and the same on every retry of that change. |
| `X-Vapula-Timestamp` | Unix seconds, as a string |
| `X-Vapula-Signature-256` | `sha256=<hex HMAC-SHA256(callback_secret, "<timestamp>.<raw body>")>` |

Delivery rules:

- Each state change produces one event. A job that stalls, is steered, and then merges sends `job.stalled` and then `job.finished`.
- Delivery is at least once: a crash during a POST repeats it. Drop repeats by `X-Vapula-Event-Id`.
- Any 2xx response counts as delivered. Anything else fails the attempt, including timeouts (10 s), connection errors, and 3xx (redirects are not followed). A failed attempt is retried after 30 s, 2 min and 10 min, then hourly. Messenger gives up a day after the change and raises a Messenger alert.
- Before each attempt, Messenger checks again that the client exists, still has a secret, and still allows the host. If any of these fails, delivery is given up at once with an alert.
- Delivery runs on its own loop and never delays the engine.

Verify the signature against the raw body bytes before parsing them. Reject old timestamps (for example, more than 5 minutes off) to block replays.

Python:

```python
import hashlib, hmac, time

def verify(secret: str, headers, body: bytes, max_skew=300) -> bool:
    ts = headers.get("X-Vapula-Timestamp", "")
    if not ts.isdigit() or abs(time.time() - int(ts)) > max_skew:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers.get("X-Vapula-Signature-256", ""))
```

Go:

```go
func verify(secret string, r *http.Request, body []byte) bool {
	ts := r.Header.Get("X-Vapula-Timestamp")
	sec, err := strconv.ParseInt(ts, 10, 64)
	if err != nil || math.Abs(float64(time.Now().Unix()-sec)) > 300 {
		return false
	}
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(ts + "."))
	mac.Write(body)
	expected := "sha256=" + hex.EncodeToString(mac.Sum(nil))
	return hmac.Equal([]byte(expected), []byte(r.Header.Get("X-Vapula-Signature-256")))
}
```

To watch deliveries on the controller: `sqlite3 ~/.local/state/fleet-messenger/messenger.db 'SELECT event_id, status, attempts, last_error FROM callbacks ORDER BY id DESC LIMIT 20'`.

## Deploying

1. Deploy as usual. On first start, the store adds the new thread columns and the `callbacks` and `pulls` tables, and copies each thread's current PR into `pulls`. No manual migration is needed.
2. Optionally set `public_url` in `messenger.json` so job links are absolute.
3. Mint a client with `python3 -m messenger.apitoken` (see above) and hand its token and callback secret to the client's operator.
4. Restart `fleet-messenger.service` after editing `messenger.json`. Agents, models, the direct worker limit, the usage threshold and the local endpoint (`local_endpoint`, the llama.cpp server) live in `fleet-settings.json` and change from the Settings page without a restart. `contacts` and `max_direct_workers` in `messenger.json` are read only once, to write the first `fleet-settings.json`, and are ignored after that. A settings file written before the second local engine is upgraded once when Messenger starts: its old endpoint is replaced by the default `local_endpoint` and agents on `nemotron-lightning:128k` move to `ornith-1.5-q4`, the default local model; a local agent on `nemotron-lightning:128k` in a newer file moves too. The `local-small` tier is retired: a settings file that still has `local_small_endpoint` or a `local-small` agent (Pip) is upgraded once with both removed and a warning, and `tier:local-small` tickets run on `local`.
