# Vapula job API

Other services and agent sessions hand Vapula coding work through the jobs MCP server at `POST /mcp`. Each job is an ordinary direct thread: it shows in the Vapula UI under its contact, and the owner can steer, stop or retry it like any other thread. The compute pool's routes (`/api/v1/compute/...`) are documented below as well.

This file describes the Go `vapulad`. The Python controller this document used to describe (`/api/v1/jobs`, per-client scopes and limits, signed callbacks, the track record, `python3 -m vapula.apitoken`, the compute queue) was removed at the cutover (vap-gtqq); its text is in git history before vap-yk2y.5.

## Authentication

Every route below except the runner routes takes either of two credentials, checked by `requireAuth` (`go/internal/server/auth.go`):

- a bearer token whose SHA-256 hex is listed under `api_clients` in `~/.config/vapula/config.json` (`{"name": "...", "token_sha256": "..."}`); or
- the web app's session cookie.

A missing or wrong credential gets 401. An entry with `owner: true` acts as the owner. Any other entry is a scoped client (vap-g83q). A scoped client submits only to its `contacts` and `repos` (globs), sees and acts only on the jobs it submitted, and is held to `max_open_jobs` queued or running jobs (default 10; more gets 429 with `Retry-After: 60`). `may_submit_jobs: false` makes it read-only. Restart `vapula.service` after editing `config.json`.

Errors are JSON, `{"error": "...", "field": "...", "request_id": "..."}`, with the HTTP status.

## MCP server

`POST /mcp` on vapulad's port (8800) is the jobs MCP server (`vapula-jobs`): other agents (desk sessions, Hermes, Waygate's `vapula` namespace) use it to dispatch work to the fleet. Code: `go/internal/server/jobs_mcp.go` (tools), `go/internal/coord/mcp_protocol.go` (the protocol).

- **Transport.** Stateless Streamable HTTP, JSON only. Each POST carries one JSON-RPC 2.0 message and gets one `application/json` reply, or `202 Accepted` with no body for a notification such as `notifications/initialized`. There is no `Mcp-Session-Id` and no SSE stream, so `GET` and `DELETE` get 405. `initialize`, `ping`, `tools/list` and `tools/call` are answered. Supported protocol versions are `2025-11-25`, `2025-06-18` and `2025-03-26`; `initialize` echoes the client's version when it is one of these and otherwise answers with the newest.
- **Auth.** As in [Authentication](#authentication).
- **Origin.** A request carrying an `Origin` header whose host is not the request's own `Host` gets 403 (DNS rebinding). A request without the header passes; Claude Code and Waygate send none.
- **Errors.** A refusal (validation, an unknown agent, a route's error) is a tool result with `isError: true` whose text is the route's own message, without the route or its HTTP status. An unknown method is a JSON-RPC error.

Each tool replays the caller's request, with the caller's own `Authorization` and `Cookie` headers, onto the web app's route in-process, so the route's checks and side effects apply unchanged.

| Tool | Route | Arguments | Returns |
| --- | --- | --- | --- |
| `submit_job` | POST /api/contacts/{contact}/threads | `task`; `repo` as `owner/name`, or `new_repo: true` with `repo` as the new repository's name (or empty); optional `contact` (default `local`, must be a fleet agent) | The job: `job_id`, `kind`, `contact`, `repo`, `title`, `state`, `done`, `reason`, `kept` (what was kept or lost of unpublished work), `branch` (`vapula/<job id>` for a direct job), `pr_number`, `pr_url`, `created_at`, `updated_at` |
| `job_status` | GET /api/threads/{id} | `job_id` | The job; a running one also has `last_activity_at`, `last_activity` and `checkin` (below) |
| `send_message` | POST /api/threads/{id}/messages | `job_id`, `text` | `{"ok": true, "result": "delivered" or "queued"}`: a running agent gets it at once, a finished job runs again with it. Refused (an error result) for a finished job whose PR merged or closed: submit a new job instead |
| `stop_job` | POST /api/threads/{id}/stop | `job_id` | The job, `stopped`; a `done` or `failed` one stays as it was |
| `list_jobs` | GET /api/threads | optional `repo`, `state`, `limit` (default 20, at most 200) | `{"jobs": [...]}`, most recently updated first |
| `list_beads` | GET /api/v1/beads | `repo`, optional `status`, `ready`, `full` | `{"beads": [...]}`: id, title, status, priority, issue_type, labels, parent, assignee (left out when unassigned); read-only. Without `full`, at most 100 ready beads, and `truncated` says how many of how many are shown. `full` lists them all and adds description (never cut), created_at, updated_at, defer_until (null when empty, assignee too) |
| `show_bead` | GET /api/v1/beads/{id} | `repo`, `id` | The bead with its description and dependencies; read-only |
| `create_bead` | POST /api/v1/beads | `repo`, `title`; optional `description`, `priority` (0 to 4, default 2), `issue_type` (bd's built-in types, default `task`), `labels`, `parent` | The new bead. A client token needs `may_write_beads` and writes only in its own repositories. A title, label or parent with control characters is refused (a description may have newlines and tabs). A token that may not submit jobs gets no fleet marks: labels it names that mark work for the fleet (`fleet`, `agent:<id>`) are refused (403), and any the bead inherits from its parent through `bd --parent` are taken off before the bead is returned |
| `add_label` | POST /api/v1/beads/{id}/labels | `repo`, `id`, `label` | The bead with the label added; the same rules as `create_bead`, fleet marks included: a token that may not submit jobs is refused (403) when it adds one |
| `note_bead` | POST /api/v1/beads/{id}/notes | `repo`, `id`, `text` | The bead with `text` appended to its notes (`bd update --append-notes`); `text` is at most 2048 bytes, with no control characters other than newlines and tabs; the same rules as `create_bead` |
| `handoff_project` | POST /api/projects | `repo`, optional `epics` (ids; empty means every epic), `agent` (default `local`) | `{"project": {...}}`, or the repository's active project with `"existing": true` when it already has one. The repository is enrolled as an active project, and vapulad's intake loop queues its ready beads under those epics for the agent every 30 seconds (`docs/beads.md`, "Enroll a repo for fleet intake") |

A running job (`state` `running` or `publishing`) in `job_status` and `list_jobs` also carries, as `GET /api/v1/jobs` does: `last_activity_at`, when its agent last did something (an ISO time, null before its first event); `last_activity`, what kind of thing in words (`ran a command`, never the command itself); and `checkin`, Vapula's latest check-in line on the job as `{"at", "text"}`, or null. Vapula's own check-ins do not count as the agent's activity. A finished job has none of the three.

`done` is true once the job is neither `queued` nor `running`. A queued job also carries `queue`, which says why it has not started, using the same tests the scheduler applies: `blocker` is `slots` (its agent's `running` jobs fill its `slots`), `dependencies` (an earlier work item has not finished), `lock` (another job holds a lock it needs) empty (it starts on the scheduler's next pass), or `held`, `failed` or `needs_owner` when its work item stopped and will not start on its own; `reason` says the same in words, and `ahead` counts the jobs for the same agent queued before it. `GET /api/threads/{id}` returns the same `queue` field. A job with a pull request carries `pr_state`, read from the forge when asked: `open`, `merged`, `closed`, or `unknown` when the forge cannot be read; it is null without a PR. `state: done` with a PR says only that the job left one, so a caller deciding whether the work is finished should read `pr_state`. `state: blocked` means the agent ended with no commit and no pull request: it is not done, and an owner or supervisor is expected to act on it — send it a message (it runs again with the message) or retry it. `reason` is `No change made: ` followed by the agent's own answer. (A bead whose agent changes nothing still fails, with the agent's answer in the reason.) Jobs always run with the agent's own usage-gate setting (`inherit`). A bare repository name without `new_repo: true` is refused, so a typo cannot create a repository.

A client token with `max_open_jobs` (default 10) may have that many jobs queued or running at once. A submission past it is refused and nothing is created: HTTP 429 with `Retry-After: 60` and `{"error": "Not submitted: <client> already has N jobs queued or running, its limit (max_open_jobs N). Submit it again once one of them finishes, in about 60 seconds.", "code": "too_many_open_jobs", "open_jobs": N, "max_open_jobs": N, "retry_after_seconds": 60}`; over MCP, `submit_job` returns that message as an error result. Vapula does not retry it; the caller submits again. The owner's token has no cap.

A direct job can do the work of a bead in its own repository: put a line `bead: <id>` on its own in the task (one bead; nothing else on the line). When the job's PR merges, whether Vapula merges it or the owner does, Vapula closes that bead in the repository's enrolled beads database, with a reason naming the PR and the job. A PR closed without merging leaves the bead open with a note. A bead that is already closed, or that is not in the job's own repository, is left alone.

A job for a frontier agent whose `bead:` line names a bead labelled `size:l` is a large job: it counts against the day's large-job budget (`GET /api/v1/large-jobs/budget`) and is refused with 429 and code `large_budget_exhausted` past it, whether or not the request set `large: true` (vap-493h). `docs/runbook.md` describes the budget.

A client token writes beads only when its `api_clients` entry has `"may_write_beads": true` (default false); without it `create_bead`, `add_label` and `note_bead` are refused with `this token may not write beads` (HTTP 403) before anything runs. Reading beads needs no flag. Either way the token is held to the repositories its `repos` globs allow, and the repository must be enrolled with Vapula (otherwise 404). A token that may not submit jobs (`"may_submit_jobs": false`, or no `contacts`) may not hand work to the fleet through labels: marked work is fleet work, so a label it names that marks one (`fleet`, `agent:<id>`, or the older `tier:local` / `fleet:intake`) is refused with `this token may not submit jobs, so it may not put the fleet mark … on a bead` (403), and whatever a new bead inherits from its parent through `bd --parent` — the labels come down with the parent — is taken back off before the bead is returned.

The vapula-mail tools (`list_agents`, `send`, `inbox`, `ack`, `ask_owner`, `check_answers`, `mark_acted`, `withdraw_questions`) are a separate MCP server at `POST /mail-mcp`, with the same transport and auth. Workstation sessions reach mail through the coordination bridge's REST calls instead (`controller/docs/coordination-api.md`). A scoped client token is refused at `/mail-mcp` unless its entry names standing mailboxes (`"mailboxes": ["paperclip-supervisor"]`). It then reads, acks and sends only as those mailboxes ("Standing mailboxes" in `controller/docs/coordination-api.md`).

### Client setup

1. Give the client a bearer token: put the SHA-256 hex of a random token under `api_clients` in `~/.config/vapula/config.json` on the host and restart `vapula.service`.

2. Add the server, for example `claude mcp add --transport http vapula http://192.0.2.10:8800/mcp --header "Authorization: Bearer $VAPULA_TOKEN"`. Inside the session, `/mcp` should list `vapula` as connected with eight tools.

3. Check the endpoint by hand:

   ```bash
   curl -sS http://192.0.2.10:8800/mcp -H "Authorization: Bearer $VAPULA_TOKEN" \
     -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}'
   ```

Over plain HTTP the token travels in clear text; keep the port LAN-only.

## Bearer job routes

Plain HTTP routes, for callers that do not speak MCP (vap-ygek.10, vap-ygek.12): Ancilla's orchestrator, the operation map's status poll, `bin/vapula agents` and `bin/fleet-handoff`. Code: `go/internal/server/job_api_v1.go` and `orchestrator_budget.go`. Only what those callers use was ported from the Python controller; team and goal jobs, `new_repo`, `callback_url`, `GET /api/v1/jobs/{id}` and `/api/v1/owner-merge` are not served.

### GET /api/v1/agents

The agents this client may name as `contact`, in its `contacts` order (every agent for the owner), as `{"agents": [...], "free_workers": n}`. Archived agents are left out unless `?archived=true`. Each agent has `id`, `name`, `handle`, `tier` (`local` for an agent on the local model, else `frontier`), `provider` (`claude`, `codex`, `antigravity` or null), `engine`, `modes`, `archived`, `running` (its work items claimed, running or verifying now), `available` and `waiting`. `available` is true when a direct job given to it now would start rather than wait; otherwise `waiting` says why: `archived`, `works tickets only` (no `direct` mode) or its slots being full. `free_workers` sums the unused slots of the usable agents listed.

### GET /api/v1/jobs

The client's own direct jobs (every direct and team job for the owner), newest first, as `{"jobs": [<job>, ...]}`. `?done=true` or `?done=false` filters; `?limit=` caps the count (1-100, default 20). A job has `id`, `kind`, `contact`, `repo`, `state`, `done`, `reason`, `kept` (what was kept or lost of the job's unpublished work, apart from its report; empty when nothing to say), `pr_number`, `pr_url`, `pr_state` (`open`, `merged`, `closed` or `unknown` when the forge cannot be read; null without a PR), `branch`, `summary` (null), `client_ref`, `past_usage_gate`, `created_at`, `updated_at`, `url` (the thread in the UI when `VAPULA_PUBLIC_URL` is set, else null) and `base_branch` when the client chose one.

`state` is `queued`, `running`, `pr-open` (it ended with a pull request not merged yet), `merged`, `needs-you` (it needs the owner, or its pull request was closed unmerged), `blocked` (the agent ended with no commit and no pull request; `reason` carries its answer, and a message or retry runs it again), `done`, `failed` (also when it opened a pull request, named in `pr_number`) or `stopped`. `done` is false only while the job is queued (or held for room) or running. `branch` is the job's branch (`vapula/<id>`), null while it is queued.

### POST /api/v1/jobs

Queues a direct job and answers the job with 201.

| Field | Required | Notes |
| --- | --- | --- |
| `contact` | one of | An agent id in the client's `contacts` that takes direct jobs and is not archived |
| `tier` | one of | `local` or `frontier`: without `contact`, the first such agent the client may use |
| `repo` | yes | `owner/name`, inside the client's `repos` |
| `instruction` | yes | 1-8000 characters |
| `kind` | no | `direct` only |
| `client_ref` | no | The client's own id, up to 200 printable characters. A resend with the same `client_ref` answers the job it already made with 200, even at `max_open_jobs`. |
| `handoff` | no | `true`: the instruction carries an orchestrator Work Order (contract 1.x) in a fenced `` ```json opmodel-handoff `` block. It is validated (400 names the bad field), its `work_id` becomes the `client_ref` (a different `client_ref` is 400), and a work order re-issued under a new `approval_id` after its job was stopped or failed starts a new job that takes the `client_ref` over. |
| `base_branch` | no | An existing branch to start from; the pull request targets it, and the repository's integration branch is not used. Naming the default branch is the same as leaving it out. That branch's own `.fleet.json` decides whether Vapula merges. An unknown branch is 400 with field `base_branch`; 503 when the forge cannot say. |
| `start_from` | no | An existing branch of the repository to start from, such as work saved earlier on another branch. Vapula fetches it with its own forge access (the worker has none), puts the job's branch on its head and pushes it; the job still works on its own branch and its pull request targets the base. An unknown branch is 400 with field `start_from`. `submit_job` over MCP and `POST /api/contacts/{contact}/threads` take it too, and `POST /api/threads/{id}/retry` takes `{"start_from": "<branch>"}` to run a stopped job again from that branch. |
| `drill` | no | `true` marks a test run. Its end reaches no owner Inbox, page, feed or fault bead; the session that submitted it reads it with `job_status` or `GET /api/threads/{id}`. `submit_job` takes it too. |
| `past_usage_gate` | no | `inherit` (default), `off`, or `on` (owner only) |
| `owner_asked` | no | Only for a job the owner asked for: what they asked for, in a few words (up to 200 characters, logged at each start). The job passes the weekly usage line, not the five-hour line. Leave it out for work an automation, a schedule or another bot started on its own. Only an owner token may set it; a scoped client that sends it gets 403. `submit_job` and `POST /api/contacts/{contact}/threads` take it too, with the same rule. |

Any other field is refused with 400 naming it. The `client_ref` lookup, the open-job count and the insert run under one lock, so a retried POST never makes a second job.

### GET /api/v1/usage-guard

Whether work may start now, and on which provider. Every starter of background work asks it. It changes nothing; a start the owner asked for is written to vapulad's log. Any token may read it.

| Parameter | Meaning |
|---|---|
| `kind` | `background` (default), `basic` or `owner-asked`. The starter's own settings say what is basic (renewing sign-ins, alerts, backups, supervisor checks, restores, repairs of an outage); an agent does not choose it. Work an automation, a schedule or another bot started on its own is background. |
| `reason` | Required with `owner-asked`: what the owner asked for, in a few words. Logged (up to 200 characters). |
| `provider` | Optional: `claude`, `codex`, `gemini`. Without it the answer names the first provider with room. |

It answers 200 for yes and for no; 400 names a bad `kind`, `provider` or a missing `reason`.

```json
{"version": 1, "kind": "background", "allowed": false, "provider": "claude",
 "reason": "Claude has used 91 percent of its week, and background work stops at 90. Its week starts again Mon Jan 4 10:51 AM CST. Codex can take it (14 percent of its week used).",
 "providers": {
  "claude": {"limit_percent": 90, "used_percent": 91, "resets_at": "2027-01-04T16:51:00Z", "read_at": "2027-01-01T14:05:00Z", "age_seconds": 40, "has_room": false, "reason": "Claude has used 91 percent of its week, ..."},
  "codex": {"limit_percent": null, "used_percent": 14, "resets_at": "2027-01-06T12:00:00Z", "read_at": "2027-01-01T14:05:00Z", "age_seconds": 40, "has_room": true},
  "gemini": {"limit_percent": null, "resets_at": null, "has_room": true}}}
```

The rule:

- Only background work on a provider with a limit is held back: at or over the limit, or when the last good reading is older than `max_age_minutes` or missing.
- Basic work, work the owner asked for, and a provider without a limit never need a reading. A provider without a limit whose week is known to be at 100 percent has `has_room: false`, so nobody is sent there; naming it still answers yes.
- A provider that is signed out, refused a job for its usage limit, or is out of credits has `has_room: false`, limit or not, so nobody is sent there; naming one without a limit still answers yes, with the reason.
- A provider that cannot be read keeps its last good reading with its old `read_at`, and `reason` says what fails. The readings are kept in `<state dir>/usage-readings.json` across restarts.
- A provider never read has no `used_percent`. The broker does not read Gemini; vapulad reads its week with `agy -p /usage`, which starts no model run, in the worker image at most every 10 minutes. Without an Antigravity sign-in it has none. Only its week is read, so its five-hour line holds nothing.

Settings are `fleet.usage_guard` in the settings (`GET`/`PUT /api/settings`); what is left out takes these defaults, and the next save keeps them:

```json
{"max_age_minutes": 30, "answer_file": "~/.local/state/usage-guard/answer.json",
 "basic_clients": [],
 "providers": [{"name": "claude", "limit_percent": 90, "five_hour_limit_percent": 70},
   {"name": "codex", "five_hour_limit_percent": 70},
   {"name": "gemini", "source": "antigravity", "five_hour_limit_percent": 70}]}
```

`name` is what the answer calls a provider, `source` its name at the broker, and a provider without `limit_percent` has no limit. The order is the order work is offered in. Vapula's own queued jobs follow the same weekly line, and also `five_hour_limit_percent` of each provider (default 70), which this address does not judge. `basic_clients` names the API clients whose jobs are basic work; the repair of a red default branch that vapulad starts itself is basic too (runbook, "Usage gating").

**Answer file.** vapulad writes `answer_file` every 5 minutes on its own machine for a hook that may not use the network: `{"version": 1, "providers": {...}}`, the entries as above. `""` writes none. The reply of the address holds the same two fields, so another machine can save it as it is:

```sh
d=~/.local/state/usage-guard; mkdir -p "$d"
curl -fsS -m 20 -H @"$HEADER_FILE" "$VAPULA_URL/api/v1/usage-guard" -o "$d/answer.tmp" && mv "$d/answer.tmp" "$d/answer.json"
```

`HEADER_FILE` holds the line `Authorization: Bearer <token>`, mode 0600, so the token is not on the command line. A failed request leaves the old file, whose `read_at` then ages.

**Test configuration only.** `config.json` `"usage_guard": {"readings_file": "..."}` replaces the broker with a fake reader of that file (`{"claude": {"used_percent": 91, "resets_at": "...", "read_at": "..."}}`, keyed by `source`). `bin/tests/usage_guard_writer STATE FILE` writes an answer file in one state of the shared test with it.

## Goal jobs

Not served. `go/internal/jobs/direct.go` has the goal loop (`GoalSpec`, `RunGoalLoop`: up to `MaxIterations` evaluated iterations, keeping the best or all), but nothing in vapulad calls it and no route or MCP tool takes a goal. The design is in `docs/design.md` (vap-ec0r.9).

## Deploying

Jenkins runs `controller/deploy.sh` on every merge to `master`; `docs/runbook.md` describes it.

What each API client may do can come from a versioned file instead of hand edits (vap-g8kk). Name it in the install configuration as `FLEET_API_CLIENTS_FILE`. It is an `api-clients.json` of the form `{"clients": [{"name": ..., "repos": [...], "contacts": [...], "may_write_beads": true, "max_open_jobs": 3, ...}]}`; `docs/api-clients.example.json` shows one. Every key of an `api_clients` entry is allowed except `token_sha256`, because the file holds no secrets.

- deploy.sh checks the file with `vapula api-clients check FILE` on the host, installs it as `~/.config/vapula/api-clients.json`, and restarts vapulad when it changed.
- The check refuses an unknown key, a token hash, a repeated or missing name, or a repository that is not owner/name. The deploy then stops before the restart.
- At start, vapulad gives each `config.json` client the file's entry of the same name. The file's entry replaces everything about that client except its token hash.
- A client the file does not name keeps what `config.json` says.
- A name the file lists with no token in `config.json` cannot sign in, and vapulad logs it.
- If the installed file cannot be read, vapulad logs that and the clients keep their `config.json` settings, rather than losing access.

Tokens stay in `config.json` on the host. To add a client, put the SHA-256 hex of its token under `api_clients` there and give it an entry in the file. Team handoff from the beads server, which needed the Python scanner's own token, has no Go counterpart (see `docs/beads.md`).

## Compute offload

`bin/vapula run` (`docs/compute-offload.md`) asks vapulad for a pool host and a ticket, then sends the working tree straight to that host's runner; the tree and the output never pass through vapulad. The runner's wire protocol and ticket format are in `runner/README.md`. Code: `go/internal/server/compute_routes.go`.

The routes are always registered; `compute.enabled` is only reported by `GET /api/v1/compute/pool`. The router keeps hosts and runs in memory only, so a vapulad restart forgets every registration and run: runners get 409 on their next heartbeat and register again. A run's data goes straight between the client and its runner, so the run itself carries on through a restart. A run the runner still lists in its heartbeat's `running_runs`, or reports a result for, is recorded again under that host (a run recorded under another host is left alone), so its client can renew its ticket to fetch outputs.

### Configuration

`compute` in `~/.config/vapula/config.json`:

| Key | Meaning |
| --- | --- |
| `enabled` | Reported by `GET /api/v1/compute/pool`; nothing else reads it |
| `runners` | One entry per pool host: `name`, `token_sha256` (the hash of its runner token) and `ticket_secret` (signs that host's tickets). The secret is never logged or returned |
| `power` | The reading of the power supply the hosts share, and the limits held to it (`docs/compute-offload.md`, "Power") |

### Who may call what

The client routes take any credential in [Authentication](#authentication). The runner routes (`hosts/register`, `hosts/heartbeat`, `runs/{id}/result`) take only a runner token from `compute.runners`, and act as that runner's host. Any client may read, stop or get a ticket for any run.

### POST /api/v1/compute/runs

```json
{"request": {"command": ["go", "test", "./..."], "cpus": 4, "image": "run-go:local"},
 "requires": ["go"], "host": "pool-host-1", "repo": "example-owner/lab"}
```

| Field | Meaning |
| --- | --- |
| `request` | The run request exactly as the client will send it to the runner in `Vapula-Run` (`runner/README.md`, "Wire protocol"). The ticket is signed over these bytes. `cpus` and `memory`, when present, are read for host choice; a value that is not a positive number or size gets 400 |
| `requires` | Host labels the run needs |
| `host` | Run on this pool host only |
| `repo` | Bound into the ticket |
| `dry_run` | Choose a host and sign a ticket, but record no run |

Host choice (`go/internal/server/compute_capacity.go`, `compute_warm.go`, `compute_power.go`): among enabled hosts heard from within the last 5 minutes, not marked `busy`, carrying every label in `requires` (and matching `host`, when given), not barred by the power gate, fitting `cores`, `max_run_cpus`, `max_run_memory_bytes`, `max_runs`, and free cores, vapulad prefers a host holding a free warm slot for this tree, then one whose `warm_repository_max_bytes` allows the requested warm `max_bytes`, then the most free cores. There is no queue, no idle-core or CPU pressure filter, no exclusive-label lock, and no per-client compute limit: the answer comes at once.

201:

```json
{"run": {"id": "r-..."}, "run_id": "r-...", "host": "pool-host-1",
 "data_url": "http://192.0.2.20:8787", "ticket": "v2....", "ticket_expires": 1763140000}
```

Send the snapshot to `data_url` + `/v1/runs/<id>` with `Authorization: Vapula-Ticket <ticket>` within the ticket's five minutes.

| Status | When |
| --- | --- |
| 400 | Invalid JSON, or a `cpus` or `memory` that does not parse (`field` is `request`) |
| 503 | No online host can take it now, but a configured host that could is offline or has not registered since vapulad started (as right after a restart): `{"error": "no online compute pool host can take this run yet", "reason": "no host free"}` with `Retry-After: 5`. `vapula run` asks again until its `--wait` runs out, then exits 75 |
| 503 | The power supply's load is above the start limit, or a large run started too shortly before this one: `error` says which, `"reason": "no host free"` |
| 503 | No configured host could take it: every one with the labels (and the `host` pin) allows less in one run, or none has the labels: `{"error": "no pool host allows N cpus in one run", "reason": "no host can take the run"}` (or `no enabled pool host has labels [...]`). `vapula run` exits 75 at once |

### Warm slots in host choice

Runners list their slots in each heartbeat (`slots`) and their per-repository size overrides (`warm_repository_max_bytes`) at registration. When `request.warm` names `repo` and `tree`, vapulad computes the slot key (`go/internal/server/compute_warm.go`) and prefers a host holding that slot free, then one allowing `warm.max_bytes`, before breaking ties by free cores.

### GET /api/v1/compute/runs/{id}

The run as recorded: `{"id", "host", "data_url", "state", "command", "exit_code", "created_at"}`. `state` is `leased` when the run was handed out, `stopped` after a stop, and then whatever the runner's result says. 404 for a run vapulad does not hold: one from before its last restart is held again once its runner lists it in a heartbeat or reports its result. A run Vapula stopped itself, to protect the power supply, reads `failed` with the reason in `failure_reason`.

### POST /api/v1/compute/runs/{id}/stop

Marks the run `stopped` and answers `{"ok": true}`. Its runner is told at its next heartbeat that still lists the run, and cancels it. No ticket is needed, so this works however long the run has gone on.

### POST /api/v1/compute/runs/{id}/ticket

A fresh five-minute ticket for an existing run, signed for no run request, so the runner takes it for the run's status, outputs and cancel but never a start. Answers `{"host", "data_url", "ticket", "ticket_expires"}`; 404 for an unknown run.

### GET /api/v1/compute/pool

`{"enabled": <compute.enabled>, "configured_runners": N, "hosts": [...], "power": ...}`. `power` is null when `compute.power` is not configured, and otherwise `{"load": <percent or null>, "hold", "hold_large", "large_cpus"}`: `hold` says why no run starts now and `hold_large` why none of `large_cpus` cores or more does, each empty when nothing is held. `hosts` has one entry per registered host: `name`, `data_url`, `labels`, `cores`, `memory_mb`, `active_runs`, `running`, `free_cores`, `max_runs`, `busy`, `busy_reason`, `host_cores`, `cores_in_use_elsewhere`, `load_1m`, `runner_version`, `runner`, `images`, `update_error`, `enabled`, `disabled_reason`, `last_seen_at`, `max_run_cpus`, `max_run_memory_bytes`, `live`, `warm_slots`, `slot`, `slot_room`.

### POST /api/v1/compute/hosts/register

Runner only. `{"data_url", "labels", "cores", "memory_mb", "runner_version", "max_run_cpus", "max_run_memory_bytes"}`. The host's name is its runner's name in `compute.runners`. Registering replaces what vapulad knew of the host and sets its free cores to `cores`. Answers `{"ok": true, "host": NAME}`.

### POST /api/v1/compute/hosts/heartbeat

Runner only. `{"active_runs", "load_1m", "free_cores", "running_runs"}`; a `free_cores` of 0 or less leaves the last value. 409 for a host that has not registered since vapulad started (register again). `running_runs` lists the runs the runner holds, from upload until their result is reported. Answers `{"ok": true, "stop": [ids]}`: those of the listed runs that a client stopped, which the runner then cancels.

### POST /api/v1/compute/runs/{id}/result

Runner only. `{"state": "finished", "exit_code": 0}`. Records the state and exit code on the run, if vapulad holds it, and answers `{"ok": true}`.
