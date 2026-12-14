package store

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strings"
	"time"
)

// CoordSession tracks a connected workstation or worker agent session.
type CoordSession struct {
	ID               string `json:"sessionId"`
	PrincipalID      string `json:"agentId"`
	InstanceID       string `json:"instanceId"`
	Generation       int    `json:"generation"`
	TokenHash        string `json:"-"`
	Runtime          string `json:"runtime"`
	ModelProvider    string `json:"modelProvider"`
	ModelID          string `json:"modelId"`
	Repo             string `json:"repository"`
	Status           string `json:"status"`
	BeadID           string `json:"beadId"`
	CapabilitiesJSON string `json:"capabilitiesJson"`
	StartedAt        int64  `json:"startedAt"`
	LastHeartbeatAt  int64  `json:"lastHeartbeatAt"`
	ExpiresAt        int64  `json:"expiresAt"`
}

// CoordMail is one peer-to-peer message stored in the coordination bus.
type CoordMail struct {
	Seq             int64  `json:"seq"`
	ID              string `json:"id"`
	SenderSession   string `json:"sender_session"`
	SenderPrincipal string `json:"sender"`
	RecipientKey    string `json:"recipient"`
	Repo            string `json:"repo"`
	Body            string `json:"body"`
	Priority        string `json:"priority"`
	State           string `json:"state"`
	CreatedAt       int64  `json:"created_at"`
	ExpiresAt       int64  `json:"expires_at"`
	// Metadata is the sender's signature envelope as JSON, "" when unsigned.
	Metadata string `json:"metadata,omitempty"`
}

// ApprovalBatch is one batch of owner questions queued via ask_owner.
type ApprovalBatch struct {
	ID           string `json:"id"`
	SessionID    string `json:"session_id"`
	PrincipalID  string `json:"principal_id"`
	Repo         string `json:"repo"`
	SessionLabel string `json:"session_label"`
	// ClientRef is the asking agent's name for the request, so a retry stores it once.
	ClientRef   string         `json:"-"`
	CreatedAt   int64          `json:"created_at"`
	WithdrawnAt int64          `json:"withdrawn_at"`
	ExpiredAt   int64          `json:"expired_at"`
	Items       []ApprovalItem `json:"items"`
}

// ApprovalItem is one question inside an ApprovalBatch.
type ApprovalItem struct {
	ID          string           `json:"id"`
	BatchID     string           `json:"batch_id"`
	Position    int              `json:"position"`
	Title       string           `json:"title"`
	Body        []string         `json:"body"`
	Options     []map[string]any `json:"options"`
	Hands       bool             `json:"hands"`
	Answer      string           `json:"answer"`
	Note        string           `json:"note"`
	AnsweredAt  int64            `json:"answered_at"`
	DismissedAt int64            `json:"dismissed_at"`
	Acted       string           `json:"acted"`
	// Images are the pictures the question carries. A new question names uploaded ids in
	// ImageIDs (AddApprovalImage); a stored one lists them in Images.
	ImageIDs []string        `json:"-"`
	Images   []ApprovalImage `json:"images"`
}

// UpsertCoordSession registers or updates a connected agent session.
func (s *Store) UpsertCoordSession(ctx context.Context, sess CoordSession) error {
	if sess.CapabilitiesJSON == "" {
		sess.CapabilitiesJSON = "{}"
	}
	_, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_coord_sessions (
			id, principal_id, instance_id, generation, token_hash, runtime,
			model_provider, model_id, repo, status, bead_id, capabilities_json,
			started_at, last_heartbeat_at, expires_at
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT (id) DO UPDATE SET
			status = excluded.status,
			bead_id = excluded.bead_id,
			repo = excluded.repo,
			last_heartbeat_at = excluded.last_heartbeat_at,
			expires_at = excluded.expires_at
	`, sess.ID, sess.PrincipalID, sess.InstanceID, sess.Generation, sess.TokenHash,
		sess.Runtime, sess.ModelProvider, sess.ModelID, sess.Repo, sess.Status,
		sess.BeadID, sess.CapabilitiesJSON, sess.StartedAt, sess.LastHeartbeatAt, sess.ExpiresAt)
	return err
}

// ListLiveCoordSessions returns active sessions whose lease has not expired.
func (s *Store) ListLiveCoordSessions(ctx context.Context, now time.Time) ([]CoordSession, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, principal_id, instance_id, generation, runtime,
			model_provider, model_id, repo, status, bead_id, capabilities_json,
			started_at, last_heartbeat_at, expires_at
		FROM vap_coord_sessions
		WHERE ended_at = 0 AND expires_at > ?
		ORDER BY last_heartbeat_at DESC
	`, now.Unix())
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []CoordSession
	for rows.Next() {
		var cs CoordSession
		if err := rows.Scan(&cs.ID, &cs.PrincipalID, &cs.InstanceID, &cs.Generation,
			&cs.Runtime, &cs.ModelProvider, &cs.ModelID, &cs.Repo, &cs.Status,
			&cs.BeadID, &cs.CapabilitiesJSON, &cs.StartedAt, &cs.LastHeartbeatAt, &cs.ExpiresAt); err != nil {
			return nil, err
		}
		out = append(out, cs)
	}
	return out, rows.Err()
}

// MailboxKey is the recipient key of an agent's mailbox in a repository, the
// address mail_signing.mailbox_recipient signs held mail for (vap-ygek.29);
// "" without both.
func MailboxKey(agentID, repo string) string {
	if agentID == "" || repo == "" {
		return ""
	}
	return "p:" + agentID + ":" + repo
}

// StandingMailboxKey is the recipient key of standing mailbox name: a mailbox
// that belongs to no session, read by the API client its api_clients entry
// grants it to (vap-9z5x).
func StandingMailboxKey(name string) string {
	if name == "" {
		return ""
	}
	return "box:" + name
}

// sessionMailKey is where mail for session id goes now: the session while it
// is live, else its agent's mailbox in its repository, so that agent's next
// session there reads it.
func (s *Store) sessionMailKey(ctx context.Context, id string, now time.Time) (string, error) {
	cs, endedAt, ok, err := s.GetCoordSession(ctx, id)
	if err != nil || !ok || (endedAt == 0 && cs.ExpiresAt > now.Unix()) {
		return id, err
	}
	if k := MailboxKey(cs.PrincipalID, cs.Repo); k != "" {
		return k, nil
	}
	return id, nil
}

// GetCoordSession reads one session row; false when there is none.
func (s *Store) GetCoordSession(ctx context.Context, id string) (CoordSession, int64, bool, error) {
	var cs CoordSession
	var endedAt int64
	err := s.db.QueryRowContext(ctx, `
		SELECT id, principal_id, instance_id, generation, runtime,
			model_provider, model_id, repo, status, bead_id, capabilities_json,
			started_at, last_heartbeat_at, expires_at, ended_at
		FROM vap_coord_sessions WHERE id = ?`, id).Scan(&cs.ID, &cs.PrincipalID, &cs.InstanceID, &cs.Generation,
		&cs.Runtime, &cs.ModelProvider, &cs.ModelID, &cs.Repo, &cs.Status,
		&cs.BeadID, &cs.CapabilitiesJSON, &cs.StartedAt, &cs.LastHeartbeatAt, &cs.ExpiresAt, &endedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return CoordSession{}, 0, false, nil
	}
	return cs, endedAt, err == nil, err
}

// ListOfflineCoordSessions returns sessions that ended or lapsed after since,
// newest first, at most limit.
func (s *Store) ListOfflineCoordSessions(ctx context.Context, now, since time.Time, limit int) ([]CoordSession, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, principal_id, instance_id, generation, runtime,
			model_provider, model_id, repo, status, bead_id, capabilities_json,
			started_at, last_heartbeat_at, expires_at
		FROM vap_coord_sessions
		WHERE (ended_at > 0 OR expires_at <= ?) AND last_heartbeat_at > ?
		ORDER BY last_heartbeat_at DESC LIMIT ?
	`, now.Unix(), since.Unix(), limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []CoordSession
	for rows.Next() {
		var cs CoordSession
		if err := rows.Scan(&cs.ID, &cs.PrincipalID, &cs.InstanceID, &cs.Generation,
			&cs.Runtime, &cs.ModelProvider, &cs.ModelID, &cs.Repo, &cs.Status,
			&cs.BeadID, &cs.CapabilitiesJSON, &cs.StartedAt, &cs.LastHeartbeatAt, &cs.ExpiresAt); err != nil {
			return nil, err
		}
		out = append(out, cs)
	}
	return out, rows.Err()
}

// SendCoordMail persists one peer message for recipient.
func (s *Store) SendCoordMail(ctx context.Context, m CoordMail) (int64, error) {
	if m.Priority == "" {
		m.Priority = "normal"
	}
	if m.State == "" {
		m.State = "queued"
	}
	res, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_coord_mail (
			id, sender_session, sender_principal, recipient_key, repo, body, priority, state, created_at, expires_at
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
	`, m.ID, m.SenderSession, m.SenderPrincipal, m.RecipientKey, m.Repo, m.Body, m.Priority, m.State, m.CreatedAt, m.ExpiresAt)
	if err != nil {
		return 0, err
	}
	return res.LastInsertId()
}

// ListInboxMail returns unexpired queued messages for recipient after seq.
func (s *Store) ListInboxMail(ctx context.Context, recipient string, afterSeq int64, now time.Time) ([]CoordMail, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT m.seq, m.id, m.sender_session, m.sender_principal, m.recipient_key, m.repo, m.body,
			m.priority, m.state, m.created_at, m.expires_at, COALESCE(x.metadata_json, '')
		FROM vap_coord_mail m LEFT JOIN vap_coord_mail_meta x ON x.message_id = m.id
		WHERE m.recipient_key = ? AND m.seq > ? AND m.state != 'read' AND m.expires_at > ?
		ORDER BY m.seq ASC
	`, recipient, afterSeq, now.Unix())
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []CoordMail
	for rows.Next() {
		var m CoordMail
		if err := rows.Scan(&m.Seq, &m.ID, &m.SenderSession, &m.SenderPrincipal, &m.RecipientKey,
			&m.Repo, &m.Body, &m.Priority, &m.State, &m.CreatedAt, &m.ExpiresAt, &m.Metadata); err != nil {
			return nil, err
		}
		out = append(out, m)
	}
	return out, rows.Err()
}

// ErrClientRefReused is a send that repeats a clientRef with another
// recipient or body.
var ErrClientRefReused = errors.New("this clientRef was already used for a different message")

// MailRefRetention is how long a clientRef keeps naming its message.
const MailRefRetention = 7 * 24 * time.Hour

// SendCoordMailOnce stores m unless m.SenderPrincipal already sent clientRef:
// then it returns that message's id with created false, or
// ErrClientRefReused when the address or body differ. address is what the
// sender named, so a retry keeps the mailbox its first send went to even if
// the recipient went offline in between. An empty clientRef always stores a
// new message.
func (s *Store) SendCoordMailOnce(ctx context.Context, m CoordMail, address, clientRef string) (string, bool, error) {
	sum := sha256.Sum256([]byte(m.Body))
	bodySHA := hex.EncodeToString(sum[:])
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", false, err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, `DELETE FROM vap_coord_mail_refs WHERE created_at < ?`,
		m.CreatedAt-int64(MailRefRetention/time.Second)); err != nil {
		return "", false, err
	}
	if clientRef != "" {
		var id, recipient, sha string
		err = tx.QueryRowContext(ctx, `SELECT message_id, recipient_key, body_sha256 FROM vap_coord_mail_refs
			WHERE sender_principal = ? AND client_ref = ?`, m.SenderPrincipal, clientRef).Scan(&id, &recipient, &sha)
		switch {
		case err == nil:
			if recipient != address || sha != bodySHA {
				return "", false, ErrClientRefReused
			}
			return id, false, nil
		case !errors.Is(err, sql.ErrNoRows):
			return "", false, err
		}
	}
	if err := mailWithinLimits(ctx, tx, m); err != nil {
		return "", false, err
	}
	if m.Priority == "" {
		m.Priority = "normal"
	}
	if m.State == "" {
		m.State = "queued"
	}
	if _, err := tx.ExecContext(ctx, `
		INSERT INTO vap_coord_mail (
			id, sender_session, sender_principal, recipient_key, repo, body, priority, state, created_at, expires_at
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
	`, m.ID, m.SenderSession, m.SenderPrincipal, m.RecipientKey, m.Repo, m.Body, m.Priority, m.State, m.CreatedAt, m.ExpiresAt); err != nil {
		return "", false, err
	}
	if m.Metadata != "" {
		if _, err := tx.ExecContext(ctx, `INSERT INTO vap_coord_mail_meta (message_id, metadata_json) VALUES (?, ?)`,
			m.ID, m.Metadata); err != nil {
			return "", false, err
		}
	}
	if clientRef == "" {
		return m.ID, true, tx.Commit()
	}
	if _, err := tx.ExecContext(ctx, `INSERT INTO vap_coord_mail_refs
		(sender_principal, client_ref, message_id, recipient_key, body_sha256, created_at) VALUES (?, ?, ?, ?, ?, ?)`,
		m.SenderPrincipal, clientRef, m.ID, address, bodySHA, m.CreatedAt); err != nil {
		return "", false, err
	}
	return m.ID, true, tx.Commit()
}

// Mail limits (vap-ygek.9), as the Python coordinator had them: a session
// sends at most MailSendsPerHour messages an hour, and a recipient holds at
// most MailQueueLimit unread ones.
const (
	MailSendsPerHour = 60
	MailQueueLimit   = 500
)

// ErrMailRateLimited is a send past the sender's MailSendsPerHour.
var ErrMailRateLimited = errors.New("this session sent its limit of messages in the last hour")

// ErrMailboxFull is a send to a recipient holding MailQueueLimit unread messages.
var ErrMailboxFull = errors.New("the recipient has too many unread messages")

// mailWithinLimits refuses m when its sender or recipient is at a limit.
// Server-generated mail (no sender session) is not counted against a sender.
func mailWithinLimits(ctx context.Context, tx *sql.Tx, m CoordMail) error {
	var n int
	if m.SenderSession != "" {
		if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_coord_mail WHERE sender_session = ? AND created_at > ?`,
			m.SenderSession, m.CreatedAt-3600).Scan(&n); err != nil {
			return err
		}
		if n >= MailSendsPerHour {
			return ErrMailRateLimited
		}
	}
	if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_coord_mail WHERE recipient_key = ? AND state != 'read' AND expires_at > ?`,
		m.RecipientKey, m.CreatedAt).Scan(&n); err != nil {
		return err
	}
	if n >= MailQueueLimit {
		return ErrMailboxFull
	}
	return nil
}

// MailRetainAfterExpiry is how long an expired message is kept before
// PruneCoordMail deletes it (vap-ygek.9).
const MailRetainAfterExpiry = 30 * 24 * time.Hour

// PruneCoordMail deletes messages that expired more than
// MailRetainAfterExpiry ago and returns how many went.
func (s *Store) PruneCoordMail(ctx context.Context, now time.Time) (int64, error) {
	res, err := s.db.ExecContext(ctx, `DELETE FROM vap_coord_mail WHERE expires_at < ?`,
		now.Add(-MailRetainAfterExpiry).Unix())
	if err != nil {
		return 0, err
	}
	n, _ := res.RowsAffected()
	if n > 0 {
		if _, err := s.db.ExecContext(ctx, `DELETE FROM vap_coord_mail_meta
			WHERE message_id NOT IN (SELECT id FROM vap_coord_mail)`); err != nil {
			return n, err
		}
	}
	return n, nil
}

// MailSentByPrincipalSince counts the messages sender (a principal or
// standing mailbox name) sent with no sender session after since: the
// per-hour send limit for a standing mailbox, which has no session for
// mailWithinLimits to count by (vap-9z5x).
func (s *Store) MailSentByPrincipalSince(ctx context.Context, sender string, since int64) (int, error) {
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_coord_mail WHERE sender_principal = ? AND sender_session = '' AND created_at > ?`,
		sender, since).Scan(&n)
	return n, err
}

// HasMailFromSession reports whether session sender ever sent mail that is
// still stored to recipient (read or not): a standing mailbox may reply to
// it even after it went offline (vap-9z5x).
func (s *Store) HasMailFromSession(ctx context.Context, sender, recipient string) (bool, error) {
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_coord_mail WHERE sender_session = ? AND recipient_key = ?`,
		sender, recipient).Scan(&n)
	return n > 0, err
}

// AckCoordMailFor marks a message read if it was sent to one of recipients;
// false when no such message is addressed to them.
func (s *Store) AckCoordMailFor(ctx context.Context, msgID string, recipients ...string) (bool, error) {
	for _, r := range recipients {
		if r == "" {
			continue
		}
		res, err := s.db.ExecContext(ctx, `UPDATE vap_coord_mail SET state = 'read' WHERE id = ? AND recipient_key = ?`, msgID, r)
		if err != nil {
			return false, err
		}
		if n, _ := res.RowsAffected(); n > 0 {
			return true, nil
		}
	}
	return false, nil
}

// AckCoordMail marks a message as read.
func (s *Store) AckCoordMail(ctx context.Context, msgID string) error {
	_, err := s.db.ExecContext(ctx, `UPDATE vap_coord_mail SET state = 'read' WHERE id = ?`, msgID)
	return err
}

// CreateApprovalBatch inserts an owner approval batch and all of its items atomically.
//
// A batch whose ClientRef the same principal already used is not stored again: existingID
// names the first one. A batch over the limits fails with ErrApprovalRequest.
func (s *Store) CreateApprovalBatch(ctx context.Context, b ApprovalBatch) (existingID string, err error) {
	if err := checkApprovalBatch(b); err != nil {
		return "", err
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer func() { _ = tx.Rollback() }()
	if existingID, err := approvalBatchForRef(ctx, tx, b.PrincipalID, b.ClientRef); err != nil || existingID != "" {
		return existingID, err
	}
	if err := checkOpenApprovalBatches(ctx, tx, b.PrincipalID); err != nil {
		return "", err
	}
	if b.ClientRef != "" {
		if _, err := tx.ExecContext(ctx, `INSERT INTO vap_approval_batch_refs (principal_id, client_ref, batch_id) VALUES (?, ?, ?)`,
			b.PrincipalID, b.ClientRef, b.ID); err != nil {
			return "", err
		}
	}

	if _, err := tx.ExecContext(ctx, `
		INSERT INTO vap_approval_batches (id, session_id, principal_id, repo, session_label, created_at)
		VALUES (?, ?, ?, ?, ?, ?)
	`, b.ID, b.SessionID, b.PrincipalID, b.Repo, b.SessionLabel, b.CreatedAt); err != nil {
		return "", err
	}
	for i, it := range b.Items {
		bodyRaw, _ := json.Marshal(it.Body)
		optRaw, _ := json.Marshal(it.Options)
		hands := 0
		if it.Hands {
			hands = 1
		}
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO vap_approval_items (id, batch_id, position, title, body_json, options_json, hands)
			VALUES (?, ?, ?, ?, ?, ?, ?)
		`, it.ID, b.ID, i, it.Title, string(bodyRaw), string(optRaw), hands); err != nil {
			return "", err
		}
		if err := attachApprovalImages(ctx, tx, b.PrincipalID, it.ID, it.ImageIDs); err != nil {
			return "", err
		}
	}
	return "", tx.Commit()
}

// ApprovalChange is one edit the owner makes to a question on the Inbox page. A nil field keeps
// what is stored, because the page sends only what changed: picking an option sends Answer, saving
// a note sends Note (vap-9qjw). Answer "" clears the picked option. Dismissed true dismisses the
// question unanswered and clears both; false takes that back, as giving an answer or note does.
type ApprovalChange struct {
	Answer    *string
	Note      *string
	Dismissed *bool
}

// Results of AnswerApprovalItem.
const (
	ApprovalAnswered = "ok"
	ApprovalMissing  = "missing" // no such question, or its batch was withdrawn or expired
	ApprovalActed    = "acted"   // the agent already acted on it, which locks it
	ApprovalInvalid  = "invalid" // the answer is not one of the question's options
)

// AnswerApprovalItem applies the owner's change to a question and says what happened.
func (s *Store) AnswerApprovalItem(ctx context.Context, itemID string, change ApprovalChange, now time.Time) (string, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer func() { _ = tx.Rollback() }()
	var answer, note, optRaw, acted string
	var dismissedAt, withdrawnAt, expiredAt int64
	err = tx.QueryRowContext(ctx, `
		SELECT i.answer, i.note, i.options_json, i.acted, i.dismissed_at, b.withdrawn_at, b.expired_at
		FROM vap_approval_items i JOIN vap_approval_batches b ON b.id = i.batch_id WHERE i.id = ?
	`, itemID).Scan(&answer, &note, &optRaw, &acted, &dismissedAt, &withdrawnAt, &expiredAt)
	if errors.Is(err, sql.ErrNoRows) || (err == nil && (withdrawnAt > 0 || expiredAt > 0)) {
		return ApprovalMissing, nil
	}
	if err != nil {
		return "", err
	}
	if acted != "" {
		return ApprovalActed, nil
	}
	if change.Answer != nil && *change.Answer != "" && !hasOption(optRaw, *change.Answer) {
		return ApprovalInvalid, nil
	}
	if change.Answer != nil {
		answer = *change.Answer
	}
	if change.Note != nil {
		note = strings.TrimSpace(*change.Note)
	}
	dismissed := dismissedAt > 0
	if change.Dismissed != nil {
		dismissed = *change.Dismissed
	}
	if change.Dismissed != nil && *change.Dismissed {
		answer, note = "", ""
	} else if answer != "" || note != "" {
		dismissed = false
	}
	ts := now.Unix()
	answeredAt := int64(0)
	if answer != "" || note != "" || dismissed {
		answeredAt = ts
	}
	if !dismissed {
		dismissedAt = 0
	} else if dismissedAt == 0 {
		dismissedAt = ts
	}
	if _, err := tx.ExecContext(ctx, `
		UPDATE vap_approval_items SET answer = ?, note = ?, answered_at = ?, dismissed_at = ? WHERE id = ?
	`, answer, note, answeredAt, dismissedAt, itemID); err != nil {
		return "", err
	}
	if err := scheduleApprovalNotice(ctx, tx, itemID, ts); err != nil {
		return "", err
	}
	return ApprovalAnswered, tx.Commit()
}

func hasOption(optionsJSON, key string) bool {
	var options []map[string]any
	_ = json.Unmarshal([]byte(optionsJSON), &options)
	for _, o := range options {
		if k, _ := o["key"].(string); k == key {
			return true
		}
	}
	return false
}

// MarkApprovalActed records what the agent did with the owner's answer.
func (s *Store) MarkApprovalActed(ctx context.Context, itemID, acted string) error {
	_, err := s.db.ExecContext(ctx, `UPDATE vap_approval_items SET acted = ? WHERE id = ?`, acted, itemID)
	return err
}

// ListApprovalBatches returns all non-withdrawn, non-expired batches with their items.
func (s *Store) ListApprovalBatches(ctx context.Context) ([]ApprovalBatch, error) {
	return s.queryApprovalBatches(ctx, `WHERE withdrawn_at = 0 AND expired_at = 0 ORDER BY created_at DESC`)
}

// GetApprovalBatch returns one batch with its items, withdrawn or expired ones included.
// ok is false when no batch has that id.
func (s *Store) GetApprovalBatch(ctx context.Context, id string) (ApprovalBatch, bool, error) {
	batches, err := s.queryApprovalBatches(ctx, `WHERE id = ?`, id)
	if err != nil || len(batches) == 0 {
		return ApprovalBatch{}, false, err
	}
	return batches[0], true, nil
}

// ApprovalItemBatchID returns the id of the batch that holds an item; ok is false for an unknown item.
func (s *Store) ApprovalItemBatchID(ctx context.Context, itemID string) (string, bool, error) {
	var batchID string
	err := s.db.QueryRowContext(ctx, `SELECT batch_id FROM vap_approval_items WHERE id = ?`, itemID).Scan(&batchID)
	if errors.Is(err, sql.ErrNoRows) {
		return "", false, nil
	}
	return batchID, err == nil, err
}

// WithdrawApprovalBatch takes a batch out of the owner's Inbox. Withdrawing twice keeps the first time.
func (s *Store) WithdrawApprovalBatch(ctx context.Context, id string, now time.Time) error {
	_, err := s.db.ExecContext(ctx, `UPDATE vap_approval_batches SET withdrawn_at = ? WHERE id = ? AND withdrawn_at = 0`,
		now.Unix(), id)
	return err
}

func (s *Store) queryApprovalBatches(ctx context.Context, where string, args ...any) ([]ApprovalBatch, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, session_id, principal_id, repo, session_label, created_at, withdrawn_at, expired_at
		FROM vap_approval_batches `+where, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var batches []ApprovalBatch
	for rows.Next() {
		var b ApprovalBatch
		if err := rows.Scan(&b.ID, &b.SessionID, &b.PrincipalID, &b.Repo, &b.SessionLabel, &b.CreatedAt,
			&b.WithdrawnAt, &b.ExpiredAt); err != nil {
			return nil, err
		}
		batches = append(batches, b)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	for i := range batches {
		irows, err := s.db.QueryContext(ctx, `
			SELECT id, batch_id, position, title, body_json, options_json, hands, answer, note, answered_at, dismissed_at, acted
			FROM vap_approval_items WHERE batch_id = ? ORDER BY position ASC
		`, batches[i].ID)
		if err != nil {
			return nil, err
		}
		for irows.Next() {
			var it ApprovalItem
			var bodyRaw, optRaw string
			var hands int
			if err := irows.Scan(&it.ID, &it.BatchID, &it.Position, &it.Title, &bodyRaw, &optRaw,
				&hands, &it.Answer, &it.Note, &it.AnsweredAt, &it.DismissedAt, &it.Acted); err != nil {
				irows.Close()
				return nil, err
			}
			it.Hands = hands != 0
			_ = json.Unmarshal([]byte(bodyRaw), &it.Body)
			_ = json.Unmarshal([]byte(optRaw), &it.Options)
			batches[i].Items = append(batches[i].Items, it)
		}
		irows.Close()
		if err := irows.Err(); err != nil {
			return nil, err
		}
		for j := range batches[i].Items {
			images, err := s.approvalItemImages(ctx, batches[i].Items[j].ID)
			if err != nil {
				return nil, err
			}
			batches[i].Items[j].Images = images
		}
	}
	return batches, nil
}
