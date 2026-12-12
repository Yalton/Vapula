package store

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
)

// Limits on a batch of questions to the owner, as in the Python controller (vap-dqju.15).
const (
	MaxApprovalItems       = 20
	MaxApprovalOptions     = 8
	MaxApprovalItemImages  = 4
	MaxApprovalTitle       = 200
	MaxApprovalBody        = 4000
	MaxApprovalLabel       = 40
	MaxApprovalOptionKey   = 40
	MaxApprovalOptionLabel = 200
	MaxApprovalClientRef   = 80
	// MaxOpenApprovalBatches is how many of one agent's batches may wait on the owner at once.
	MaxOpenApprovalBatches = 50
)

// ErrApprovalRequest marks a batch, question or picture the asking agent must correct.
var ErrApprovalRequest = errors.New("invalid approval request")

type approvalRequestError struct{ msg string }

func (e approvalRequestError) Error() string { return e.msg }
func (e approvalRequestError) Unwrap() error { return ErrApprovalRequest }

func approvalRequestErr(format string, args ...any) error {
	return approvalRequestError{fmt.Sprintf(format, args...)}
}

func checkApprovalText(value string, limit int, what string, required bool) error {
	n := len([]rune(value))
	if n > limit || (required && n == 0) {
		if required {
			return approvalRequestErr("%s must be non-empty text of at most %d characters", what, limit)
		}
		return approvalRequestErr("%s must be text of at most %d characters", what, limit)
	}
	return nil
}

// checkApprovalBatch says what is wrong with a new batch, or nil.
func checkApprovalBatch(b ApprovalBatch) error {
	if len(b.Items) < 1 || len(b.Items) > MaxApprovalItems {
		return approvalRequestErr("a batch has 1 to %d questions", MaxApprovalItems)
	}
	if err := checkApprovalText(b.SessionLabel, MaxApprovalLabel, "label", false); err != nil {
		return err
	}
	if err := checkApprovalText(b.ClientRef, MaxApprovalClientRef, "clientRef", false); err != nil {
		return err
	}
	for _, it := range b.Items {
		if err := checkApprovalText(it.Title, MaxApprovalTitle, "title", true); err != nil {
			return err
		}
		total := 0
		for _, p := range it.Body {
			total += len([]rune(p))
		}
		if total > MaxApprovalBody {
			return approvalRequestErr("body is paragraphs of text, at most %d characters in total", MaxApprovalBody)
		}
		if len(it.Options) > MaxApprovalOptions {
			return approvalRequestErr("a question has at most %d options", MaxApprovalOptions)
		}
		keys, recommended := map[string]bool{}, 0
		for _, o := range it.Options {
			key, _ := o["key"].(string)
			label, _ := o["label"].(string)
			if err := checkApprovalText(key, MaxApprovalOptionKey, "option key", true); err != nil {
				return err
			}
			if err := checkApprovalText(label, MaxApprovalOptionLabel, "option label", true); err != nil {
				return err
			}
			if keys[key] {
				return approvalRequestErr("option keys must differ")
			}
			keys[key] = true
			if rec, _ := o["rec"].(bool); rec {
				recommended++
			}
		}
		if recommended > 1 {
			return approvalRequestErr("at most one option may be recommended")
		}
		if len(it.ImageIDs) > MaxApprovalItemImages {
			return approvalRequestErr("a question has at most %d images", MaxApprovalItemImages)
		}
	}
	return nil
}

// approvalBatchForRef is the batch an earlier request with the same clientRef created, or "".
func approvalBatchForRef(ctx context.Context, tx *sql.Tx, principalID, clientRef string) (string, error) {
	if clientRef == "" {
		return "", nil
	}
	var id string
	err := tx.QueryRowContext(ctx, `SELECT batch_id FROM vap_approval_batch_refs WHERE principal_id = ? AND client_ref = ?`,
		principalID, clientRef).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		return "", nil
	}
	return id, err
}

// checkOpenApprovalBatches refuses a new batch while too many of the agent's wait on the owner.
func checkOpenApprovalBatches(ctx context.Context, tx *sql.Tx, principalID string) error {
	var waiting int
	if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_approval_batches b
		WHERE b.principal_id = ? AND b.withdrawn_at = 0 AND b.expired_at = 0
		AND EXISTS (SELECT 1 FROM vap_approval_items i WHERE i.batch_id = b.id
			AND i.answer = '' AND i.note = '' AND i.dismissed_at = 0)`, principalID).Scan(&waiting); err != nil {
		return err
	}
	if waiting >= MaxOpenApprovalBatches {
		return approvalRequestErr("too many batches are already waiting on the owner; withdraw some")
	}
	return nil
}
