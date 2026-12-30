package store

import (
	"context"
	"database/sql"
	"errors"
)

// Meta is the number kept under key in vap_meta, 0 when none is.
func (s *Store) Meta(ctx context.Context, key string) (int64, error) {
	var v int64
	err := s.db.QueryRowContext(ctx, `SELECT v FROM vap_meta WHERE k = ?`, key).Scan(&v)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, nil
	}
	return v, err
}

// SetMeta keeps v under key in vap_meta.
func (s *Store) SetMeta(ctx context.Context, key string, v int64) error {
	_, err := s.db.ExecContext(ctx, `INSERT INTO vap_meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v`, key, v)
	return err
}
