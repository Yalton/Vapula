package store

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// Attempt is one agent run of a job (vap-dqju.11).
type Attempt struct {
	ID         int64
	ThreadID   string
	WorkItemID string
	Agent      string
	Runtime    string
	Provider   string
	Model      string
	// Stage is how far the run's publishing got, as the job page reads it:
	// "" while the agent works, "launched" while the work is checked,
	// "pushed" while the PR is opened or merged.
	Stage         string
	VerifyCommand string
	// Status is "running" until the run ends, then the work item's final
	// state (done, failed, needs_owner, queued, ...).
	Status string
	Detail string
	// Outcome is how the agent's run ended (harnesses.RunOutcome) and Phase
	// the phase the job ended in; "" while running or before an agent ran.
	Outcome    string
	Phase      string
	StartedAt  string
	FinishedAt string
}

// StartAttempt records a run that is starting and returns its id.
func (s *Store) StartAttempt(ctx context.Context, a Attempt, now time.Time) (int64, error) {
	res, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_attempts (thread_id, work_item_id, agent, runtime, provider, model, started_at)
		VALUES (?, ?, ?, ?, ?, ?, ?)`,
		a.ThreadID, a.WorkItemID, a.Agent, a.Runtime, a.Provider, a.Model, now.UTC().Format(time.RFC3339))
	if err != nil {
		return 0, err
	}
	id, err := res.LastInsertId()
	if err != nil {
		return 0, err
	}
	return id, s.touchAttemptThread(ctx, id, now)
}

// touchAttemptThread moves the attempt's thread's updated_at. The job's
// shown state follows its latest attempt (running or publishing), so each
// attempt change is a change of the job (vap-j29d).
func (s *Store) touchAttemptThread(ctx context.Context, id int64, now time.Time) error {
	_, err := s.db.ExecContext(ctx, `UPDATE vap_threads SET updated_at = ?
		WHERE id = (SELECT thread_id FROM vap_attempts WHERE id = ?) AND updated_at < ?`,
		now.UTC().Format(time.RFC3339), id, now.UTC().Format(time.RFC3339))
	return err
}

// SetAttemptStage records how far a running attempt's publishing got.
func (s *Store) SetAttemptStage(ctx context.Context, id int64, stage, verifyCommand string) error {
	res, err := s.db.ExecContext(ctx, `UPDATE vap_attempts SET stage = ?, verify_command = ? WHERE id = ? AND finished_at = '' AND stage != ?`,
		stage, verifyCommand, id, stage)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return nil
	}
	return s.touchAttemptThread(ctx, id, time.Now())
}

// AttemptEnd is how an attempt ended.
type AttemptEnd struct{ Status, Outcome, Phase, Detail string }

// FinishAttempt records how an attempt ended; an attempt already finished
// keeps its first ending.
func (s *Store) FinishAttempt(ctx context.Context, id int64, end AttemptEnd, now time.Time) error {
	if len(end.Detail) > 2000 {
		end.Detail = end.Detail[:2000]
	}
	res, err := s.db.ExecContext(ctx, `UPDATE vap_attempts SET status = ?, outcome = ?, phase = ?, detail = ?, finished_at = ? WHERE id = ? AND finished_at = ''`,
		end.Status, end.Outcome, end.Phase, end.Detail, now.UTC().Format(time.RFC3339), id)
	if err != nil {
		return err
	}
	if n, _ := res.RowsAffected(); n == 0 {
		return nil
	}
	return s.touchAttemptThread(ctx, id, now)
}

// SetKept records on a work item's newest attempt what was kept or lost of
// its unpublished work; nothing is recorded for an item that never ran.
func (s *Store) SetKept(ctx context.Context, workItemID, kept string, now time.Time) error {
	var id int64
	err := s.db.QueryRowContext(ctx, `UPDATE vap_attempts SET kept = ?
		WHERE id = (SELECT MAX(id) FROM vap_attempts WHERE work_item_id = ?) RETURNING id`, kept, workItemID).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	return s.touchAttemptThread(ctx, id, now)
}

// ThreadKept is the newest such record of a thread's attempts, "" for none:
// it stays when the job is queued or run again.
func (s *Store) ThreadKept(ctx context.Context, threadID string) (kept string) {
	_ = s.db.QueryRowContext(ctx, `SELECT kept FROM vap_attempts
		WHERE thread_id = ? AND kept != '' ORDER BY id DESC LIMIT 1`, threadID).Scan(&kept)
	return kept
}

// LatestAttempt is a thread's newest attempt, or nil before its first.
func (s *Store) LatestAttempt(ctx context.Context, threadID string) (*Attempt, error) {
	var a Attempt
	err := s.db.QueryRowContext(ctx, `
		SELECT id, thread_id, work_item_id, agent, runtime, provider, model, stage, verify_command, status, detail, outcome, phase, started_at, finished_at
		FROM vap_attempts WHERE thread_id = ? ORDER BY id DESC LIMIT 1`, threadID).Scan(
		&a.ID, &a.ThreadID, &a.WorkItemID, &a.Agent, &a.Runtime, &a.Provider, &a.Model, &a.Stage, &a.VerifyCommand,
		&a.Status, &a.Detail, &a.Outcome, &a.Phase, &a.StartedAt, &a.FinishedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &a, nil
}

// ListAttempts is every agent run of a thread, oldest first: a bead run
// again (a retry, or a step up to another agent) adds a run to its one
// thread (vap-ukce).
func (s *Store) ListAttempts(ctx context.Context, threadID string) ([]Attempt, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT id, thread_id, work_item_id, agent, runtime, provider, model,
		stage, verify_command, status, detail, outcome, phase, started_at, finished_at FROM vap_attempts WHERE thread_id = ? ORDER BY id`, threadID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Attempt
	for rows.Next() {
		var a Attempt
		if err := rows.Scan(&a.ID, &a.ThreadID, &a.WorkItemID, &a.Agent, &a.Runtime, &a.Provider, &a.Model,
			&a.Stage, &a.VerifyCommand, &a.Status, &a.Detail, &a.Outcome, &a.Phase, &a.StartedAt, &a.FinishedAt); err != nil {
			return nil, err
		}
		out = append(out, a)
	}
	return out, rows.Err()
}
