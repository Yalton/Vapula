package store

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// Phases and error kinds of a work item that decide what its thread says.
const (
	PhaseBeadClosed    = "bead-closed"    // the source bead was closed elsewhere
	PhaseClaimConflict = "claim-conflict" // someone else holds the source bead
	PhasePRMerged      = "pr_merged"      // the owner's pull request merged
	PhasePRClosed      = "pr_closed"      // it was closed unmerged
	// ErrKindOwnerPRRed marks an item whose pull request, waiting for the
	// owner, has red CI; its error detail is the red head commit.
	ErrKindOwnerPRRed = "owner_pr_ci_red"
)

// ThreadStateFor is what the thread of a work item in this state says. It is
// the only mapping from the one to the other (vap-nu2w5).
func ThreadStateFor(state, phase string, prNumber int) string {
	switch {
	case phase == "stopped" || phase == PhaseBeadClosed:
		return "stopped"
	case phase == PhaseClaimConflict:
		// Held so nothing retries it, but only the owner can go on.
		return WorkStateNeedsOwner
	case state == WorkStateDone && prNumber > 0:
		// Only a finished job reads as its pull request: one that waits,
		// runs again or failed says so (vap-iu4c).
		return "pr"
	}
	return state
}

// writeThreadTx writes the thread of work item id from the item as tx stored
// it. Following the owner's pull request (merged, closed, red) of a done job
// leaves the thread alone: it already links the PR, whose state is read from the forge,
// and a newer item of the same thread may be running.
func writeThreadTx(ctx context.Context, tx *sql.Tx, id string) error {
	var w WorkItem
	err := tx.QueryRowContext(ctx, `
		SELECT source_kind, external_id, payload_json, state, phase, error_kind, error_detail, pr_number, pr_url
		FROM work_items WHERE id = ?`, id).Scan(&w.SourceKind, &w.ExternalID, &w.PayloadJSON,
		&w.State, &w.Phase, &w.ErrorKind, &w.ErrorDetail, &w.PRNumber, &w.PRURL)
	if err != nil {
		return err
	}
	if w.State == WorkStateDone && (w.Phase == PhasePRMerged || w.Phase == PhasePRClosed || w.ErrorKind == ErrKindOwnerPRRed) {
		return nil
	}
	// An item that is queued, runs or was stopped may not know the thread's
	// pull request, as the new item of a Retry does not: the link stays.
	switch {
	case w.PRNumber > 0:
	case w.Phase == "stopped", w.State == WorkStateQueued, w.State == WorkStateClaimed, w.State == WorkStateRunning, w.State == WorkStateVerifying:
		err = tx.QueryRowContext(ctx, `SELECT pr_number, pr_url FROM vap_threads WHERE id = ?`,
			workItemThreadID(&w)).Scan(&w.PRNumber, &w.PRURL)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return err
		}
	}
	return updateThreadResult(ctx, tx, workItemThreadID(&w),
		ThreadStateFor(w.State, w.Phase, w.PRNumber), w.ErrorDetail, w.PRNumber, w.PRURL)
}

// updateItems runs an UPDATE of work_items and writes the thread of each item
// it changed, in one transaction. It reports whether any item changed.
func (s *Store) updateItems(ctx context.Context, update string, args ...any) (bool, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer tx.Rollback()
	rows, err := tx.QueryContext(ctx, update+" RETURNING id", args...)
	if err != nil {
		return false, err
	}
	defer rows.Close()
	var ids []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return false, err
		}
		ids = append(ids, id)
	}
	if err := errors.Join(rows.Err(), rows.Close()); err != nil {
		return false, err
	}
	for _, id := range ids {
		if err := writeThreadTx(ctx, tx, id); err != nil {
			return false, err
		}
	}
	return len(ids) > 0, tx.Commit()
}

// EnqueueForThread is EnqueueWorkItem for an item that takes over a thread: a
// new item writes the thread in the same transaction.
func (s *Store) EnqueueForThread(ctx context.Context, item WorkItem, now time.Time) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	added, err := insertWorkItem(ctx, tx, item, now)
	if err != nil || !added {
		return err
	}
	if err := writeThreadTx(ctx, tx, item.ID); err != nil {
		return err
	}
	return tx.Commit()
}
