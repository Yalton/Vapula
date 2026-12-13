package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"
)

// A pull request the local model wrote is never merged by Vapula on its own
// (vap-vvgh). Its job ends done with its PR open (PhasePROpened) and
// ErrorKindHeldForReview; when a frontier agent has usage again the job runs
// once more on it with FrontierReviewKey's instruction, on the same branch,
// and the frontier run's PR merges under the repository's git authority.

// ErrorKindHeldForReview marks a done job whose PR waits for a frontier or
// owner review although git authority would let Vapula merge it.
const ErrorKindHeldForReview = "held_for_review"

// PhaseFrontierReview is a held job queued again for its frontier review.
const PhaseFrontierReview = "frontier_review"

// FrontierReviewKey is the work item payload's instruction for the frontier
// run that reviews the local model's work; FrontierReviewsKey counts those
// runs.
const (
	FrontierReviewKey  = "frontier_review"
	FrontierReviewsKey = "frontier_reviews"
)

// HeldForReview are the work items whose PR is held for a frontier review.
func (s *Store) HeldForReview(ctx context.Context) ([]WorkItem, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, source_kind, repo, external_id, agent_id, payload_json, pr_number, pr_url
		FROM work_items WHERE state = ? AND phase = ? AND error_kind = ? AND pr_number > 0
		ORDER BY updated_at ASC, id ASC`, WorkStateDone, PhasePROpened, ErrorKindHeldForReview)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []WorkItem
	for rows.Next() {
		w := WorkItem{State: WorkStateDone, Phase: PhasePROpened, ErrorKind: ErrorKindHeldForReview}
		if err := rows.Scan(&w.ID, &w.SourceKind, &w.Repo, &w.ExternalID, &w.AgentID, &w.PayloadJSON, &w.PRNumber, &w.PRURL); err != nil {
			return nil, err
		}
		out = append(out, w)
	}
	return out, rows.Err()
}

// QueueFrontierReview queues a held work item again on agentID with
// instruction for its frontier review, counting the review. It reports false
// when the item is no longer held.
func (s *Store) QueueFrontierReview(ctx context.Context, id, agentID, instruction string, now time.Time) (bool, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer func() { _ = tx.Rollback() }()
	var payload string
	err = tx.QueryRowContext(ctx, `SELECT payload_json FROM work_items WHERE id = ? AND state = ? AND phase = ? AND error_kind = ?`,
		id, WorkStateDone, PhasePROpened, ErrorKindHeldForReview).Scan(&payload)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	var m map[string]any
	if json.Unmarshal([]byte(payload), &m) != nil || m == nil {
		m = map[string]any{}
	}
	n, _ := m[FrontierReviewsKey].(float64)
	m[FrontierReviewKey], m[FrontierReviewsKey] = instruction, n+1
	raw, err := json.Marshal(m)
	if err != nil {
		return false, err
	}
	if _, err := tx.ExecContext(ctx, `
		UPDATE work_items
		SET payload_json = ?, agent_id = ?, state = ?, phase = ?, error_kind = '', error_detail = '',
		    attempts = 0, infra_attempts = 0, lease_owner = '', leased_until = 0, updated_at = ?
		WHERE id = ?`, string(raw), agentID, WorkStateQueued, PhaseFrontierReview, now.Unix(), id); err != nil {
		return false, err
	}
	return true, tx.Commit()
}

// UncountFrontierReview takes back one of item id's frontier reviews, for a
// review no frontier provider could run.
func (s *Store) UncountFrontierReview(ctx context.Context, id string) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	var payload string
	if err := tx.QueryRowContext(ctx, `SELECT payload_json FROM work_items WHERE id = ?`, id).Scan(&payload); err != nil {
		return err
	}
	var m map[string]any
	if json.Unmarshal([]byte(payload), &m) != nil || m == nil {
		return nil
	}
	if n, _ := m[FrontierReviewsKey].(float64); n > 0 {
		m[FrontierReviewsKey] = n - 1
	}
	raw, err := json.Marshal(m)
	if err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE work_items SET payload_json = ? WHERE id = ?`, string(raw), id); err != nil {
		return err
	}
	return tx.Commit()
}

// FrontierReviews is how many frontier reviews item's payload counts.
func FrontierReviews(payloadJSON string) int {
	var m map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &m)
	n, _ := m[FrontierReviewsKey].(float64)
	return int(n)
}
