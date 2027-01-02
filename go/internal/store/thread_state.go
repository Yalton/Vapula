package store

import (
	"context"
	"database/sql"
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
	case state == WorkStateQueued || state == WorkStateHeld || state == WorkStateNeedsOwner:
		// A job still to run, or one that waits for the owner, says so even
		// with a pull request open (vap-iu4c).
		return state
	case prNumber > 0:
		return "pr"
	}
	return state
}

// writeThreadTx writes the thread of work item id from the item as tx stored
// it. Following the owner's pull request (merged, closed, red) leaves the
// thread alone: it already links the PR, whose state is read from the forge,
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
	if w.Phase == PhasePRMerged || w.Phase == PhasePRClosed || w.ErrorKind == ErrKindOwnerPRRed {
		return nil
	}
	return updateThreadResult(ctx, tx, workItemThreadID(&w),
		ThreadStateFor(w.State, w.Phase, w.PRNumber), w.ErrorDetail, w.PRNumber, w.PRURL)
}
