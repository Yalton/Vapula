# Vapula job API

Vapula takes coding jobs from other services over HTTP and reports back when they finish. A job is an ordinary direct thread. It shows in the Vapula UI under its contact, marked "via <client>", and the owner can steer or retry it like any other thread.

The same API is also an MCP server at `POST /mcp`, so a Claude Code session on another machine can submit and follow jobs as tools. See [MCP server](#mcp-server).

Code: `vapula/server.py` (routes), `vapula/mcp.py` (the MCP endpoint), `vapula/jobs.py` (the job body), `vapula/callbacks.py` (signed delivery), `vapula/apitoken.py` (tokens). Tests: `test_vapula_jobapi.py`, `test_vapula_mcp.py`, `test_vapula_callbacks.py`.

## Clients and tokens

Each client is an entry in `~/.config/vapula/config.json` under `api_clients`:

```json
{
  "public_url": "http://devhost:8800",
  "api_clients": [
    {
      "name": "ancilla",
      "token_sha256": "<sha256 hex of the bearer token>",
      "callback_secret": "<64 hex chars>",
      "contacts": ["local", "claude"],
      "repos": ["example-owner/*", "fleet/agent-integration-lab"],
      "may_create_repo": false,
      "may_merge_review": false,
      "may_pass_usage_gate": false,
      "may_report_outcomes": false,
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
| `callback_secret` | HMAC key for callbacks. Stored as-is because Vapula signs with it, so the file stays 0600. A client without one cannot name a `callback_url`. |
| `contacts` | Agent ids the client may submit to, from `~/.config/agent-fleet/fleet-settings.json` (the Settings page shows each agent; its id is fixed when the agent is created). Any other id reads as 404. Vapula refuses to start when a client names an id the settings do not have. |
| `repos` | `owner/name` globs (`fnmatch`, case-sensitive) the client may work in. |
| `may_create_repo` | Whether `new_repo: true` is allowed. Default false. |
| `may_merge_review` | Whether a team job may set `merge_review: true`. Default false; `--may-merge-review` grants it. |
| `may_pass_usage_gate` | Whether a direct job may set `past_usage_gate: "on"` and run past the fleet usage gate. Default false; `--may-pass-usage-gate` grants it. `"off"` and `"inherit"` need no grant. |
| `may_report_outcomes` | Whether the client may report closed fleet pull requests for the track record (`/api/v1/track-record/pulls`), for any repository. Only the scanner's client should have it. Default false; `--may-report-outcomes` grants it, and deploy grants it to the client holding the scanner's token (`~/agent-fleet/vapula-token`, matched by hash, token not rotated) before restarting Vapula (`python3 -m vapula.apitoken --grant-scanner-outcomes <token-file>`). Reading the summary needs no grant. |
| `may_hand_off_projects` | Whether the client's MCP may start projects from a repository's epics and read their progress (`handoff_project`, `project_status`). Default false; `--grant-project-handoff NAME` grants it without rotating the token, `--may-hand-off-projects` sets it when minting. |
| `may_submit_goal_jobs` | Whether the client may submit `kind: "goal"` jobs (see Goal jobs below), loops that keep running iterations until a stop condition holds or a cap is reached. Default false; `--may-submit-goal-jobs` grants it. The owner's New task form needs no grant. |
| `callback_hosts` | Required for callbacks. A callback URL's host must be one of these: either a bare `host` (any port) or `host:port`. When empty, the client cannot use `callback_url`; this allowlist is the SSRF control. |
| `max_open_jobs` | Optional positive integer, default 10. How many of the client's jobs may be not done (any state but `merged`, `stalled` or `failed`) at once. A POST past the cap gets 429. This bounds what a leaked or looping token can queue. |
| `public_url` | Top-level and optional. Vapula address used to build each job's `url`. Without it, `url` is a relative path. Its origin is also the one browser origin `/mcp` accepts by default. |
| `mcp_origins` | Top-level and optional. Further browser origins (`scheme://host[:port]`) that `/mcp` accepts, such as `http://localhost:6274` for the MCP Inspector. Requests without an `Origin` header, which is what Claude Code sends, always pass. |

Mint, rotate and revoke tokens with the CLI. Run it on the controller host from the controller directory:

```bash
cd ~/agent-fleet/controller
# new client: needs --contact and --repo (or --may-create-repo)
python3 -m vapula.apitoken ancilla --contact local --contact claude \
    --repo 'example-owner/*' --callback-host ancilla.lan
# change the open-job cap (kept across rotations like the other scopes)
python3 -m vapula.apitoken ancilla --max-open-jobs 20
# rotate the token (scopes are kept unless you pass new ones)
python3 -m vapula.apitoken ancilla
# rotate the callback secret as well
python3 -m vapula.apitoken ancilla --rotate-secret
# remove the client
python3 -m vapula.apitoken ancilla --revoke
systemctl --user restart vapula.service   # config is read at startup
```

The CLI prints the token once, and also the callback secret when it mints one, which happens on the client's first mint or with `--rotate-secret`. It refuses, and changes nothing, when the result would not load. Tokens look like `vap_<43 url-safe chars>`.

## Authentication

Send `Authorization: Bearer <token>` on every request.

- The bearer token works only on `/api/v1/` routes and `/mcp`. The browser routes (`/api/contacts`, `/api/threads/...`) ignore it and still require the owner's session cookie. `/api/v1/` in turn ignores the cookie.
- Bearer requests skip the browser cross-site checks, because a browser never sends a bearer token on its own. POST bodies must still be `Content-Type: application/json`.
- Each token is compared in constant time against every client. Neither the token nor its hash is ever logged.
- A client sees and steers only its own jobs. Any other thread id, including the owner's threads, reads as 404.

Errors are JSON `{"error": "..."}`:

| Status | When |
| --- | --- |
| 401 | Token missing or wrong (with `WWW-Authenticate: Bearer`) |
| 403 | Repo outside `repos`, `new_repo` without `may_create_repo`, `past_usage_gate: "on"` without `may_pass_usage_gate`, `kind: "goal"` without `may_submit_goal_jobs`, an agent that only works tickets, an archived agent, or the bot cannot write to the repo |
| 404 | Unknown route, a contact outside `contacts`, or a job that is not yours |
| 400 | Invalid body |
| 415 | POST without a JSON content type |
| 429 | POST /api/v1/jobs when the client already has `max_open_jobs` jobs that are not done, with `Retry-After: 60` |

## Routes

### POST /api/v1/jobs

```bash
curl -sS -X POST http://devhost:8800/api/v1/jobs \
  -H "Authorization: Bearer $VAPULA_TOKEN" -H 'Content-Type: application/json' \
  -d '{"contact": "local", "repo": "example-owner/agent-integration-lab",
       "instruction": "Add a --version flag to the CLI",
       "client_ref": "ancilla-task-42",
       "callback_url": "https://ancilla.lan/hooks/vapula"}'
```

| Field | Required | Notes |
| --- | --- | --- |
| `contact` | yes | An agent id in the client's `contacts` that takes direct tasks and is not archived |
| `repo` | one of | `owner/name`, matching `repos`. The bot must be able to write to it. |
| `new_repo` | one of | `true` creates a repository under `new_repo_org`. Needs `may_create_repo`. |
| `base_branch` | no | An existing branch for a direct or goal job with `repo`. The worker starts from it, the pull request targets it, and its current `.fleet.json` governs automatic merge. An unknown branch returns 400 with field `base_branch`. Omit it to use the configured integration branch. |
| `instruction` | yes | 1-8000 characters |
| `client_ref` | no | Your own id, up to 200 printable characters. Resubmitting the same `client_ref` returns the existing job with 200 instead of 201, so a retried POST is safe. |
| `callback_url` | no | An http(s) URL with no credentials, inside `callback_hosts` |
| `past_usage_gate` | no | `inherit` (default), `on` or `off`. Whether this job may run past the fleet usage gate (`usage_threshold`, 70% by default). `inherit` uses the agent's own "allowed past the usage gate" setting; `on` and `off` win over it in either direction. `on` needs the client's `may_pass_usage_gate` (otherwise 403 `past_usage_gate on needs may_pass_usage_gate`); `off` and `inherit` are open to every client. A job past the gate starts and keeps going until a usage window reaches 100% or the vendor refuses with a usage-limit error; then it pauses in `usage-wait` like any other job. Direct jobs only: a team job with `on` or `off` gets 400. The owner can change it later from the job page. |

Validation is the same as the owner's New task form. Scope checks run before the Gitea write check, so a client cannot use the API to probe repositories outside its scope.

For a long-running team job, submit `kind: "team"` with `repos` (one to five writable `owner/name` repositories), `instruction`, and optionally `team`. Set `epic_mode: true` to have the lead plan ordered epics, assign pieces within the current epic, review each epic, and run a whole-job final review. `standing_team_id` is an optional lowercase workspace name (up to 32 characters); jobs with the same name reuse the saved roster and receive a bounded snapshot of successful earlier job summaries. Names belong to the client. The first job under a name must give `team`, which starts that saved team; a name the client has not used, given without `team`, is refused (400, field `standing_team_id`) rather than run with the default team. Jobs without a name share no team context. Existing jobs keep their original workflow.

Set `merge_review: true` on a team job (needs `may_merge_review`; otherwise 403 `merge_review needs a team job and may_merge_review`) to have Vapula merge the job's integration -> default-branch review pull request itself. It merges only after the final review approved, only when the pull request head is the integration commit that final review checked out (the integration branch is shared, so a head that moved holds work the review never saw), and only when that head's combined CI status is success; the merge is pinned to that head and records the event `review-pr-merged:<repo>:<n>`. While CI runs it retries on a later tick. When the head moved, CI fails, the repository has no CI, or CI has not finished 24 hours after the job merged, it records `review-pr-not-merged:<repo>:<n>` and leaves the pull request for a person. Each pull request is merged at most once. Without `merge_review` the review pull request is never merged by the fleet.

```json
{"kind":"team","instruction":"Build the reporting suite","repos":["example-owner/service","example-owner/docs"],
 "epic_mode":true,"standing_team_id":"reporting","client_ref":"reporting-v1"}
```

The owner's New team job form starts with epic mode enabled and a `main` team workspace. The thread detail includes ordered epics, their state, scoped pieces, and reviews. The job API response includes the team and repositories; the browser thread route has the detailed graph.

The response is `201 Created` with the job body (below). A repeated `client_ref` gets `200 OK` instead.

When the client already has `max_open_jobs` jobs that are not done, the response is `429 Too Many Requests` with `Retry-After: 60` and nothing is created. Stalled jobs count as done, so they do not hold a slot. A stalled or merged job that gets a follow-up message is open again and counts toward the cap. However, the cap never refuses a follow-up message itself. Resending a `client_ref` the client already used still returns that job with 200, even at the cap. The `client_ref` lookup, the count, and the insert run in one database write transaction, so concurrent submissions cannot exceed the cap.

### Goal jobs

Submit `kind: "goal"` (needs `may_submit_goal_jobs`; otherwise 403 `goal jobs need may_submit_goal_jobs`) with the direct-job fields and a `goal` object to run a loop of iterations on one branch. Before iteration 1, Vapula runs the goal's check once on the base (the branch head the loop starts from) and records it as iteration 0, the baseline; it counts against no cap but the wall clock. When the baseline already meets the goal the job ends at once in state `merged` with `goal_outcome` `already met`, no worker, no pull request and `branch` null. Each iteration is a fresh worker that gets the instruction, the controller's log of earlier iterations (commit, check result, metric, why an iteration was not committed) and the end of the last check's output. Vapula verifies the iteration with the project's `verify_command` as for any job, commits it, then runs the goal's check on the same frozen candidate in a fresh network-less verifier container (never on the Vapula host), with the check timeout and the usual 4 MiB output cap. A committed iteration is pushed to the job's branch at once. An iteration that fails verification or changes nothing is not committed but still counts; three in a row end the loop as stuck. A failing check does not stop the loop: the next iteration is told what it printed.

| `goal` field | Required | Notes |
| --- | --- | --- |
| `stop_command` | one of | Done when this command exits 0 |
| `metric_command` | one of | With `target` (a number) and `direction` (`min` or `max`). The metric is the last line of its output that is a single number; done when it is `<= target` (`min`) or `>= target` (`max`). No number, or a non-zero exit, is a failed check. |
| `max_iterations` | no | 1-50, default 5 |
| `max_minutes` | no | 5-1440, default 480. Wall clock from the baseline check's start, including time spent waiting on the usage gate. A worker still running when it runs out is stopped and its work dropped; verification and the check get at most the time left, and none starts once it is spent. |
| `token_budget` | no | 50000-50000000 frontier tokens; leave it out for no token limit (the default), so only the iteration and time caps bound the loop. When set, each iteration's broker grant is capped at what is left; an iteration is charged what the broker reports at revoke (input plus output tokens), or its whole grant when that is unknown (a failed launch included). The publication reviewer and its repair are charged the same way when they run on a frontier provider. Iterations leave them a review reserve of 150000 tokens (a quarter of budgets under 600000): each iteration's grant excludes it and the loop ends once less than 20000 plus the reserve is left. The review gets what remains; with less than the reserve left it is skipped and the pull request says so. Local-model workers are charged 0. |
| `check_timeout_seconds` | no | 10-3600, default 600 |
| `keep` | no | `all` (default) commits every verified iteration. `best` (metric goals; a stop goal ignores it) discards an iteration whose metric is worse than the best so far, the baseline included, or that printed no metric: it is measured but never committed or pushed, the branch stays at the best kept commit, and the iteration is listed as `discarded`. It still counts as an iteration. |

A goal job never runs past the usage gate: `past_usage_gate` is stored `off` and `"on"` is 400, and the owner cannot change it later. A gate pause waits in `usage-wait` and resumes the same iteration; it is not counted. `new_repo` is 400 (a goal needs code to measure). The loop ends when the condition holds or a cap is reached; then one pull request lists the baseline and every iteration's commit, check result and metric, titled `Goal met: ...` or `Goal not met: ...`, through the usual publication review. The check runs the candidate's own files, so the body warns when the iterations changed a file the check command names. Vapula never merges a goal pull request: the owner keeps or drops commits and merges it. When no iteration was committed the job fails with `goal not met: ...`. Stop keeps every committed iteration on the job's branch, and Release pushes them to a release branch. Once a loop has ended, messages are refused; submit a new goal job to continue. Design notes: [docs/design.md](../../docs/design.md#goal-jobs).

The job body for a goal job has `kind: "goal"`, `goal` (the parsed spec: `mode` `check` or `metric`, `command`, `target`, `direction`, `keep` and the caps), `goal_outcome` (`null` while it runs, then `met`, `already met` or `not met: <reason>`) and `iterations` (`seq`, `outcome` `running`/`committed`/`failed`/`baseline`/`discarded`, `commit_sha`, `check`, `metric`). Seq 0 with outcome `baseline` is the check on the base before iteration 1; its `commit_sha` is the base it measured.

```json
{"kind":"goal","contact":"claude","repo":"example-owner/service","instruction":"Make the parser faster",
 "goal":{"metric_command":"python bench.py","target":120,"direction":"min","max_iterations":8,"token_budget":2000000}}
```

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
  "repo": "example-owner/agent-integration-lab",
  "repo_url": "https://gitea.example.net/example-owner/agent-integration-lab",
  "pr_number": 12,
  "pr_url": "https://gitea.example.net/example-owner/agent-integration-lab/pulls/12",
  "pr_state": "open",
  "prs": [
    {"series": 0, "pr_number": 11, "pr_url": "https://gitea.example.net/example-owner/agent-integration-lab/pulls/11", "state": "merged"},
    {"series": 1, "pr_number": 12, "pr_url": "https://gitea.example.net/example-owner/agent-integration-lab/pulls/12", "state": "open"}
  ],
  "branch": "direct/d-3f2a9c1b7e04-2",
  "summary": null,
  "client_ref": "ancilla-task-42",
  "created_at": "2026-10-04T10:00:00+00:00",
  "updated_at": "2026-10-04T10:21:13+00:00",
  "done": false,
  "outcome": null,
  "resume_at": null,
  "past_usage_gate": "inherit",
  "url": "http://devhost:8800/?contact=local&thread=d-3f2a9c1b7e04"
}
```

`repo` is null until a `new_repo` job has created its repository. `url` opens the thread in the Vapula UI (after login).

Each run of a job is a series: the first is series 0, and every follow-up message or retry that needs a fresh branch starts the next one.

- `pr_number` and `pr_url` belong to the current series only. They go back to null when a follow-up starts and stay null until that series opens its own pull request. A series that stalls before opening one leaves them null.
- `prs` lists every pull request the job has opened, oldest series first, so earlier PRs stay linkable after a follow-up. Each entry has `series`, `pr_number`, `pr_url` (null if Gitea gave no link), and `state`:
  - `open`: not merged or closed yet, as far as Vapula knows.
  - `merged`: merged into the integration branch.
  - `closed`: closed unmerged, either on Gitea or because a retry replaced it with a new series. Vapula closes the replaced PR on Gitea on a best-effort basis.
- A job on a repository it created itself pushes straight to main and opens no pull requests, so its `prs` stays empty.
- `pr_state` is the current PR's `state` from `prs` (`open`, `merged` or `closed`), or null when `pr_number` is.
- `branch` is the branch the current series pushes to, taken from its latest attempt: `direct/<id>` for series 0, `direct/<id>-<n+1>` for series n, or `main` for a created repository. It is null before the series' first launch and for team jobs, whose pieces each have a branch.
- `summary` is a team job's closing summary, else null.
- `past_usage_gate` is a direct job's usage gate override: `inherit`, `on` or `off` (see POST). Team jobs have no such field.
- `base_branch` is present when the client explicitly chose the job's target branch.

Jobs from before PR history was kept list only the PR they had at upgrade time.

### GET /api/v1/jobs

Lists this client's own jobs, newest first, as `{"jobs": [<job body>, ...]}`. `?done=true` keeps only jobs that are done, `?done=false` only those that are not, and `?limit=` caps the count (1-100, default 20).

### GET /api/v1/agents

Lists the agents this client may name as `contact`, in its `contacts` order, as `{"agents": [...], "free_workers": n}`. Archived agents are left out unless `?archived=true`. Each agent has `id`, `name`, `handle`, `tier` (`local` or `frontier`), `provider` (a pinned frontier provider, or null), `engine` (a short label), `modes`, `archived`, `running` (the direct, team and publication workers assigned to it), `available` and `waiting`. `available` is true when a direct job given to the agent now would start rather than wait; otherwise `waiting` says why: `archived`, `works tickets only`, the agent's concurrency limit, or the frontier usage gate. The hint uses the contact's slots and usage gate. A separate planner and a local model's free slots are checked at launch. `free_workers` sums unused concurrency slots across this token's active direct contacts, before usage and model checks.

From a shell, `bin/vapula agents` prints the same list as a table (`--all` adds archived agents, `--json` prints the body). It reads the token from `$VAPULA_TOKEN` or `~/.config/vapula/token` and Vapula's address from `$VAPULA_URL` (default `http://127.0.0.1:8800`). It needs only Python 3.9, so it runs on macOS as it is.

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

### GET /api/v1/track-record

The fleet's track record: how the owner treated each pull request the fleet or Vapula opened, grouped by review risk, tier and model. Read-only and open to every client. It names no repository.

```json
{"settled": 41, "open": 3, "since": "2026-11-03T14:00:00Z",
 "by_risk": [{"key": "low", "total": 20, "merged_unchanged": 17, "merged_owner_commits": 1,
              "changes_requested": 1, "closed_unmerged": 1, "withdrawn": 0, "unchanged_rate": 0.85,
              "evidence_rate": 0.6, "median_merge_seconds": 840, "median_lines": 36}],
 "by_tier": [{"key": "local", "...": "same fields"}], "by_model": [{"key": "qwen3-coder", "...": "same fields"}]}
```

Outcomes, first match wins: `merged_owner_commits` (merged, but someone pushed after the fleet's last commit), `changes_requested` (someone other than the bot requested changes; it merged anyway, or the fleet withdrew it), `merged_unchanged`, `closed_unmerged` (closed by someone other than the bot) and `withdrawn` (the fleet closed its own pull request). `unchanged_rate` is `merged_unchanged` over the group's total less `withdrawn`, null when that is 0. `risk` is `low`, `medium`, `high` or `unrated` (no `risk:*` label and no review). A tier or model the record does not know reads `unknown`.

### GET and POST /api/v1/track-record/pulls

The scanner's side, for a client with `may_report_outcomes` (403 otherwise). `GET ?repo=owner/name` answers `{"settled": [numbers], "open": {"number": {"fleet_sha": "commit Vapula last pushed", "fleet_shas": ["every commit Vapula pushed to it"], "source": "vapula-direct, vapula-team or vapula-team-review"}}}` (for `vapula-team-review`, a team job's integration -> default-branch pull request, `fleet_shas` are the integration commits its final reviews checked; see docs/design.md, Track record), so the scanner reports only what is new; `GET` without `repo` answers `{"repos": [...]}`, the repositories where Vapula noted a pull request still open. `POST {"reports": [...]}` (at most 100) settles closed pull requests; each report holds `repo`, `number`, `merged`, `owner_commits`, `changes_requested`, `closed_by_fleet`, `evidence` (booleans), `opened_at`, `closed_at` (ISO times), `lines_changed` (-1 unknown), `risk` and `rules` (the scanner's judging rules; a report on a `vapula-team-review` pull request below 2 is rejected and the row stays open), and for a pull request Vapula did not open also `source` (`fleet-bead` or `fleet-issue`), `work_ref`, `tier`, `model`, `agent` and `fleet_sha`. Each report is checked on its own; a body that is not such a list is 400. The answer lists one result per report: `recorded`, `already` (settled before; never rewritten), `unknown` (Vapula never noted it and the report cannot create it) or `rejected: <reason>` naming the first bad field, while the other reports are kept.

## States

`state` is the engine's own thread state:

| state | done | outcome | Meaning |
| --- | --- | --- | --- |
| `queued` | false | null | Waiting to start. `held: true` means it is waiting for room, and `reason` says why: the frontier usage gate, an unknown usage window, the broker being down, the agent's concurrency limit, or a previous worker still being cleaned up. A held job is not failed. It starts once there is room. |
| `planning` | false | null | A frontier planner is splitting the task into steps (local contacts) |
| `starting` | false | null | Launching a worker |
| `running` | false | null | The agent is working |
| `publishing` | false | null | Verifying, pushing, and opening or merging the PR |
| `awaiting-ci` | false | null | The PR is open and waiting for checks or the merge |
| `merged` | true | `merged` | Done. The work is on main. |
| `stalled` | true | `stalled` | Stopped and needs help. `reason` says why. A message or a retry from the UI starts it again, so `done` goes back to false. |
| `failed` | true | `failed` | Cannot run at all, for example because the contact no longer takes direct tasks or the repository was deleted |

Direct jobs and team jobs can enter `stopped` after Stop. Team jobs may temporarily show `stopping` while cleanup is retried; neither state accepts further work.

## MCP server

`POST /mcp` on Vapula's own port (8800) speaks the [Model Context Protocol](https://modelcontextprotocol.io/specification/2025-11-25) over the Streamable HTTP transport. There is no new service or port.

- **Transport.** Stateless and JSON only. Each POST carries one JSON-RPC 2.0 message and gets one `application/json` reply, or `202 Accepted` with no body for a notification. There are no sessions (`Mcp-Session-Id`) and no SSE stream, so `GET` and `DELETE` get 405. Batches are refused, as the spec has dropped them. Supported protocol versions are `2025-11-25`, `2025-06-18` and `2025-03-26`. `initialize` echoes the client's version when it is one of these, and otherwise answers with the newest. A request whose `MCP-Protocol-Version` header names another version gets 400.
- **Auth.** The same bearer token and scopes as `/api/v1/`. A missing or wrong token gets 401 with `WWW-Authenticate: Bearer`, before the body is read as JSON-RPC.
- **Origin.** A request with an `Origin` header must come from `public_url`'s origin or one of `mcp_origins`. Anything else gets 403, which blocks DNS rebinding from a browser. A request without the header passes; Claude Code sends none.
- **Errors.** A refusal by the job API (scope, validation, `max_open_jobs`, a job that is not yours) is a tool result with `isError: true` whose text is the route's error and HTTP status, for example `this client may not work in other/repo (HTTP 403)`. An unknown tool or method is a JSON-RPC error.

Every tool calls the same code as the matching route, so its checks and results are the route's own. A successful result carries the data as `structuredContent` and as JSON text, and a job-shaped result starts with a one-line summary.

| Tool | Route | Arguments | Returns |
| --- | --- | --- | --- |
| `submit_job` | POST /api/v1/jobs | Direct: `task`, `repo` or `new_repo: true`, and `contact` or `tier`; optional `base_branch` and `past_usage_gate`. Team: `kind: "team"`, `task`, and `repos`; optional `team`, `epic_mode`, `standing_team_id`, `merge_review`, `client_ref`, `callback_url` | `{"created": bool, "job": <job body>}`. `created` is false when `client_ref` named an existing job. Team job bodies include `branches`, one entry per piece with its `name`, `branch`, `pr_url`, and `state`. |
| `job_status` | GET /api/v1/jobs/{id} | `job_id` | The job body: `state`, `done`, `reason`, `summary`, `url` (the thread link), `branch`, `pr_url`, `pr_state`, `prs`; team jobs include per-piece `branches` |
| `wait_for_job` | GET /api/v1/jobs/{id} | `job_id`, `timeout_seconds` (default 60, at most 300) | The job body plus `timed_out` |
| `send_message` | POST /api/v1/jobs/{id}/messages | `job_id`, `text` | `{"job_id", "result": "delivered" or "queued"}` |
| `stop_job` | POST /api/v1/jobs/{id}/stop | `job_id` | The job body |
| `list_agents` | GET /api/v1/agents | optional `include_archived` | `{"agents": [...], "free_workers": n}`, this token's agents only |
| `list_my_jobs` | GET /api/v1/jobs | optional `done`, `limit` | `{"jobs": [...]}`, this token's jobs only |
| `handoff_project` | POST /api/projects (the Projects page's start) | `repo`, `epics` (ids or `"all"`), `agent`, optional `replace`, `past_usage_gate`, `confirm` | without `confirm: true`: `{"done": false, "plan": {...}, "next": ...}`, nothing written; with it: `{"done": true, "project": {...}}` |
| `project_status` | GET /api/projects/repo | `repo` | the repository's epics, beads (state, phase, pull request), what waits on the owner, the open review pull request, and its projects: each with `state` (the stored record: `active` until it is released, whatever its beads did), and `run`, `complete` and `lifecycle_stage` for its own epics (`finished`, `true` and `checking_results` once every one is closed, `accepted` after `accept_project`) |

`handoff_project` and `project_status` need `may_hand_off_projects` (vap-uxa7). The owner grants it to an existing client with `python3 -m vapula.apitoken --grant-project-handoff NAME`, which rotates nothing, then restarts `vapula.service`. The repository must be in the token's `repos` and the agent in its `contacts`. `past_usage_gate: "on"` also needs `may_pass_usage_gate`. `handoff_project` pins open top-level epics on the shared beads server to one agent, as the Projects page's start does: the plan lists each epic, the pins to other agents it would take over (`needs_replace` when that needs `replace: true`), and beads pinned elsewhere that stay as they are. `serial` lists, per epic and file, the open beads that name the same file and have no dependency between them (`{"epic", "path", "beads"}`, at most 20, `serial_more` counting the rest), with `serial_note` saying in one line that the scanner will run them one after another; it is information, not part of `warning`. Teams are handed off from the Projects page or with `bin/fleet-handoff`. A repository not on the beads server yet is refused with what to run: enroll the clone with `bin/beads-enroll NAME` (and `bin/beads-migrate` for local beads), push the `.fleet.json` it writes, then hand it off again. Vapula does not enroll a repository itself, since the beads to push live in the local clone.

A `title` becomes the first line of the instruction, and the engine titles the PR with that line.

`wait_for_job` is a long poll. It returns as soon as the job is done (`merged`, `failed`, `stopped`) or needs input (`stalled`, or `needs-you` for a team job), or when the timeout passes. Either way it returns the current status, so call it again to keep waiting. The request's own server thread sleeps until the store commits a write that changes some thread, then checks the job again. It also rechecks every 5 seconds. The engine thread is never involved. Each client may have 4 waits running at once.

### Client setup

1. On the host, mint a token for the client (see [Clients and tokens](#clients-and-tokens)) and restart Vapula:

   ```bash
   cd ~/agent-fleet/controller
   python3 -m vapula.apitoken ancilla --contact local --contact claude --repo 'example-owner/*'
   systemctl --user restart vapula.service
   ```

   The last line printed is the token. Store it on the client machine, for example in `~/.config/vapula/token` with mode 0600, and export it as `VAPULA_TOKEN` in the shell that starts Claude Code.

2. Add the server to the client's `.mcp.json` (project scope), or run `claude mcp add --transport http vapula https://vapula.example.net/mcp --header "Authorization: Bearer $VAPULA_TOKEN"`:

   ```json
   {
     "mcpServers": {
       "vapula": {
         "type": "http",
         "url": "https://vapula.example.net/mcp",
         "headers": {"Authorization": "Bearer ${VAPULA_TOKEN}"}
       }
     }
   }
   ```

   Claude Code expands `${VAPULA_TOKEN}` from its environment, so the token stays out of the file. Inside the session, `/mcp` should list `vapula` as connected with seven tools.

3. Check the endpoint by hand:

   ```bash
   curl -sS https://vapula.example.net/mcp -H "Authorization: Bearer $VAPULA_TOKEN" \
     -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
   ```

`https://vapula.example.net` stands for your `VAPULA_PUBLIC_ORIGIN` behind the HTTPS proxy profile ([Browser access](../README.md#browser-access)); a client on the host itself can use `http://127.0.0.1:8800`. Over plain HTTP the token travels in clear text, as it does for `/api/v1/`.

## Callbacks

When a job with a `callback_url` enters `merged` or `failed` (event `job.finished`) or `stalled` (event `job.stalled`), Vapula POSTs:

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
- Any 2xx response counts as delivered. Anything else fails the attempt, including timeouts (10 s), connection errors, and 3xx (redirects are not followed). A failed attempt is retried after 30 s, 2 min and 10 min, then hourly. Vapula gives up a day after the change and raises a Vapula alert.
- Before each attempt, Vapula checks again that the client exists, still has a secret, and still allows the host. If any of these fails, delivery is given up at once with an alert.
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

To watch deliveries on the controller: `sqlite3 ~/.local/state/vapula/vapula.db 'SELECT event_id, status, attempts, last_error FROM callbacks ORDER BY id DESC LIMIT 20'`.

## Deploying

1. Deploy as usual. On first start, the store adds the new thread columns and the `callbacks` and `pulls` tables, and copies each thread's current PR into `pulls`. No manual migration is needed.
2. Optionally set `public_url` in `config.json` so job links are absolute.
3. Mint a client with `python3 -m vapula.apitoken` (see above) and hand its token and callback secret to the client's operator.
4. Restart `vapula.service` after editing `config.json`. Agents, models, per-agent concurrency limits, the usage threshold and the local endpoint (`local_endpoint`, the llama.cpp server) live in `fleet-settings.json` and change from the Settings page without a restart. `contacts` and `max_direct_workers` in `config.json` are read only once, to write the first `fleet-settings.json`, and are ignored after that. A settings file written before the second local engine is upgraded once when Vapula starts: its old endpoint is replaced by the default `local_endpoint` and agents on `nemotron-lightning:128k` move to `ornith-1.5-q4`, the default local model; a local agent on `nemotron-lightning:128k` in a newer file moves too. The `local-small` tier is retired: a settings file that still has `local_small_endpoint` or a `local-small` agent (Pip) is upgraded once with both removed and a warning, and `tier:local-small` tickets run on `local`.
5. For team handoff from the beads server (vap-nwzg.6), give the scanner its own client. Its contacts limit which agents a `team:<name>` roster may use, and its repos limit where team jobs can run:

   ```bash
   cd ~/agent-fleet/controller
   python3 -m vapula.apitoken fleet-scanner --contact nova --contact forge --contact vector \
       --contact clio --repo 'example-owner/*' --max-open-jobs 10 | grep -o 'vap_[A-Za-z0-9_-]*' \
       | head -1 > ~/agent-fleet/vapula-token
   chmod 600 ~/agent-fleet/vapula-token
   systemctl --user restart vapula.service
   ```

   The scanner reads the token from `~/agent-fleet/vapula-token` (`VAPULA_TOKEN_FILE`) and calls Vapula at `http://127.0.0.1:8800` (`VAPULA_URL`). Without the token, team beads stay claimed, and the scan journal says `waiting for Vapula` until the token is in place.

## Compute offload (experimental)

Experimental and off by default. Everything in this section exists only while `config.json` has `"compute": {"enabled": true}`. While it is off, every path below answers exactly as an unknown `/api/v1/` route (404 with a client's token, 401 without one), no runner token is accepted, and the database has no compute table. Design: `docs/compute-offload.md`. Code: `vapula/compute.py` (the router and its routes), `vapula/run_ticket.py` (a byte-for-byte copy of `runner/vapula_runner/ticket.py`, which `deploy.sh` does not ship; `tests/test_compute_router.py` fails if the two differ). Tests: `test_compute_router.py`, `test_vapula_compute.py`.

A client hands Vapula a command; the router picks a pool host and answers with that host's data port and a short-lived ticket. The working tree and the output travel between the client and the runner, never through Vapula. The wire protocol of the data port and the ticket format are in `runner/README.md`.

### Configuration

```json
{
  "compute": {
    "enabled": true,
    "images": ["gitea.example/fleet/run-python:latest"],
    "exclusive_labels": ["gpu"],
    "runners": [{"name": "mlbox", "token_sha256": "<sha256 hex>", "ticket_secret": "<64 hex chars>"}]
  }
}
```

| Key | Meaning |
| --- | --- |
| `enabled` | Turns the feature on. Default false. |
| `images` | The image allowlist: the only images a run request may name. Empty (the default) refuses every request that names one. A request that names no image runs in the runner's own default image. Each runner also keeps its own allowlist. |
| `exclusive_labels` | Host labels that take the whole host. A run whose `requires` names one is given only a host with no run on it, and that host is given nothing else while the run lasts. A run that does not require the label may use a host that carries it, when no exclusive run is there. At most 32 labels, spelled as a host label is. Default none. Read when a host is chosen, so a change applies to the runs already there. |
| `high_pressure` | The CPU pressure above which a host is given no run, except one that names it (`host`). A number from 0 to 100, default 20; 100 turns the rule off. It is compared with the host's `some avg10` of `/proc/pressure/cpu`, a percent of time and so the same measure on hosts of any size; it is not divided by cores. The default is a guess, not measured on a pool host. |
| `runners` | One entry per pool host, written by `python3 -m vapula.apitoken --runner NAME`: the host's name, the hash of its runner token (`vaprun_...`) and the secret that signs tickets for it. The secret is never logged or returned. An entry may also carry `high_pressure`, that host's own threshold in place of the pool's. |

A client needs `may_run_compute` (`python3 -m vapula.apitoken NAME --may-run-compute`), and is held to `max_compute_runs` (runs queued or running at once, default 2), `max_compute_cores` (cores one run may ask for, default 8) and `max_compute_runs_per_hour` (default 60).

The hour counts the runs that were given a host, however they ended, and the runs still queued. A request that ended without ever having a host (`no host free`, `no host can take the run`, stopped or abandoned while it queued) is not counted, so a client that asks a busy pool again keeps its hour. What bounds such requests instead: each one that waits is one of the client's `max_compute_runs` while it waits, and a client is held to 10 of them ending in any 60 seconds, after which `POST /runs` answers 429 with `"limit": "attempts"` and records nothing. That number is not configurable. A request refused with 429 or 403 records no run at all.

### Who may call what

| Token | Routes | Otherwise |
| --- | --- | --- |
| An API client with `may_run_compute` | the seven client routes | 403 without the scope; 403 on a runner route |
| A runner (`vaprun_...`) | the three runner routes, for its own host and its own runs | 401 everywhere else, as an unknown token; another host's run reads as 404 |

A client sees and stops only its own runs; any other run id reads as 404. Times are seconds since the Unix epoch.

### POST /api/v1/compute/runs

```json
{"request": {"command": ["pytest", "-q"], "cpus": 4, "image": "gitea.example/fleet/run-python:latest"},
 "requires": ["python"], "wait": 120, "host": "mlbox", "repo": "example-owner/lab"}
```

| Field | Meaning |
| --- | --- |
| `request` | Required. The run request exactly as the client will send it to the runner in `Vapula-Run` (`runner/README.md`, "Wire protocol"). The ticket is signed for the canonical encoding of this object as it stands: nothing is filled in, and the runner refuses a request that differs by one byte. `command` (a non-empty list of strings) and `cpus` (above 0; a part of a core counts as a whole one) are required here. `image`, when present, must be on `compute.images`. The other keys are the runner's to check; `warm` (build directories kept between runs, `runner/README.md`, "Warm slots") is one of them, and a runner from before warm slots refuses it. At most 45000 bytes encoded. |
| `requires` | Host labels the run needs. Default none. |
| `wait` | Seconds to queue for a host, 0 to 600. Default 0. The request is held open while it queues. `vapula run --wait` takes up to 14400 seconds and asks again, 600 seconds at most at a time, each time as a new run at the end of the queue; a request that ended with `no host free` is not counted in the client's hour. |
| `host` | Run on this pool host only. |
| `repo` | A note of which repository the run is for, kept with the run. |

The run id is chosen by Vapula (`r-` and 32 hexadecimal digits); a client cannot name it.

201:

```json
{"run": {"id": "r-...", "state": "running", "host": "mlbox", "...": "as GET /api/v1/compute/runs/{id}"},
 "host": "mlbox", "data_url": "http://192.168.1.20:8787", "ticket": "v2....", "ticket_expires": 1763140000}
```

Send the snapshot to `data_url` + `/v1/runs/<id>` with `Authorization: Vapula-Ticket <ticket>` within the ticket's five minutes. This ticket is the only one that can start the run, and this answer is the only place it appears; it is not stored and cannot be read again. It also serves the run's status, outputs and cancel on the runner while it lasts; after that, ask for a fresh one with `POST /api/v1/compute/runs/{id}/ticket`.

| Status | When |
| --- | --- |
| 400 | Invalid body (`field` names the part) |
| 403 | `image` not on the allowlist, or `cpus` above `max_compute_cores`. Decided before a host is looked for; no run is recorded |
| 429 | `max_compute_runs` or `max_compute_runs_per_hour` reached (`limit` is `concurrent` or `hourly`), or 10 of this client's requests ended without a host within 60 seconds (`limit` is `attempts`); with `Retry-After: 60`. No run is recorded |
| 503 | No host was free within `wait` (`"reason": "no host free"`, `Retry-After: 30`). The run is recorded as `failed`. `vapula run` exits 75 |
| 503 | No host could ever take the run (`"reason": "no host can take the run"`; `error` says which of labels, `host` or size; no `Retry-After`). Answered at once, whatever `wait` is. The run is recorded as `failed`. `vapula run` exits 75 |
| 409 | The run was stopped while it queued |

Host choice, in order: the host is enabled and its runner is in `compute.runners`; it heartbeated within 15 seconds; its runner does not say the host is busy with other work (`busy`); it carries every label in `requires` (and is `host`, when given); its runner takes a run of this size (`cpus` at most its `max_run_cpus`, and `memory`, when the request names one that reads as a size, at most its `max_run_memory_bytes`); its free cores (cores less those of its running runs) cover `cpus`; it has a run slot left (fewer running runs than its `max_runs`); it holds no exclusive run, and no run at all if this run is exclusive (it requires a label in `compute.exclusive_labels`); it has as many cores idle as the run's `cpus` rounded up, within half a core (`idle_cores`: its `host_cores` less its `cores_in_use_elsewhere` less the cores of its running runs; a host whose runner says neither passes), also when the run names it with `host`; its CPU pressure is not above its threshold (`compute.high_pressure`, or `high_pressure` of its entry in `compute.runners`; a host that reports no pressure passes), unless the run names it with `host`; of those, a host that holds this tree's warm slot free is preferred (see below); then the most `idle_cores` wins (a host whose runner does not report idle cores ranks after those that do), and ties go to the lowest CPU pressure (none ranks last), then the most free cores. A limit a host's runner did not register is no limit.

Hosts that are not given runs now. A host that is disabled, that says it is busy with other work, whose cores other work is using, or whose CPU pressure is above its threshold is given no new run; the runs it has go on. The first three hold for a run that names the host too. The threshold does not: `host` is how a loaded host is looked into. Cores in use by other work are what keeps a run off a host somebody else is using: the pressure is the time tasks wait for a CPU, and stays near zero while ten threads use ten of twelve cores. A host has room for a run when its idle cores, `host_cores - cores_in_use_elsewhere - (cores - free_cores)`, are at least the run's cores less `idle_slack` (0.5: other work of half a core is noise). A run whose only hosts are busy elsewhere, in use or above the threshold queues, as for a full pool, and ends as `no host free` when its `wait` is over; it is never started on such a host for want of another. A disabled host is not waited for (see `no host can take the run` below). Disabling is the owner's, on the controller's machine as the account that runs the service: `python3 -m vapula.compute_admin disable HOST [--reason TEXT]`, `enable HOST`, and `list`, which shows each host with one word for why it is or is not given runs (disabled, no runner, silent, busy, in use, loaded, open), its idle cores of all it has (`IDLE`, `-` when its runner does not say) and the reason; `in use` means not one core is idle, and an `open` host whose line says how many cores other work is using is passed over for a run larger than what is idle there. It writes the service's database (`VAPULA_DB`); the running service needs no restart. No route does this and no client scope allows it.

Warm slots in host choice. A request with `warm` (its `repo` and `tree`) names one slot on any runner: a key computed from the authenticated client's name, the repository and the tree, by the one function the runner names the slot with (`slot_key` in `runner/vapula_runner/ticket.py`, which the controller carries a copy of). Runners list the slots they hold in their heartbeats. A host that lists the run's slot as free, and that Vapula has given no run of that tree since is taken before the others that passed every rule above. The slot is a preference and nothing else: it never brings in a host a rule dropped, and a run never waits for the host that has its slot while another fits; it starts cold there. A runner from before warm slots refuses a request with `warm` (400), so such a request is not given to a host whose runner did not register `warm_slots` while some host that is heard from and could take the run did: it waits for that host as for any busy one. When no such host did, the run is placed as any other, the runner refuses it, and the client reports that; nothing retries it without `warm`. In a pool of mixed versions that has three consequences. A warm run may wait out its whole `wait` for the only host that takes warm requests while other hosts are idle. If that host is disabled or has not been heard from for 15 seconds, the run is not held for it: it goes to an older runner and is refused there with 400. And a runner that registered with a controller from before warm slots keeps registering as an older runner until it registers again, so restart the runners after upgrading the controller (a controller restart has the same effect: the runner's next heartbeat is answered 409 and it registers anew with `warm_slots`). A run that fits nowhere now queues. The queue is served in arrival order: an earlier queued run is offered a free host first, and a run that fits no host holds nothing back, with one exception: a queued exclusive run that finds no empty host keeps one from the runs behind it (the live host it could take that has the fewest runs, then by name), so that the host empties for it. A queued request that hangs up gives up its place within about a second.

Running runs are counted from Vapula's own record: every run it gave the host that has not ended, including one still on its way to the runner. The list in a heartbeat is seconds old and is not what is counted. A runner frees a run's slot before it reports the run's end, so Vapula's count is not below the runner's own, with one exception: a run Vapula failed as `runner lost` or `runner does not have the run` no longer counts here though its runner may still hold it. A run sent to a runner that is full all the same is answered 503 there, and `vapula run` tries that host again within its `--wait`.

A run that no host could ever take does not queue: it is answered 503 `no host can take the run` at once. That is judged against the hosts that are registered, enabled and in `compute.runners` at that moment, busy or silent or not: no such host has the labels (or `host` is not one of them), or `cpus` is above each one's cores and limit for one run, or `memory` is above each one's limit. A host that registers or is enabled a moment later is not waited for; ask again. An exclusive run whose hosts are all busy is not such a run: it queues.

### POST /api/v1/compute/runs/by-reference

```json
{"repository": "example-owner/lab", "commit": "0123456789abcdef0123456789abcdef01234567", "command": ["pytest", "-q"]}
```

Requires a repository in the client's configured repository globs, a full Git commit ID (40 or 64 hexadecimal characters), and a command as an argument array. Returns HTTP 202 with `{"run_id": "r-..."}` as soon as the run is recorded. The same client limits apply as for `POST /runs`. The dispatcher waits up to 120 seconds for a host, using one core and the runner's default image and limits. The command runs at the repository root. The CLI handles working-tree snapshots and `.vapula/run.toml` profiles.

The controller fetches the commit's gzip tar archive from Gitea with the controller's existing bot credentials. The archive must include the repository directory prefix and the requested commit ID in its Git tar metadata. The controller refuses archive redirects, verifies the commit ID, and removes the global tar metadata before handing the snapshot to the runner. The prepared snapshot is capped at 1 GiB compressed. The controller sends it with a runner ticket and starts a detached run. Check run status for placement, archive, or runner failures. If the controller restarts before handoff, the pending dispatch is lost and the run eventually settles through the router's queue and runner expiry checks.

### Compute MCP tools

The `/mcp` endpoint offers these tools when compute is enabled and the token has `may_run_compute`.

| Tool | Arguments | Result |
| --- | --- | --- |
| `compute_pool` | None | Pool hosts and queue length |
| `list_runs` | Optional `limit` (1–100, default 20) | The caller's recent runs, newest first |
| `submit_run` | `repository`, `commit`, `command` | The new run ID, with placement and dispatch continuing in the background |
| `run_status` | `run_id` | Run state, exit status, and output tail |
| `stop_run` | `run_id` | Updated run status after requesting cancellation |

### GET /api/v1/compute/runs/{id}

```json
{"id": "r-...", "state": "running", "host": "mlbox", "data_url": "http://192.168.1.20:8787",
 "command": ["pytest", "-q"], "requires": ["python"], "cores": 4, "pinned_host": "", "repo": "",
 "queued_at": 1763139700.0, "started_at": 1763139700.5, "finished_at": null, "exit_status": null,
 "failure_reason": "", "stop_requested": false, "timings": {}}
```

`state` is `queued`, `running` (given a host), `finished` (`exit_status` is the command's), `failed` (`failure_reason` says why) or `cancelled`. Reasons the router gives: `no host free`; `runner lost` (the run's runner sent no heartbeat for 30 seconds; `vapula run` exits 70); `runner does not have the run` (five and a half minutes after it was given a host the runner still does not list it, so its ticket can no longer start it). The last two are replaced by the runner's own result if one arrives later. These are found when any compute route is called, not on a timer. No ticket is ever in this answer.

With `?output=tail`, used by MCP `run_status`, the response also includes `output_tail` (up to the last 64 KiB of runner output). The controller uses the same per-client ticket rate limit as the ticket route. The field is null while the queue has no runner, after the runner's retention period, or when the tail cannot be retrieved. The run's recorded state and result remain available.

### GET /api/v1/compute/runs

`{"runs": [...]}`: the client's own runs, newest first. `?limit=` 1 to 100, default 20. Ended runs are retained for 7 days (`RUN_RETENTION_SECONDS`) before `Router.sweep` deletes their rows.

### POST /api/v1/compute/runs/{id}/stop

A queued run is cancelled at once. A running run is flagged (`stop_requested`), its runner is told on its next heartbeat, and the run becomes `cancelled` when the runner reports. Answers the run as above; stopping an ended run changes nothing.

### POST /api/v1/compute/runs/{id}/ticket

A fresh ticket for the client's own run, for a run that has outlived its first one. No body (or `{}`). 200, with `Cache-Control: no-store`:

```json
{"id": "r-...", "state": "running", "host": "mlbox", "data_url": "http://192.168.1.20:8787",
 "ticket": "v2....", "ticket_expires": 1763140300}
```

The ticket is signed for the run id and the client's name and for no run request (its request field is `-`; `runner/README.md`, "Tickets"). The runner takes it for the run's status, its declared outputs and cancel, and never for a start. It lasts five minutes. `vapula run` asks for one before it fetches the declared outputs of a run whose first ticket has expired.

It is a route of its own, and a POST, so that a ticket is never in the answer to a GET (which a proxy may cache and an access log may be taken to be harmless), and so that reading a run never mints a credential. Like the first ticket it is in this one answer only: not stored, not logged, not readable again; ask again for another.

| Status | When |
| --- | --- |
| 404 | Not this client's run, or no such run (the two read the same) |
| 409 | Nothing to sign for or with; `reason` says which: `run is queued` (no host yet), `run never had a host` (it ended while queued), `host is not a configured pool host` (the runner left `compute.runners`, so there is no secret), `run ended too long ago` |
| 429 | More than 30 fresh tickets for this client within 60 seconds (`"limit": "tickets"`, with `Retry-After`) |
| 400 | A body that is not empty or `{}` |

A ticket is signed while the run is `running` and for one hour after it ended, however it ended. The runner keeps a finished run's status and outputs for its `retain_seconds` (900 by default), which Vapula is not told; the hour covers a runner set to keep them longer, and a ticket for a run its runner has forgotten opens nothing there (404). A run failed as `runner lost` or `runner does not have the run` is given one too: the runner may be out of Vapula's sight and still within the client's, and the ticket is how the client reads or cancels the run there. The limit of 30 a minute is counted in memory, per client, over tickets actually signed; one run needs one every five minutes at most.

### GET /api/v1/compute/pool

Requires `may_run_compute` or `may_manage_compute`.

```json
{"queue": 0, "exclusive_labels": ["gpu"],
 "hosts": [{"name": "mlbox", "labels": ["python"], "cores": 16, "free_cores": 12,
  "memory_mb": 64000, "pressure": 2.5, "running": 1, "exclusive": false, "max_runs": 2, "max_run_cpus": 8.0,
  "max_run_memory_bytes": 8589934592, "enabled": true, "disabled_reason": "", "live": true,
  "busy": false, "busy_reason": "", "high_pressure": 20.0, "over_pressure": false,
  "host_cores": 24, "cores_in_use_elsewhere": 9.6, "idle_cores": 10.4,
  "runner_version": "0.1", "disk": {"warm_bytes": 0, "cache_bytes": 0}, "warm_slots": true}],
 "high_pressure": 20.0, "idle_slack": 0.5}
```

`live` says whether the host heartbeated within 15 seconds; `queue` counts queued runs. `cores` is what the host gives the pool over all its runs, `running` the runs Vapula has given it that have not ended, `exclusive` whether one of those takes the whole host (the host is then given nothing, whatever `free_cores` says), and `max_runs`, `max_run_cpus` and `max_run_memory_bytes` what its runner takes (null: the runner did not say, and there is no such limit). `exclusive_labels` is `compute.exclusive_labels`: the labels that take a whole host when a run requires them. `warm_slots` says whether the host's runner takes a request with `warm`, and the top-level `high_pressure` is `compute.high_pressure`. Per host, four things say why it is given no run now: `enabled` false with `disabled_reason` (the owner's words, or empty); `busy` true with `busy_reason` (its runner's one line, such as the lock file another process holds); `idle_cores` below the run's cores less the top-level `idle_slack`; and `over_pressure` true, its `pressure` being above its `high_pressure` (the pool's, or the host's own). A host whose runner is from before `busy` reads `busy` false. `host_cores` is all the cores the host has (`cores` is the part it gives the pool), `cores_in_use_elsewhere` how many of them work that Vapula did not start was using over about the last 30 seconds as its runner measured (what the runner's own runs used is not in it), and `idle_cores` is `host_cores` less `cores_in_use_elsewhere` less the cores of the host's running runs, never below 0. All three are null for a host whose runner does not say (an older runner, a kernel that does not tell, or a runner in its first seconds): every core then counts as idle. `vapula run --dry-run` prints the host Vapula would choose and, for each host that could take the run and is given none now, a line `passed over: NAME (why)`. With `?repo=` and `?tree=` (a request's `warm.repo` and `warm.tree`, at most 200 characters each), each host also has `slot`: whether it holds that tree's slot for the asking client with no run on it, as host choice sees it now. `vapula run --dry-run` asks this way. Other clients' run ids are not shown, and no slot key is.

### POST /api/v1/compute/hosts/register

Runner only. `{"labels": ["python"], "cores": 16, "memory_mb": 64000, "version": "0.1", "data_url": "http://192.168.1.20:8787", "max_runs": 2, "max_run_cpus": 8, "max_run_memory_bytes": 8589934592, "warm_slots": true}`. `cores` is the number of cores the host gives the pool over all its runs at once (a whole number, 1 to 4096). The last three are optional and say what the runner takes: the runs it holds at once (a whole number from 1), and the most cpus (a number) and memory (bytes) one run may ask for. A runner that leaves one out (a runner from before they existed) has no such limit as far as Vapula knows and is chosen by its cores alone; registering again without one forgets it. `busy` (optional, true or false) and `busy_reason` (optional, one printable line of at most 200 characters, kept only with `busy` true) say whether the host is doing work Vapula did not start, as in a heartbeat; a runner that leaves `busy` out is not busy. `host_cores` (optional, a whole number from 1 to 4096) and `cores_in_use_elsewhere` (optional, a number from 0 to 4096) are as in a heartbeat; a registration without them forgets them. `warm_slots` (optional, true or false) says the runner takes a request with `warm`; a runner that leaves it out is one from before warm slots, and is sent such a request only when no host says it takes them. Registering forgets the slots the host's heartbeats listed. The host's name is the runner's name in `compute.runners`; a `name` in the body must equal it (403). `data_url` must be `http://host:port` and nothing more: no other scheme, no credentials, path, query or fragment, not a wildcard or multicast address (400). It is not compared with the address the request came from: Vapula may sit behind a proxy, and a runner may listen on another interface than the one it calls from. Clients upload their working tree to this address, so a runner token is trusted with that, as the runner itself is. Registering counts as a heartbeat and does not re-enable a host the owner disabled. Answers `{"name", "enabled", "data_url", "heartbeat_seconds": 5}`.

### POST /api/v1/compute/hosts/heartbeat

Runner only. `{"pressure": 2.5, "running_runs": ["r-..."], "disk": {"warm_bytes": 0, "cache_bytes": 0}, "slots": [{"key": "af2893df266cfc7752f16f7d4a29e1b7", "free": true}]}`: the CPU pressure reading (or null), the run ids the runner holds, optionally its warm and cache disk use, and optionally the warm slots it holds: at most 64, each the 32 hex digits of the slot's key and whether no run holds it, each key once (400 otherwise). A heartbeat without `slots` keeps the last list. Optionally also `"busy": true, "busy_reason": "another process holds the lock file /home/bench/sundering-eval/lock"`: the host is doing work Vapula did not start, and is given no run until a heartbeat says otherwise. Each heartbeat sets it anew: one without `busy` (a runner from before it), or with `busy` false, says the host is not busy. The reason is shown with the pool and used for nothing. Optionally also `"host_cores": 12, "cores_in_use_elsewhere": 9.6`: all the cores the host has (a whole number from 1 to 4096), and how many of them work that is not the runner's own runs was using, averaged over about the last 30 seconds (a number from 0 to 4096; from `/proc/stat`, less what the runner's run containers used). Vapula gives the host a run only while `host_cores` less `cores_in_use_elsewhere` less the cores of the runs it has there covers the run. Each heartbeat sets both anew: one without them (a runner from before vap-oq6f.58, or one that cannot measure) says nothing, and every core of the host then counts as idle. What a runner lists is kept with its own host and read for that host alone: a runner can make its own host preferred for a tree, as it could by reporting less pressure, and can say nothing of another host. 409 for a host that has not registered (register again). Answers `{"stop": ["r-..."]}`: the listed runs of this host that their client stopped. A run of another host, or an id Vapula does not know, is never in it.

### POST /api/v1/compute/runs/{id}/result

Runner only, for a run given to its own host; any other id is 404. `{"state": "finished", "exit_status": 0, "timings": {"run": 41.2}}`, `{"state": "failed", "reason": "image pull failed"}` or `{"state": "cancelled"}`. Answers `{"recorded": true, "state": "finished"}`; a report for a run that already has a result answers 200 with `"recorded": false`, so a runner that retries can stop.

### POST /api/v1/compute/hosts/{name}/disable and POST /api/v1/compute/hosts/{name}/enable

Requires `may_manage_compute`. Takes a pool host out of (or puts it back into) scheduling without restarting the controller. `disable` accepts an optional `{"reason": "..."}` (up to 200 printable characters, shown in `GET /api/v1/compute/pool` and cleared on `enable`). Answers `{"host": "mlbox", "enabled": false, "disabled_reason": "..."}` or `404` for an unknown host. Also exposed via `vapula pool list`, `vapula pool disable <host> [--reason ...]`, and `vapula pool enable <host>`.
