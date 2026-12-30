package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"
)

// FollowUpsKey is the work item payload's list of the owner's follow-up messages, in
// the order sent; the scheduler adds them to the prompt (FollowUpPrompt).
const FollowUpsKey = "follow_ups"

// FollowUpPrompt is prompt with the owner's follow-up messages from payload m.
func FollowUpPrompt(prompt string, m map[string]any) string {
	msgs, _ := m[FollowUpsKey].([]any)
	for _, raw := range msgs {
		if text, ok := raw.(string); ok && text != "" {
			prompt += "\n\nThe owner sent this follow-up message; act on it:\n" + text
		}
	}
	return prompt
}

// followUpPending marks a work item that took an owner's message while an attempt
// was in flight: when that attempt ends, the item runs again (TransitionWorkItem).
const followUpPending = "follow_up_pending"

// AddFollowUpForThread carries an owner's message to the work item of threadID or
// (repo, externalID) when no agent session is there to take it (vap-ygek.36). The
// message is added to the prompt of the item's next attempt: a queued item keeps
// waiting; one that ended (done, blocked, needs_owner, failed or held) is queued
// again; one whose attempt is in flight between agent turns runs again when that
// attempt ends.
// It returns the item's state before the call and whether the message was taken:
// not when the thread has no work item, nor when its job merged.
func (s *Store) AddFollowUpForThread(ctx context.Context, threadID, repo, externalID, text string, now time.Time) (string, bool, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", false, err
	}
	defer func() { _ = tx.Rollback() }()
	var id, state, phase, payload string
	err = tx.QueryRowContext(ctx, `
		SELECT id, state, phase, payload_json FROM work_items
		WHERE external_id = ?
		   OR (repo = ? AND LOWER(external_id) = LOWER(?))
		   OR payload_json LIKE ?
		ORDER BY updated_at DESC, created_at DESC LIMIT 1
	`, threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`).Scan(&id, &state, &phase, &payload)
	if errors.Is(err, sql.ErrNoRows) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	if state == WorkStateDone && (phase == "merged" || phase == "pr_merged" || phase == "pr_closed") {
		return state, false, nil // its branch is spent: a message would redo the job
	}
	var m map[string]any
	if json.Unmarshal([]byte(payload), &m) != nil || m == nil {
		m = map[string]any{}
	}
	// Kept apart from the instruction, which also gives the job its title.
	prior, _ := m[FollowUpsKey].([]any)
	m[FollowUpsKey] = append(prior, text)
	inFlight := state == WorkStateClaimed || state == WorkStateRunning || state == WorkStateVerifying
	if inFlight {
		m[followUpPending] = true
	}
	raw, err := json.Marshal(m)
	if err != nil {
		return "", false, err
	}
	if state == WorkStateQueued || inFlight {
		_, err = tx.ExecContext(ctx, `UPDATE work_items SET payload_json = ?, updated_at = ? WHERE id = ?`,
			string(raw), now.Unix(), id)
	} else {
		_, err = tx.ExecContext(ctx, `
			UPDATE work_items
			SET payload_json = ?, state = ?, phase = 'requeued', error_kind = '', error_detail = '',
			    attempts = 0, lease_owner = '', leased_until = 0, updated_at = ?
			WHERE id = ?`, string(raw), WorkStateQueued, now.Unix(), id)
	}
	if err != nil {
		return "", false, err
	}
	return state, true, tx.Commit()
}

// takeFollowUpPending reports whether the work item took an owner's message while
// its attempt was in flight, clearing the mark, so that the attempt's end queues it
// again instead.
func takeFollowUpPending(ctx context.Context, tx *sql.Tx, id string) (bool, error) {
	var payload string
	if err := tx.QueryRowContext(ctx, `SELECT payload_json FROM work_items WHERE id = ?`, id).Scan(&payload); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return false, nil
		}
		return false, err
	}
	var m map[string]any
	if json.Unmarshal([]byte(payload), &m) != nil || m[followUpPending] != true {
		return false, nil
	}
	delete(m, followUpPending)
	raw, err := json.Marshal(m)
	if err != nil {
		return false, err
	}
	_, err = tx.ExecContext(ctx, `UPDATE work_items SET payload_json = ?, attempts = 0 WHERE id = ?`, string(raw), id)
	return err == nil, err
}

// FollowUpWillOverride reports whether TransitionWorkItem would now store
// work item id as queued in place of this end, so that what is done about the
// end can follow the state that will be stored (vap-logpj). It changes
// nothing.
func (s *Store) FollowUpWillOverride(ctx context.Context, id, state, phase, errKind string) (bool, error) {
	if !followUpCanOverride(state, phase, errKind) {
		return false, nil
	}
	var payload string
	if err := s.db.QueryRowContext(ctx, `SELECT payload_json FROM work_items WHERE id = ?`, id).Scan(&payload); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return false, nil
		}
		return false, err
	}
	var m map[string]any
	return json.Unmarshal([]byte(payload), &m) == nil && m[followUpPending] == true, nil
}
