"""SQLite schema and compatibility upgrades for Vapula state."""

from contextlib import closing
from urllib.parse import urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL);
INSERT OR IGNORE INTO meta VALUES ('version', 0);
CREATE TABLE IF NOT EXISTS threads (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, contact TEXT, tier TEXT, repo TEXT NOT NULL,
  instruction TEXT, title TEXT, issue INTEGER, container TEXT,
  state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', retries_used INTEGER NOT NULL DEFAULT 0,
  followups INTEGER NOT NULL DEFAULT 0, pr_number INTEGER, pr_url TEXT,
  repo_created INTEGER NOT NULL DEFAULT 0,
  base_branch TEXT NOT NULL DEFAULT '',
  planner TEXT NOT NULL DEFAULT '', bead_seq INTEGER NOT NULL DEFAULT 0,
  api_client TEXT NOT NULL DEFAULT '', client_ref TEXT NOT NULL DEFAULT '',
  callback_url TEXT NOT NULL DEFAULT '', held INTEGER NOT NULL DEFAULT 0,
  stop_message_id INTEGER NOT NULL DEFAULT 0,
  team_json TEXT NOT NULL DEFAULT '', repos_json TEXT NOT NULL DEFAULT '[]',
  checkpoints_json TEXT NOT NULL DEFAULT '[]', readable_repos_json TEXT NOT NULL DEFAULT '[]',
  lead_runs INTEGER NOT NULL DEFAULT 0, invalid_batches INTEGER NOT NULL DEFAULT 0,
  final_rounds INTEGER NOT NULL DEFAULT 0, bases_json TEXT NOT NULL DEFAULT '{}',
  bd_parent TEXT NOT NULL DEFAULT '', bd_closed INTEGER NOT NULL DEFAULT 0,
  epic_mode INTEGER NOT NULL DEFAULT 0, standing_team_id TEXT NOT NULL DEFAULT '',
  context_json TEXT NOT NULL DEFAULT '[]', completion_summary TEXT NOT NULL DEFAULT '',
  past_gate TEXT NOT NULL DEFAULT 'inherit',
  goal_json TEXT NOT NULL DEFAULT '', goal_outcome TEXT NOT NULL DEFAULT '',
  ticket_bead TEXT NOT NULL DEFAULT '', ticket_attempt TEXT NOT NULL DEFAULT '',
  ticket_outcome TEXT NOT NULL DEFAULT '', ticket_tokens INTEGER,
  inbox_dismissed_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS team_specs (
  thread_id TEXT PRIMARY KEY, docs_json TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, branch TEXT NOT NULL,
  workspace TEXT NOT NULL, provider TEXT NOT NULL, container TEXT NOT NULL DEFAULT '',
  runtime TEXT NOT NULL DEFAULT 'openhands', model TEXT NOT NULL DEFAULT '',
  agent TEXT NOT NULL DEFAULT '',
  endpoint TEXT NOT NULL DEFAULT '', key TEXT NOT NULL DEFAULT '', conversation TEXT NOT NULL DEFAULT '',
  opencode_turn_id TEXT NOT NULL DEFAULT '', opencode_user_id TEXT NOT NULL DEFAULT '',
  opencode_started_ms INTEGER NOT NULL DEFAULT 0,
  starting_sha TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  finished_at TEXT, bead_seq INTEGER NOT NULL DEFAULT 0,
  series INTEGER NOT NULL DEFAULT 0,
  piece_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
  event_seq INTEGER NOT NULL DEFAULT 0, continuation_of INTEGER NOT NULL DEFAULT 0,
  cleanup_done INTEGER NOT NULL DEFAULT 0, review_scope_hash TEXT NOT NULL DEFAULT '',
  team_token_hash TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS live_attempts_by_thread ON attempts (thread_id, id) WHERE finished_at IS NULL;
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, text TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt_id INTEGER, delivery_kind TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, event_id TEXT NOT NULL,
  timestamp TEXT, body TEXT NOT NULL, bead_seq INTEGER NOT NULL DEFAULT 0,
  series INTEGER NOT NULL DEFAULT 0,
  piece_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
  UNIQUE (thread_id, event_id));
CREATE TABLE IF NOT EXISTS screenshots (
  attempt_id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, png BLOB NOT NULL,
  width INTEGER NOT NULL, height INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS beads (
  thread_id TEXT NOT NULL, series INTEGER NOT NULL, seq INTEGER NOT NULL, bd_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL, description TEXT NOT NULL, acceptance TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending', commit_sha TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  tier TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, series, seq));
CREATE INDEX IF NOT EXISTS events_thread ON events (thread_id, seq);
CREATE TABLE IF NOT EXISTS goal_iterations (
  thread_id TEXT NOT NULL, series INTEGER NOT NULL, seq INTEGER NOT NULL, attempt_id INTEGER NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL DEFAULT 'running', commit_sha TEXT NOT NULL DEFAULT '',
  check_result TEXT NOT NULL DEFAULT '', metric REAL, detail TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, series, seq));
CREATE TABLE IF NOT EXISTS callbacks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, thread_id TEXT NOT NULL,
  client TEXT NOT NULL, url TEXT NOT NULL, event TEXT NOT NULL, snapshot TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL, first_at REAL NOT NULL, last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, delivered_at TEXT);
CREATE INDEX IF NOT EXISTS callbacks_due ON callbacks (status, next_at);
-- Every pull request a thread has opened, one series each; threads.pr_* is only
-- the current series' and is cleared when a follow-up starts. state: open,
-- merged, or closed (unmerged, or superseded by a new series).
CREATE TABLE IF NOT EXISTS pulls (
  thread_id TEXT NOT NULL, repo TEXT NOT NULL DEFAULT '', series INTEGER NOT NULL, pr_number INTEGER NOT NULL,
  pr_url TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open', merged_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, repo, pr_number));
CREATE TABLE IF NOT EXISTS pieces (
  thread_id TEXT NOT NULL, piece_id TEXT NOT NULL, repo TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT NOT NULL, acceptance TEXT NOT NULL, builder TEXT NOT NULL,
  depends_on_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'pending',
  branch TEXT NOT NULL DEFAULT '', starting_sha TEXT NOT NULL DEFAULT '', commit_sha TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '', pr_number INTEGER, pr_url TEXT NOT NULL DEFAULT '',
  review_rounds INTEGER NOT NULL DEFAULT 0, rebases INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', bd_id TEXT NOT NULL DEFAULT '',
  bd_closed INTEGER NOT NULL DEFAULT 0,
  epic_id TEXT NOT NULL DEFAULT '', created_seq INTEGER NOT NULL, PRIMARY KEY (thread_id, piece_id));
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, piece_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL, round INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
  verdict TEXT NOT NULL, notes_json TEXT NOT NULL DEFAULT '[]',
  risk TEXT NOT NULL DEFAULT 'high', risk_reasons_json TEXT NOT NULL DEFAULT '[]',
  merged INTEGER NOT NULL DEFAULT 0,
  scope_hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS epics (
  thread_id TEXT NOT NULL, epic_id TEXT NOT NULL, title TEXT NOT NULL,
  description TEXT NOT NULL, acceptance TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending', ordinal INTEGER NOT NULL, bd_id TEXT NOT NULL DEFAULT '',
  bd_closed INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (thread_id, epic_id));
CREATE TABLE IF NOT EXISTS standing_teams (
  id TEXT PRIMARY KEY, team_json TEXT NOT NULL, context_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL);
-- Messages between the agents of one team job; from_attempt 0 is the owner. Kept for the
-- life of the thread. delivered_by: steered, prompt, inbox or lead-state.
CREATE TABLE IF NOT EXISTS agent_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
  from_role TEXT NOT NULL, from_piece TEXT NOT NULL DEFAULT '', from_attempt INTEGER NOT NULL,
  to_role TEXT NOT NULL, to_piece TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL, urgent INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, delivered_attempt INTEGER, delivered_at TEXT, delivered_by TEXT,
  push_attempt INTEGER, push_id TEXT, push_turn_id TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS agent_messages_to ON agent_messages (thread_id, to_role, to_piece, id);
CREATE INDEX IF NOT EXISTS agent_messages_from ON agent_messages (from_attempt);
-- Team MCP tool calls of team attempts, one row per call ID, written by add_events as the
-- runtimes' tool_call events arrive: team is 1 once an event names a team tool, refused 1 once a
-- result carries /team-mcp's refusal. A Claude Code result names no tool, so either may come first.
CREATE TABLE IF NOT EXISTS team_tool_calls (
  thread_id TEXT NOT NULL, call_id TEXT NOT NULL, attempt_id INTEGER NOT NULL,
  team INTEGER NOT NULL DEFAULT 0, refused INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (thread_id, call_id));
CREATE INDEX IF NOT EXISTS team_tool_calls_attempt ON team_tool_calls (attempt_id, refused);
CREATE TABLE IF NOT EXISTS deleted_tickets (
  thread_id TEXT NOT NULL, started_at TEXT NOT NULL, deleted_at TEXT NOT NULL,
  PRIMARY KEY (thread_id, started_at));
CREATE TABLE IF NOT EXISTS coordination_sessions (
  id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, instance_id TEXT NOT NULL,
  generation INTEGER NOT NULL, token_hash TEXT NOT NULL UNIQUE, credential_hash TEXT NOT NULL,
  runtime TEXT NOT NULL, model_provider TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '',
  repo TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'idle', bead_id TEXT NOT NULL DEFAULT '',
  beads_database TEXT NOT NULL DEFAULT '',
  capabilities_json TEXT NOT NULL DEFAULT '{}', started_at REAL NOT NULL, last_heartbeat_at REAL NOT NULL,
  expires_at REAL NOT NULL, ended_at REAL,
  UNIQUE (principal_id, instance_id, generation));
CREATE INDEX IF NOT EXISTS coordination_live ON coordination_sessions (expires_at, ended_at);
CREATE INDEX IF NOT EXISTS coordination_instance ON coordination_sessions (principal_id, instance_id, generation);
CREATE TABLE IF NOT EXISTS coordination_mail (
  id TEXT PRIMARY KEY, sender_session TEXT NOT NULL, sender_principal TEXT NOT NULL,
  repo TEXT NOT NULL, body TEXT, priority TEXT NOT NULL, client_ref TEXT NOT NULL,
  thread_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, expires_at REAL NOT NULL,
  metadata_json TEXT NOT NULL DEFAULT '',
  UNIQUE (sender_principal, client_ref));
CREATE INDEX IF NOT EXISTS coordination_mail_retention ON coordination_mail (expires_at);
CREATE INDEX IF NOT EXISTS coordination_mail_rate ON coordination_mail (sender_principal, created_at);
CREATE TABLE IF NOT EXISTS coordination_mail_recipients (
  event_seq INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL,
  recipient_key TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
  surfaced_at REAL, read_at REAL, UNIQUE (message_id, recipient_key));
CREATE INDEX IF NOT EXISTS coordination_mail_inbox ON coordination_mail_recipients (recipient_key, event_seq);
CREATE TABLE IF NOT EXISTS coordination_mail_cursors (
  recipient_key TEXT PRIMARY KEY, event_seq INTEGER NOT NULL DEFAULT 0);
-- Owner approvals (vap-zm2c): questions an agent session queues for the owner, answered in the
-- Inbox. notify_due_at is when the asking session is next told its batch is answered; notified_*
-- on an item is what it was last told, so a later change by the owner is noticed.
-- expired_at (vap-lb7i): when a batch still waiting on the owner a day after it was asked left the
-- Inbox; dismissed_at on an item: when the owner dismissed it instead of answering. Columns added
-- after the first release are also listed in MIGRATIONS.
CREATE TABLE IF NOT EXISTS approval_batches (
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL, instance_id TEXT NOT NULL,
  principal_id TEXT NOT NULL, repo TEXT NOT NULL DEFAULT '', session_label TEXT NOT NULL DEFAULT '',
  client_ref TEXT NOT NULL, created_at REAL NOT NULL, notify_due_at REAL, notified_at REAL,
  withdrawn_at REAL, expired_at REAL, UNIQUE (principal_id, client_ref));
CREATE INDEX IF NOT EXISTS approval_batches_due ON approval_batches (notify_due_at);
CREATE TABLE IF NOT EXISTS approval_items (
  id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, position INTEGER NOT NULL, title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '[]', options TEXT NOT NULL DEFAULT '[]', hands INTEGER NOT NULL DEFAULT 0,
  answer TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', answered_at REAL,
  notified_answer TEXT NOT NULL DEFAULT '', notified_note TEXT NOT NULL DEFAULT '',
  acted TEXT NOT NULL DEFAULT '', acted_at REAL, dismissed_at REAL,
  notified_dismissed INTEGER NOT NULL DEFAULT 0, UNIQUE (batch_id, position));
CREATE TABLE IF NOT EXISTS approval_images (
  id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, item_id TEXT, position INTEGER NOT NULL DEFAULT 0,
  alt TEXT NOT NULL DEFAULT '', png BLOB NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS approval_images_item ON approval_images (item_id, position);
CREATE TABLE IF NOT EXISTS coordination_help_reservations (
  id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, client_ref TEXT NOT NULL,
  fingerprint TEXT NOT NULL, thread_id TEXT NOT NULL UNIQUE, provider TEXT NOT NULL,
  slot_key TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  released_at REAL, UNIQUE (principal_id, client_ref));
CREATE INDEX IF NOT EXISTS coordination_help_live ON coordination_help_reservations (released_at, expires_at);
CREATE TABLE IF NOT EXISTS coordination_delegations (
  id TEXT PRIMARY KEY, repo TEXT NOT NULL, bead_id TEXT NOT NULL,
  sender_principal TEXT NOT NULL, sender_session TEXT NOT NULL,
  sender_actor TEXT NOT NULL, receiver_principal TEXT NOT NULL,
  receiver_session TEXT NOT NULL, receiver_actor TEXT NOT NULL,
  client_ref TEXT NOT NULL, fingerprint TEXT NOT NULL,
  reason TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'proposed',
  error_code TEXT NOT NULL DEFAULT '', error_detail TEXT NOT NULL DEFAULT '',
  workspace TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
  expires_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE (sender_principal, client_ref));
CREATE UNIQUE INDEX IF NOT EXISTS coordination_delegation_active
  ON coordination_delegations (repo, bead_id)
  WHERE state IN ('proposed', 'accepted', 'preparing', 'committed');
CREATE INDEX IF NOT EXISTS coordination_delegation_expiry
  ON coordination_delegations (state, expires_at);
CREATE TABLE IF NOT EXISTS coordination_handoff_senders (
  session_id TEXT PRIMARY KEY, credential_hash TEXT NOT NULL, principal_id TEXT NOT NULL,
  repo TEXT NOT NULL, bead_id TEXT NOT NULL, database_name TEXT NOT NULL,
  gate_id TEXT NOT NULL UNIQUE, opencode_session TEXT NOT NULL,
  workspace TEXT NOT NULL UNIQUE, source_branch TEXT NOT NULL DEFAULT '',
  starting_sha TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS coordination_handoff_receivers (
  delegation_id TEXT PRIMARY KEY, gate_id TEXT NOT NULL UNIQUE,
  container_name TEXT NOT NULL UNIQUE, password TEXT NOT NULL,
  opencode_session TEXT NOT NULL DEFAULT '', endpoint TEXT NOT NULL DEFAULT '',
  prompt_state TEXT NOT NULL DEFAULT 'pending', prompt_input_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, retired_at REAL);
CREATE TABLE IF NOT EXISTS coordination_handoff_publications (
  delegation_id TEXT PRIMARY KEY REFERENCES coordination_delegations(id),
  branch TEXT NOT NULL, base_sha TEXT NOT NULL, source_branch TEXT NOT NULL,
  stage TEXT NOT NULL DEFAULT 'requested', commit_sha TEXT NOT NULL DEFAULT '',
  pr_number INTEGER NOT NULL DEFAULT 0, pr_url TEXT NOT NULL DEFAULT '',
  ci_state TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT '',
  error_detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS coordination_claims (
  principal_id TEXT NOT NULL, client_ref TEXT NOT NULL, repo TEXT NOT NULL,
  session_id TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL,
  bead_id TEXT NOT NULL DEFAULT '', database_name TEXT NOT NULL DEFAULT '',
  request_token TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (principal_id, client_ref));
CREATE UNIQUE INDEX IF NOT EXISTS coordination_claim_pending
  ON coordination_claims (principal_id) WHERE state = 'pending';
-- Projects page (vap-a2dx.6): the owner's choices for a run of a repository's epics. Bead
-- state is read live from the beads server, never stored. labels: whether the agent and
-- usage-override labels are on the epics ('pending' until written, 'partial' when an
-- epic failed: labels_failed_json says which and why, 'applied').
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, repo TEXT NOT NULL, database_name TEXT NOT NULL, agent TEXT NOT NULL,
  past_gate TEXT NOT NULL DEFAULT 'inherit', needs_approval INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'beads', state TEXT NOT NULL,
  labels TEXT NOT NULL DEFAULT 'pending', labels_failed_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  -- slice D: fleet:held taken off the work under its epics once per start or hand-off
  -- (unheld_json: the beads given back), and the agents it was handed off from.
  unhold_pending INTEGER NOT NULL DEFAULT 0, unheld_json TEXT NOT NULL DEFAULT '[]',
  previous_agents TEXT NOT NULL DEFAULT '',
  -- slice E1: a project planned from a spec or concept (source 'spec' or 'concept'). brief: the
  -- owner's text; spec: the spec a concept's planner wrote; breakdown_json: the last valid
  -- breakdown (plain data, validated by plan.validate_breakdown); plan_replies_json: the
  -- planner's answer per turn; planning_thread: the direct thread that runs the turns.
  brief TEXT NOT NULL DEFAULT '', spec TEXT NOT NULL DEFAULT '', breakdown_json TEXT NOT NULL DEFAULT '',
  plan_replies_json TEXT NOT NULL DEFAULT '[]', planning_thread TEXT NOT NULL DEFAULT '',
  -- slice E2: the beads written from the breakdown ({key: id}), those a revision could not
  -- close ([{key, id, why}]), whether they still carry plan:pending, and the owner's approval.
  plan_beads_json TEXT NOT NULL DEFAULT '{}', plan_kept_json TEXT NOT NULL DEFAULT '[]',
  plan_pending INTEGER NOT NULL DEFAULT 0, approved INTEGER NOT NULL DEFAULT 0,
  -- vap-54fm: single beads under its epics the owner pinned to an agent from the page
  -- ({bead id: agent id}); Vapula wrote each agent: label, and a release takes it off.
  bead_pins_json TEXT NOT NULL DEFAULT '{}',
  -- vap-k8y8: durable project lifecycle, idea metadata, bounded effort, and acceptance.
  title TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 2,
  why TEXT NOT NULL DEFAULT '', increment TEXT NOT NULL DEFAULT '',
  acceptance_json TEXT NOT NULL DEFAULT '[]', decisions_json TEXT NOT NULL DEFAULT '[]',
  effort_json TEXT NOT NULL DEFAULT '{}', repo_target_json TEXT NOT NULL DEFAULT '{}',
  evidence_json TEXT NOT NULL DEFAULT '{}', next_action TEXT NOT NULL DEFAULT '',
  accepted_at TEXT NOT NULL DEFAULT '', acceptance_note TEXT NOT NULL DEFAULT '',
  client_ref TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS project_epics (
  project_id TEXT NOT NULL, database_name TEXT NOT NULL, epic_id TEXT NOT NULL, position INTEGER NOT NULL,
  replace_from TEXT, wrote_agent INTEGER NOT NULL DEFAULT 0, wrote_usage TEXT,
  wrote_pin TEXT,  -- the agent whose pin Vapula wrote (wrote_agent)
  PRIMARY KEY (project_id, epic_id));
CREATE INDEX IF NOT EXISTS project_epics_bead ON project_epics (database_name, epic_id);
-- The track record (vap-ec0r.6): one row per pull request the fleet or Vapula opened, noted
-- when Vapula opens it or when the scanner first reports it closed. outcome '' while open;
-- fleet_sha is the last commit the fleet pushed; vapula/track_record.py has the outcomes.
CREATE TABLE IF NOT EXISTS fleet_pulls (
  repo TEXT NOT NULL, number INTEGER NOT NULL, source TEXT NOT NULL, work_ref TEXT NOT NULL DEFAULT '',
  risk TEXT NOT NULL DEFAULT 'unrated', tier TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  agent TEXT NOT NULL DEFAULT '', fleet_sha TEXT NOT NULL DEFAULT '', fleet_shas TEXT NOT NULL DEFAULT '',
  lines_changed INTEGER NOT NULL DEFAULT -1, evidence INTEGER NOT NULL DEFAULT 0,
  opened_at TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '', closed_at TEXT NOT NULL DEFAULT '',
  merge_seconds INTEGER, recorded_at TEXT NOT NULL, PRIMARY KEY (repo, number));
-- Orchestrator daily frontier usage brake and usage-out live sessions (vap-b526.3).
CREATE TABLE IF NOT EXISTS orchestrator_budget_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  work_id TEXT NOT NULL,
  attempt TEXT NOT NULL DEFAULT '',
  target TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  UNIQUE (day, kind, work_id, attempt));
CREATE INDEX IF NOT EXISTS orchestrator_budget_events_day ON orchestrator_budget_events (day);
-- Per-project rolling 7-day and daily frontier usage burn attribution (vap-fqnz).
CREATE TABLE IF NOT EXISTS project_usage_burns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  burned_pct REAL NOT NULL,
  day TEXT NOT NULL,
  recorded_at REAL NOT NULL,
  source TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS project_usage_burns_proj ON project_usage_burns (project_id, recorded_at);
CREATE TABLE IF NOT EXISTS orchestrator_session_usage (
  session_id TEXT PRIMARY KEY,
  reason TEXT NOT NULL DEFAULT '',
  unavailable_until REAL NOT NULL,
  marked_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orchestrator_provider_baselines (
  day TEXT NOT NULL,
  provider TEXT NOT NULL,
  baseline_pct REAL NOT NULL,
  reset_at REAL,
  last_pct REAL NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY (day, provider));
-- Orchestrator finished-work digest buffer and active block tracking (vap-b526.5, vap-hca3).
CREATE TABLE IF NOT EXISTS orchestrator_finished_buffer (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  work_id TEXT NOT NULL,
  thread_id TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  repo TEXT NOT NULL DEFAULT '',
  pr_url TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  finished_at REAL NOT NULL,
  digest_batch_id TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS orchestrator_finished_pending
  ON orchestrator_finished_buffer (digest_batch_id, finished_at);
CREATE TABLE IF NOT EXISTS orchestrator_active_blocks (
  work_id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL,
  created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orchestrator_thread_blocks (
  block_key TEXT PRIMARY KEY,
  work_id TEXT NOT NULL,
  thread_id TEXT NOT NULL DEFAULT '',
  batch_id TEXT NOT NULL,
  item_id TEXT NOT NULL DEFAULT '',
  thread_updated_at TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS orchestrator_thread_blocks_item
  ON orchestrator_thread_blocks (item_id);
CREATE INDEX IF NOT EXISTS orchestrator_thread_blocks_work
  ON orchestrator_thread_blocks (work_id);
CREATE TABLE IF NOT EXISTS orchestrator_reported_finished (
  thread_id TEXT NOT NULL,
  followups INTEGER NOT NULL DEFAULT 0,
  recorded_at REAL NOT NULL,
  PRIMARY KEY (thread_id, followups));
CREATE TABLE IF NOT EXISTS orchestrator_report_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL);
"""
MIGRATIONS = {
    # Existing projects were started before held work was given back: none is owed now.
    "projects": {"unhold_pending": "INTEGER NOT NULL DEFAULT 0", "unheld_json": "TEXT NOT NULL DEFAULT '[]'",
                 "previous_agents": "TEXT NOT NULL DEFAULT ''",
                 "brief": "TEXT NOT NULL DEFAULT ''", "spec": "TEXT NOT NULL DEFAULT ''",
                 "breakdown_json": "TEXT NOT NULL DEFAULT ''", "plan_replies_json": "TEXT NOT NULL DEFAULT '[]'",
                 "planning_thread": "TEXT NOT NULL DEFAULT ''",
                 "plan_beads_json": "TEXT NOT NULL DEFAULT '{}'", "plan_kept_json": "TEXT NOT NULL DEFAULT '[]'",
                 "plan_pending": "INTEGER NOT NULL DEFAULT 0", "approved": "INTEGER NOT NULL DEFAULT 0",
                 "bead_pins_json": "TEXT NOT NULL DEFAULT '{}'",
                 "title": "TEXT NOT NULL DEFAULT ''", "priority": "INTEGER NOT NULL DEFAULT 2",
                 "why": "TEXT NOT NULL DEFAULT ''", "increment": "TEXT NOT NULL DEFAULT ''",
                 "acceptance_json": "TEXT NOT NULL DEFAULT '[]'", "decisions_json": "TEXT NOT NULL DEFAULT '[]'",
                 "effort_json": "TEXT NOT NULL DEFAULT '{}'", "repo_target_json": "TEXT NOT NULL DEFAULT '{}'",
                 "evidence_json": "TEXT NOT NULL DEFAULT '{}'", "next_action": "TEXT NOT NULL DEFAULT ''",
                 "accepted_at": "TEXT NOT NULL DEFAULT ''", "acceptance_note": "TEXT NOT NULL DEFAULT ''",
                 "weekly_budget_pct": "REAL", "daily_pace_pct": "REAL",
                 "client_ref": "TEXT NOT NULL DEFAULT ''"},
    "project_epics": {"wrote_pin": "TEXT"},
    # Expiry and dismissal of owner questions (vap-lb7i).
    "approval_batches": {"expired_at": "REAL"},
    "approval_items": {"dismissed_at": "REAL", "notified_dismissed": "INTEGER NOT NULL DEFAULT 0"},
    # The shared-server Beads database a session says its repository uses (vap-fywr).
    "coordination_sessions": {"beads_database": "TEXT NOT NULL DEFAULT ''"},
    "coordination_mail": {"metadata_json": "TEXT NOT NULL DEFAULT ''"},
    "threads": {"repo_created": "INTEGER NOT NULL DEFAULT 0", "planner": "TEXT NOT NULL DEFAULT ''",
                "base_branch": "TEXT NOT NULL DEFAULT ''",
                # Ticket runs (vap-z0az): the fleet bead a run belongs to, its stage (the scanner's
                # view attempt: normal, repair, review, review-repair, ci, ...), how it ended, and
                # the broker tokens it was charged (NULL when not metered or not yet known).
                "ticket_bead": "TEXT NOT NULL DEFAULT ''", "ticket_attempt": "TEXT NOT NULL DEFAULT ''",
                "ticket_outcome": "TEXT NOT NULL DEFAULT ''", "ticket_tokens": "INTEGER",
                "bead_seq": "INTEGER NOT NULL DEFAULT 0",
                # Job API: which client asked, its own reference, where to report back.
                "api_client": "TEXT NOT NULL DEFAULT ''", "client_ref": "TEXT NOT NULL DEFAULT ''",
                "callback_url": "TEXT NOT NULL DEFAULT ''",
                # 1 while a queued thread waits for room (usage gate, worker limit, cleanup).
                "held": "INTEGER NOT NULL DEFAULT 0",
                "stop_message_id": "INTEGER NOT NULL DEFAULT 0",
                # Team jobs: the team, its repos, queued lead checkpoints, and run counters.
                "team_json": "TEXT NOT NULL DEFAULT ''", "repos_json": "TEXT NOT NULL DEFAULT '[]'",
                "checkpoints_json": "TEXT NOT NULL DEFAULT '[]'",
                "readable_repos_json": "TEXT NOT NULL DEFAULT '[]'",
                "lead_runs": "INTEGER NOT NULL DEFAULT 0", "invalid_batches": "INTEGER NOT NULL DEFAULT 0",
                "final_rounds": "INTEGER NOT NULL DEFAULT 0", "bases_json": "TEXT NOT NULL DEFAULT '{}'",
                "bd_parent": "TEXT NOT NULL DEFAULT ''", "bd_closed": "INTEGER NOT NULL DEFAULT 0",
                "epic_mode": "INTEGER NOT NULL DEFAULT 0", "standing_team_id": "TEXT NOT NULL DEFAULT ''",
                "context_json": "TEXT NOT NULL DEFAULT '[]'", "completion_summary": "TEXT NOT NULL DEFAULT ''",
                # A finished team job's integration -> default-branch review pull requests (vap-ziwm):
                # '' never asked (jobs from before), 'pending' until opened or found unneeded, then 'done'.
                "review_pull": "TEXT NOT NULL DEFAULT ''",
                # 1: the client asked Vapula to merge the review pull request after the final review
                # approves and CI passes (job API merge_review, needs may_merge_review).
                "merge_review": "INTEGER NOT NULL DEFAULT 0",
                # The integration commit, per repository, the latest final review checked out; merge_review
                # merges only that commit. merged_at: when the job reached merged (merge_review's CI wait).
                "reviewed_shas_json": "TEXT NOT NULL DEFAULT '{}'", "merged_at": "TEXT NOT NULL DEFAULT ''",
                # usage-wait: when (UTC ISO) to re-check usage and resume; '' = unknown, check now.
                "resume_at": "TEXT NOT NULL DEFAULT ''",
                # Owner dismissed this stalled/needs-you thread from the Inbox (vap-btmj).
                "inbox_dismissed_at": "TEXT NOT NULL DEFAULT ''",
                # Consecutive usage-limit pauses while usage read as available; the third stalls the thread.
                "usage_pauses": "INTEGER NOT NULL DEFAULT 0",
                # A direct job's "allowed past the usage gate": 'inherit' its agent's setting, 'on' or 'off'.
                "past_gate": "TEXT NOT NULL DEFAULT 'inherit'",
                # The branch Release pushed the job's unpublished work to; '' when never released.
                "released_branch": "TEXT NOT NULL DEFAULT ''",
                # A project's planning chat (vap-a2dx.6 E1): its turns plan, they never build.
                "project_id": "TEXT NOT NULL DEFAULT ''",
                # A goal job (vap-ec0r.9): its stop condition and caps as JSON, '' for every other chat;
                # goal_outcome: '' while looping, then 'met' or 'not met: <why>'.
                "goal_json": "TEXT NOT NULL DEFAULT ''", "goal_outcome": "TEXT NOT NULL DEFAULT ''",
                # 1 when the job was explicitly submitted as an operation-map handoff (vap-b526.1).
                "handoff": "INTEGER NOT NULL DEFAULT 0"},
    "attempts": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0",
                 "runtime": "TEXT NOT NULL DEFAULT 'openhands'",
                 # Written before each OpenCode prompt submission so a new process can observe,
                 # without resending, the same logical turn and deduplicate its activity.
                 "opencode_turn_id": "TEXT NOT NULL DEFAULT ''",
                 "opencode_user_id": "TEXT NOT NULL DEFAULT ''",
                 "opencode_started_ms": "INTEGER NOT NULL DEFAULT 0",
                 # The model the attempt launched with; steering and resumes keep it.
                 "model": "TEXT NOT NULL DEFAULT ''",
                 # Actual team worker contact, including a substitute reviewer.
                 "agent": "TEXT NOT NULL DEFAULT ''",
                 # A final review: {repo: integration commit it checked out}, for merge_review.
                 "repo_shas_json": "TEXT NOT NULL DEFAULT '{}'",
                 # Team jobs: the piece and role (lead, builder, reviewer) the attempt works for.
                 "piece_id": "TEXT NOT NULL DEFAULT ''", "role": "TEXT NOT NULL DEFAULT ''",
                 # The newest event seq when the attempt was created: its own events come after it.
                 "event_seq": "INTEGER NOT NULL DEFAULT 0",
                 "continuation_of": "INTEGER NOT NULL DEFAULT 0",
                 "cleanup_done": "INTEGER NOT NULL DEFAULT 0", "review_scope_hash": "TEXT NOT NULL DEFAULT ''",
                 # SHA-256 of the team worker's /team-mcp token; '' once revoked. The token itself is kept nowhere.
                 "team_token_hash": "TEXT NOT NULL DEFAULT ''",
                 # A usage-wait attempt's work as pushed to refs/vapula/wip/...; '' when not saved off this machine.
                 "wip_sha": "TEXT NOT NULL DEFAULT ''",
                 # A frontier worker's broker grant budget, and the input plus output tokens the broker
                 # reported when the grant was revoked (-1: never reported). Goal jobs charge these.
                 "token_budget": "INTEGER NOT NULL DEFAULT 0", "tokens_spent": "INTEGER NOT NULL DEFAULT -1",
                 # A team piece or final review: {repo: the PR line naming the data contracts it checked}
                 # (vap-vzse), as JSON; '' when none were read.
                 "review_contracts": "TEXT NOT NULL DEFAULT ''"},
    "events": {"bead_seq": "INTEGER NOT NULL DEFAULT 0", "series": "INTEGER NOT NULL DEFAULT 0",
               "piece_id": "TEXT NOT NULL DEFAULT ''", "role": "TEXT NOT NULL DEFAULT ''"},
    "messages": {"delivery_kind": "TEXT NOT NULL DEFAULT ''"},
    "pulls": {"merged_at": "TEXT NOT NULL DEFAULT ''"},
    # The planner's tier for the bead. Unused since the local-small tier was retired: older
    # rows may say 'local-small', and every bead runs on the thread's own agent.
    "beads": {"tier": "TEXT NOT NULL DEFAULT ''"},
    # When the piece last changed state (its creation until then); '' for pieces from before the column.
    "pieces": {"state_changed_at": "TEXT NOT NULL DEFAULT ''", "epic_id": "TEXT NOT NULL DEFAULT ''",
               "bd_closed": "INTEGER NOT NULL DEFAULT 0",
               # Why the last build failed, for the rebuild's prompt; the note may since say it waits.
               "last_failure": "TEXT NOT NULL DEFAULT ''"},
    "reviews": {"scope_hash": "TEXT NOT NULL DEFAULT ''",
                "risk": "TEXT NOT NULL DEFAULT 'high'",
                "risk_reasons_json": "TEXT NOT NULL DEFAULT '[]'"},
    "epics": {"bd_id": "TEXT NOT NULL DEFAULT ''", "bd_closed": "INTEGER NOT NULL DEFAULT 0"},
    # A send_to_agent call's first message id on every row it stored (a broadcast stores several);
    # NULL for the lead's batch and the owner's messages.
    # A push owns an unread message until OpenCode definitely accepts or refuses it.
    # Keep an ambiguous submission reserved across process restarts rather than
    # exposing the same instruction to read_inbox or another worker attempt.
    "agent_messages": {"tool_send": "INTEGER", "push_attempt": "INTEGER", "push_id": "TEXT",
                       "push_turn_id": "TEXT NOT NULL DEFAULT ''"},
    # Old submitting/uncertain rows used OpenCode-generated IDs. They must not
    # be retried with a newly derived ID after upgrade.
    # retired_at: when the recipient container was removed after its publication finished.
    "coordination_handoff_receivers": {"prompt_input_id": "TEXT NOT NULL DEFAULT ''", "retired_at": "REAL"},
    "coordination_handoff_senders": {
        "source_branch": "TEXT NOT NULL DEFAULT ''", "starting_sha": "TEXT NOT NULL DEFAULT ''"},
    "coordination_claims": {"database_name": "TEXT NOT NULL DEFAULT ''",
                            "request_token": "TEXT NOT NULL DEFAULT ''"},
    "orchestrator_finished_buffer": {"thread_id": "TEXT NOT NULL DEFAULT ''"},
}
# After MIGRATIONS: an upgraded database has no api_client column until then.
INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS threads_client_ref ON threads (api_client, client_ref)
  WHERE api_client != '' AND client_ref != '';
DROP INDEX IF EXISTS orchestrator_finished_undigested_work;
CREATE UNIQUE INDEX IF NOT EXISTS orchestrator_finished_undigested_key
  ON orchestrator_finished_buffer (work_id, thread_id) WHERE digest_batch_id = '';
CREATE UNIQUE INDEX IF NOT EXISTS coordination_claim_request_token
  ON coordination_claims (request_token) WHERE request_token != '';
-- A database from before the pulls table: keep the current PR of each thread.
INSERT OR IGNORE INTO pulls (thread_id, repo, series, pr_number, pr_url, state)
  SELECT id, repo, followups, pr_number, COALESCE(pr_url, ''),
         CASE WHEN state = 'merged' THEN 'merged' ELSE 'open' END
  FROM threads WHERE pr_number IS NOT NULL;
"""


# Compute offload (docs/compute-offload.md, vap-oq6f). Experimental and off by default, so these
# tables are NOT part of SCHEMA: ensure_compute_schema creates them, and Store calls it only when
# config.json has compute.enabled true. A database that never had the feature on is unchanged.
# Turning the feature off again leaves the tables (and the run history) in place, unread.
# Times are epoch seconds, as the router compares heartbeats within seconds.
COMPUTE_SCHEMA = """
-- A pool host, keyed by the name its runner registers. labels_json: the labels it offers.
-- pressure: the last /proc/pressure/cpu reading its heartbeat sent (NULL: none yet).
-- running_runs_json: the run ids its last heartbeat said it is running. enabled: 0 takes the
-- host out of host choice; registering again does not turn it back on.
CREATE TABLE IF NOT EXISTS compute_hosts (
  name TEXT PRIMARY KEY, labels_json TEXT NOT NULL DEFAULT '[]',
  cores INTEGER NOT NULL DEFAULT 0, memory_mb INTEGER NOT NULL DEFAULT 0,
  runner_version TEXT NOT NULL DEFAULT '', data_url TEXT NOT NULL DEFAULT '',
  last_heartbeat_at REAL NOT NULL DEFAULT 0, pressure REAL,
  running_runs_json TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1,
  registered_at REAL NOT NULL);
-- One command run once on one host. client: the API client that asked. command_json: its argv.
-- host '' until one is chosen. state: queued, running, then finished (exit_status set), failed
-- (failure_reason set) or cancelled.
CREATE TABLE IF NOT EXISTS compute_runs (
  id TEXT PRIMARY KEY, client TEXT NOT NULL, repo_hint TEXT NOT NULL DEFAULT '',
  command_json TEXT NOT NULL, labels_json TEXT NOT NULL DEFAULT '[]', cores INTEGER NOT NULL,
  host TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'queued',
  queued_at REAL NOT NULL, started_at REAL, finished_at REAL,
  exit_status INTEGER, failure_reason TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS compute_runs_client ON compute_runs (client, queued_at);
CREATE INDEX IF NOT EXISTS compute_runs_state ON compute_runs (state, queued_at);
"""
# Columns added to the compute tables after their first release go here, as in MIGRATIONS, so a
# database that already has the tables gains them.
# The router's columns (vap-oq6f.7). compute_hosts.disk_json: the warm and cache disk use the last
# heartbeat reported. compute_runs: queue_until, when a queued run stops waiting for a host (NULL:
# no deadline); pinned_host, the one host its client asked for ('' any); stop_requested_at, when
# its client asked for a running run to be stopped (the runner is told on its next heartbeat);
# timings_json, the timings its runner reported with the result.
# What a runner takes (vap-oq6f.34), each NULL when its runner did not say (an older runner) and
# then no limit to the router. compute_hosts: max_runs, the runs it holds at once; max_run_cpus and
# max_run_memory_bytes, the most one run may ask for. compute_hosts.cores stays what it was: the
# cores the host gives the pool over all its runs. compute_runs: cpus, the request's cpus as
# asked (cores is that rounded up); memory_bytes, its memory when the request names one.
# Warm slots in host choice (vap-oq6f.45). compute_hosts: warm_slots, 1 when the runner registered
# that it takes a request with `warm` (NULL: it did not say, an older runner); slots_json, the
# slots its last heartbeat listed, [{"key": 32 hex digits, "free": bool}], emptied when it
# registers. compute_runs.warm_key: the key of the slot the run's tree has ('' for a run without
# `warm`), by which the router knows which slots the runs it placed are using.
# A host that is not to be given runs now (vap-oq6f.54, vap-oq6f.31). compute_hosts: busy, 1 while
# its runner says the host is busy with work Vapula did not start (NULL: it does not say, an older
# runner, and then not busy), as of its last heartbeat or registration; busy_reason, the runner's
# one line on why; disabled_reason, the owner's words for why enabled is 0 ('' when enabled).
# Cores in use by other work (vap-oq6f.58). compute_hosts: host_cores, all the cores of the host
# (cores is only what it gives the pool); cores_in_use_elsewhere, how many of them work that is
# not the runner's own runs was using, as of its last heartbeat or registration. Each NULL when
# its runner did not say (an older runner, or a kernel that does not tell), and then every core
# counts as idle.
COMPUTE_MIGRATIONS = {
    "compute_hosts": {"disk_json": "TEXT NOT NULL DEFAULT '{}'", "max_runs": "INTEGER", "max_run_cpus": "REAL",
                      "max_run_memory_bytes": "INTEGER", "warm_slots": "INTEGER",
                      "slots_json": "TEXT NOT NULL DEFAULT '[]'", "busy": "INTEGER",
                      "busy_reason": "TEXT NOT NULL DEFAULT ''", "disabled_reason": "TEXT NOT NULL DEFAULT ''",
                      "host_cores": "INTEGER", "cores_in_use_elsewhere": "REAL"},
    "compute_runs": {"queue_until": "REAL", "pinned_host": "TEXT NOT NULL DEFAULT ''",
                     "stop_requested_at": "REAL", "timings_json": "TEXT NOT NULL DEFAULT '{}'",
                     "cpus": "REAL", "memory_bytes": "INTEGER", "warm_key": "TEXT NOT NULL DEFAULT ''"},
}


def _add_columns(db, migrations):
    for table, columns in migrations.items():
        have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def ensure_compute_schema(connect):
    """Create or upgrade the compute tables; called only when compute.enabled is true."""
    with closing(connect()) as db, db:
        db.executescript(COMPUTE_SCHEMA)
        _add_columns(db, COMPUTE_MIGRATIONS)


def ensure_schema(connect):
    """Create current tables and upgrade legacy databases before Store serves reads."""
    with closing(connect()) as db, db:
        db.executescript(SCHEMA)
        if "repo" not in {row[1] for row in db.execute("PRAGMA table_info(pulls)")}:
            # Preserve old history, including closed PRs, while giving team
            # jobs a repository-aware identity. Keep the original table as
            # a rollback copy until the transaction completes.
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE pulls RENAME TO pulls_legacy")
            db.execute("CREATE TABLE pulls (thread_id TEXT NOT NULL, repo TEXT NOT NULL DEFAULT '', "
                       "series INTEGER NOT NULL, pr_number INTEGER NOT NULL, "
                       "pr_url TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'open', "
                       "PRIMARY KEY (thread_id, repo, pr_number))")
            for old in db.execute("SELECT * FROM pulls_legacy").fetchall():
                piece = db.execute("SELECT repo FROM pieces WHERE thread_id = ? AND pr_number = ? "
                                   "AND pr_url = ? LIMIT 1",
                                   (old["thread_id"], old["pr_number"], old["pr_url"])).fetchone()
                thread = db.execute("SELECT repo FROM threads WHERE id = ?", (old["thread_id"],)).fetchone()
                repo = (piece["repo"] if piece else _pull_repo_from_url(old["pr_url"], old["pr_number"])
                        or (thread["repo"] if thread else ""))
                db.execute("INSERT INTO pulls (thread_id, repo, series, pr_number, pr_url, state) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (old["thread_id"], repo, old["series"], old["pr_number"],
                            old["pr_url"], old["state"]))
            db.execute("DROP TABLE pulls_legacy")
        _add_columns(db, MIGRATIONS)
        # Pieces from before state_changed_at: their thread's last change is the closest known time.
        db.execute("UPDATE pieces SET state_changed_at = COALESCE((SELECT updated_at FROM threads"
                   " WHERE threads.id = pieces.thread_id), '') WHERE state_changed_at = ''")
        db.executescript(INDEXES)



def _pull_repo_from_url(url, number):
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or len(parts) < 4:
        return ""
    if parts[-2:] != ["pulls", str(number)]:
        return ""
    return "/".join(parts[-4:-2])
