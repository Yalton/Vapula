package store

import (
	"context"
	"database/sql"
	"errors"
	"strings"
	"time"
)

// Thread represents a direct, ticket, or team conversation row for vapula-ui.
type Thread struct {
	ID             string `json:"id"`
	Kind           string `json:"kind"`
	Contact        string `json:"contact"`
	Repo           string `json:"repo"`
	Title          string `json:"title"`
	Instruction    string `json:"instruction"`
	State          string `json:"state"`
	Reason         string `json:"reason"`
	PRNumber       int    `json:"pr_number"`
	PRURL          string `json:"pr_url"`
	PastGate       string `json:"past_usage_gate"`
	StandingTeamID string `json:"standing_team_id,omitempty"`
	TicketBead     string `json:"ticket_bead,omitempty"`
	// Client is the API client that submitted the thread ("" for the owner
	// or the fleet), from vap_thread_clients.
	Client string `json:"client,omitempty"`
	// ReleasedBranch is the branch the chat's work was released to (vap-dqju.5),
	// from vap_thread_releases; only GetThread reads it.
	ReleasedBranch string `json:"released_branch,omitempty"`
	// RepoCreated is true when the job created its own repository (vap-wbar.6),
	// from vap_thread_created_repos.
	RepoCreated bool `json:"repo_created"`
	// ClientRef, BaseBranch and Handoff are what a job API submission named
	// (vap-ygek.10), from vap_thread_api: the client's own id for the job,
	// the branch it chose to start from, and whether the instruction carries
	// an orchestrator work order. Only GetThread and ListAPIJobs read them.
	ClientRef  string `json:"client_ref,omitempty"`
	BaseBranch string `json:"base_branch,omitempty"`
	Handoff    bool   `json:"handoff,omitempty"`
	// ReplacesThread, on CreateThread, is an earlier job of the same client
	// whose ClientRef this one takes over (a re-issued handoff).
	ReplacesThread string `json:"-"`
	CreatedAt      string `json:"created_at"`
	UpdatedAt      string `json:"updated_at"`
	Version        int    `json:"version"`
}

// ThreadEvent is one streamed event row backing /api/threads/{id}/events and SSE.
type ThreadEvent struct {
	Seq       int64  `json:"seq"`
	ThreadID  string `json:"thread_id"`
	EventID   string `json:"event_id"`
	Series    int    `json:"series"`
	BeadSeq   int    `json:"bead_seq"`
	PieceID   string `json:"piece_id"`
	Role      string `json:"role"`
	BodyJSON  string `json:"body_json"`
	CreatedAt string `json:"created_at"`
}

// CreateThread inserts a new thread row.
func (s *Store) CreateThread(ctx context.Context, th Thread) error {
	now := time.Now().UTC().Format(time.RFC3339)
	if th.CreatedAt == "" {
		th.CreatedAt = now
	}
	if th.UpdatedAt == "" {
		th.UpdatedAt = now
	}
	if th.State == "" {
		th.State = "queued"
	}
	if th.PastGate == "" {
		th.PastGate = "inherit"
	}
	if th.Version <= 0 {
		th.Version = 1
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback() //nolint:errcheck
	_, err = tx.ExecContext(ctx, `
		INSERT INTO vap_threads (
			id, kind, contact, repo, title, instruction, state, reason,
			pr_number, pr_url, past_gate, standing_team_id, ticket_bead,
			created_at, updated_at, version
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
	`, th.ID, th.Kind, th.Contact, th.Repo, th.Title, th.Instruction, th.State, th.Reason,
		th.PRNumber, th.PRURL, th.PastGate, th.StandingTeamID, th.TicketBead,
		th.CreatedAt, th.UpdatedAt, th.Version)
	if err != nil {
		return err
	}
	if th.Client != "" {
		if _, err := tx.ExecContext(ctx, `INSERT INTO vap_thread_clients (thread_id, client) VALUES (?, ?)`, th.ID, th.Client); err != nil {
			return err
		}
	}
	if err := insertThreadAPITx(ctx, tx, th); err != nil {
		return err
	}
	return tx.Commit()
}

// OpenThreadsOfClient counts the threads client submitted that are still
// queued or running.
func (s *Store) OpenThreadsOfClient(ctx context.Context, client string) (int, error) {
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_thread_clients c JOIN vap_threads t ON t.id = c.thread_id
		WHERE c.client = ? AND t.state IN ('queued', 'running')`, client).Scan(&n)
	return n, err
}

// ThreadIDsOfClient returns the ids of the threads client submitted.
func (s *Store) ThreadIDsOfClient(ctx context.Context, client string) (map[string]bool, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT thread_id FROM vap_thread_clients WHERE client = ?`, client)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]bool{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		out[id] = true
	}
	return out, rows.Err()
}

// BeadThreadID is the thread a bead's job reports to: "bead-" and the bead id
// lowercased, with anything but letters, digits and hyphens made a hyphen.
func BeadThreadID(beadID string) string {
	var b strings.Builder
	for _, r := range strings.ToLower(beadID) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '-' {
			b.WriteRune(r)
		} else {
			b.WriteByte('-')
		}
	}
	return "bead-" + strings.Trim(b.String(), "-")
}

// GetThread retrieves one thread by ID.
func (s *Store) GetThread(ctx context.Context, id string) (*Thread, error) {
	var th Thread
	err := s.db.QueryRowContext(ctx, `
		SELECT id, kind, contact, repo, title, instruction, state, `+threadReason+`,
			pr_number, pr_url, past_gate, standing_team_id, ticket_bead,
			created_at, updated_at, version,
			COALESCE((SELECT client FROM vap_thread_clients WHERE thread_id = vap_threads.id), ''),
			COALESCE((SELECT branch FROM vap_thread_releases WHERE thread_id = vap_threads.id), ''),
			EXISTS (SELECT 1 FROM vap_thread_created_repos WHERE thread_id = vap_threads.id),
			COALESCE(a.client_ref, ''), COALESCE(a.base_branch, ''), COALESCE(a.handoff, 0)
		FROM vap_threads LEFT JOIN vap_thread_api a ON a.thread_id = vap_threads.id WHERE id = ?
	`, id).Scan(&th.ID, &th.Kind, &th.Contact, &th.Repo, &th.Title, &th.Instruction,
		&th.State, &th.Reason, &th.PRNumber, &th.PRURL, &th.PastGate,
		&th.StandingTeamID, &th.TicketBead, &th.CreatedAt, &th.UpdatedAt, &th.Version, &th.Client, &th.ReleasedBranch, &th.RepoCreated,
		&th.ClientRef, &th.BaseBranch, &th.Handoff)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &th, nil
}

// KeptEventPrefix starts the id of a thread event that says what was kept or
// lost of a job's unpublished work.
const KeptEventPrefix = "kept-"

const keptText = `COALESCE((SELECT json_extract(body_json, '$.text') FROM vap_events
	WHERE thread_id = vap_threads.id AND event_id LIKE '` + KeptEventPrefix + `%' ORDER BY seq DESC LIMIT 1), '')`

// threadReason is a thread's reason with the newest such sentence last: it
// stays when the job is queued or run again, which empties the reason itself.
const threadReason = `TRIM(TRIM(REPLACE(reason, ` + keptText + `, '')) || ' ' || ` + keptText + `)`

// UpdateThreadResult updates a thread's state, reason, and PR metadata.
func (s *Store) UpdateThreadResult(ctx context.Context, id, state, reason string, prNumber int, prURL string) error {
	return updateThreadResult(ctx, s.db, ThreadEnd{ID: id, State: state, Reason: reason, PRNumber: prNumber, PRURL: prURL})
}

// ThreadEnd is what a job's thread says once TransitionWorkItem has stored
// the job's state. State "" changes nothing unless the stored state is not the
// one asked for.
type ThreadEnd struct {
	ID, State, Reason string
	PRNumber          int
	PRURL             string
}

type execer interface {
	ExecContext(ctx context.Context, query string, args ...any) (sql.Result, error)
}

func updateThreadResult(ctx context.Context, db execer, t ThreadEnd) error {
	now := time.Now().UTC().Format(time.RFC3339)
	_, err := db.ExecContext(ctx, `
		UPDATE vap_threads
		SET state = ?, reason = ?, pr_number = ?, pr_url = ?, updated_at = ?, version = version + 1
		WHERE id = ?
	`, t.State, t.Reason, t.PRNumber, t.PRURL, now, t.ID)
	return err
}

// requeueThreadTx marks a thread queued again, keeping its pull request.
func requeueThreadTx(ctx context.Context, tx *sql.Tx, id string) error {
	_, err := tx.ExecContext(ctx, `
		UPDATE vap_threads
		SET state = ?, reason = '', updated_at = ?, version = version + 1
		WHERE id = ?
	`, WorkStateQueued, time.Now().UTC().Format(time.RFC3339), id)
	return err
}

// ReassignThread updates a thread's contact (agent), resets its state/reason,
// and increments version so SSE/UI refreshes move it to the target agent.
func (s *Store) ReassignThread(ctx context.Context, id, contact, state, reason string) error {
	now := time.Now().UTC().Format(time.RFC3339)
	_, err := s.db.ExecContext(ctx, `
		UPDATE vap_threads
		SET contact = ?, state = ?, reason = ?, updated_at = ?, version = version + 1
		WHERE id = ?
	`, contact, state, reason, now, id)
	return err
}

// ListThreadsByContact returns all threads for a contact ordered newest first.
func (s *Store) ListThreadsByContact(ctx context.Context, contact string) ([]Thread, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, kind, contact, repo, title, instruction, state, `+threadReason+`,
		       pr_number, pr_url, past_gate, standing_team_id, ticket_bead,
		       created_at, updated_at, version,
		       COALESCE((SELECT client FROM vap_thread_clients WHERE thread_id = vap_threads.id), ''),
		       EXISTS (SELECT 1 FROM vap_thread_created_repos WHERE thread_id = vap_threads.id)
		FROM vap_threads WHERE contact = ? ORDER BY updated_at DESC, created_at DESC
	`, contact)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Thread{}
	for rows.Next() {
		var th Thread
		if err := rows.Scan(&th.ID, &th.Kind, &th.Contact, &th.Repo, &th.Title, &th.Instruction,
			&th.State, &th.Reason, &th.PRNumber, &th.PRURL, &th.PastGate,
			&th.StandingTeamID, &th.TicketBead, &th.CreatedAt, &th.UpdatedAt, &th.Version, &th.Client, &th.RepoCreated); err != nil {
			return nil, err
		}
		out = append(out, th)
	}
	return out, rows.Err()
}

// ListThreadsByKind returns all threads matching kind ordered newest first.
func (s *Store) ListThreadsByKind(ctx context.Context, kind string) ([]Thread, error) {
	q := `
		SELECT id, kind, contact, repo, title, instruction, state, ` + threadReason + `,
		       pr_number, pr_url, past_gate, standing_team_id, ticket_bead,
		       created_at, updated_at, version,
		       EXISTS (SELECT 1 FROM vap_thread_created_repos WHERE thread_id = vap_threads.id)
		FROM vap_threads`
	var args []any
	if kind != "" {
		q += ` WHERE kind = ?`
		args = append(args, kind)
	}
	q += ` ORDER BY updated_at DESC, created_at DESC`
	rows, err := s.db.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Thread{}
	for rows.Next() {
		var th Thread
		if err := rows.Scan(&th.ID, &th.Kind, &th.Contact, &th.Repo, &th.Title, &th.Instruction,
			&th.State, &th.Reason, &th.PRNumber, &th.PRURL, &th.PastGate,
			&th.StandingTeamID, &th.TicketBead, &th.CreatedAt, &th.UpdatedAt, &th.Version, &th.RepoCreated); err != nil {
			return nil, err
		}
		out = append(out, th)
	}
	return out, rows.Err()
}

// DeleteThread removes a thread and its stored events.
func (s *Store) DeleteThread(ctx context.Context, id string) error {
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_events WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_thread_clients WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_thread_releases WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_thread_created_repos WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_thread_dismissals WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_thread_stop_routes WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_attempts WHERE thread_id = ?`, id)
	_, _ = s.db.ExecContext(ctx, `DELETE FROM vap_thread_api WHERE thread_id = ?`, id)
	_, err := s.db.ExecContext(ctx, `DELETE FROM vap_threads WHERE id = ?`, id)
	return err
}

// ReconcileInterruptedThreads resets any threads left in 'running' state after a process restart.
func (s *Store) ReconcileInterruptedThreads(ctx context.Context) error {
	_, err := s.db.ExecContext(ctx, `
		UPDATE vap_threads
		SET state = 'queued', updated_at = ?
		WHERE state = 'running'
	`, time.Now().UTC().Format(time.RFC3339))
	return err
}

// LatestThreadEvent returns the most recent stored event for threadID (or nil if none).
func (s *Store) LatestThreadEvent(ctx context.Context, threadID string) (*ThreadEvent, error) {
	return s.LatestThreadEventExcept(ctx, threadID, "")
}

// LatestThreadEventExcept is LatestThreadEvent leaving out the events whose
// id starts with skipPrefix ("" leaves out none): Vapula's own periodic
// check-ins are not the agent's activity.
func (s *Store) LatestThreadEventExcept(ctx context.Context, threadID, skipPrefix string) (*ThreadEvent, error) {
	var ev ThreadEvent
	err := s.db.QueryRowContext(ctx, `
		SELECT seq, thread_id, event_id, series, bead_seq, piece_id, role, body_json, created_at
		FROM vap_events
		WHERE thread_id = ? AND (? = '' OR substr(event_id, 1, length(?)) <> ?)
		ORDER BY seq DESC
		LIMIT 1
	`, threadID, skipPrefix, skipPrefix, skipPrefix).Scan(&ev.Seq, &ev.ThreadID, &ev.EventID, &ev.Series, &ev.BeadSeq, &ev.PieceID, &ev.Role, &ev.BodyJSON, &ev.CreatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &ev, nil
}

// AddEvent appends an event idempotently by (thread_id, event_id) and returns its seq.
func (s *Store) AddEvent(ctx context.Context, ev ThreadEvent) (int64, error) {
	if ev.CreatedAt == "" {
		ev.CreatedAt = time.Now().UTC().Format(time.RFC3339)
	}
	res, err := s.db.ExecContext(ctx, `
		INSERT OR IGNORE INTO vap_events (
			thread_id, event_id, series, bead_seq, piece_id, role, body_json, created_at
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
	`, ev.ThreadID, ev.EventID, ev.Series, ev.BeadSeq, ev.PieceID, ev.Role, ev.BodyJSON, ev.CreatedAt)
	if err != nil {
		return 0, err
	}
	seq, _ := res.LastInsertId()
	return seq, nil
}

// ListEventsAfter returns events for threadID with seq > after in ascending order.
func (s *Store) ListEventsAfter(ctx context.Context, threadID string, after int64) ([]ThreadEvent, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT seq, thread_id, event_id, series, bead_seq, piece_id, role, body_json, created_at
		FROM vap_events WHERE thread_id = ? AND seq > ? ORDER BY seq ASC
	`, threadID, after)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []ThreadEvent
	for rows.Next() {
		var ev ThreadEvent
		if err := rows.Scan(&ev.Seq, &ev.ThreadID, &ev.EventID, &ev.Series,
			&ev.BeadSeq, &ev.PieceID, &ev.Role, &ev.BodyJSON, &ev.CreatedAt); err != nil {
			return nil, err
		}
		out = append(out, ev)
	}
	return out, rows.Err()
}

// OwnerMessageEvents is threadID's events whose id has prefix, in order: the
// owner's messages, which the server writes as "owner-…" events.
func (s *Store) OwnerMessageEvents(ctx context.Context, threadID, prefix string) ([]ThreadEvent, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT seq, thread_id, event_id, series, bead_seq, piece_id, role, body_json, created_at
		FROM vap_events WHERE thread_id = ? AND substr(event_id, 1, ?) = ? ORDER BY seq ASC
	`, threadID, len(prefix), prefix)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []ThreadEvent
	for rows.Next() {
		var ev ThreadEvent
		if err := rows.Scan(&ev.Seq, &ev.ThreadID, &ev.EventID, &ev.Series,
			&ev.BeadSeq, &ev.PieceID, &ev.Role, &ev.BodyJSON, &ev.CreatedAt); err != nil {
			return nil, err
		}
		out = append(out, ev)
	}
	return out, rows.Err()
}

// MarkRepoCreated records that threadID's job created repo itself
// (vap-wbar.6); Thread.RepoCreated reads it back.
func (s *Store) MarkRepoCreated(ctx context.Context, threadID, repo string) error {
	_, err := s.db.ExecContext(ctx, `INSERT OR IGNORE INTO vap_thread_created_repos (thread_id, repo, created_at) VALUES (?, ?, ?)`,
		threadID, repo, time.Now().UTC().Format(time.RFC3339))
	return err
}
