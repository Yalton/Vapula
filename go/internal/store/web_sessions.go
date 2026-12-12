package store

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// SaveWebSession records an owner login so it survives a vapulad restart (vap-9qjw). Only the
// SHA-256 of the cookie value is kept, so the database never holds a usable credential.
// Logins that have expired are deleted in the same call.
func (s *Store) SaveWebSession(ctx context.Context, tokenSHA256 string, now, expires time.Time) error {
	if _, err := s.db.ExecContext(ctx, `DELETE FROM vap_web_sessions WHERE expires_at <= ?`, now.Unix()); err != nil {
		return err
	}
	_, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_web_sessions (token_sha256, created_at, expires_at) VALUES (?, ?, ?)
		ON CONFLICT(token_sha256) DO UPDATE SET expires_at = excluded.expires_at
	`, tokenSHA256, now.Unix(), expires.Unix())
	return err
}

// WebSessionExpiry is when the owner login tokenSHA256 names expires; the zero time when there
// is no such login.
func (s *Store) WebSessionExpiry(ctx context.Context, tokenSHA256 string) (time.Time, error) {
	var expires int64
	err := s.db.QueryRowContext(ctx, `SELECT expires_at FROM vap_web_sessions WHERE token_sha256 = ?`,
		tokenSHA256).Scan(&expires)
	if errors.Is(err, sql.ErrNoRows) {
		return time.Time{}, nil
	}
	if err != nil {
		return time.Time{}, err
	}
	return time.Unix(expires, 0), nil
}
