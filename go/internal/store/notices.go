package store

import (
	"context"
	"time"
)

// noticeKeep is how long a sent signal is remembered (vap_notices).
const noticeKeep = 7 * 24 * time.Hour

// NoticeRule says when a signal on one channel may go out: not when the same
// key went out within Dedup, and not when Max signals already went out within
// Per (Max 0: no limit).
type NoticeRule struct {
	Dedup time.Duration
	Max   int
	Per   time.Duration
}

// ClaimNotice decides whether the signal key on channel goes out now and, if
// it does, records it first, so a vapulad stopped half way never sends it
// twice. A repeat within rule.Dedup is dropped without a trace. A signal over
// the hourly limit is recorded as held back, and held reports how many were
// held back since the last one sent, for the next signal to mention.
func (s *Store) ClaimNotice(ctx context.Context, channel, key string, rule NoticeRule, now time.Time) (send bool, held int, err error) {
	at := now.Unix()
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return false, 0, err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, `DELETE FROM vap_notices WHERE at < ?`, now.Add(-noticeKeep).Unix()); err != nil {
		return false, 0, err
	}
	if rule.Dedup > 0 {
		var n int
		if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_notices WHERE channel = ? AND key = ? AND at > ?`,
			channel, key, now.Add(-rule.Dedup).Unix()).Scan(&n); err != nil {
			return false, 0, err
		}
		if n > 0 {
			return false, 0, tx.Commit()
		}
	}
	if rule.Max > 0 && rule.Per > 0 {
		var n int
		if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_notices WHERE channel = ? AND delivered = 1 AND at > ?`,
			channel, now.Add(-rule.Per).Unix()).Scan(&n); err != nil {
			return false, 0, err
		}
		if n >= rule.Max {
			if _, err := tx.ExecContext(ctx, `INSERT INTO vap_notices (channel, key, at, delivered) VALUES (?, ?, ?, 0)`, channel, key, at); err != nil {
				return false, 0, err
			}
			return false, 0, tx.Commit()
		}
	}
	if err := tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_notices WHERE channel = ? AND delivered = 0
		AND id > COALESCE((SELECT MAX(id) FROM vap_notices WHERE channel = ? AND delivered = 1), 0)`,
		channel, channel).Scan(&held); err != nil {
		return false, 0, err
	}
	if _, err := tx.ExecContext(ctx, `INSERT INTO vap_notices (channel, key, at, delivered) VALUES (?, ?, ?, 1)`, channel, key, at); err != nil {
		return false, 0, err
	}
	return true, held, tx.Commit()
}
