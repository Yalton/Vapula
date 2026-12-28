package store

import (
	"context"
	"time"
)

// Review again (vap-iu4c): the owner reruns only the review of a job's open
// pull request, as it stands. Retry reruns the whole job, and a job sent to
// the owner has lost its checkout, so the review cannot be had any other
// way. The work item is queued again with ReviewOnlyKey set; the scheduler
// then skips the agent and takes the PR through CI, the review and the
// merge (scheduler.reviewOnlyStart). Retry clears the key.

// ReviewOnlyKey marks a work item payload whose next run only reviews its PR.
const ReviewOnlyKey = "review_only"

// PhaseReviewAgain is a work item queued again by Review again.
const PhaseReviewAgain = "review_again"

// RequeueWorkItemForReview queues the work item matching threadID or (repo,
// externalID), as RequeueWorkItemForThread matches it, to review its open
// pull request again. Only an item that has a PR and has stopped (waiting
// for the owner, failed, held or blocked, or done with its PR still open)
// is queued; it returns false when none is.
func (s *Store) RequeueWorkItemForReview(ctx context.Context, threadID, repo, externalID string, now time.Time) (bool, error) {
	res, err := s.db.ExecContext(ctx, `
		UPDATE work_items
		SET state = ?, phase = ?, error_kind = '', error_detail = '',
		    attempts = 0, lease_owner = '', leased_until = 0, updated_at = ?,
		    payload_json = json_set(CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END, '$.`+ReviewOnlyKey+`', json('true'))
		WHERE pr_number > 0
		  AND (state IN (?, ?, ?, ?) OR (state = ? AND phase = ?))
		  AND (
		    external_id = ?
		    OR (repo = ? AND LOWER(external_id) = LOWER(?))
		    OR payload_json LIKE ?
		  )
	`, WorkStateQueued, PhaseReviewAgain, now.Unix(),
		WorkStateNeedsOwner, WorkStateFailed, WorkStateHeld, WorkStateBlocked, WorkStateDone, PhasePROpened,
		threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}
