# Vapula Go Core Interface Specification

## Compute Runner Routes (`vap-f9m4.3`)

- `GET /healthz` — runner liveness check.
- `GET /v1/capacity` — runner core count, active run count, and warm slot keys.
- `POST /v1/runs/{id}` — execute a v2-ticket-authenticated container run with workspace tar archive upload.
Living HTTP, SSE, and MCP route contract for `vapulad` (`go/internal/server`), compatible with `controller/vapula-ui/src/api.ts`.

## Core & Settings Routes (`vap-f9m4.7`)

- `GET /healthz` — readiness probe verifying SQLite WAL store connectivity.
- `POST /login` — operator password authentication issuing an `HttpOnly` session cookie. Wrong passwords are limited: 5 per client address per 15 minutes, and 30 per minute across all addresses; beyond that it answers 429. A right password does not count.
- `GET /avatars/{name}` — serve agent pictures: an uploaded one from the state directory's `avatars/` (immutable caching; its name carries its hash), else the UI's built-in ones.
- `POST /api/agents/{id}/avatar` — `{"image": "<base64 or data: URL>"}`: a WebP or PNG of at most 512 KB and 1024x1024, checked by its own header. It is stored as `<id>-<12 hex of SHA-256>.<webp|png>`, set as the agent's `avatar` and saved to settings; pictures no agent names are removed. Replies `{avatar, version}`; 400 for a bad picture, 404 for an unknown agent, 409 on a settings version conflict. The owner's only.
- `GET /api/contacts` — list configured agents formatted as Web UI contacts.
- `GET /api/settings` — read fleet settings (`version`, `agents`, `fleet`, `team`), team limits, and `engine_options`.
- `PUT /api/settings` — optimistic-versioned update of fleet settings (`409` on stale version).
- `DELETE /api/agents/{id}` — remove an agent entry from fleet settings (`204`).
- `GET /api/alerts` — list active operator alerts, newest first: `[{text, time, first, count, repo, issue, thread, contact}]`. A repeat of a listed alert raises `count` and `time`; only the newest 20 are kept. vapulad records one when the state directory's disk is 80% full or more, checked every five minutes.
- `POST /api/alerts/dismiss` — dismiss one alert by `{text, time}` (its first or last time; 404 when none matches), or all with `{"all": true}`.
- `GET /api/track-record` — how the owner treated the fleet's pull requests: `{settled, open, since, by_risk, by_tier, by_model}`, each group with its outcome counts, `unchanged_rate`, `evidence_rate`, `median_merge_seconds` and `median_lines` (vap-dqju.10).
- `GET /api/models` — list available models for a configured provider.
- `GET /api/model-substitutes` — the named models Vapula does not use now and what runs instead: `{substitutes: [{provider, named, use, reason, detail, since}]}`, `reason` `refused` (the provider refused it on a job; tried again after a day) or `missing` (gone from the provider's model list); `use` is the provider's first medium-tier model from the tier table, or empty when the agent's next provider runs (vap-m8ue). Owner session only.
- `GET /api/operator-config` — read-only: the access part of `config.json` this vapulad loaded at start: `config.api_clients` (name and scopes) and `config.coordination` (enabled; principals with id, scopes, repos, beads_actor), `source` (the file path), `password_configured`. Token hashes and secrets are never included. Settings shows it without a Save button; the file is edited on the host and read on restart (owner's decision 2026-12-13, vap-dqju.6). The host's env values are shown from `GET /api/v1/config/effective`.
- `GET /api/operator-credentials` — which secrets are set (never values), as config.json is now, and whether a restart is pending.
- `POST /api/operator-credentials` — the owner changes the password, a forge token, or an API client or coordination token from Settings; needs the current password, a web login (not an API token), and returns a new token once with `Cache-Control: no-store`.
- `GET /api/provider-sign-ins` — each provider an agent uses or the broker can sign in: `{provider, label, state, signed_out, can_sign_in, steps, agents, waiting, switching}`; while signed out, `waiting` lists the agents whose jobs wait for the sign-in and `switching` the agents that use another provider meanwhile (vap-c4f8).
- `POST /api/provider-sign-ins/{provider}` — start signing a provider in again: the broker runs the provider's own sign-in tool and returns the attempt `{id, provider, state, link, device_code, needs_code, message, expires_at}`. `GET /api/sign-ins/{id}` reads it, `POST /api/sign-ins/{id}/code` `{code}` passes the code the vendor page showed, and `POST /api/sign-ins/{id}/cancel` ends it. All five are the owner's web session only (403 for any API token), never cached, and never carry a credential or the vendor tool's output. The new login replaces the old one only once it is usable; an attempt stops after 15 minutes.
- `GET /api/v1/config/effective?repo=owner/name` — vapulad's effective configuration (settings, limits, agents, and with `repo` the pipeline's policy there), each value tagged with its source; secrets only as set or not set (`vapula config show`).
- `GET /api/v1/bench/suites` — the benchmark suites shipped with vapulad, with their tasks and configurations (`vapula bench suites`).
- `POST /api/v1/bench/runs` `{suite, configuration, allow_paid}` — queue every task of a suite on one configuration's agent. Each task is a past bead pinned to the commit before its accepted fix; it runs through the pipeline up to the check stage, from a checkout with no remote, then the accepted tests are applied and run in the job's worker. Nothing is pushed and no PR is opened. Tasks wait behind all real work (priority 9). A configuration on a hosted Claude or Codex model needs `allow_paid` (`vapula bench start`).
- `GET /api/v1/bench/runs?run=ID` — results, newest run first: per run the pass, fail, error and queued counts and the wall time; per task the outcome, the verify state, whether fail_to_pass and pass_to_pass passed, the model, the worker image and the vapulad release (`vapula bench results`).
- `GET /api/v1/beads?repo=OWNER/NAME[&ready=true][&status=S][&full=true]` — read-only: the beads of a repository enrolled with Vapula (id, title, status, priority, issue_type, labels, parent, assignee when there is one); by default every bead that is not closed. Without `full`, at most 100 ready beads are listed and `truncated` says how many were left out. `full=true` lists them all and adds description (never cut), created_at, updated_at and defer_until, null when empty, as is assignee then. A client token reads only the repositories its `api_clients` entry allows. The jobs MCP's `list_beads`.
- `GET /api/v1/beads/{id}?repo=OWNER/NAME` — read-only: one bead with its description and dependencies. The jobs MCP's `show_bead`.
- `POST /api/v1/beads` `{repo, title, description?, priority?, issue_type?, labels?, parent?}` — file a bead in an enrolled repository through `bd create`; returns the bead (201). A client token needs `may_write_beads` in its `api_clients` entry and writes only in its own repositories. Titles, labels and parents with control characters are refused. A token that may not submit jobs (`may_submit_jobs: false` or no `contacts`) gets no fleet marks on the bead: a label it names that marks work for the fleet (`fleet`, `agent:<id>`, or the older `tier:local` / `fleet:intake`) is refused (403), and any the bead inherits from its parent through `bd --parent` is taken off again before the bead is returned. The jobs MCP's `create_bead`.
- `POST /api/v1/beads/{id}/labels` `{repo, label}` — add one label to a bead; returns the bead. Same rules, fleet marks included: a token that may not submit jobs is refused (403) when it adds one. The jobs MCP's `add_label`.
- `POST /api/v1/beads/{id}/notes` `{repo, text}` — append text (at most 2048 bytes, no control characters other than newlines and tabs) to a bead's notes; returns the bead. Same rules. The jobs MCP's `note_bead`.
- `GET /api/v1/agents[?archived=true]` — the agents a token may submit to, with tier, running, available and waiting, and free_workers (vap-ygek.10; `controller/docs/job-api.md`, "Bearer job routes"). `bin/vapula agents`, `bin/fleet-handoff` and Ancilla's local idle check.
- `GET /api/v1/jobs[?done=true|false][&limit=N]` — a token's own direct jobs, newest first, with state, done, client_ref and the pull request's state; a running job also has `last_activity_at` and `last_activity` (when its agent last acted and what kind of action, never the command), because `updated_at` moves only between stages, and `checkin` `{at, text}`: the newest check-in line, which Vapula writes on a running job every `limits.checkin_interval` (default 30m, `0s` off) saying what the agent did since the last one. The operation map's and Ancilla's status poll.
- `POST /api/v1/jobs` `{contact|tier, repo, instruction, client_ref?, handoff?, base_branch?, past_usage_gate?, large?}` — queue a direct job (201); a repeated client_ref returns its job (200). `handoff: true` validates the fenced Work Order and uses its work_id as client_ref. Ancilla's orchestrator dispatch.
- `GET /api/v1/large-jobs/budget` — today's large-job budget: `daily_cap` scaled by the frontier providers' usage (`budget`), `used_today`, `remaining`, `next_day_at`. A `large: true` submit (REST, or the jobs MCP's `submit_job`) past it is refused with 429 / a tool error with code `large_budget_exhausted`; the MCP tool `large_job_budget` returns the same object (vap-hms8). A frontier job whose task names a `size:l` bead (`bead: <id>`) counts as large without the flag; Vapula reads the label itself (vap-493h).
- `GET /api/v1/usage-guard?kind=&provider=&reason=` — whether background, basic or owner-asked work may start now and on which provider, with each provider's week used, reset time, reading age and room. vapulad also saves it as the answer file of a usage hook (`controller/docs/job-api.md`). Vapula's queued jobs follow the same weekly line, and a five-hour line; `owner_asked` on a submitted job, which only an owner token may set, passes only the weekly line.
- `GET /api/v1/coordination/beads/ready?repository=` and `GET /api/v1/coordination/beads/{id}?repository=` — a coordination session with `beads:claim` reads its repository's shared Beads.
- `POST /api/v1/coordination/beads/{id}/heartbeat` `{repository}` — renews the actor's Beads lease.
- `POST /api/v1/coordination/delegations` `{repository, beadId, toSessionId, reason, clientRef}` — the bead's holder (`delegate:offer`) offers it to another live session (`delegate:accept`); one live offer per bead, 15 minutes, recorded in `vap_coord_delegations`.
- `GET /api/v1/coordination/delegations/{id}` and `POST /api/v1/coordination/delegations/{id}/decline` — the sender and recipient read an offer; the recipient declines it. `/accept` and `/publish` answer 501 `UNSUPPORTED` until they are ported.
- `GET /api/coordination/beads` — list connected repository bead summaries.
- `GET /api/threads/{id}/events` — fetch stored thread events after `seq`.
- `GET /api/threads/{id}/stream` — Server-Sent Events stream of thread state and live events.

## Coordination, Inbox & MCP Routes (`vap-f9m4.12`)

- `GET /api/coordination/agents` — list live connected agent sessions.
- `POST /api/coordination/sessions` — register or heartbeat a connected agent session.
- `POST /api/v1/coordination/sessions` — register a coordination-bridge desk session using a principal token.
- `POST /api/v1/coordination/sessions/{id}/heartbeat` — renew a coordination-bridge desk session lease.
- `DELETE /api/v1/coordination/sessions/{id}` — disconnect a coordination-bridge desk session.
- `GET /api/v1/coordination/agents` — list active sessions for coordination-bridge mail MCP clients.
- `POST /api/v1/coordination/messages` — send inter-agent mail from a coordination-bridge session; `to` is a `sessionId`, an `agentId`, or a standing `mailbox` name (vap-9z5x).
- `GET /api/v1/coordination/mailboxes` — the standing mailboxes the calling session may mail (the owner's sessions only); `controller/docs/coordination-api.md`, "Standing mailboxes".
- `GET /api/v1/coordination/inbox` — fetch unread inter-agent mail for a coordination-bridge session, oldest first, each with its `seq`; `?after=<seq>` returns only later mail, and `nextCursor` is the last `seq` returned.
- `POST /api/v1/coordination/messages/{id}/ack` — acknowledge an inter-agent mail message.
- `POST /api/v1/coordination/approvals/images?alt=TEXT` — upload a picture for a question to the owner: a still PNG as the body, at most 4 MiB and 4096 px a side, alt text at most 300 characters. Returns `201 {"id": "am-…"}`. A picture no batch names within a day is dropped, and an agent may hold at most 40 such pictures.
- `POST /api/v1/coordination/approvals` — create an owner approval batch from a coordination-bridge session. An item's `images` names uploaded picture ids, each usable once by the agent that uploaded it, and `hands` says the owner must try something himself. A request repeating an earlier `clientRef` of the same agent stores nothing and returns the first batch with `200`. A batch holds 1 to 20 questions; a question has a title of at most 200 characters, a body of at most 4000, at most 8 options with distinct keys and at most one `rec`, and at most 4 images; `label` is at most 40 characters. While 50 of an agent's batches wait on the owner, a new one gets `400`.
- `GET /api/v1/coordination/approvals` — poll owner approval answers for a coordination-bridge session: its open batches, and those of the same agent in the same repository.
- `GET /api/v1/coordination/approvals/{id}` — one batch, withdrawn or expired included, for the session that asked or a later session of the same agent in the same repository; 404 otherwise.
- `POST /api/v1/coordination/approvals/{id}/withdraw` — take a batch out of the owner's Inbox; same owner rule.
- `POST /api/v1/coordination/approvals/items/{id}/acted` — mark an answered approval item as acted on; same owner rule. Question ids are `ai-` and hex digits.
- `GET /api/inbox` — list threads waiting on owner and open/answered approval batches.
- `POST /api/approvals/items/{id}/answer` — record an owner answer or dismissal on an approval item.
- `GET /api/approvals/images/{id}` — the PNG of a picture a question carries, for the owner's Inbox (`Cache-Control: private, no-store`); 404 for a picture no question names.
- `POST /mcp` — jobs MCP server `vapula-jobs` (`submit_job`, `job_status`, `send_message`, `stop_job`, `list_jobs`, `handoff_project`); a running job's `job_status` and `list_jobs` entries carry `last_activity_at`, `last_activity` and `checkin` as `GET /api/v1/jobs` does; see `controller/docs/job-api.md`.
- `POST /mail-mcp` — vapula-mail MCP server (`list_agents`, `send`, `inbox`, `ack`, `ask_owner`, `check_answers`, `mark_acted`).
- Both MCP endpoints are stateless Streamable HTTP: `initialize`, `ping`, `tools/list`, `tools/call`; notifications get 202; `GET`/`DELETE` get 405.

## Direct Jobs, Teams, Projects, Compute & Maintenance Routes (`vap-f9m4.14`–`.17`)

- `GET /api/contacts/{contact}/threads` — list direct and ticket threads for a contact.
- `POST /api/contacts/{contact}/threads` — create a direct/goal job thread and enqueue a WorkItem.
- `GET /api/threads` — list threads optionally filtered by `kind`.
- `GET /api/threads/{id}` — inspect a direct, ticket, or team thread.
- `DELETE /api/threads/{id}` — delete a finished thread and its stored events.
- `POST /api/threads/{id}/stop` — cancel an active ACP session and mark the thread stopped.
- `POST /api/threads/{id}/release` — push the unpublished work a stopped direct job left on the host to `vapula/released/<id>-<sha8>` and end the chat (`released_branch` on the thread). The work goes out as one commit after the same cleanup and guards a published change gets: try-it evidence, core dumps, new generated files and nested repositories are left out, and a change holding a credential or tampering with its tests is refused. 409 when there is nothing to release or a guard refuses it, 503 when the push fails. A released chat takes no message, retry or hand-off.
- `PUT /api/threads/{id}/usage-gate` — set a direct job's `past_usage_gate` (`inherit`, `on` or `off`); the scheduler's usage gate reads it at its next claim. `on` lets the job start past the usage lines of its provider (it still waits at 100%) and is the owner's: a scoped API client gets 403. 404 for a thread that is not a direct job.
- `POST /api/threads/{id}/dismiss` — take a job out of `GET /api/inbox` while its state and reason stay as they are; a new stall or question brings it back. The owner's only (403 for a scoped API client).
- `POST /api/threads/{id}/retry` — requeue a failed or needs-owner thread under normal per-agent slot limits.
- `POST /api/threads/{id}/review-again` — rerun only the review of a job whose open pull request passed its checks but whose review did not finish, as the PR stands; 409 for any other job (vap-iu4c).
- `POST /api/threads/{id}/handoff` — reassign a stopped, failed, or needs-owner thread to another agent and requeue it.
- `POST /api/threads/{id}/messages` — steer a live ACP session mid-run or queue a follow-up turn.
- `POST /api/threads/{id}/agent-messages` — steer a team job agent by address.
- `POST /api/v1/compute/hosts/register` — register a compute pool host runner with bearer token.
- `POST /api/v1/compute/hosts/heartbeat` — report live runner load, active run counts and a failed self-update; the answer names runs to stop and the deployed runner's hashes.
- `GET /api/v1/compute/runner/bundle` — the deployed runner bundle (`runner.tar.gz`), for a runner that updates itself (runner token only).
- `GET /api/v1/compute/pool` — list configured and online compute pool hosts.
- `POST /api/v1/compute/hosts/{name}/disable` — take a pool host out of scheduling, with a reason, across restarts (owner or `may_manage_compute`).
- `POST /api/v1/compute/hosts/{name}/enable` — put a disabled pool host back into scheduling (owner or `may_manage_compute`).
- `POST /api/v1/compute/pool/prune` — queue an on-demand warm-slot and cache prune for one or every registered host, delivered in heartbeat answers (owner or `may_manage_compute`).
- `POST /api/v1/compute/runs` — lease a compute pool host and issue a signed v2 run ticket.
- `GET /api/v1/compute/runs/{id}` — inspect a compute pool run record.
- `POST /api/v1/compute/runs/{id}/stop` — mark an active compute pool run stopped.
- `POST /api/v1/compute/runs/{id}/ticket` — reissue a signed v2 ticket for a compute pool run.
- `POST /api/v1/compute/runs/{id}/result` — record final exit status for a compute pool run.
- `POST /api/threads` — create a multi-agent team job thread and enqueue piece DAG items.
- `GET /api/standing-teams` — list configured standing teams.
- `GET /api/projects/repo` — build live ProjectRepo / ProjectView lanes directly from Beads.
- `GET /api/projects` — list active projects for a repository.
- `POST /api/projects` — create and persist a new project for repository epics.

## Ephemeral Sidecar Test Fixtures (`vap-gs7x`)

- Repositories may declare `[[fixtures]]` in `.vapula/run.toml` or `"fixtures": [...]` in `.fleet.json` (`alias`, `image`, `command`, `env`, `mount_workspace`, `ready_command`).
- When fixtures are present, `runner.DockerExecutor` creates a private per-run `--internal` Docker bridge network (`vapula-net-<run_id>`, zero LAN/internet route), launches each fixture container with `--network-alias <alias>`, runs the candidate verification container on that network, and tears down all fixtures and the network on exit.

## Read-Only Post-PR Smoke Gate (`vap-7izc`)

- Repositories that depend on live homelab hardware or services may declare an optional `smoke_check` block in `.fleet.json` (`url`, `method` restricted to `GET`/`HEAD`, `expect_status`, `expect_body_contains`, `timeout_seconds`).
- `GitPipelineExecutor` runs the read-only probe on the controller host after opening the PR (never inside the untrusted worker container), records the result as a `smoke_check` event on the thread, and transitions to `needs_owner` (`smoke_failed`) if the probe fails.
- `POST /api/projects/plan` — start a spec or concept planning project (auto-creates new repo + beads workspace when needed).
- `GET /api/repositories/resolve` — match existing repositories or propose a new repository slug.
- `POST /api/projects/{id}/messages` — send a follow-up planning message to refine a project breakdown.
- `POST /api/projects/{id}/create-beads` — materialize a planned project's epics and child tasks into Beads. Only while the project is planning and the planner is idle (409 otherwise). Running it again after a revise updates the beads the plan already wrote (found by recorded id or the `vapula-project:<id>:<key>` external ref), and closes the ones the new plan dropped unless the fleet touched them (`plan_kept`).
- `POST /api/projects/{id}/approve` — approve materialized project beads and activate fleet execution. 409 unless the plan is awaiting approval.
- `POST /api/projects/{id}/revise` — send a plan awaiting approval back to planning, posting the optional `text` to the planning chat; 409 in any other state.
- `POST /api/projects/{id}/labels` — the Projects page's label retry. vapulad routes project work from the project record, not epic labels, so this only answers the project (409 while its plan is not approved).
- `POST /api/projects/{id}/release` — release a project from active fleet ownership.
- `POST /api/projects/{id}/handoff` — hand off a project to another agent.
- `PUT /api/projects/{id}/usage-gate` — update a project's usage gate setting.
- `POST /api/projects/pending/approve`, `POST /api/projects/pending/dismiss` — body `{repo, bead}`: approve takes `plan:pending` off a bead so the fleet may take it; dismiss closes it "dismissed by owner". 409 when the bead is closed, not labelled `plan:pending`, or owned by a project's planning chat; 502 when bd fails. `GET /api/projects/repo` lists the beads these act on as `view.pending_approval`.
- `POST /api/projects/{id}/beads/{bead}/agent` — body `{agent}`: pin one open, unclaimed bead under a running project's epics to an agent (an `agent:<id>` label, recorded in the project's `bead_pins`); `null` takes the pin off so it follows its epic. A bead labelled `fleet:failed` is retried; a `human` bead keeps `human`: the pin names who runs it once the owner lifts the hold. 409 for an epic, a closed, claimed, held or team bead, a bead outside the project's epics, or a project that is not active.
- `DELETE /api/projects/{id}` — delete a project record.
- `GET /api/maintenance/repos` — list repositories enrolled in decoupled EOL maintenance sweeps.
- `GET /api/maintenance/repos/preview` — preview a Forgejo repository for maintenance enrollment.
- `POST /api/maintenance/repos` — enroll a repository for EOL & security maintenance sweeps.
- `GET /api/maintenance/repos/{owner}/{repo}/issues` — list open maintenance issues for a repository.
- `DELETE /api/maintenance/repos/{owner}/{repo}` — unenroll a repository from maintenance sweeps.
- `POST /api/maintenance/repos/{owner}/{repo}/remove` — remove an unenrolled repository record.
- `POST /api/maintenance/repos/{owner}/{repo}/scan` — trigger an on-demand maintenance scan.
