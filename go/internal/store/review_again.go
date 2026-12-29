package store

import (
	"context"
	"database/sql"
	"errors"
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

// PhaseReviewFailed is a job whose PR passed its checks but whose review did
// not finish, so it waits for the owner (scheduler.PhaseReviewFailed).
const PhaseReviewFailed = "review_failed"

// PhaseReviewRepairFailed is a job whose review asked for changes and whose
// repair round did not finish (scheduler stage_ci.go: "review" +
// "_repair_failed"), for example because its agent process was killed.
// Nothing of the repair was pushed, so the PR is still the one that passed
// its checks; Review again reviews it once more, and the changes it asks for
// go to a new repair round (vap-tc5d).
const PhaseReviewRepairFailed = "review_repair_failed"

// RequeueWorkItemForReview queues the work item matching threadID or (repo,
// externalID), as RequeueWorkItemForThread matches it, to review its open
// pull request again. Only an item whose PR passed its checks and then
// waited for the owner because its review, or the repair round of the
// review, did not finish (review_failed, review_repair_failed) is queued: a
// PR left open with failing checks must not skip them. It returns false
// when none is.
func (s *Store) RequeueWorkItemForReview(ctx context.Context, threadID, repo, externalID string, now time.Time) (bool, error) {
	res, err := s.db.ExecContext(ctx, `
		UPDATE work_items
		SET state = ?, phase = ?, error_kind = '', error_detail = '',
		    attempts = 0, lease_owner = '', leased_until = 0, updated_at = ?,
		    payload_json = json_set(CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END, '$.`+ReviewOnlyKey+`', json('true'))
		WHERE pr_number > 0 AND state = ? AND phase IN (?, ?)
		  AND (
		    external_id = ?
		    OR (repo = ? AND LOWER(external_id) = LOWER(?))
		    OR payload_json LIKE ?
		  )
	`, WorkStateQueued, PhaseReviewAgain, now.Unix(), WorkStateNeedsOwner, PhaseReviewFailed, PhaseReviewRepairFailed,
		threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// ClearReviewOnly takes the Review again flag off work item id once its run
// has started reviewing, so a later message or hand-off runs the agent.
func (s *Store) ClearReviewOnly(ctx context.Context, id string) error {
	_, err := s.db.ExecContext(ctx, `
		UPDATE work_items SET payload_json = json_remove(payload_json, '$.`+ReviewOnlyKey+`')
		WHERE id = ? AND json_valid(payload_json)`, id)
	return err
}

// ReviewAgainAvailable says RequeueWorkItemForReview would queue a work item
// for threadID or (repo, externalID).
func (s *Store) ReviewAgainAvailable(ctx context.Context, threadID, repo, externalID string) (bool, error) {
	var one int
	err := s.db.QueryRowContext(ctx, `
		SELECT 1 FROM work_items
		WHERE pr_number > 0 AND state = ? AND phase IN (?, ?)
		  AND (
		    external_id = ?
		    OR (repo = ? AND LOWER(external_id) = LOWER(?))
		    OR payload_json LIKE ?
		  )
		LIMIT 1`, WorkStateNeedsOwner, PhaseReviewFailed, PhaseReviewRepairFailed,
		threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	return err == nil, err
}
