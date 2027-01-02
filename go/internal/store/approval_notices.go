package store

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"fmt"
	"strings"
	"time"
)

// The asking session is told the owner finished its batch this long after the owner's last
// change, so one notice covers a sitting (vap-ygek.18).
const approvalNoticeDelay = 60 * time.Second

// ApprovalExpireAfter is how long a batch may wait on the owner before it leaves the Inbox.
const ApprovalExpireAfter = 24 * time.Hour

// ApprovalNoticeSender is the sender of the notice mail. It has no sender session, which the
// clients show as a notice from Vapula itself; a colon cannot occur in a principal id, so no
// agent can send mail that looks like it.
const ApprovalNoticeSender = "vapula:owner"

// approvalState is what the owner has said on a batch, to compare with what the agent was told.
func approvalState(ctx context.Context, q interface {
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}, batchID string) (state string, allAnswered bool, err error) {
	rows, err := q.QueryContext(ctx, `
		SELECT answer, note, dismissed_at, answered_at FROM vap_approval_items WHERE batch_id = ? ORDER BY position
	`, batchID)
	if err != nil {
		return "", false, err
	}
	defer rows.Close()
	var parts []string
	allAnswered = true
	for rows.Next() {
		var answer, note string
		var dismissedAt, answeredAt int64
		if err := rows.Scan(&answer, &note, &dismissedAt, &answeredAt); err != nil {
			return "", false, err
		}
		if answer == "" && note == "" && dismissedAt == 0 {
			allAnswered = false
		}
		parts = append(parts, fmt.Sprintf("%s\x1f%s\x1f%t", answer, note, dismissedAt > 0))
	}
	return strings.Join(parts, "\x1e"), allAnswered && len(parts) > 0, rows.Err()
}

// scheduleApprovalNotice runs after each owner change to the question itemID: the notice is due
// a delay after this change when every question is answered and something differs from what the
// agent was last told; otherwise nothing is due.
func scheduleApprovalNotice(ctx context.Context, tx *sql.Tx, itemID string, now int64) error {
	var batchID string
	if err := tx.QueryRowContext(ctx, `SELECT batch_id FROM vap_approval_items WHERE id = ?`, itemID).Scan(&batchID); err != nil {
		return err
	}
	state, all, err := approvalState(ctx, tx, batchID)
	if err != nil {
		return err
	}
	var told string
	err = tx.QueryRowContext(ctx, `SELECT notified_state FROM vap_approval_notices WHERE batch_id = ?`, batchID).Scan(&told)
	if err != nil && err != sql.ErrNoRows {
		return err
	}
	due := int64(0)
	if all && state != told {
		due = now + int64(approvalNoticeDelay/time.Second)
	}
	_, err = tx.ExecContext(ctx, `
		INSERT INTO vap_approval_notices (batch_id, due_at) VALUES (?, ?)
		ON CONFLICT(batch_id) DO UPDATE SET due_at = excluded.due_at
	`, batchID, due)
	return err
}

// SweepApprovals expires batches still waiting on the owner after ApprovalExpireAfter, then
// mails each batch whose notice is due to the session that asked. It returns the ids of the
// batches whose sessions were mailed.
func (s *Store) SweepApprovals(ctx context.Context, now time.Time) ([]string, error) {
	ts := now.Unix()
	cutoff := now.Add(-ApprovalExpireAfter).Unix()
	open, err := s.queryApprovalBatches(ctx, `WHERE withdrawn_at = 0 AND expired_at = 0 AND created_at <= ?`, cutoff)
	if err != nil {
		return nil, err
	}
	for _, b := range open {
		if _, all, err := approvalState(ctx, s.db, b.ID); err != nil {
			return nil, err
		} else if all {
			continue
		}
		if _, err := s.db.ExecContext(ctx, `UPDATE vap_approval_batches SET expired_at = ? WHERE id = ?`, ts, b.ID); err != nil {
			return nil, err
		}
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO vap_approval_notices (batch_id, due_at) VALUES (?, ?)
			ON CONFLICT(batch_id) DO UPDATE SET due_at = excluded.due_at
		`, b.ID, ts); err != nil {
			return nil, err
		}
	}

	rows, err := s.db.QueryContext(ctx, `
		SELECT n.batch_id, n.notified_at FROM vap_approval_notices n
		JOIN vap_approval_batches b ON b.id = n.batch_id
		WHERE n.due_at > 0 AND n.due_at <= ? AND b.withdrawn_at = 0 ORDER BY n.due_at
	`, ts)
	if err != nil {
		return nil, err
	}
	type due struct {
		id         string
		notifiedAt int64
	}
	var dueBatches []due
	for rows.Next() {
		var d due
		if err := rows.Scan(&d.id, &d.notifiedAt); err != nil {
			rows.Close()
			return nil, err
		}
		dueBatches = append(dueBatches, d)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}

	var sent []string
	for _, d := range dueBatches {
		b, found, err := s.GetApprovalBatch(ctx, d.id)
		if err != nil {
			return sent, err
		}
		if !found {
			continue
		}
		state, _, err := approvalState(ctx, s.db, b.ID)
		if err != nil {
			return sent, err
		}
		// The asking session may have ended while the owner answered.
		to, err := s.sessionMailKey(ctx, b.SessionID, now)
		if err != nil {
			return sent, err
		}
		raw := make([]byte, 8)
		_, _ = rand.Read(raw)
		if _, err := s.SendCoordMail(ctx, CoordMail{
			ID: "cm-" + hex.EncodeToString(raw), SenderPrincipal: ApprovalNoticeSender,
			RecipientKey: to, Repo: b.Repo, Body: approvalNoticeBody(b, d.notifiedAt > 0),
			CreatedAt: ts, ExpiresAt: now.Add(7 * 24 * time.Hour).Unix(),
		}); err != nil {
			return sent, err
		}
		if _, err := s.db.ExecContext(ctx, `
			UPDATE vap_approval_notices SET due_at = 0, notified_at = ?, notified_state = ? WHERE batch_id = ?
		`, ts, state, b.ID); err != nil {
			return sent, err
		}
		sent = append(sent, b.ID)
	}
	if _, err := s.pruneApprovals(ctx, now); err != nil {
		return sent, err
	}
	return sent, nil
}

// ApprovalRetainAfter is how long a finished batch is kept: every question
// answered or dismissed, expired, or withdrawn.
const ApprovalRetainAfter = 24 * time.Hour

// approvalDoneAt is when a batch finished, or NULL while it is open.
const approvalDoneAt = `CASE
	WHEN b.withdrawn_at > 0 THEN b.withdrawn_at
	WHEN b.expired_at > 0 THEN b.expired_at
	WHEN NOT EXISTS (SELECT 1 FROM vap_approval_items i
		WHERE i.batch_id = b.id AND i.answer = '' AND i.note = '' AND i.dismissed_at = 0)
		AND EXISTS (SELECT 1 FROM vap_approval_items i WHERE i.batch_id = b.id)
		THEN (SELECT MAX(MAX(i.answered_at, i.dismissed_at)) FROM vap_approval_items i WHERE i.batch_id = b.id)
	END`

// pruneApprovals deletes the batches finished over ApprovalRetainAfter ago,
// with their questions and notice rows. A batch whose notice is still due is
// kept until the notice is sent, unless it was withdrawn: no notice goes to
// a withdrawn batch. It returns the ids deleted.
func (s *Store) pruneApprovals(ctx context.Context, now time.Time) ([]string, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback() }()
	rows, err := tx.QueryContext(ctx, `
		SELECT b.id FROM vap_approval_batches b
		LEFT JOIN vap_approval_notices n ON n.batch_id = b.id
		WHERE (COALESCE(n.due_at, 0) = 0 OR b.withdrawn_at > 0) AND (`+approvalDoneAt+`) <= ?
	`, now.Add(-ApprovalRetainAfter).Unix())
	if err != nil {
		return nil, err
	}
	var ids []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return nil, err
		}
		ids = append(ids, id)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}
	for _, id := range ids {
		for _, q := range []string{
			`DELETE FROM vap_approval_images WHERE item_id IN (SELECT id FROM vap_approval_items WHERE batch_id = ?)`,
			`DELETE FROM vap_approval_items WHERE batch_id = ?`,
			`DELETE FROM vap_approval_notices WHERE batch_id = ?`,
			`DELETE FROM vap_approval_batch_refs WHERE batch_id = ?`,
			`DELETE FROM vap_approval_batches WHERE id = ?`,
		} {
			if _, err := tx.ExecContext(ctx, q, id); err != nil {
				return nil, err
			}
		}
	}
	return ids, tx.Commit()
}

// approvalNoticeBody tells the asking session what became of its batch. It never carries the
// answers: mail is shown to the model as untrusted text, and the answers are read with
// check_answers.
func approvalNoticeBody(b ApprovalBatch, toldBefore bool) string {
	count, given, dismissed := len(b.Items), 0, 0
	for _, it := range b.Items {
		if it.Answer != "" || it.Note != "" {
			given++
		}
		if it.DismissedAt > 0 {
			dismissed++
		}
	}
	read := fmt.Sprintf("Call the vapula-mail check_answers tool with batch_id %s to read the answers, "+
		"and mark_acted for each one once you have acted on it.", b.ID)
	if b.ExpiredAt > 0 {
		text := fmt.Sprintf("Your approval batch %s expired: the owner had not answered %d of its %d questions "+
			"a day after you asked, so it was taken out of the Inbox. To ask the owner a question: a bot puts the question on its Orca item; "+
			"a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.", b.ID, count-given-dismissed, count)
		if given > 0 {
			return text + " " + read
		}
		return text
	}
	if dismissed == count {
		return fmt.Sprintf("The owner dismissed your approval batch %s without answering, most likely because "+
			"it was settled some other way, such as in your chat. Do not ask it again unless something changed.", b.ID)
	}
	what := "answered"
	if toldBefore {
		what = "changed an answer in"
	} else if count > 1 {
		what = fmt.Sprintf("answered all %d questions in", count)
	}
	return fmt.Sprintf("The owner %s your approval batch %s. %s", what, b.ID, read)
}
