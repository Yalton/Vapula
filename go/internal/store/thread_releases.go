package store

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// A released chat (vap-dqju.5): its unpublished work was pushed to a branch
// of its own and the chat is over. vap_thread_releases keeps the branch;
// the chat takes no message, retry or hand-off after it.

// ReleasableWorkItemForThread is the newest work item of threadID, matched as
// RequeueWorkItemForThread matches one, that ended waiting for the owner or
// failed, or nil when there is none.
func (s *Store) ReleasableWorkItemForThread(ctx context.Context, threadID, repo, externalID string) (*WorkItem, error) {
	var w WorkItem
	err := s.db.QueryRowContext(ctx, `
		SELECT id, repo, external_id, state, phase, error_kind, error_detail
		FROM work_items
		WHERE state IN (?, ?)
		  AND (
		    external_id = ?
		    OR (repo = ? AND LOWER(external_id) = LOWER(?))
		    OR payload_json LIKE ?
		  )
		ORDER BY updated_at DESC LIMIT 1
	`, WorkStateNeedsOwner, WorkStateFailed,
		threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`).Scan(
		&w.ID, &w.Repo, &w.ExternalID, &w.State, &w.Phase, &w.ErrorKind, &w.ErrorDetail)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &w, nil
}

// MarkThreadReleased records that threadID's work is on branch: the thread is
// stopped with a reason that names it, and the work item that held the work
// is done, so nothing runs it again.
func (s *Store) MarkThreadReleased(ctx context.Context, threadID, workItemID, branch string, now time.Time) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err := tx.ExecContext(ctx, `INSERT INTO vap_thread_releases (thread_id, branch, released_at) VALUES (?, ?, ?)`,
		threadID, branch, now.UTC().Format(time.RFC3339)); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `
		UPDATE vap_threads SET state = 'stopped', reason = ?, updated_at = ?, version = version + 1 WHERE id = ?`,
		"Released to branch "+branch, now.UTC().Format(time.RFC3339), threadID); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, `
		UPDATE work_items SET state = ?, phase = 'released', error_kind = '', error_detail = ?,
		    lease_owner = '', leased_until = 0, updated_at = ?
		WHERE id = ?`, WorkStateDone, "released to branch "+branch, now.Unix(), workItemID); err != nil {
		return err
	}
	return tx.Commit()
}
