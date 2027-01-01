/** An agent from the fleet settings. handle, avatar (a URL or "") and engine (a short label) come from the server. */
export type Contact = {
  id: string; name: string; tier: string; provider: string | null; modes: string[];
  handle?: string; avatar?: string; engine?: string;
  /** An auto/frontier agent may actually run this local model when frontier capacity is exhausted. */
  fallback_model?: string;
  engine_model?: string;
  /** Archived agents are listed only so their threads stay reachable. */
  archived?: boolean;
  /** Allowed past the usage gate: its jobs run until the vendor refuses unless a job says otherwise. */
  past_usage_gate?: boolean;
};
/** A direct job's usage gate override: its agent's setting, or on / off whatever the agent says. */
export type PastGate = "inherit" | "on" | "off";
export type ConnectedAgent = {
  sessionId: string; agentId: string; runtime: string;
  model: { provider: string; id: string }; repository: string | null;
  status: string; beadId: string | null; currentWorkVerified: boolean;
  capabilities: Record<string, unknown>; lastHeartbeatAt: number; expiresAt: number;
};
export type RepoBead = { beadId: string; title: string; status: string; assignee: string | null; priority: number | null };
/** Counts cover the whole lists; readyByPriority is keyed "P0".."P4", or "none" for an unranked Bead. */
export type RepoBeadCounts = { inProgress: number; ready: number; readyByPriority: Record<string, number> };
/** A connected repository's remaining Beads; state is "ok", "not-enrolled", "conflict" or "unavailable".
 * ready holds the top few by priority unless asked for in full; inProgress is complete. */
export type RepoBeads = {
  repository: string; state: string; counts: RepoBeadCounts; ready: RepoBead[]; inProgress: RepoBead[]; databases?: string[];
};
/** One bead of a project lane (GET /api/projects/repo). state drives its colour. */
/** in-progress: a worker of it is live now; between-runs: claimed, but none is (the scanner's next pass moves it on). */
export type ProjectBeadState = "epic" | "done" | "in-progress" | "between-runs" | "usage-wait" | "needs-owner" | "failed"
  | "blocked" | "deferred" | "ready" | "held" | "planned";
export type ProjectBead = {
  id: string; title: string; status: string; issue_type: string; priority: number | null; assignee: string | null;
  labels: string[]; parent: string | null; epic: string; depends_on: string[];
  /** A blocked bead's open blockers: its own, else those of blocked_via, the nearest blocked epic above it. */
  blocked_by?: string[]; blocked_via?: string | null;
  /** The agent its nearest agent:<id> pin names; a team:<name> pin sets team instead. */
  agent: string | null; team: string | null; state: ProjectBeadState; assumed: boolean;
  /** Its newest worker session is live now. */
  live?: boolean;
  /** While claimed: the fleet scanner's phase ("verifying", "awaiting-ci", "publication-review:review-running", ...)
   * and when it began, as the scanner last copied them onto the bead. */
  phase?: string | null; phase_at?: string | null;
  /** While claimed: why the fleet has not started the step its phase is due for ("waiting for codex review usage"). */
  wait?: string | null;
  usage_wait_until: string | null; usage_wait_provider: string | null;
  /** held (fleet:held, from a project release): the branch the fleet pushed its work to, once pushed. */
  released_branch: string | null;
  /** Its pull request as the scanner last recorded it (vap-iriw). state ci: open, waiting on checks;
   * null: recorded open on a bead no longer claimed, so only the link is known. */
  pull?: { number: number; url: string; state: "open" | "ci" | "merged" | "closed" | null; merged_at: string | null } | null;
  /** The newest scanner run of this bead, and the agent whose list shows it. */
  ticket: { thread_id: string; contact: string | null; state: string;
    /** Its newest run whose worker is live now, a reviewer's included. */
    live?: { thread_id: string; contact: string | null } | null } | null;
};
/** needs-owner: nothing left the agent can do, but beads wait on the owner. */
export type ProjectRunState = "running" | "between-runs" | "usage-wait" | "queued" | "not-started" | "needs-owner" | "held" | "finished"
  | "empty";
export type ProjectEpic = {
  id: string; title: string; priority: number | null; agent: string | null; team: string | null;
  /** A closed epic kept as a lane only because open beads under it have no open epic above them. */
  closed: boolean;
  /** For a closed epic: when, and bd's close reason (often "Merged in PR #N"). */
  closed_at?: string | null; close_reason?: string | null;
  state: ProjectRunState; usage_wait_until: string | null; agents: string[];
  /** The journey walk run before the epic closes: "running", "owner" or none, and the last walk's outcome. */
  walk?: { state: string | null; summary: string | null } | null;
  counts: { total: number; done: number; in_progress: number; needs_owner: number };
};
export type ProjectView = {
  state: ProjectRunState; usage_wait_until: string | null; epics: ProjectEpic[]; beads: ProjectBead[];
  agents: string[]; needs_owner: ProjectBead[]; assumptions: ProjectBead[];
  /** Closed work under no open epic, a lane per highest closed epic (vap-kik1). */
  finished?: ProjectEpic[]; finished_beads?: ProjectBead[];
  /** Every bead under an epic, by status; complete: there are epics and none is open. */
  totals?: { closed: number; deferred: number; open: number }; complete?: boolean;
  /** Open plan:pending beads no planning chat owns (review themes): the owner approves or dismisses each. */
  pending_approval?: PendingBead[];
  /** The open integration -> default-branch pull request the owner reviews, if any (vap-iriw). */
  integration_pull?: { number: number; url: string } | null;
};
export type PendingBead = { id: string; title: string; priority: number | null; status: string; issue_type: string; labels: string[] };
/** inherit: the agent's own past_usage_gate setting; on/off: this project's override (usage labels on its epics). */
export type ProjectUsageGate = "inherit" | "on" | "off";
export type ProjectUsageBudget = {
  weekly_budget_pct: number | null;
  daily_pace_pct: number | null;
  weekly_used_pct: number;
  daily_used_pct: number;
  paused: boolean;
  reason: string;
};
/** A project: the owner's choices, stored by Vapula. labels says whether its labels reached the epics. */
export type Project = {
  id: string; repo: string; database: string; epics: string[]; agent: string; past_gate: ProjectUsageGate;
  weekly_budget_pct?: number | null; daily_pace_pct?: number | null; usage_budget?: ProjectUsageBudget;
  needs_approval: boolean; source: string; state: string;
  labels: "pending" | "applied" | "partial"; labels_failed: { epic: string; error: string }[];
  /** state: "active", "releasing" (cancelled; its labels are coming off and it still holds its epics) or "released".
   * writing: a label write is queued or running. */
  writing: boolean;
  /** scan: the fleet's scan Vapula started after the owner's change (vap-4l0m):
   * "starting" until it ends, "queued" behind a scan already running, "" otherwise. */
  scan?: "" | "starting" | "queued";
  created_at: string; updated_at: string;
  /** A project planned from a spec or concept (source "spec" or "concept", state "planning"): the owner's text,
   * the spec a concept's planner wrote, the last valid breakdown, and its planning chat. */
  brief?: string; spec?: string; breakdown?: Breakdown | null; planning_thread?: string;
  planning?: PlanningChat | null;
  /** Its breakdown written as beads (states "creating", then "awaiting-approval" or "active"): {key: bead id},
   * the beads a revision dropped but could not close, whether they still carry plan:pending, and the approval. */
  plan_beads?: Record<string, string>; plan_kept?: PlanKept[]; plan_pending?: boolean; approved?: boolean;
  /** Single beads under its epics the owner gave to an agent from the graph: {bead id: agent id}. A hand-off
   * leaves these; a release holds them and takes the pins off. */
  bead_pins?: Record<string, string>;
  /** Live, from the cached beads read; null while the beads server cannot be read. */
  run?: { state: ProjectRunState; usage_wait_until: string | null; needs_owner: number } | null;
};
export type PlanKept = { key: string; id: string; why: string; epic: boolean };
export type BreakdownBead = { key: string; title: string; description: string; acceptance: string; priority: number;
  depends_on: string[] };
export type BreakdownEpic = { key: string; title: string; description: string; children: BreakdownBead[] };
export type Breakdown = { summary: string; questions: string[]; epics: BreakdownEpic[] };
/** One line of a planning chat: the owner's message, or the planner's reply to one turn. */
export type PlanningMessage = { role: "owner"; text: string; at: string }
  | { role: "planner"; turn: number; at: string; summary: string; questions: string[]; note: string };
/** state is the planning thread's: queued, planning, planned (waiting on the owner), usage-wait, stalled, stopped. */
export type PlanningChat = { thread_id: string; state: string; reason: string; resume_at: string; messages: PlanningMessage[] };
export type ProjectPin = { id: string; epic: string; agent: string | null; team: string | null };
export type ProjectEpicPin = { epic: string; agent: string };
export type ProjectStartReply = { project: Project; replaced: ProjectEpicPin[]; other_pins: ProjectPin[] };
/** state: "ok", "no-config" (.fleet.json names no beads database), "not-enrolled" or "unavailable". */
export type ProjectRepo = {
  repo: string; database: string | null; state: "ok" | "no-config" | "not-enrolled" | "unavailable";
  view: ProjectView | null;
  enroll: { prefix: string | null; database: string | null; command: string | null;
    fleet_json: { beads: { database: string } } | null };
};
/** What a goal job's form submits (vapula.goals.parse). */
export type GoalInput = {
  stop_command?: string; metric_command?: string; target?: number; direction?: "min" | "max";
  max_iterations?: number; max_minutes?: number; token_budget?: number; check_timeout_seconds?: number;
  keep?: "all" | "best";
};
/** A goal job's parsed spec. keep is absent on jobs submitted before it existed (they keep all). */
export type Goal = {
  mode: "check" | "metric"; command: string; target: number | null; direction: "min" | "max" | null;
  max_iterations: number; max_minutes: number; token_budget: number | null; check_timeout_seconds: number;
  keep?: "all" | "best";
};
/** One iteration of a goal job: committed, failed (not committed), discarded (keep best: measured worse
 * than the best, not committed) or still running; seq 0 is the baseline, the check run on the base
 * before iteration 1 (outcome "baseline"). */
export type GoalIteration = {
  seq: number; outcome: "running" | "committed" | "failed" | "baseline" | "discarded"; commit_sha: string; check_result: string;
  metric: number | null; detail: string; created_at: string; finished_at: string;
};
/** A thread waiting on the owner (vap-7al4): why, and the repo bead whose agent asked, if any. */
/** summary is the plain lead the owner reads first, cue its "Needs you" label (vap-xw46); why is the full report. */
export type InboxItem = { thread: Thread; why: string; summary?: string; cue?: string; bead: string | null; updated_at: string };
/** One question an agent session queued for the owner (vap-zm2c). answer is an option key or "";
 * dismissed is true when the owner dismissed it instead of answering (vap-lb7i); acted is what the
 * agent did with the answer, which locks it, or null. */
export type ApprovalItem = {
  id: string; batch_id: string; title: string; body: string[]; hands: boolean;
  options: { key: string; label: string; rec: boolean }[]; images: { id: string; alt: string }[];
  answer: string; note: string; answered_at: number | null; dismissed: boolean; acted: string | null;
};
/** Answered, or dismissed, which counts the same: the owner is done with it. */
export const isAnswered = (item: ApprovalItem) => !!item.answer || !!item.note || item.dismissed;
/** open: batches with a question still unanswered, each with all its questions. answered: the most
 * recent questions of the batches that are done. A batch left unanswered a day expires and leaves
 * both; a done one is deleted a day after it was done (vap-lb7i). */
export type Approvals = {
  open: { id: string; repo: string; session_label: string; created_at: number; items: ApprovalItem[] }[];
  answered: (ApprovalItem & { repo: string; session_label: string })[];
};
export type InboxReply = { items: InboxItem[]; approvals?: Approvals };
/** What the Inbox badge counts: threads waiting on the owner plus unanswered approval questions. */
export const inboxCount = (r: InboxReply) => r.items.length
  + (r.approvals?.open ?? []).reduce((n, b) => n + b.items.filter((i) => !isAnswered(i)).length, 0);
export type Thread = {
  id: string; kind: "direct" | "ticket" | "team"; contact: string | null; repo: string; title: string | null;
  issue: number | null;
  instruction: string | null; state: string; reason: string; summary?: string; summary_cue?: string;
  /** What was kept or lost of the job's unpublished work; empty when nothing to say. */
  kept?: string;
  /** A usage-wait thread's expected restart (UTC ISO); empty when unknown. */
  resume_at?: string | null; pr_number: number | null; pr_url: string | null;
  /** Thread detail: the PR passed its checks but its review did not finish, so Review again is offered (vap-iu4c). */
  review_again?: boolean;
  /** The branch the owner's Release pushed the chat's unpublished work to; empty when never released. */
  released_branch?: string;
  followups: number; repo_created: boolean; created_at: string; updated_at: string; readonly: boolean;
  /** Thread detail: a ticket thread's bead waits on the owner, who may answer here (vap-kwlc). */
  owner_question?: { bead: string; question: string } | null;
  planner: string; bead_seq: number; beads: Bead[]; bead_plans?: BeadPlan[];
  /** The job API client that submitted this thread; null for the owner's own. */
  api_client?: string | null;
  /** Thread detail: where a blocked job's stop went instead of the owner's Inbox (vap-wulp): an agent, or the API client that sent it. */
  stop_route?: { route: "agent" | "sender"; to: string; line: string } | null;
  /** A direct job's usage gate override, and (thread detail) what its agent allows on "inherit". */
  past_usage_gate?: PastGate; agent_past_usage_gate?: boolean;
  /** Goal jobs only: the spec, "" or "met" / "not met: why" once the loop ended, and (detail) each iteration. */
  goal?: Goal | null; goal_outcome?: string; goal_iterations?: GoalIteration[]; goal_tokens?: number;
  messages?: OwnerMessage[]; live_usage?: LiveUsage | null;
  /** While a worker is busy on the thread: its liveness for the working indicator; null otherwise. */
  activity?: Activity | null;
  /** The model the current attempt launched with; "" before the first launch. */
  model?: string;
  /** How far the current attempt's publishing got: "launched" (checking), "committed", "pushed", "pr"; "" before a launch. */
  stage?: string;
  /** The command checking the work, while publishing has yet to commit it; "" otherwise or when unknown. */
  verify_command?: string;
  /** Thread detail only: finished, with nothing still running, so the owner may delete it. */
  deletable?: boolean;
  /** The repository's Gitea page; null when the server knows no Gitea URL or there is no repository yet. */
  repo_url?: string | null;
  /** Team jobs only: the job's own team, its repositories, pieces and reviews, and the lead's progress. */
  team?: Team; repos?: string[]; pieces?: Piece[]; reviews?: Review[]; lead_runs?: number; final_rounds?: number;
  team_attempts?: TeamAttempt[];
  epic_mode?: boolean; standing_team_id?: string; epics?: Epic[]; team_context?: TeamContext[]; final_approved?: boolean;
  /** The team jobs list only: how many of the job's pieces there are and how many have merged. */
  pieces_total?: number; pieces_merged?: number;
  /** A ticket's agent runs, oldest first (vap-ukce): a bead run again keeps its one thread. */
  runs?: ThreadRun[];
};
export type ThreadRun = { agent: string; model: string; status: string; detail: string; started_at: string; finished_at: string };
export type Team = { lead: string; builders: string[]; piece_reviewer: string; final_reviewer: string; max_parallel: number };
export type TeamAttempt = { role: "lead" | "builder" | "piece-review" | "final-review"; piece_id: string;
  agent: string; provider: string; model: string; status: string; created_at: string };
export type PieceState = "pending" | "building" | "reviewing" | "publishing" | "awaiting-ci" | "done" | "merged" | "stuck" | "cancelled";
export type Piece = {
  id: string; repo: string; title: string; description: string; acceptance: string; builder: string;
  depends_on: string[]; state: PieceState; note: string; branch: string; pr_number: number | null; pr_url: string; epic_id?: string;
  review_rounds: number; rebases: number;
  /** When the piece entered its current state; "" for pieces from before the server recorded it. */
  state_changed_at?: string;
  /** The agent its latest builder attempt ran as; "" before one recorded it. */
  builder_agent?: string;
  /** Its review attempts that started, oldest first: each one's agent (a same-model swap reviews as another
   * agent than the team's piece reviewer) and the event seq its own events come after. */
  review_attempts?: { event_seq: number; agent: string }[];
};
export type Review = {
  piece_id: string; kind: "piece" | "final" | "epic" | "publication"; round: number;
  agent: string; model: string; verdict: string; notes: string[];
  risk?: "low" | "medium" | "high"; risk_reasons?: string[];
};
export type Epic = { epic_id: string; title: string; description: string; acceptance: string; state: string; ordinal: number; approved?: boolean };
export type TeamContext = { job_id: string; repos: string[]; summary: string; at: string };
export type StandingTeam = { id: string; team: Team; context_count: number };
export type EventRole = "" | "lead" | "builder" | "piece-review" | "final-review";
/** The running worker's broker grant so far (frontier workers only). */
export type LiveUsage = { provider: string | null; input_tokens: number; output_tokens: number; requests: number; denied: number; budget: number | null; active: number };
/** The newest worker event's time (null before the first) and the tool still running, if any. */
export type Activity = { last_event_at: string | null; tool: string | null };
export type Bead = { seq: number; title: string; state: string; note: string };
export type BeadPlan = { series: number; beads: Bead[] };
export type OwnerMessage = { text: string; created_at: string; delivered: boolean };
/** piece_id and role tag a team job's events; both are "" elsewhere. */
export type CachedEvent = { seq: number; series: number; bead_seq: number; piece_id: string; role: EventRole; origin?: "owner" | "controller"; event: { id: string; kind?: string; [k: string]: unknown } };
/** time is when the alert was last seen; a repeat raises count and keeps first. */
// vap-ec0r.6: how the owner treated the fleet's pull requests, per risk level, tier and model.
export type TrackRecordGroup = {
  key: string; total: number; merged_unchanged: number; merged_owner_commits: number; changes_requested: number;
  closed_unmerged: number; withdrawn: number; unchanged_rate: number | null; evidence_rate: number;
  median_merge_seconds: number | null; median_lines: number | null;
};
export type TrackRecord = {
  settled: number; open: number; since: string | null;
  by_risk: TrackRecordGroup[]; by_tier: TrackRecordGroup[]; by_model: TrackRecordGroup[];
};
export type Alert = { text: string; time: string; first: string; count: number; repo: string | null; issue: number | null; thread: string | null; contact: string | null; job?: string | null };
export type MaintenanceEvent = { at: string; kind: "setup" | "scan" | "live" | "error" | "outcome" | "status"; text: string;
  url?: string; modules?: number; created?: number; deferred?: number; upkeep_created?: boolean;
  issue?: number; status?: string; evidence?: string;
  new_issues?: { number: number; id: string; component: string; version: string; source: string; reason: string }[] };
export type MaintenanceEcosystem = "go" | "python";
export type MaintainedRepo = { status: "pending" | "maintained" | "scan-failed" | "setup-closed" | "unenroll-pending" | "unenrolled"; pr_number?: number;
  ecosystem?: MaintenanceEcosystem; pr_url?: string; unenroll_pr_number?: number; unenroll_pr_url?: string; modules?: number; deferred?: number; last_scan?: string; next_scan?: string; events: MaintenanceEvent[] };
/** ecosystem is null when both manifests are present and the owner must choose. */
export type MaintenancePreview = { repo: string; default_branch: string; ecosystem: MaintenanceEcosystem | null;
  ecosystems_available: MaintenanceEcosystem[]; verify_command: string; upstream: string; enrolled: boolean };
export type MaintenanceIssue = { number: number; title: string; url: string;
  state: "open" | "pending-default" | "not-applicable" | "unresolved"; summary: string };
export type MessageResult = { ok: true; result: "delivered" | "queued" };
/** One entry per recipient of an owner's message to an agent (team_messages.send): "inbox" while a
 * worker holds the address, "next-run" for its next worker's prompt, "held" for a stuck piece. */
export type AgentMessageResult = { ok: true; messages: { id: number; to: string; delivery: "inbox" | "next-run" | "held" }[];
  skipped: { to: string; reason: string }[] };

/** The local engine: the llama.cpp server at fleet.local_endpoint. */
export type LocalProvider = "local";
export type CliProvider = {
  id: string; label: string; command: string;
  models_command?: string; default_model?: string; auth_dir?: string;
};
export type FrontierProviderOption = {
  id: string; label: string; builtin: boolean; required: boolean; models_command?: boolean;
};
export type EngineSettings = {
  runtime: string; provider: string;
  model?: string; models?: Record<string, string>;
  fallback_model?: string;
};
/** Choices and defaults come from fleet/settings.py in the owner-only settings reply. */
export type EngineOption = { value: string; runtime: string; provider: string; model_field: "model" | "models"; label: string };
export type EngineOptions = {
  engines: EngineOption[]; default_models: Record<string, string>;
  default_max_concurrent?: Record<string, number>;
  frontier_providers?: FrontierProviderOption[];
};
export type AgentSettings = {
  id: string; name: string; handle: string; avatar: string; engine: EngineSettings; modes: string[]; archived: boolean;
  max_concurrent?: number;
  /** Omitted when off. */
  past_usage_gate?: boolean;
  /** No new jobs start for the agent while set; running ones carry on. Omitted when off; kept by a UI save. */
  paused?: boolean;
  /** Minutes a worker may show no output or tool activity before it is stopped as hung; 0 never. Omitted: 30. Workers have no wall-clock limit. */
  idle_minutes?: number;
};
export type UsageGuardProvider = {
  name: string; source?: string;
  /** Percent of the week at which background work stops; omitted: no weekly line. */
  limit_percent?: number;
  /** Percent of the five-hour window at which Vapula's jobs stop; omitted: 70. */
  five_hour_limit_percent?: number;
};
export type FleetLimits = {
  local_endpoint: string;
  /** The usage lines of each provider; the server keeps them when a save leaves this out. */
  usage_guard?: {
    max_age_minutes?: number; answer_file?: string;
    /** API clients whose jobs are basic work, which no line holds; edited in the file. */
    basic_clients?: string[]; providers?: UsageGuardProvider[];
  };
  /** Repositories whose red default branch is watched (unset: none) and the agent that repairs it. */
  watch_default_branch?: string[]; repair_contact?: string;
  /** "owner/repo" names the scan never grants the bot write on; edited in the file, kept by a UI save. */
  bot_grant_skip?: string[];
  /** Accounts given read or write on the owner's new repositories alongside the bot (at most 50; never admin). Edited in the file, kept by a UI save. */
  extra_collaborators?: { login: string; permission: "read" | "write" }[];
  /** Reviewer agent per author agent ID ("*": every other author) for the PRs Vapula jobs open; unset: the author's own agent in a fresh session. Set on the Fleet page ("*"); other keys are kept by a UI save. */
  review_agents?: Record<string, string>;
  /** Model each frontier provider (claude, antigravity, codex) reviews on; unset: review_model_defaults (vap-52rg). */
  review_models?: Record<string, string>;
  /** Provider order a job moves through when its provider is out of usage; unset: claude, antigravity, codex, local (vap-vvgh). Edited in the file, kept by a UI save. */
  fallback_order?: string[];
  /** Label on a PR the local model wrote while it waits for a frontier or owner review; unset: fleet:needs-review, "-": none. */
  held_review_label?: string;
  /** Agent that reviews held local PRs once its provider has usage; unset: the first frontier agent of fallback_order with usage. */
  held_review_agent?: string;
  /** Labels of a bead filed for a PR reviewer's follow-up; unset: fleet:follow-up, ["-"]: none (vap-bc0j). Edited in the file, kept by a UI save. */
  follow_up_labels?: string[];
  /** Label added to a follow-up that needs a host, a credential or another repository; unset: agent:hands-on, "-": none. Edited in the file, kept by a UI save. */
  hands_on_label?: string;
  /** Frontier providers treated as out of usage for a drill, "*": every one; unset: no drill (vap-htif). Edited in the file, kept by a UI save. */
  drill_frontier_out?: string[];
  /** Organisation name to the login that counts as the owner of its repositories. */
  org_owners?: Record<string, string>;
  /** Owner-configured CLI-spawnable frontier providers (vap-3nb1). */
  cli_providers?: CliProvider[];
};
/** The settings document; its version rides inside and is also sent at the top level of a save. */
export type FleetSettings = { version: number; agents: AgentSettings[]; fleet: FleetLimits; team: Team | null };
/** An API client's access, as config.json grants it; token hashes are never sent. */
export type ApiClientAccess = { name: string; owner: boolean; contacts: string[]; repos: string[];
  may_submit_jobs: boolean; may_create_repo: boolean; may_hand_off_projects: boolean; may_run_compute: boolean;
  may_manage_compute: boolean; may_write_beads: boolean; max_open_jobs: number };
export type CoordPrincipal = { id: string; scopes: string[]; repos: string[]; beads_actor: string };
/** The access part of config.json, read-only (GET /api/operator-config). */
export type OperatorConfigReply = { read_only: boolean; source: string; version: string;
  config: { api_clients: ApiClientAccess[]; coordination: { enabled: boolean; principals: CoordPrincipal[] } };
  api_clients: string[]; coordination_enabled: boolean; password_configured: boolean };
/** One value vapulad runs with and where it came from (GET /api/v1/config/effective). */
export type ConfigValue = { key: string; value: string; source: string; note?: string };
export type EffectiveConfig = { service: ConfigValue[]; limits: ConfigValue[]; agents: ConfigValue[] };
/** Which secrets are set (GET /api/operator-credentials), never their values. */
export type CredentialStatus = { password: boolean; forge: { configured: boolean; file: string };
  owner_forge: { configured: boolean; file: string }; forge_checkable: boolean;
  api_clients: { name: string; owner: boolean; from_policy_file: boolean }[]; coordination_principals: string[];
  pending_restart: boolean };
/** One secret change from Settings; every change carries the current password. */
export type CredentialChange = { kind: "password" | "forge" | "owner_forge" | "api-client" | "coordination";
  current_password: string; new_password?: string; token?: string; name?: string; owner?: boolean;
  repos?: string[]; contacts?: string[]; beads_actor?: string; revoke?: boolean };
/** A new token is here once; it is never stored or shown again. */
export type CredentialChangeReply = { pending_restart: boolean; token?: string; login?: string; old_token_ended?: boolean };
/** What the server enforces on a team job (LIMITS in vapula/server.py), sent beside the settings. */
export type TeamLimits = { repos: number; builders: number; max_parallel: number; instruction_length: number };
/** Used until GET /api/settings answers, or when it carries no limits (a server from before they were sent). */
export const DEFAULT_TEAM_LIMITS: TeamLimits = { repos: 5, builders: 8, max_parallel: 8, instruction_length: 20000 };
type SettingsReply = { settings: FleetSettings; version: number; limits?: { team?: Partial<TeamLimits> };
  engine_options?: EngineOptions;
  /** Per provider, the medium-tier model a review runs on when review_models names none; never saved. */
  review_model_defaults?: Record<string, string> };
export type ModelOption = { id: string; name: string };
/** signed_out: the list could not be read because the provider is not signed in (vap-xkla). */
export type ModelsReply = { models: ModelOption[]; error: string; signed_out?: boolean };
/** A model an agent names that Vapula does not use now, and the provider's medium-tier model it
 * uses instead ("" when there is none and the agent's next provider runs). vap-m8ue. */
export type ModelSubstitute = { provider: string; named: string; use?: string; reason: "refused" | "missing"; detail?: string; since: string };
export type AvatarReply = { avatar: string; version: number };

/** A refused request: *field* names the bad value (400), *version* is the file's current one (409);
 * *detail* is the whole reply body. */
export class ApiError extends Error {
  status: number;
  field: string;
  version: number | null;
  detail: Record<string, unknown>;
  constructor(message: string, status: number, field = "", version: number | null = null, detail: Record<string, unknown> = {}) {
    super(message);
    this.status = status;
    this.field = field;
    this.version = version;
    this.detail = detail;
  }
}

/** A provider's sign-in state and the agents it affects (vap-c4f8). */
export type ProviderSignIn = {
  provider: string; label: string; state: string; signed_out: boolean; can_sign_in: boolean; steps?: string; agents: string[];
  /** While signed out: agents whose jobs wait for the sign-in, and agents that use another provider meanwhile. */
  waiting?: string[]; switching?: string[];
};

/** A sign-in from the page: the vendor's own sign-in page, any one-time code it shows, and a plain message. */
export type SignIn = {
  id: string; provider: string; state: "starting" | "waiting" | "checking" | "done" | "failed" | "expired" | "cancelled";
  link?: string; device_code?: string; needs_code: boolean; code_hint?: string; message: string; expires_at: string;
};

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...init });
  if (res.status === 401) throw new Error("login");
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new ApiError(body.error ?? `HTTP ${res.status}`, res.status, typeof body.field === "string" ? body.field : "",
      typeof body.version === "number" ? body.version : null, body && typeof body === "object" ? body : {});
  }
  return body as T;
}

export const api = {
  login: (password: string) => call<{ ok: true }>("/login", { method: "POST", body: JSON.stringify({ password }) }),
  contacts: () => call<Contact[]>("/api/contacts"),
  alerts: () => call<Alert[]>("/api/alerts"),
  trackRecord: () => call<TrackRecord>("/api/track-record"),
  connectedAgents: () => call<ConnectedAgent[]>("/api/coordination/agents"),
  connectedBeads: () => call<{ repositories: RepoBeads[] }>("/api/coordination/beads"),
  repoBeads: (repo: string) => call<{ repositories: RepoBeads[] }>(
    `/api/coordination/beads?repo=${encodeURIComponent(repo)}&all=1`),
  projectRepo: (repo: string) => call<ProjectRepo>(`/api/projects/repo?repo=${encodeURIComponent(repo)}`),
  projects: (repo: string) => call<{ projects: Project[] }>(`/api/projects?repo=${encodeURIComponent(repo)}`),
  startProject: (body: { repo: string; epics: string[]; agent: string; past_usage_gate: ProjectUsageGate; replace?: boolean }) =>
    call<ProjectStartReply>("/api/projects", { method: "POST", body: JSON.stringify(body) }),
  planProject: (body: { repo: string; agent: string; kind: "spec" | "concept"; text: string; past_usage_gate: ProjectUsageGate;
    approval: boolean }) => call<{ project: Project }>("/api/projects/plan", { method: "POST", body: JSON.stringify(body) }),
  sendProjectMessage: (id: string, text: string) => call<{ project: Project }>(
    `/api/projects/${encodeURIComponent(id)}/messages`, { method: "POST", body: JSON.stringify({ text }) }),
  createProjectBeads: (id: string) => call<{ project: Project }>(`/api/projects/${encodeURIComponent(id)}/create-beads`,
    { method: "POST", body: "{}" }),
  approveProject: (id: string) => call<{ project: Project }>(`/api/projects/${encodeURIComponent(id)}/approve`,
    { method: "POST", body: "{}" }),
  reviseProject: (id: string, text: string) => call<{ project: Project }>(`/api/projects/${encodeURIComponent(id)}/revise`,
    { method: "POST", body: JSON.stringify({ text }) }),
  /** approve: plan:pending comes off and the fleet may take it; dismiss: the bead is closed "dismissed by owner". */
  pendingBead: (action: "approve" | "dismiss", repo: string, bead: string) => call<{ bead: string; state: string }>(
    `/api/projects/pending/${action}`, { method: "POST", body: JSON.stringify({ repo, bead }) }),
  retryProjectLabels: (id: string) => call<{ project: Project }>(`/api/projects/${encodeURIComponent(id)}/labels`,
    { method: "POST", body: "{}" }),
  setProjectUsageGate: (id: string, value: ProjectUsageGate) => call<{ project: Project }>(
    `/api/projects/${encodeURIComponent(id)}/usage-gate`, { method: "PUT", body: JSON.stringify({ past_usage_gate: value }) }),
  setProjectUsageBudget: (id: string, body: { weekly_budget_pct?: number | null; daily_pace_pct?: number | null }) =>
    call<{ project: Project }>(`/api/projects/${encodeURIComponent(id)}/usage-budget`,
      { method: "PUT", body: JSON.stringify(body) }),
  releaseProject: (id: string) => call<{ project: Project }>(`/api/projects/${encodeURIComponent(id)}/release`,
    { method: "POST", body: "{}" }),
  deleteProject: (id: string) => call<Record<string, never>>(`/api/projects/${encodeURIComponent(id)}`, { method: "DELETE" }),
  handOffProject: (id: string, agent: string) => call<{ project: Project }>(
    `/api/projects/${encodeURIComponent(id)}/handoff`, { method: "POST", body: JSON.stringify({ agent }) }),
  /** Give one open, unclaimed bead under the project's epics to *agent*; null puts it back on its epic's agent. */
  pinProjectBead: (id: string, bead: string, agent: string | null) => call<{ project: Project; bead: string;
    agent: string | null; before: string | null; retried: boolean }>(
    `/api/projects/${encodeURIComponent(id)}/beads/${encodeURIComponent(bead)}/agent`,
    { method: "POST", body: JSON.stringify({ agent }) }),
  maintenanceRepos: () => call<{ repos: Record<string, MaintainedRepo>; gitea_url: string }>("/api/maintenance/repos"),
  maintenancePreview: (repo: string) => call<MaintenancePreview>(
    `/api/maintenance/repos/preview?repo=${encodeURIComponent(repo)}`),
  maintenanceIssues: (repo: string) => call<{ issues: MaintenanceIssue[] }>(
    `/api/maintenance/repos/${repo.split("/").map(encodeURIComponent).join("/")}/issues`),
  enrollMaintenance: (repo: string, settings: { upstream?: string; security_scan: "daily" | "weekly";
    upkeep_scan: "weekly" | "monthly"; max_new_issues: number; ecosystem?: MaintenanceEcosystem; verify_command?: string }) =>
    call<{ repo: string; pr_number: number; pr_url: string }>("/api/maintenance/repos",
      { method: "POST", body: JSON.stringify({ repo, settings }) }),
  unenrollMaintenance: (repo: string) => call<{ repo: string; pr_number: number; pr_url: string }>(
    `/api/maintenance/repos/${repo.split("/").map(encodeURIComponent).join("/")}`, { method: "DELETE" }),
  removeMaintenanceRepo: (repo: string) => call<{ ok: boolean; repo: string }>(
    `/api/maintenance/repos/${repo.split("/").map(encodeURIComponent).join("/")}/remove`, { method: "POST", body: "{}" }),
  // The first-seen time, unlike the last-seen one, does not move when the alert repeats.
  dismissAlert: (alert: Pick<Alert, "text" | "first">) =>
    call<{ ok: true }>("/api/alerts/dismiss", { method: "POST", body: JSON.stringify({ text: alert.text, time: alert.first }) }),
  dismissAllAlerts: () => call<{ ok: true }>("/api/alerts/dismiss", { method: "POST", body: JSON.stringify({ all: true }) }),
  threads: (contact: string) => call<Thread[]>(`/api/contacts/${contact}/threads`),
  thread: (id: string) => call<Thread>(`/api/threads/${id}`),
  inbox: () => call<InboxReply>("/api/inbox"),
  // A field left out keeps its stored value; answer "" clears the picked option; dismissed true
  // dismisses the question unanswered and false takes that back.
  answerApproval: (item: string, change: { answer?: string; note?: string; dismissed?: boolean }) =>
    call<{ ok: true }>(`/api/approvals/items/${item}/answer`, { method: "POST", body: JSON.stringify(change) }),
  events: (id: string, after = 0) => call<{ items: CachedEvent[]; next: number }>(`/api/threads/${id}/events?after=${after}`),
  create: (contact: string, repo: string, instruction: string, pastGate: PastGate = "inherit", goal?: GoalInput) =>
    call<Thread>(`/api/contacts/${contact}/threads`, { method: "POST",
      body: JSON.stringify({ repo, instruction, past_usage_gate: pastGate, ...(goal ? { goal } : {}) }) }),
  setPastGate: (id: string, value: PastGate) =>
    call<Thread>(`/api/threads/${id}/usage-gate`, { method: "PUT", body: JSON.stringify({ past_usage_gate: value }) }),
  message: (id: string, text: string) =>
    call<MessageResult>(`/api/threads/${id}/messages`, { method: "POST", body: JSON.stringify({ text }) }),
  // A team job's agent by address (p2, reviewer:p2, final-reviewer, builders); the lead takes message().
  agentMessage: (id: string, to: string, text: string, urgent: boolean) =>
    call<AgentMessageResult>(`/api/threads/${id}/agent-messages`, { method: "POST", body: JSON.stringify({ to, text, urgent }) }),
  retry: (id: string) => call(`/api/threads/${id}/retry`, { method: "POST", body: "{}" }),
  // Reruns only the review of the job's open PR, as it stands (vap-iu4c).
  reviewAgain: (id: string) => call(`/api/threads/${id}/review-again`, { method: "POST", body: "{}" }),
  stop: (id: string) => call<Thread>(`/api/threads/${id}/stop`, { method: "POST", body: "{}" }),
  release: (id: string) => call<Thread>(`/api/threads/${id}/release`, { method: "POST", body: "{}" }),
  handoff: (id: string, contact: string) =>
    call<Thread>(`/api/threads/${id}/handoff`, { method: "POST", body: JSON.stringify({ contact }) }),
  deleteThread: (id: string) => call<{ ok: true }>(`/api/threads/${id}`, { method: "DELETE" }),
  settings: () => settingsReply().then((reply) => reply.settings),
  settingsDetail: () => settingsReply(),
  operatorConfig: () => call<OperatorConfigReply>("/api/operator-config"),
  effectiveConfig: () => call<EffectiveConfig>("/api/v1/config/effective"),
  credentialStatus: () => call<CredentialStatus>("/api/operator-credentials"),
  providerSignIns: () => call<{ providers: ProviderSignIn[] }>("/api/provider-sign-ins"),
  signInStart: (provider: string) => call<SignIn>(`/api/provider-sign-ins/${encodeURIComponent(provider)}`, { method: "POST", body: "{}" }),
  signInStatus: (id: string) => call<SignIn>(`/api/sign-ins/${encodeURIComponent(id)}`),
  signInCode: (id: string, code: string) => call<SignIn>(`/api/sign-ins/${encodeURIComponent(id)}/code`,
    { method: "POST", body: JSON.stringify({ code }) }),
  signInCancel: (id: string) => call<SignIn>(`/api/sign-ins/${encodeURIComponent(id)}/cancel`, { method: "POST", body: "{}" }),
  credentialChange: (change: CredentialChange) =>
    call<CredentialChangeReply>("/api/operator-credentials", { method: "POST", body: JSON.stringify(change) }),
  // warnings: models the credential broker would refuse; the save went through regardless.
  saveSettings: (settings: FleetSettings) =>
    call<{ settings: FleetSettings; version: number; warnings?: { field: string; message: string }[] }>("/api/settings",
      { method: "PUT", body: JSON.stringify({ settings, version: settings.version }) }).then((reply) => ({
      settings: reply.settings, warnings: (reply.warnings ?? []).map((w) => w.message) })),
  // The server answers 204 with no body; call() reads that as {}.
  deleteAgent: (id: string) => call<Record<string, never>>(`/api/agents/${id}`, { method: "DELETE" }),
  models: (provider: string = "local") => call<ModelsReply>(`/api/models?provider=${encodeURIComponent(provider)}`),
  modelSubstitutes: () => call<{ substitutes: ModelSubstitute[] }>("/api/model-substitutes"),
  uploadAvatar: (id: string, image: string) =>
    call<AvatarReply>(`/api/agents/${id}/avatar`, { method: "POST", body: JSON.stringify({ image }) }),
  dismissThread: (id: string) =>
    call<{ ok: boolean; id: string }>(`/api/threads/${encodeURIComponent(id)}/dismiss`, { method: "POST" }),
};

// The limits are fixed by the server's code, so the first reply's serve the page for its lifetime.
let knownLimits: Promise<TeamLimits> | null = null;
function settingsReply() {
  const reply = call<SettingsReply>("/api/settings");
  knownLimits = reply.then((r) => ({ ...DEFAULT_TEAM_LIMITS, ...r.limits?.team }),
    () => { knownLimits = null; return DEFAULT_TEAM_LIMITS; });
  return reply;
}
/** The server's team limits, from the last settings read or a fresh one; today's defaults if it fails. */
export function teamLimits(): Promise<TeamLimits> {
  if (!knownLimits) settingsReply().catch(() => undefined);
  return knownLimits!;
}

// A null team asks the server for the saved default team.
export type SpecUpload = { name: string; content_b64: string };
export const createTeamJob = (instruction: string, repos: string[], team: Team | null, standingTeamId = "main", specUploads: SpecUpload[] = []) =>
  call<{ thread: Thread; spec_upload_note?: string }>("/api/threads", { method: "POST", body: JSON.stringify({ kind: "team", instruction, repos, team, epic_mode: true, standing_team_id: standingTeamId, ...(specUploads.length ? { spec_uploads: specUploads } : {}) }) });
export const resolveRepository = (name: string) =>
  call<{ matches: string[]; create_target: string | null }>(`/api/repositories/resolve?q=${encodeURIComponent(name)}`);
export const createRepository = (name: string) =>
  call<{ repo: string }>("/api/repositories", { method: "POST", body: JSON.stringify({ name }) });
export const teamJobs = () => call<{ threads: Thread[] }>("/api/threads?kind=team");
export const standingTeams = () => call<StandingTeam[]>("/api/standing-teams");
export const changeTeam = (id: string, team: Team, repos: string[]) =>
  call<{ thread: Thread }>(`/api/threads/${id}/team`, { method: "PUT", body: JSON.stringify({ team, repos }) });

export const isAuthLost = (err: unknown) => err instanceof Error && err.message === "login";

export function stream(
  id: string, after: number,
  onEvent: (e: CachedEvent) => void, onThread: (t: Thread) => void,
  onConnection: (connected: boolean) => void = () => {},
) {
  // Firefox sometimes gives up on an EventSource for good (readyState CLOSED,
  // no automatic retry). Reopen it ourselves from the last event we saw.
  let last = after;
  let source: EventSource | null = null;
  let retry: ReturnType<typeof setTimeout> | null = null;
  let stopped = false;
  const open = () => {
    source = new EventSource(`/api/threads/${id}/stream?after=${last}`);
    source.onopen = () => onConnection(true);
    source.onerror = () => {
      onConnection(false);
      if (source && source.readyState === EventSource.CLOSED && !stopped && retry === null) {
        retry = setTimeout(() => { retry = null; if (!stopped) open(); }, 3000);
      }
    };
    source.onmessage = (msg) => {
      let data: { type?: string; seq?: number; series?: number; bead_seq?: number; piece_id?: string; role?: EventRole; event?: CachedEvent["event"]; thread?: Thread };
      try { data = JSON.parse(msg.data); } catch { return; }  // ignore bad frames
      onConnection(true);
      if (data.type === "event" && data.event && typeof data.seq === "number") {
        last = Math.max(last, data.seq);
        onEvent({ seq: data.seq, series: data.series ?? 0, bead_seq: data.bead_seq ?? 0,
          piece_id: data.piece_id ?? "", role: data.role ?? "", event: data.event });
      }
      if (data.type === "thread" && data.thread) onThread(data.thread);
    };
  };
  open();
  return () => {
    stopped = true;
    if (retry !== null) clearTimeout(retry);
    source?.close();
  };
}
