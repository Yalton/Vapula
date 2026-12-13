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
	_, expires, err := s.WebSession(ctx, tokenSHA256)
	return expires, err
}

// WebSession is when the owner login tokenSHA256 names was made and when it expires; zero
// times when there is no such login.
func (s *Store) WebSession(ctx context.Context, tokenSHA256 string) (created, expires time.Time, err error) {
	var c, e int64
	err = s.db.QueryRowContext(ctx, `SELECT created_at, expires_at FROM vap_web_sessions WHERE token_sha256 = ?`,
		tokenSHA256).Scan(&c, &e)
	if errors.Is(err, sql.ErrNoRows) {
		return time.Time{}, time.Time{}, nil
	}
	if err != nil {
		return time.Time{}, time.Time{}, err
	}
	return time.Unix(c, 0), time.Unix(e, 0), nil
}

// EndWebSessionsExcept deletes every owner login but the one keepSHA256
// names ("" keeps none), so a password change ends the other logins at once
// whatever second they were made in (vap-9riw).
func (s *Store) EndWebSessionsExcept(ctx context.Context, keepSHA256 string) error {
	_, err := s.db.ExecContext(ctx, `DELETE FROM vap_web_sessions WHERE token_sha256 != ?`, keepSHA256)
	return err
}
