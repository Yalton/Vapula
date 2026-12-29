package store

// SchemaSQL initializes Vapula's single SQLite WAL database.
// All SQL schema definitions live exclusively in go/internal/store.
const SchemaSQL = `
CREATE TABLE IF NOT EXISTS vap_meta (
	k TEXT PRIMARY KEY,
	v INTEGER NOT NULL
);
INSERT OR IGNORE INTO vap_meta VALUES ('schema_version', 1);

CREATE TABLE IF NOT EXISTS work_items (
	id TEXT PRIMARY KEY,
	source_kind TEXT NOT NULL,
	repo TEXT NOT NULL,
	external_id TEXT NOT NULL,
	epic_id TEXT NOT NULL DEFAULT '',
	agent_id TEXT NOT NULL DEFAULT '',
	tier TEXT NOT NULL DEFAULT '',
	priority INTEGER NOT NULL DEFAULT 2,
	state TEXT NOT NULL DEFAULT 'queued',
	phase TEXT NOT NULL DEFAULT '',
	lease_owner TEXT NOT NULL DEFAULT '',
	leased_until INTEGER NOT NULL DEFAULT 0,
	attempts INTEGER NOT NULL DEFAULT 0,
	infra_attempts INTEGER NOT NULL DEFAULT 0,
	candidate_branch TEXT NOT NULL DEFAULT '',
	candidate_sha TEXT NOT NULL DEFAULT '',
	pr_number INTEGER NOT NULL DEFAULT 0,
	pr_url TEXT NOT NULL DEFAULT '',
	depends_on_json TEXT NOT NULL DEFAULT '[]',
	lock_keys_json TEXT NOT NULL DEFAULT '[]',
	payload_json TEXT NOT NULL DEFAULT '{}',
	error_kind TEXT NOT NULL DEFAULT '',
	error_detail TEXT NOT NULL DEFAULT '',
	created_at INTEGER NOT NULL,
	updated_at INTEGER NOT NULL,
	UNIQUE (source_kind, repo, external_id)
);
CREATE INDEX IF NOT EXISTS idx_work_items_state_prio ON work_items (state, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_work_items_lease ON work_items (state, leased_until);

CREATE TABLE IF NOT EXISTS resource_locks (
	lock_key TEXT PRIMARY KEY,
	work_item_id TEXT NOT NULL,
	leased_until INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resource_locks_item ON resource_locks (work_item_id);

-- repo_verify_state held learned timeouts for the removed offline verifier.
DROP TABLE IF EXISTS repo_verify_state;

CREATE TABLE IF NOT EXISTS repo_smoke_state (
	repo TEXT NOT NULL,
	runtime TEXT NOT NULL,
	config_hash TEXT NOT NULL,
	passed INTEGER NOT NULL DEFAULT 0,
	detail TEXT NOT NULL DEFAULT '',
	checked_at INTEGER NOT NULL,
	PRIMARY KEY (repo, runtime)
);

CREATE TABLE IF NOT EXISTS vap_threads (
	id TEXT PRIMARY KEY,
	kind TEXT NOT NULL,
	contact TEXT NOT NULL DEFAULT '',
	repo TEXT NOT NULL DEFAULT '',
	title TEXT NOT NULL DEFAULT '',
	instruction TEXT NOT NULL DEFAULT '',
	state TEXT NOT NULL DEFAULT 'queued',
	reason TEXT NOT NULL DEFAULT '',
	pr_number INTEGER NOT NULL DEFAULT 0,
	pr_url TEXT NOT NULL DEFAULT '',
	past_gate TEXT NOT NULL DEFAULT 'inherit',
	goal_json TEXT NOT NULL DEFAULT '',
	goal_outcome TEXT NOT NULL DEFAULT '',
	team_json TEXT NOT NULL DEFAULT '',
	repos_json TEXT NOT NULL DEFAULT '[]',
	standing_team_id TEXT NOT NULL DEFAULT '',
	ticket_bead TEXT NOT NULL DEFAULT '',
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_vap_threads_kind ON vap_threads (kind, updated_at);

-- The branch a released chat's unpublished work was pushed to (vap-dqju.5).
-- A job that created its own repository (vap-wbar.6): the UI marks its repo
-- "new" and, once merged, links to the pushed repository.
CREATE TABLE IF NOT EXISTS vap_thread_created_repos (
	thread_id TEXT PRIMARY KEY,
	repo TEXT NOT NULL,
	created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vap_thread_releases (
	thread_id TEXT PRIMARY KEY,
	branch TEXT NOT NULL,
	released_at TEXT NOT NULL
);

-- One agent run of a job: the agent, runtime, provider and model it launched
-- with, how far it got and how it ended. The job page shows the latest run's
-- model, and while it is checked or published its stage and verify command
-- (vap-dqju.11).
CREATE TABLE IF NOT EXISTS vap_attempts (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	thread_id TEXT NOT NULL,
	work_item_id TEXT NOT NULL,
	agent TEXT NOT NULL,
	runtime TEXT NOT NULL,
	provider TEXT NOT NULL,
	model TEXT NOT NULL,
	stage TEXT NOT NULL DEFAULT '',
	verify_command TEXT NOT NULL DEFAULT '',
	status TEXT NOT NULL DEFAULT 'running',
	detail TEXT NOT NULL DEFAULT '',
	started_at TEXT NOT NULL,
	finished_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS vap_attempts_by_thread ON vap_attempts (thread_id, id);

-- Each pull request the fleet opened and, once it merged or closed, how the
-- owner treated it: the fleet's track record (vap-dqju.10). fleet_sha is the
-- last commit the fleet pushed; a merge at another head had owner commits.
CREATE TABLE IF NOT EXISTS vap_fleet_pulls (
	repo TEXT NOT NULL,
	number INTEGER NOT NULL,
	source TEXT NOT NULL,
	work_ref TEXT NOT NULL,
	agent TEXT NOT NULL,
	model TEXT NOT NULL,
	tier TEXT NOT NULL,
	risk TEXT NOT NULL DEFAULT 'unrated',
	lines_changed INTEGER NOT NULL DEFAULT -1,
	evidence INTEGER NOT NULL DEFAULT 0,
	fleet_sha TEXT NOT NULL DEFAULT '',
	opened_at TEXT NOT NULL,
	outcome TEXT NOT NULL DEFAULT '',
	closed_at TEXT NOT NULL DEFAULT '',
	merge_seconds INTEGER,
	PRIMARY KEY (repo, number)
);

-- A thread the owner dismissed from the Inbox, and the state and reason it
-- had then: it stays out of the Inbox until either changes (vap-dqju.4).
CREATE TABLE IF NOT EXISTS vap_thread_dismissals (
	thread_id TEXT PRIMARY KEY,
	state TEXT NOT NULL,
	reason TEXT NOT NULL,
	dismissed_at TEXT NOT NULL
);

-- Where a blocked job's end went instead of the owner's Inbox (vap-wulp):
-- route is agent (a bead was filed for an agent) or sender (the API client
-- that sent the job reads it back); target names the sender; lacking is what
-- the job was missing; state is the thread state it was routed at. The Inbox
-- skips the thread while it is still in that state.
CREATE TABLE IF NOT EXISTS vap_thread_stop_routes (
	thread_id TEXT PRIMARY KEY,
	route TEXT NOT NULL,
	target TEXT NOT NULL DEFAULT '',
	lacking TEXT NOT NULL DEFAULT '',
	state TEXT NOT NULL,
	routed_at TEXT NOT NULL
);

-- The API client that submitted each thread; a scoped client sees only its
-- own (vap-g83q). Threads the owner or the fleet started have no row.
CREATE TABLE IF NOT EXISTS vap_thread_clients (
	thread_id TEXT PRIMARY KEY,
	client TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vap_thread_clients_client ON vap_thread_clients (client);

-- What a job API submission named (vap-ygek.10): the client's own id for the
-- job, so a resent POST returns the job it already made, the branch it chose
-- to start from, and whether it carries an orchestrator work order. client is
-- the submitting API client ('' for the owner).
CREATE TABLE IF NOT EXISTS vap_thread_api (
	thread_id TEXT PRIMARY KEY,
	client TEXT NOT NULL DEFAULT '',
	client_ref TEXT NOT NULL DEFAULT '',
	base_branch TEXT NOT NULL DEFAULT '',
	handoff INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vap_thread_api_ref ON vap_thread_api (client, client_ref) WHERE client_ref != '';

-- Compute pool hosts the operator took out of scheduling with
-- vapula pool disable, so they stay out across vapulad restarts
-- (vap-no9n). disabled_at is epoch seconds.
CREATE TABLE IF NOT EXISTS vap_compute_disabled (
	host TEXT PRIMARY KEY,
	reason TEXT NOT NULL DEFAULT '',
	disabled_at INTEGER NOT NULL
);

-- Jobs submitted with large: true, counted per day against the
-- usage-aware large-job budget (vap-hms8). created_at is epoch seconds.
CREATE TABLE IF NOT EXISTS vap_large_jobs (
	thread_id TEXT PRIMARY KEY,
	created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vap_large_jobs_created ON vap_large_jobs (created_at);

-- Each frontier provider's 7-day usage at the start of the orchestrator's
-- day, so GET /api/v1/orchestrator/budget reports the day's burn
-- (vap-ygek.12). reset_at is the window's reset time (epoch seconds).
CREATE TABLE IF NOT EXISTS vap_orchestrator_baselines (
	day TEXT NOT NULL,
	provider TEXT NOT NULL,
	baseline_pct REAL NOT NULL,
	reset_at REAL,
	last_pct REAL NOT NULL,
	updated_at INTEGER NOT NULL,
	PRIMARY KEY (day, provider)
);

CREATE TABLE IF NOT EXISTS vap_events (
	seq INTEGER PRIMARY KEY AUTOINCREMENT,
	thread_id TEXT NOT NULL,
	event_id TEXT NOT NULL,
	series INTEGER NOT NULL DEFAULT 0,
	bead_seq INTEGER NOT NULL DEFAULT 0,
	piece_id TEXT NOT NULL DEFAULT '',
	role TEXT NOT NULL DEFAULT '',
	body_json TEXT NOT NULL,
	created_at TEXT NOT NULL,
	UNIQUE (thread_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_vap_events_thread ON vap_events (thread_id, seq);

CREATE TABLE IF NOT EXISTS vap_alerts (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	text TEXT NOT NULL,
	first_at TEXT NOT NULL,
	last_at TEXT NOT NULL,
	count INTEGER NOT NULL DEFAULT 1,
	repo TEXT NOT NULL DEFAULT '',
	thread_id TEXT NOT NULL DEFAULT '',
	dismissed INTEGER NOT NULL DEFAULT 0
);

-- Pages and feed posts Vapula sent the owner (vap-yk2y.3): one row per signal, kept a
-- week, so a repeat within the dedup window is not sent again, the pager stays under its
-- hourly limit, and a vapulad restart does not send an outcome twice. delivered is 0 for a
-- page the hourly limit held back; the next page sent counts those.
CREATE TABLE IF NOT EXISTS vap_notices (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	channel TEXT NOT NULL,
	key TEXT NOT NULL,
	at INTEGER NOT NULL,
	delivered INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_vap_notices_key ON vap_notices (channel, key, at);

CREATE TABLE IF NOT EXISTS vap_coord_sessions (
	id TEXT PRIMARY KEY,
	principal_id TEXT NOT NULL,
	instance_id TEXT NOT NULL,
	generation INTEGER NOT NULL,
	token_hash TEXT NOT NULL UNIQUE,
	runtime TEXT NOT NULL,
	model_provider TEXT NOT NULL DEFAULT '',
	model_id TEXT NOT NULL DEFAULT '',
	repo TEXT NOT NULL DEFAULT '',
	status TEXT NOT NULL DEFAULT 'idle',
	bead_id TEXT NOT NULL DEFAULT '',
	capabilities_json TEXT NOT NULL DEFAULT '{}',
	started_at INTEGER NOT NULL,
	last_heartbeat_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	ended_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_vap_coord_live ON vap_coord_sessions (expires_at, ended_at);

CREATE TABLE IF NOT EXISTS vap_coord_mail (
	seq INTEGER PRIMARY KEY AUTOINCREMENT,
	id TEXT NOT NULL UNIQUE,
	sender_session TEXT NOT NULL,
	sender_principal TEXT NOT NULL,
	recipient_key TEXT NOT NULL,
	repo TEXT NOT NULL DEFAULT '',
	body TEXT NOT NULL,
	priority TEXT NOT NULL DEFAULT 'normal',
	state TEXT NOT NULL DEFAULT 'queued',
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vap_coord_mail_inbox ON vap_coord_mail (recipient_key, seq);
CREATE INDEX IF NOT EXISTS idx_vap_coord_mail_expiry ON vap_coord_mail (expires_at);
CREATE INDEX IF NOT EXISTS idx_vap_coord_mail_sender ON vap_coord_mail (sender_session, created_at);

-- A signed message's envelope (keyId, signature, sentAt, nonce), kept as the
-- sender gave it and returned in the inbox; recipients verify it
-- (vap-ygek.9).
CREATE TABLE IF NOT EXISTS vap_coord_mail_meta (
	message_id TEXT PRIMARY KEY,
	metadata_json TEXT NOT NULL
);

-- A sender's clientRef names one message, so a retried send stores it once
-- (vap-ygek.9). Kept a week.
CREATE TABLE IF NOT EXISTS vap_coord_mail_refs (
	sender_principal TEXT NOT NULL,
	client_ref TEXT NOT NULL,
	message_id TEXT NOT NULL,
	recipient_key TEXT NOT NULL,
	body_sha256 TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	PRIMARY KEY (sender_principal, client_ref)
);
CREATE INDEX IF NOT EXISTS idx_vap_coord_mail_refs_age ON vap_coord_mail_refs (created_at);

-- One shared-Beads claim a coordination principal asked for under its
-- clientRef (vap-ygek.8.1). The row is written, durably, with a fresh
-- request_token before bd claims; bd records the token with the claim, so a
-- lost reply is resolved from that receipt and never claimed twice. state is
-- pending (bd's outcome unknown), claimed (bead_id) or empty (nothing ready).
-- One pending row per principal blocks its new claims until it is resolved.
CREATE TABLE IF NOT EXISTS vap_coord_claims (
	principal_id TEXT NOT NULL,
	client_ref TEXT NOT NULL,
	repo TEXT NOT NULL,
	session_id TEXT NOT NULL,
	actor TEXT NOT NULL,
	state TEXT NOT NULL,
	bead_id TEXT NOT NULL DEFAULT '',
	database_name TEXT NOT NULL,
	request_token TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	updated_at INTEGER NOT NULL,
	PRIMARY KEY (principal_id, client_ref)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vap_coord_claims_pending ON vap_coord_claims (principal_id) WHERE state = 'pending';

-- Delegation offers (vap-ygek.8.2): a bead's holder offers it to another live
-- session. One live offer per origin bead; a proposed offer expires after 15
-- minutes. state: proposed, declined, expired (accept and publish come later).
CREATE TABLE IF NOT EXISTS vap_coord_delegations (
	id TEXT PRIMARY KEY,
	repo TEXT NOT NULL,
	bead_id TEXT NOT NULL,
	sender_principal TEXT NOT NULL,
	sender_session TEXT NOT NULL,
	sender_actor TEXT NOT NULL,
	receiver_principal TEXT NOT NULL,
	receiver_session TEXT NOT NULL,
	receiver_actor TEXT NOT NULL,
	client_ref TEXT NOT NULL,
	fingerprint TEXT NOT NULL,
	reason TEXT NOT NULL,
	state TEXT NOT NULL DEFAULT 'proposed',
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	updated_at INTEGER NOT NULL,
	UNIQUE (sender_principal, client_ref)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vap_coord_delegations_active ON vap_coord_delegations (repo, bead_id) WHERE state IN ('proposed', 'accepted', 'preparing', 'committed');

CREATE TABLE IF NOT EXISTS vap_bench_results (
	run_id TEXT NOT NULL,
	task_id TEXT NOT NULL,
	suite TEXT NOT NULL,
	configuration TEXT NOT NULL,
	agent TEXT NOT NULL,
	release TEXT NOT NULL DEFAULT '',
	model TEXT NOT NULL DEFAULT '',
	image TEXT NOT NULL DEFAULT '',
	outcome TEXT NOT NULL DEFAULT 'queued',
	verify_state TEXT NOT NULL DEFAULT '',
	fail_to_pass_ok INTEGER,
	pass_to_pass_ok INTEGER,
	input_tokens INTEGER,
	output_tokens INTEGER,
	created_at INTEGER NOT NULL,
	started_at INTEGER NOT NULL DEFAULT 0,
	ended_at INTEGER NOT NULL DEFAULT 0,
	detail TEXT NOT NULL DEFAULT '',
	PRIMARY KEY (run_id, task_id)
);

-- Owner browser logins by the SHA-256 of their cookie, so a vapulad restart does not sign the
-- owner out mid-answer (vap-9qjw).
CREATE TABLE IF NOT EXISTS vap_web_sessions (
	token_sha256 TEXT PRIMARY KEY,
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL
);

-- When to tell an asking session that the owner finished its approval batch, and what it was
-- last told, so a later change tells it again (vap-ygek.18). due_at 0: nothing to send.
CREATE TABLE IF NOT EXISTS vap_approval_notices (
	batch_id TEXT PRIMARY KEY,
	due_at INTEGER NOT NULL DEFAULT 0,
	notified_at INTEGER NOT NULL DEFAULT 0,
	notified_state TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS vap_approval_batches (
	id TEXT PRIMARY KEY,
	session_id TEXT NOT NULL,
	principal_id TEXT NOT NULL,
	repo TEXT NOT NULL DEFAULT '',
	session_label TEXT NOT NULL DEFAULT '',
	created_at INTEGER NOT NULL,
	withdrawn_at INTEGER NOT NULL DEFAULT 0,
	expired_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS vap_approval_items (
	id TEXT PRIMARY KEY,
	batch_id TEXT NOT NULL,
	position INTEGER NOT NULL,
	title TEXT NOT NULL,
	body_json TEXT NOT NULL DEFAULT '[]',
	options_json TEXT NOT NULL DEFAULT '[]',
	hands INTEGER NOT NULL DEFAULT 0,
	answer TEXT NOT NULL DEFAULT '',
	note TEXT NOT NULL DEFAULT '',
	answered_at INTEGER NOT NULL DEFAULT 0,
	dismissed_at INTEGER NOT NULL DEFAULT 0,
	acted TEXT NOT NULL DEFAULT '',
	UNIQUE (batch_id, position)
);

-- An agent's clientRef names one batch, so a retried ask_owner queues it once (vap-dqju.15).
CREATE TABLE IF NOT EXISTS vap_approval_batch_refs (
	principal_id TEXT NOT NULL,
	client_ref TEXT NOT NULL,
	batch_id TEXT NOT NULL,
	PRIMARY KEY (principal_id, client_ref)
);

CREATE TABLE IF NOT EXISTS vap_approval_images (
	id TEXT PRIMARY KEY,
	principal_id TEXT NOT NULL,
	item_id TEXT,
	position INTEGER NOT NULL DEFAULT 0,
	alt TEXT NOT NULL DEFAULT '',
	png BLOB NOT NULL,
	created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS vap_approval_images_item ON vap_approval_images (item_id, position);
`
