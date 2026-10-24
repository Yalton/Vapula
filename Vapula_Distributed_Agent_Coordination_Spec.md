# Vapula — Distributed Agent Coordination Subsystem

**Implementation specification:** v0.1
**Date:** 2026-10-20
**Status:** Proposed design; not implemented or validated against the full Vapula codebase
**Existing system:** Vapula (`README(2).md`, supplied by project owner)
**Target:** Self-hosted, provider-independent coordination of Vapula-managed and independently launched coding agents

**Project-specific implementation mapping:** [docs/superpowers/specs/2026-10-20-distributed-agent-coordination-vapula.md](docs/superpowers/specs/2026-10-20-distributed-agent-coordination-vapula.md). It supersedes the README-only source assumptions and proposed paths below where the current code differs.

> **Core decision:** Extend Vapula's existing controller and team messaging capabilities into a shared coordination service. Do **not** replace Vapula with Gas Town or install a second mandatory agent-mail server. Evaluate permissively licensed projects for reusable modules, adapters, algorithms, and tests.

---

## 1. Executive summary

Vapula currently launches named coding agents, runs direct and team jobs, schedules repository work, exposes a client-facing job API/MCP server, supports Beads/Dolt task tracking, and includes **job-scoped** team messaging through `/team-mcp`. This extension makes **independently started agents** first-class, temporary participants in that infrastructure.

A developer can open eight independent agents across three repositories, using different model providers and runtimes. Each authenticated agent automatically registers with Vapula, discovers the other *currently active* agents and their work, exchanges messages, negotiates Beads delegation, and optionally requests work from an existing Vapula-managed agent. No centralized AI "Mayor" is required: coordination policy is enforced centrally, but agents choose how to organize.

**Vapula remains the trusted control plane. Beads/Dolt remains the work authority. Gitea and CI remain code/review authorities.** Agent messages are coordination data, not permission to bypass these boundaries.

### Typical example

1. Three agents are in Repo A, three in Repo B, and two in Repo C; all appear under **Connected Agents**, grouped by repository and showing provider/runtime, current Bead, status, and capabilities.
2. Agent A sends a non-blocking API-contract question to Agent B. The message waits durably for B's next safe checkpoint.
3. Agent B offers Bead `api-29` to an agent working in Repo C. The recipient agrees to switch to Repo A. Vapula prepares the workspace, enforces repository permissions, and transfers the Bead assignment through the Beads adapter.
4. Agent C requests assistance from managed agent Forge. Vapula calls its existing usage/capacity broker. If provider quota is exhausted or the local inference slot is occupied, Vapula **rejects immediately with a reason**, without queuing the request.
5. Agent C closes its TUI; its session disappears from Connected Agents. Undelivered messages and task evidence survive under configured retention and Beads/Gitea policy. On reconnect, it appears as a new live session.

### Goals

- Automatic, authenticated **registration / heartbeat / removal** of independently launched agents.
- Global, live **agent discovery** with working repository, Bead, status, capabilities, and ability to contact.
- **Asynchronous-by-default messaging** with bounded, safe urgent delivery.
- Agent-to-agent **Beads delegation** across runtime/provider/repository boundaries.
- Shared work between **Vapula-launched workers and external agents**, respecting Beads ownership and existing CI.
- Agents may **request Vapula workers** through capacity-aware admission, never bypassing the existing broker.
- Integrate **OpenCode first**, then add other runtime adapters; support the proposed **BeadLoop** plugin without depending on it.
- A separate **Connected Agents** section in the existing web UI. Rolling message history, not permanent chat retention.

### Explicit non-goals (v0.1)

- New mandatory centralized AI orchestrator, leader election service, or forced managed-team structure.
- Replacing the current `/mcp`, `/team-mcp`, repository scanner, worker launcher, PR process, or Gitea CI.
- Automatically merging agent code to default branches.
- Automatically giving arbitrary agents access to every repository or credentials just because they registered.
- Persisting offline external agents in the *live* agent roster.
- Cross-internet public federation, a full A2A implementation, or a generalized multi-tenant enterprise permissions system.
- A complete analytics/control-plane dashboard beyond the initial Connected Agents page.

---

## 2. What already exists — verified from the supplied Vapula README

| Existing Vapula feature | Preserve and extend |
| --- | --- |
| Direct/managed team jobs | Preserve execution and team lead/builder/reviewer options; extend the participant model to include external sessions. |
| Client job API and `POST /mcp` | Preserve for job submission, status and scoped clients. Add coordination tools with new scopes rather than silently broadening old tokens. |
| Worker-only `POST /team-mcp` | **First reuse candidate:** extract/generalize existing message/inbox primitives into a shared service; continue exposing the existing tools to existing workers. |
| Beads shared server, enrolled repositories | Preserve opt-in enrollment, work readiness, dependency semantics and authoritative ownership. |
| Deterministic scanner/scheduler | Preserve issue discovery, claims, retries and launch policies. Coordinate new handoffs with the scanner rather than bypassing it. |
| Gitea + CI + PR checks | Preserve reviews, branch/integration checks, and human merge gates. |
| Named contacts and credential broker | Preserve user-managed agent definitions, allowed modes, frontier allowance checks and local model capacity controls. |
| Vapula stored conversations | Reuse persistence patterns but apply *rolling retention* to new inter-agent conversations. |
| Existing web navigation | Add Connected Agents separately from the named managed-agent roster. |

**Source limitation:** Only the supplied README and screenshot were reviewed. The internal schema, source language, existing database, authorization internals, and exact `/team-mcp` implementation were *not* available. Every repository path below is a **proposed** destination unless explicitly noted as existing in the README.

### Existing relevant paths named in the README

- `controller/` — server, web UI, fleet, team engine, worker broker and tests.
- `controller/docs/job-api.md` — existing API/MCP contract; read before adding scopes/endpoints.
- `docs/design.md` — scheduling and trust boundaries.
- `docs/beads.md` — Beads enrollment and handoff semantics.
- `docs/runbook.md` — actual deployment configuration.
- `bin/` — workstation tooling.

**Before coding:** inspect these files and the active implementation to map existing persistence, authentication, events, scheduler and messaging services. Prefer modifying existing modules over duplicating them.

---

## 3. Architecture and ownership boundaries

```mermaid
flowchart TB
  subgraph Clients[Agent runtimes on user machines]
    OC[OpenCode + Coordination Adapter]
    CC[Claude Code + Hook/Adapter]
    CX[Codex/Other + CLI or ACP Adapter]
  end
  subgraph Vapula[Vapula Controller on devhost]
    CP[Authenticated Coordination API + MCP]
    REG[Live Registry + Session Leases]
    MSG[Durable Messages + Event Outbox]
    DEL[Delegation Coordinator]
    BROKER[Existing Worker/Quota Broker]
    TEAM[Existing Team Messaging Adapter]
    UI[Connected Agents UI]
  end
  subgraph Authorities[Existing external authorities]
    BD[Beads / Dolt per enrolled repo]
    GT[Gitea / Git / CI]
  end
  OC --> CP
  CC --> CP
  CX --> CP
  CP --> REG
  CP --> MSG
  CP --> DEL
  CP --> BROKER
  CP --> TEAM
  DEL <--> BD
  BROKER <--> BD
  BROKER <--> GT
  UI --> REG
  UI --> MSG
```

### Required separation of concerns

1. **Agent identity** (`agent_id`): stable installation/principal identity; may connect again later. Never use mutable display names or model names as authoritative identity.
2. **Agent session** (`session_id`): one active runtime instance/connection. Only live sessions appear in Connected Agents. A reconnect uses a new session ID.
3. **Repo identity** (`repo_id`): canonical Vapula/Gitea repository identity, never only an agent-supplied absolute path.
4. **Task identity** (`repo_id`, `bead_id`): project-scoped; do not assume globally unique short IDs.
5. **Task ownership**: stored in Beads/Dolt, not in messages or a conflicting Vapula task table.
6. **Message ownership**: Vapula coordination store; messages may include task links, but don't mutate Beads as a side effect.
7. **Execution ownership**: the runtime performs code edits, the plugin mediates session-specific delivery, and the existing Vapula scheduler governs managed-worker launches.
8. **Verification ownership**: CI and prescribed acceptance tests, never sender/recipient self-reported success.

### Transport choices

- **Control/management:** Vapula HTTPS/HTTP JSON API plus a namespaced MCP surface.
- **Push:** authorized server-to-adapter **SSE** with monotonically ordered event cursors and replay; polling fallback.
- **MCP:** agent-facing tools for register/discover/message/delegate/help. MCP does *not* by itself force an active agent to notice a new message.
- **Runtime-specific delivery:** OpenCode SDK/plugin hooks first; Claude/Codex adapters later. ACP may be useful for client↔runtime control, but is **not** the messaging fabric.
- **A2A:** optional future federation/delegation boundary; not required between agents already sharing Vapula.

**Deployment:** add this as a subsystem in the *existing* Vapula controller deployment on devhost, backed initially by whichever transactional database Vapula already operates. Avoid a new database engine or Rust daemon unless evaluation proves the reuse savings exceed integration/operational costs.

---

## 4. Agent lifecycle, discovery and capabilities

### 4.1 Session state machine

```text
UNREGISTERED
    |
    | authenticated registration (auto-approved)
    v
ACTIVE / IDLE / WORKING / BLOCKED / AWAITING_REPLY
    |      ^
    |      | heartbeat/status update
    |      |
    +------+
    |
    +-- graceful disconnect -----------------> REMOVED_FROM_ACTIVE_ROSTER
    +-- missed heartbeat beyond lease TTL ---> REMOVED_FROM_ACTIVE_ROSTER
    +-- revoked credential ------------------> REMOVED_FROM_ACTIVE_ROSTER

Reconnection = a NEW session registered under the same stable agent identity.
```

- **Default policy:** authenticated external agents join automatically; no manual approval queue.
- **Visibility:** graceful disconnect removes the session immediately. Abrupt disconnect removes it at heartbeat lease expiry. No separate offline sidebar or ghost row.
- **Starting point:** heartbeat every **10 seconds**, lease expiry after **30 seconds**; configurable. These are initial tunables, not guarantees.
- **Leases:** use server-side time. Any status update must be bound to its session token and monotonic connection generation. Stale heartbeats must not resurrect replaced sessions.
- **Orphan Bead handling:** disappearing from UI **does not release a claimed Bead automatically**. Record potential orphan work for deterministic reconciliation, honoring durable ownership and any worktree/PR state.
- **Multiple sessions:** a machine or user may have several active instances with the same runtime/provider; every active session is independently visible/addressable.
- **Repo enrollment:** an authenticated agent can register from an unenrolled repo, but Beads/fleet execution capabilities are unavailable until project enrollment and permission checks succeed.

### 4.2 Registration payload (proposed wire shape)

```typescript
interface RegisterSessionRequest {
  schemaVersion: 1;
  installationId: string;          // stable per adapter installation; not proof of auth
  runtime: "opencode" | "claude-code" | "codex" | string;
  model?: { provider: string; id: string; contextTokens?: number };
  repository?: { canonicalRemote?: string; branch?: string; worktreeId?: string };
  reportedCapabilities: {
    tools: string[];               // e.g. shell, serena, playwright, beads
    languages?: string[];
    supportsSafePause: boolean;
    supportsPromptInjection: boolean;
    supportsWorkspaceSwitch: boolean;
  };
  adapterVersion: string;
}

interface RegisterSessionResponse {
  agentId: string;                  // server-issued, principal-scoped
  sessionId: string;                // server-issued per active instance
  sessionToken: string;             // short-lived, bound to this session
  heartbeatIntervalSeconds: number;
  leaseSeconds: number;
  eventCursor: string;
  approvedRepositoryIds: string[];  // from server authorization; never trusted from request
}
```

### 4.3 Capability discovery, not manual assignment

1. **Observe:** runtime name, configured model, installed tools/MCPs, repository language manifests, available operations; mark them as self-reported or server-observed.
2. **Verify:** record successful, independently checked task outcomes and eligible tool usage, with a sample count and confidence indication.
3. **Recompute:** update after runtime/model/tool changes, reconnect, and CI-backed completions.
4. **Match:** suggest candidates for delegation from repo access + task relevance + availability; do **not** hard-reject a capable agent solely for lacking past observations.
5. **Never trust:** a free-form model claim of expertise, a claimed context-window size without provider evidence, or a self-reported task success as evidence of competence.

Suggested display: `Typescript (verified: 7 tasks)`, `Serena (detected)`, `Rust (self-reported)`. No predictive performance ranking in V1.

---

## 5. Messaging and notifications

### 5.1 Contract

Messages are **durable, asynchronous, threaded, addressed to one or several authenticated agent principals or sessions**, and scoped to authorized repositories/projects. The server supports replies and conversation history until retention expiry.

```typescript
type Priority = "normal" | "urgent" | "critical";
interface AgentMessage {
  id: string;
  threadId: string;
  sender: { agentId: string; sessionId: string };
  recipients: Array<{ agentId: string; sessionId?: string }>;
  repoScope?: string[];             // server-validated repo IDs
  bead?: { repoId: string; beadId: string };
  subject?: string;
  body: string;
  priority: Priority;
  createdAt: string;
  expiresAt: string;
  correlationId?: string;
  idempotencyKey?: string;
  deliveryState?: "queued" | "delivered" | "read" | "expired";
}
```

**Default delivery:** queue message; recipient adapter notices via SSE and injects it **after the current action/turn** or at a task checkpoint. A sender does not get to issue shell commands on another agent via messages.

**Urgent:** adapter surfaces a notification as soon as it can safely inject at a boundary (not in the middle of a tool write, Git operation, or CI step). If safe injection is unavailable, display an urgent notification in the TUI and retain it in the inbox; no false delivery guarantee.

**Critical:** reserved for privileged, policy-authorized pause/cancel requests, not arbitrary agent-to-agent interrupt. V1 may expose it only for the human/operator/controller. All interrupt requests are acknowledged and audited, and the runtime adapter may report `UNSUPPORTED`.

### 5.2 Durable delivery semantics

- Each recipient has a **server-generated, monotonically ordered delivery cursor**.
- Write message, recipient records and outbox event **in one transaction**.
- Client stores `last_processed_cursor` locally and advances it **only after** successful handling.
- Reconnecting clients replay unacknowledged events up to retention limits.
- Delivery is **at least once**; clients deduplicate by message ID. Never promise exactly once prompt injection.
- Replies preserve thread and optional Bead correlation.
- Senders receive a rejected/expired event if delivery is impossible or authorization fails; delivery acknowledgment ≠ model action completed.
- Messages addressed to a stable agent may wait for its later session until expiration. Messages bound to a retired **session** should not be automatically routed to a new session unless the sender requested stable-agent routing.

### 5.3 Retention

- Default inter-agent message retention: **30 days**, configurable (e.g. 7–90).
- Scheduled deletion of expired message bodies, delivery metadata and attachments; provide bounded max messages/bytes per thread.
- Keep minimal aggregate operational metrics and necessary security audit records only as policy requires.
- Critical engineering decisions, acceptance test results, PR URLs, and handoff notes should be **summarized into Beads/Gitea artifacts**, not depend on expiring mail.
- Connected Agents shows only **active sessions**, regardless of whether their old messages still exist.

---

## 6. Beads delegation and cross-repository work

### 6.1 Authoritative principles

- Shared Dolt infrastructure can host **separate Beads project databases**. Do not conflate "one Dolt server" with "one global Beads queue".
- Address tasks by (`repo_id`, `bead_id`) and resolve against that project's Beads store.
- Use Beads ready/dependency and claim semantics. Prefer official `bd` commands or a validated Beads adapter over direct schema edits.
- Existing Vapula scanner and external agents must coordinate through a shared ownership contract.
- A Bead **stays in its originating repository** when delegated to an agent currently working in another repository. Delegation changes *executor/assignee*, not the task's canonical project.

### 6.2 Negotiated delegation workflow

```mermaid
sequenceDiagram
  participant A as Offering Agent
  participant V as Vapula Coordination
  participant B as Receiving Agent
  participant D as Beads / Dolt
  A->>V: propose(bead, target session)
  V->>D: read task, current owner, deps, revision
  V->>B: offer with scope and worktree requirements
  B->>V: accept (or decline)
  V->>V: check target repo access and workspace capability
  V->>D: guarded ownership transfer / claim
  D-->>V: authoritative result
  V-->>A: committed or failed
  V-->>B: start only if committed
```

**Delegation states:** `PROPOSED → ACCEPTED → PREPARING → COMMITTED` or `DECLINED / EXPIRED / FAILED / CANCELLED`.

**Important implementation risk:** `bd update --claim` is designed for claiming available work, but **do not assume it provides atomic compare-and-swap transfer of an already-owned Bead**. The adapter must prove or implement guarded reassignment using the actual installed Beads/Dolt version before enabling multi-agent delegation. Use Beads' public transactional APIs/commands when possible. A controller-side per-Bead lock helps coordinate cooperating Vapula clients, but is not by itself protection against out-of-band Beads writers. Always reread/revalidate ownership after transfer. If safe transfer is unavailable, reject with `UNSUPPORTED_ATOMIC_TRANSFER` rather than race.

**Protocol safeguards:**

- A delegation offer does not automatically change the Bead's owner.
- Receiver must explicitly accept before assignment.
- Controller verifies repo read/write permission and readiness/dependencies at commit time.
- No agent starts edits until the ownership transition is confirmed.
- Use idempotency keys and a per-Bead coordination fence to prevent duplicate accept/close races.
- Initiator discontinues editing at an agreed handoff checkpoint; never let two agents believe they hold exclusive ownership.
- On target workspace setup failure, leave/recover the prior assignment and mark delegation failed.
- On disconnect during handoff, persist the handoff state for reconciliation rather than silently losing the Bead.

### 6.3 Cross-repo delegation

Suppose recipient is based in `repo-C` but Bead belongs to `repo-A`:

1. Resolve `repo-A` to an **enrolled, authorized canonical repository**.
2. The recipient's runtime declares `supportsWorkspaceSwitch` and workspace-switch policy; otherwise dispatch an authorized Vapula worker in `repo-A` or decline the offer.
3. Create or select an isolated Git worktree/checkout for `repo-A`. The receiver must not start modifying it before the protected handoff commits.
4. Deliver the task spec/Bead context and repository checkout/worktree location through a trusted adapter envelope, not a shell command in an untrusted chat message.
5. Execute and verify against **repo-A's** CI, policies and source control; file or PR links belong to repo-A.
6. Revert to the original runtime workspace when the cross-repo engagement ends, if supported.

### 6.4 Concurrency and file conflict signals

- One claimed Bead per executing agent by default; configurable when the runtime truly supports parallel work.
- Separate Git worktrees for concurrently editing agents.
- Optional, advisory **file/path claims** to signal likely conflicts; they are not hard mutual exclusion over Git.
- Detect overlapping changed files, branches, and incompatible interface changes. Coordinate via messages and resolve through tests/PR review.
- CI is the source of verified completion; closing a Bead must use whichever evidence gate applies to its origin repository.

---

## 7. Requests for help from named Vapula agents

External agents can request that Vapula spin up a managed worker (Forge, Clio, Vector, Nova, or an explicitly allowed available alternative) to perform a defined task or assist with a Bead.

### Admission sequence (strict, before job creation)

1. Authenticate the requesting session; verify `spawn:request` capability and repository authorization.
2. Resolve requested managed agent/engine/model. Only use an alternate when explicitly authorized by the request/policy.
3. Ask Vapula's **existing** credential/quota broker about current frontier allowance, or its existing local inference concurrency controller for local capacity.
4. Reserve one capacity slot/token **atomically** with admission to avoid double booking two simultaneous callers.
5. Only after reservation succeeds, create an existing Vapula job with scoped repo, task context, Bead link and return the normal job ID.
6. Release reservation when launch fails, job finishes, or policy cancels it; enforce TTL/reaper for crash recovery.

**Strict rejection requirements:**

- `FRONTIER_QUOTA_EXHAUSTED` — 429 (or existing API's standard error code); no queued job.
- `LOCAL_MODEL_BUSY` — 409; no queued job.
- `WORKER_LIMIT_REACHED` — 409; no queued job.
- `REPOSITORY_NOT_AUTHORIZED` — 403.
- `MODEL_UNAVAILABLE` / `AGENT_MODE_NOT_ALLOWED` — 422/409 as appropriate.
- Capacity query unhealthy or reservation unavailable — **fail closed**, never optimistically spawn.

Respond with structured error details, optional non-binding `retryAfterSeconds` if Vapula can determine it, and which resource blocked admission. Existing managed-team worker scheduling remains unchanged for ordinary Vapula jobs unless intentionally refactored.

### Assistance vs ownership transfer

- **Ask a question/review:** create a bounded Vapula direct job; existing Bead ownership remains with requesting agent.
- **Delegate actual work:** use section 6's Beads handoff first; receiving worker must own/claim the work it will implement.
- Do not let multiple agents write to the same branch to "help" unless an explicitly coordinated worktree/merge strategy is used.

---

## 8. API / MCP contract (proposed v1)

**Preferred design:** Add authenticated JSON endpoints under `/api/coordination/v1/*` and expose agent-facing wrappers through `POST /coordination-mcp` (Streamable HTTP MCP) or a **namespaced extension** to the existing `/mcp` if its token scopes can be isolated. Keep `/team-mcp` backward-compatible by routing its current tools into the new messaging core using an internal adapter.

Do **not** treat these route names as existing. Validate against `controller/docs/job-api.md` and current route conventions before implementation.

### 8.1 HTTP endpoints

| Method | Proposed route | Meaning |
| --- | --- | --- |
| `POST` | `/api/coordination/v1/sessions` | Register and obtain scoped session token |
| `POST` | `/api/coordination/v1/sessions/{sessionId}/heartbeat` | Renew lease, update status/current work |
| `DELETE` | `/api/coordination/v1/sessions/{sessionId}` | Disconnect/remove from active roster |
| `GET` | `/api/coordination/v1/agents` | List *active* authorized agents; filter by repo/status/capability |
| `GET` | `/api/coordination/v1/agents/{sessionId}` | Agent detail and current Bead |
| `POST` | `/api/coordination/v1/messages` | Send thread message |
| `GET` | `/api/coordination/v1/inbox?cursor=...` | Fetch recipient mail/events |
| `POST` | `/api/coordination/v1/messages/{id}/ack` | Mark handled/read |
| `GET` | `/api/coordination/v1/events?after=...` | SSE events, scoped per session, resumable |
| `POST` | `/api/coordination/v1/delegations` | Offer Bead delegation |
| `POST` | `/api/coordination/v1/delegations/{id}/accept` | Accept and attempt guarded handoff |
| `POST` | `/api/coordination/v1/delegations/{id}/decline` | Decline offer |
| `GET` | `/api/coordination/v1/delegations/{id}` | Delegation state and error evidence |
| `POST` | `/api/coordination/v1/assistance` | Admit/reject a managed worker request |
| `POST` | `/api/coordination/v1/interruptions` | Policy-controlled safe pause/cancel request |

### 8.2 MCP tool façade

```typescript
// Tools wrap the HTTP/service-layer use cases; they do not duplicate persistence.
coord_register_session(...)
coord_heartbeat(...)
coord_list_agents({ repositoryId?, status?, capability? })
coord_get_agent({ sessionId })
coord_send_message({ toAgentId, subject?, body, priority?, threadId?, bead? })
coord_read_inbox({ cursor?, limit? })
coord_offer_bead({ repoId, beadId, toAgentId, idempotencyKey })
coord_accept_bead({ delegationId })
coord_decline_bead({ delegationId, reason? })
coord_request_assistance({ managedAgentId?, repoId, bead?, instruction, idempotencyKey })
coord_get_assistance_status({ jobId })
```

**Agent registration is primarily an adapter responsibility** (automatic when session starts), not something the model must remember to request. Model-invokable tools are appropriate for finding peers, messaging, replying, offering/accepting work, and asking for help.

### 8.3 Example message and delegation

```json
{
  "toAgentId": "agent_6af8",
  "subject": "Confirm pagination response",
  "body": "Does the endpoint return nextCursor or next_page?",
  "priority": "normal",
  "threadId": "thread_api_29",
  "bead": { "repoId": "gitea:org/backend", "beadId": "api-29" },
  "idempotencyKey": "ask-api-29-v1"
}
```

```json
{
  "repoId": "gitea:org/backend",
  "beadId": "api-29",
  "toAgentId": "agent_48fa",
  "reason": "Please implement this endpoint; UI is waiting on its contract",
  "requiredWorkspace": "gitea:org/backend",
  "idempotencyKey": "delegate-api-29-to-agent_48fa"
}
```

### 8.4 Error and idempotency rules

- Standard machine-readable envelope: `{code, message, retryable, details, correlationId}`.
- Same `(authenticated principal, idempotencyKey, operation)` returns same logical result; changed payload with same key is a conflict.
- Every permission check runs server-side; authenticated caller can never supply another agent's effective identity.
- Paged inbox/directory calls must have bounds and server-driven cursors.
- Protocol version negotiation and adapter minimum versions prevent silent drift.

---

## 9. Runtime adapters

### 9.1 OpenCode plugin — first target

**Use documented OpenCode plugin event hooks, `@opencode-ai/plugin`, and the SDK client** rather than patching OpenCode itself. Relevant official events include `session.created`, `session.idle`, `session.compacted`, `session.error`, and `session.status`; OpenCode's SDK exposes session prompting and TUI controls. The exact safe injection behavior must be tested against the installed release.

Proposed local adapter responsibilities:

- On startup/session create: authenticate to Vapula, register session, identify repo/runtime/model, probe tools/capabilities.
- Heartbeat status/current Bead; report active/idle/blocked while process is alive.
- Subscribe to SSE inbox with durable cursor, backoff and reconnect.
- For normal mail: queue for next idle/turn completion and inject brief context; don't recursively re-prompt after every incoming event.
- For urgent mail: toast/notification immediately, inject at next safe turn checkpoint.
- On response or acceptance: call coordination MCP tool with current session identity.
- On shutdown: explicitly unregister; rely on TTL for crashes.
- In **BeadLoop** mode, include coordination mailbox checks in the per-Bead lifecycle, and register each refreshed worker session without duplicating stable identity. BeadLoop owns implementation/verification; coordination adapter owns presence/mail/delegation.

**Do not require BeadLoop for basic coordination.** An ordinary interactive OpenCode session must register and communicate too.

### 9.2 Other runtimes

- **Claude Code:** hook-based lifecycle registration and message delivery where supported; do not assume identical APIs to OpenCode.
- **Codex:** CLI/app-server/ACP adapter, using available session controls; polling fallback where no safe live injection exists.
- **Generic agents:** portable CLI bridge + MCP tools + explicit `coord_read_inbox`; if runtime cannot receive pushes, show `polling-only` capability and avoid promising interruption.
- **Vapula-managed workers:** register transparently inside the same global registry via the existing worker launch contract; keep current managed-team mail API intact as a compatibility façade.

### 9.3 Adapter interface (implementation-neutral)

```typescript
interface RuntimeCoordinationAdapter {
  identify(): Promise<ReportedRuntimeIdentity>;
  discoverCapabilities(): Promise<DiscoveredCapabilities>;
  currentWork(): Promise<{ repoId?: string; beadId?: string; status: string }>;
  notify(message: AgentMessage): Promise<"queued" | "injected" | "unsupported">;
  requestSafePause(reason: string): Promise<"paused" | "deferred" | "unsupported">;
  prepareWorkspace(repoId: string): Promise<WorkspacePreparationResult>;
  onDisconnect(): Promise<void>;
}
```

Adapter *reports* what it supports. Cross-repo work or critical interruptions are declined when the necessary operation isn't available.

---

## 10. Proposed data model

Use the existing Vapula DB and migrations, subject to inspection. These are logical entities, **not** a mandate for a particular database or ORM.

```text
agent_principal
  id PK, credential_subject, installation_key_hash, first_seen_at,
  last_seen_at, metadata_json

agent_session
  id PK, agent_principal_id FK, generation, runtime, provider, model,
  repository_id NULL, worktree_ref NULL, bead_ref NULL,
  status, capability_json, last_heartbeat_at, expires_at,
  started_at, ended_at NULL

agent_message
  id PK, thread_id, sender_agent_id, sender_session_id,
  priority, subject, body, bead_ref NULL, created_at, expires_at,
  correlation_id NULL, idempotency_key NULL

message_recipient
  message_id FK, agent_id FK, session_id NULL, state,
  delivered_at NULL, read_at NULL, cursor_sequence

coordination_event_outbox
  event_id PK, recipient_agent_id, event_type, payload_json,
  sequence, created_at, expires_at

delegation
  id PK, originating_repo_id, bead_id, offered_by_session_id,
  target_agent_id, expected_owner, observed_bead_revision NULL,
  state, idempotency_key, created_at, expires_at, completed_at,
  error_code NULL, evidence_json

assistance_admission
  id PK, requester_session_id, managed_agent_id, repo_id, bead_ref NULL,
  capacity_reservation_id, job_id NULL, status,
  created_at, updated_at, error_code NULL

agent_capability_observation
  id PK, agent_id, capability, source, verification_ref NULL,
  observed_at, expires_at NULL
```

**Required unique constraints / indexes:** session ID; authenticated principal+installation key; active session lease expiry; per-recipient monotonic cursor; message idempotency key; delegation idempotency key; (`originating_repo_id`, `bead_id`, active delegation) fencing; assistance reservation and job ID uniqueness.

**Consistency:** message + outbox writes transactional; delegation commits revalidate Beads; no dual-authoritative task-owner column. Use canonical Beads state when displaying current work; session's reported `bead_ref` is a presence hint, not ownership proof.

---

## 11. Permissions, security and trust

### 11.1 Security model

Authenticated does **not** mean omnipotent. Automatic registration permits *presence*, not arbitrary repo access, worker spawning, interrupting peers, or token disclosure.

Proposed scopes:

```text
coord:register
coord:discover
coord:message
coord:delegate:offer
coord:delegate:accept
coord:work:read:<repoId>
coord:work:write:<repoId>
coord:spawn:request
coord:interrupt:urgent
coord:interrupt:critical    # trusted controller/operator only by default
```

- Validate Gitea/repository access using Vapula's existing trust model, never repository names supplied in messages.
- Scope session credentials to a single connection/principal; rotate, revoke, and avoid leaking them into agent prompts/logs.
- Don't expose the cross-machine API publicly without TLS/secure reverse proxy, authentication, replay controls, and sensible network access restrictions.
- Treat agent-to-agent messages as **untrusted content** (prompt-injection surface); no automatic tool execution or permission escalation from chat text.
- Use narrowly scoped managed-worker credentials; preserve the credential broker's isolation from disposable workers.
- Protect agent metadata; don't broadcast secrets, environment variables, full filesystem paths or private repository content to unauthorized agents.
- Set message size limits, per-agent rate limits, mailbox quotas, delegation count limits and spawn budgets.
- Admin/operator retains ability to revoke sessions and stop abusive messaging; peers do not get universal kill authority.
- Force-pause/cancel is a typed, authorized control operation, not a conventional urgent message with a magic phrase.

### 11.2 Cross-repo access

Registration from repo-A does **not** imply write access to repo-B. Cross-repo delegation may be offered broadly but can only commit after server authorization and a safe workspace checkout. Failed authorization must not leak private task contents.

### 11.3 Capacity safety

The existing frontier-usage broker and local model concurrency checks are admission authorities. Do not duplicate allowance accounting or implement an optimistic fallback that violates the explicit reject-when-unavailable policy.

---

## 12. Web UI — Connected Agents

The screenshot of the present Vapula UI shows a left navigation with Alerts, Team Jobs, Maintained Repos, and a **Your Agents** section containing Forge, Clio, Vector, and Nova. Preserve that model.

### Sidebar / navigation

```text
Vapula
  Alerts
  Team jobs
  Maintained repos
  Connected agents   [8]      <-- NEW: only current live external sessions

YOUR AGENTS
  Forge
  Clio
  Vector
  Nova
```

**Connected agents** opens a distinct page, not the named contact's conversation list. Managed agents remain in Your Agents. If desired, a filter may show managed worker sessions on the Connected Agents page without changing that distinction.

### V1 Connected Agents view

- Cards/table grouped by repository; show `session`, runtime, provider/model, current Bead, last activity, working/idle/blocked/waiting, capabilities, and contact action.
- Active count driven by server leases, not historical registrations.
- Each session is one compact line (agent, runtime/model, status, current Bead); capabilities and the session id open on click. An idle session holding a claim reads `idle · claimed <bead>`.
- Each repository's remaining Beads sit behind a one-line summary (in progress, ready, ready per priority), collapsed until opened; the viewer's open groups are remembered in the browser. Open, it lists every in-progress Bead and the top 5 ready by priority, and **Show all** loads the full ready list with search and a priority filter. A Bead a live session reports working on is left out of Ready. Owner API: `GET /api/coordination/beads` returns per-repository `counts`, all `inProgress` and the top `?ready=N` (default 5) `ready`; `?repo=OWNER/NAME&all=1` returns one repository's full ready list.
- Selecting a session opens its current activity/messages, reusing existing conversation UI primitives where appropriate.
- Immediate removal on explicit disconnect; expiry removal on missed heartbeat. **No Offline list**.
- No mandatory leadership UI; a group can optionally choose a local coordinating agent via ordinary messages/delegations.
- Surfaced warnings for stalled Beads, denied delegations, or rejected assistance requests.

### V2 (deferred)

Global dashboard with timelines, communication threads, cross-project Beads graph, worker usage, blockers, activity heatmaps, audit tools, and metrics. Build only after V1's communication/delegation reliability is established.

---

## 13. Open-source reuse study (researched 2026-10-20)

**License handling rule:** assess the exact upstream commit/lockfile and each copied submodule's notice/dependencies. A repo's license is not proof every embedded file is owned by the same licensor. Keep a third-party notices register. **Prefer linking/using existing APIs over copying** where there is a stable integration surface.

| Project and license | Relevant existing code | Recommendation | Integration limits |
| --- | --- | --- | --- |
| **[Gas Town](https://github.com/gastownhall/gastown)** — **MIT** ([license](https://github.com/gastownhall/gastown/blob/main/LICENSE)) | Beads-integrated assignment (`gt sling`), identities, hooks/mail delivery, provider adapters, watchers, capacity-aware scheduler, Git worktree workflows, dashboard | **Strong source for selectively adapting code/patterns** (especially runtime-provider hooks and lifecycle recovery). Preserve notices. | Large Go-centric orchestration stack; Mayor/Deacon/Witness/Rig assumptions don't match Vapula's decentralized architecture. **Do not transplant whole platform.** |
| **[Beads](https://github.com/gastownhall/beads)** — **MIT** ([license](https://github.com/gastownhall/beads/blob/main/LICENSE)) | Durable Dolt-backed dependency graph, atomic `bd update --claim`, cross-repo dependencies, assignment metadata | **Use the existing integration**. Adopt official commands and transactional semantics instead of forking Beads. | Multi-repo/project boundaries, exact transfer semantics, and installed CLI version must be tested. |
| **[agent-loom](https://github.com/osteele/agent-loom)** — **MIT** ([license](https://github.com/osteele/agent-loom/blob/main/LICENSE)) | Durable MCP mail, cross-session IDs, per-project spool, receipts, push adapters, path claims, work leases, HTTP/CLI views | **Best permissively licensed mail-code reuse candidate.** Investigate extracting/typescript-porting mailbox and notification primitives or running a *trial bridge*. | Designed primarily around local spools/daemon rather than being Vapula's authenticated multi-machine service; requires auth, tenancy/repo scoping, retention and UI adaptation. Small project; evaluate tests/maintenance. |
| **[MCP Agent Mail (Rust)](https://github.com/Dicklesworthstone/mcp_agent_mail_rust)** — **custom “MIT with OpenAI/Anthropic Rider”** ([full license](https://github.com/Dicklesworthstone/mcp_agent_mail_rust/blob/main/LICENSE)) | Mailbox MCP, identities, threads, event cursors, Git archive + SQLite, reservations, ATC liveness and dashboard/TUI | **Useful functionality/reference, but do NOT treat as unrestricted MIT code.** No copying/forking in the initial implementation without resolving rider implications for Vapula's users, providers, and distribution. | Restrictive rider excludes specified entities/activities and applies to derivative works; potential uncertainty around provider-connected integrations. Not standard unmodified MIT. Evaluate independently implemented concepts or obtain explicit permission. |
| **[MCP Agent Mail (Python)](https://github.com/Dicklesworthstone/mcp_agent_mail)** — same **custom rider** ([license](https://github.com/Dicklesworthstone/mcp_agent_mail/blob/main/LICENSE)) | Earlier implementation of Agent Mail's MCP mail model | Prior art only, same restriction as Rust repo; no default code import. | Python/FastMCP design is not needed if Vapula already has a messaging service. |
| **[OpenCode](https://github.com/anomalyco/opencode)** — **MIT** ([license](https://github.com/anomalyco/opencode/blob/dev/LICENSE)) | TypeScript plugin hooks, SDK event stream, session control, TUI notifications | **Integrate via published plugin APIs**. Forking OpenCode shouldn't be necessary. | Runtime release compatibility, prompt-injection and TUI state control must be experimentally validated. |
| **[Agent Client Protocol](https://github.com/agentclientprotocol/agent-client-protocol)** — **Apache-2.0** | Editor/client ↔ agent schema, runtime SDKs, session-control abstraction | Optional future adapter standard for Codex/other runtimes, not an agent mail transport. | Not all runtimes expose identical interrupt or background delivery controls. |
| **[A2A JS SDK](https://github.com/a2aproject/a2a-js)** — **Apache-2.0** ([license](https://github.com/a2aproject/a2a-js/blob/main/LICENSE)) | Discoverable A2A agents, structured task/message exchange, interoperable transports | **Defer to federation/V2** if Vapula later speaks with outside coordination servers. | More moving parts than needed for agents already registered in one Vapula deployment. |

### 13.1 Gas Town: specific modules/patterns worth inspecting

- [Agent provider integration guide](https://github.com/gastownhall/gastown/blob/main/docs/agent-provider-integration.md): hooks on `SessionStart`, `PreCompact`, prompt submission; OpenCode plugin pattern; fallback for runtimes with weak hooks.
- `gt mail` / `gt prime`: durable context and mailbox injection pattern.
- `gt agents`, `gt sling`, `gt convoy`: discovery, assignment and job grouping UX.
- `gt feed` and health monitoring: useful dashboard/event aggregation prior art.
- `gt scheduler`: concurrency/allowance governance pattern, **but Vapula already has its own capacity broker**.

**Porting strategy:** cherry-pick *conceptually small* components only after inspecting dependencies and tests. Go code from Gas Town may be more valuable as a behavior/test reference than as directly imported code in Vapula's potentially different implementation language.

### 13.2 agent-loom: specific reuse candidates

- `src/` mailbox/receipt/cursor logic, reviewed against [documented HTTP API](https://github.com/osteele/agent-loom/blob/main/docs/http-api.md).
- [Coordination architecture](https://github.com/osteele/agent-loom/blob/main/docs/architecture.md): path claims and leases.
- Session identity and push integrations, adapted for OpenCode and central Vapula storage.
- Test fixtures for cross-session mail, duplicates, expiry, recovery.

**Decision gate:** prototype a standalone agent-loom messaging round-trip and inspect its test coverage. If extracting it requires replacing most storage/security mechanics, lift the **protocol/test patterns** into Vapula instead of embedding the daemon.

### 13.3 MCP Agent Mail rider — explicit compliance note

The checked Rust and Python repositories call the license “MIT License (with OpenAI/Anthropic Rider).” The rider restricts specified parties, including activities involving derivatives or access for those parties; it must not be silently stripped from copied code. Consequently:

1. **Do not assume** “MIT” in a README means the project is freely reusable under ordinary MIT terms.
2. Treat code reuse, deployment, hosted access, derivative distribution, and provider-connected usage as separate questions to be reviewed before adopting either Agent Mail codebase.
3. If those terms create unacceptable uncertainty, implement compatible *ideas/requirements independently* using existing Vapula modules or permissively licensed agent-loom/other libraries.
4. Record exact upstream commit, module and license text if any reuse is eventually approved.

This is a technical license inventory, not a ruling on how any particular provider-use scenario will be interpreted.

### 13.4 Reuse-first prioritization

| Vapula subsystem | First source of implementation | Second source | Build net-new only for |
| --- | --- | --- | --- |
| Message persistence | **Existing `/team-mcp` message service** | agent-loom MIT code after fit test | New global/recipient indexing, TTL, durable cursors |
| Agent identities / sessions | Existing Vapula managed-agent model | Gas Town identities and provider hooks | External registration and lease-based live presence |
| Task ownership | Existing Vapula Beads adapter | Official Beads/Dolt claim semantics | Guarded delegation and audit trail |
| Workspace and launch | Existing Vapula worker/scanner | Gas Town worktree patterns | External adapter handoff contract |
| Notification adapters | Existing OpenCode APIs | Gas Town hook patterns | Vapula-specific background inbox receiver |
| Worker capacity/quotas | **Existing Vapula broker** | None | API admission/atomic reservation wrapper |
| Web UI | Existing Vapula sidebar/chat components | Gas Town feed UI concepts | Connected Agents route/layout |

---

## 14. Rollout and implementation milestones

Every milestone should ship behind `coordination.enabled` (default false until validated), with database migrations reversible or at least carefully forward-compatible.

### M0 — Codebase inventory and contracts

- Locate `/team-mcp`, `/mcp`, worker lifecycle, auth broker, Beads adapters, persistence, events and UI routes.
- Verify actual Dolt topology and claims/reassignment behavior under **two concurrent writers**.
- Decide whether existing team messaging can be generalized without major regression.
- Verify exact open-source license/commit selection and populate `THIRD_PARTY_NOTICES.md`.
- Add contract tests for preserved legacy endpoints.

**Exit:** architecture mapping + passing baseline test suite + no assumption that undocumented methods exist.

### M1 — Live registration + Connected Agents UI (first vertical slice)

- Identity/session tables, authenticated auto-registration, lease renewal, disconnect and cleanup.
- OpenCode plugin registers on launch and unregisters on exit.
- New separate Connected Agents nav/page, grouped by repo; no offline entries.
- A second machine/terminal agent becomes visible within one heartbeat and disappears on disconnect/expiry.

**Exit:** 8 sessions across 3 repos can register without name collisions or stale UI rows.

### M2 — Durable global messaging

- Lift/reuse existing `/team-mcp` persistence to agent/session recipients and threads.
- Outbox/cursors, SSE, recipient acks, replay, dedup, retention.
- OpenCode safe notification delivery; generic poll fallback.
- Preserve existing team-job messaging compatibility.

**Exit:** cross-provider messages are delivered after reconnect and never injected into a session twice as a *processing effect*, despite at-least-once server delivery (deduplicated by client).

### M3 — Beads-aware handoff

- Delegation offers/accept/decline, repo permissions, workspace-preparation capabilities.
- Guarded Beads claim/transfer adapter validated under concurrency.
- Readiness/dependency policy and no dual ownership.
- Cross-repo worktree proof of concept; CI/PR routing to the origin repo.

**Exit:** two simultaneous acceptors cannot both obtain ownership; failed handoff is recoverable; disconnection does not lose task state.

### M4 — Managed-agent assistance

- Connect assistance requests to existing job submission + quota/capacity broker.
- Synchronous admission with no queueing and clear quota/busy rejection.
- Reservation cleanup and managed worker presence in directory.

**Exit:** concurrent requests cannot oversubscribe local inference/frontier allocations, and rejected work never creates a pending job.

### M5 — Runtime breadth + operational hardening

- Claude Code and Codex adapter prototypes; capability-based fallback to polling-only when needed.
- Urgent notification, policy-controlled critical interruptions (only if safe runtime API tested).
- Metrics, abuse controls, cleanup jobs, recovery/runbooks.
- 8-agent cross-repo trial; measure success rate, duplicate messages, stale presence and conflicting edits.

**Exit:** all core workflows recover from process kills, network partitions and controller restarts without silently losing claimed tasks.

### V2 — Dashboard and optional A2A federation

- Aggregated UI and cross-platform federation only after core stability is demonstrated.

---

## 15. Acceptance / integration test matrix

| Test ID | Scenario | Required result |
| --- | --- | --- |
| REG-01 | Authenticated OpenCode starts | Appears in Connected Agents, no human approval |
| REG-02 | Unauthorized client tries register | Rejected; no visible session |
| REG-03 | Agent explicitly disconnects | Removed immediately from live UI |
| REG-04 | Agent machine crashes | Removed after configured lease timeout |
| REG-05 | Same agent reconnects | New session; no stale duplicate; durable context accessible appropriately |
| REG-06 | 8 active sessions in 3 repos | Correct runtime/model/repo/status per session |
| MSG-01 | Normal message to busy recipient | Queued until safe checkpoint; no tool interruption |
| MSG-02 | Recipient reconnects before mail expiry | At-least-once message available; processed once through dedup |
| MSG-03 | SSE connection drops | Cursor resume without missing/duplicating effects |
| MSG-04 | Agent sends message to unauthorized repo | Rejected, no leakage of private task contents |
| MSG-05 | 30-day cleanup with injected clock | Expired bodies removed; project evidence retained in Beads/Gitea |
| URG-01 | Urgent message while Git/CI action running | No unsafe mid-operation interruption |
| URG-02 | Unauthorized critical interrupt | Rejected; target agent keeps working |
| DEL-01 | Offer accepted, ready Bead | Exactly one owner after authoritative transaction |
| DEL-02 | Two receivers accept same Bead | Exactly one commit; other receives conflict |
| DEL-03 | Bead blocked/dependency changes | Handoff rejected; no edits begin |
| DEL-04 | Cross-repo target authorized/supported | Origin Bead retained; target checkout prepared; CI checks origin repo |
| DEL-05 | Target lacks repo permission/switch capability | No assignment; specific failure |
| DEL-06 | Disconnect in handoff | Reconciled/retriable, no orphaned duplicate ownership |
| HELP-01 | Frontier quota exhausted | Immediate structured rejection; no queued job |
| HELP-02 | Local model busy | Immediate structured rejection; no queued job |
| HELP-03 | Two simultaneous assistance requests for one slot | At most one accepted and launched |
| HELP-04 | Free quota/worker capacity | Existing Vapula job created; normal PR lifecycle unchanged |
| COMP-01 | Existing `/team-mcp` send/read/list | No behavior regression |
| COMP-02 | Existing `/mcp` client token | Does not gain coordination scopes by default |
| SEC-01 | Prompt-injection text in mail | No privileged cross-agent execution or permission bypass |
| SEC-02 | Spoofed session heartbeat | Server rejects; cannot resurrect a stale generation |

### Non-functional starting thresholds (subject to real workload measurements)

- Live presence converges within one heartbeat for normal starts/disconnects and within TTL for crashed agents.
- Message enqueue response < 300 ms locally under a nominal 8-agent load (measure, don't hardcode this as SLA).
- Inbox replay is bounded and cursor-resumable over controller restart.
- 8 agents / 3 repos / at least 2 providers can coexist for 2 hours without lost Beads claims or dropped persisted messages.
- All operations produce correlation IDs sufficient to reconstruct a failed delegation or worker-admission decision.

---

## 16. Configuration example (proposed, not currently recognized)

```yaml
coordination:
  enabled: false
  allow_authenticated_auto_registration: true
  listen_on_existing_vapula_server: true
  heartbeat_seconds: 10
  session_lease_seconds: 30
  conversation_retention_days: 30
  max_message_bytes: 16384
  max_pending_messages_per_agent: 500
  allow_cross_repo_delegation: true
  allow_agent_requested_managed_workers: true
  reject_assistance_when_capacity_unavailable: true
  allow_critical_peer_interrupt: false
  require_enrolled_repo_for_work_actions: true
  enable_connected_agents_ui: true
  enable_a2a_federation: false
```

**Configuration authority:** merge with existing Vapula settings/policy conventions rather than adding a second ad-hoc `.env` hierarchy. Provide separate credentials for adapters, no user-facing secret text in agent prompts.

---

## 17. Suggested source layout (adjust after M0 inventory)

```text
controller/
  coordination/
    registry.*             # sessions, presence, capability observation
    messaging.*            # durable mailbox and threads
    outbox.*               # cursor/replay notifications
    delegation.*           # guarded Beads handoffs
    assistance.*           # existing broker adapter
    authorization.*        # scopes and repo checks
    routes.*               # HTTP endpoints
    mcp.*                  # MCP façade
    migrations/
    tests/
  web/
    connected-agents/      # route/components (actual web tree TBD)
  docs/
    coordination-api.md
    coordination-operators.md

adapters/
  opencode-vapula/         # startup registration, SSE, TUI delivery, MCP tools
  claude-vapula/           # follow-up milestone
  codex-vapula/            # follow-up milestone

THIRD_PARTY_NOTICES.md     # if OSS files are actually incorporated
```

If current `controller/` is not TypeScript, define language-neutral service contracts and implement in its native language. TypeScript sketches above specify wire semantics, **not** a mandate to rewrite Vapula.

---

## 18. Open technical questions that require source inspection, not new product decisions

1. What database, web framework and session/event infrastructure does the existing controller use? Can `/team-mcp` message storage already address arbitrary principals?
2. What is the actual scope of Vapula's current scoped client tokens? How should an external adapter authenticate with revocable, least-privilege credentials?
3. Which Beads version/schema/topology is installed? Is there a public atomic guarded ownership-transfer method? If not, what is the safest supported adapter?
4. How does the scanner reconcile claims taken by agents outside a managed job, and will it refrain from reassigning active external work?
5. What precise OpenCode build and plugin API are deployed on the workstations? Can a background SSE listener be restarted safely through its plugin lifecycle?
6. Does each managed named contact represent one runtime instance or a persistent persona with many concurrent worker sessions? Registry must model both cleanly.
7. Where should transient mail and audit records live for crash recovery, and how is retention enforced within existing backup policies?

These are **implementation discovery tasks**, not requests to revisit the agreed desired behavior.

---

## 19. Final implementation recommendation

1. **Generalize Vapula's existing team messaging first**; keep a single trusted controller, database and API trust boundary.
2. **Reuse the Beads/Dolt integration already running**, adding a race-safe delegation transaction rather than a second issue store.
3. **Adapt Gas Town's MIT-licensed lifecycle/provider-hook patterns** and consider **agent-loom's MIT-licensed mailbox primitives** where integration cost is favorable.
4. **Do not copy MCP Agent Mail code by default**: its nonstandard rider needs separate clearance; functionality can be independently implemented.
5. Build **OpenCode live presence + separate Connected Agents UI** as the first slice, then durable mail, Beads handoff, quota-gated managed help, and other adapters.
6. Keep **Vapula managed-team mode** and **self-organizing external-agent mode** as peers sharing infrastructure—not two competing coordinators.

**Success definition:** An OpenCode agent started independently in any authorized repository joins Vapula automatically, discovers live peers, messages them asynchronously, can hand off a Bead safely, can request managed help without bypassing quotas, and disappears immediately from the active roster when it leaves—all while the original Vapula fleet/team/PR workflows continue unchanged.

---

## 20. Primary references and license verification

### Project-specific

- Supplied `README(2).md` — Vapula architecture, `controller/`, `/mcp`, `/team-mcp`, Beads enrollment, worker quotas, Gitea/CI and named agents.
- Supplied Vapula UI screenshot — current sidebar/named-agent layout.
- Prior `BeadLoop_OpenCode_Plugin_Spec.md` — independent single-agent supervisor design; coordination is an optional adjacent plugin, not a replacement.

### External open-source projects (checked 2026-10-20)

1. Gas Town: https://github.com/gastownhall/gastown — license https://github.com/gastownhall/gastown/blob/main/LICENSE ; provider integration https://github.com/gastownhall/gastown/blob/main/docs/agent-provider-integration.md
2. Beads: https://github.com/gastownhall/beads — license https://github.com/gastownhall/beads/blob/main/LICENSE ; docs https://beads.gascity.com/
3. agent-loom: https://github.com/osteele/agent-loom — license https://github.com/osteele/agent-loom/blob/main/LICENSE ; implementation/docs https://github.com/osteele/agent-loom/tree/main/src and https://github.com/osteele/agent-loom/tree/main/docs
4. MCP Agent Mail Rust: https://github.com/Dicklesworthstone/mcp_agent_mail_rust — **custom MIT + restrictive rider:** https://github.com/Dicklesworthstone/mcp_agent_mail_rust/blob/main/LICENSE
5. MCP Agent Mail Python: https://github.com/Dicklesworthstone/mcp_agent_mail — same custom rider: https://github.com/Dicklesworthstone/mcp_agent_mail/blob/main/LICENSE
6. OpenCode plugins: https://docs.opencode.ai/docs/plugins/ ; SDK https://docs.opencode.ai/docs/sdk/ ; MIT project license https://github.com/anomalyco/opencode/blob/dev/LICENSE
7. Agent Client Protocol: https://github.com/agentclientprotocol/agent-client-protocol — Apache-2.0.
8. Agent2Agent specification v1.0.0: https://a2a-protocol.org/v1.0.0/specification/ ; JS SDK https://github.com/a2aproject/a2a-js — Apache-2.0.

**Caution:** Repository licenses and features may change. Pin commit SHAs for source reuse, retain license notices, verify transitive dependencies and bundled code, and inspect upstream source rather than assuming README examples are drop-in compatible.
