package store

import (
	"context"
	"time"
)

// Large jobs (vap-hms8): jobs submitted with large: true, counted per day
// against the usage-aware large-job budget (server/large_budget.go).

// RecordLargeJob counts threadID as a large job submitted at at.
func (s *Store) RecordLargeJob(ctx context.Context, threadID string, at time.Time) error {
	_, err := s.db.ExecContext(ctx, `INSERT OR IGNORE INTO vap_large_jobs (thread_id, created_at) VALUES (?, ?)`,
		threadID, at.Unix())
	return err
}

// LargeJobsSince is the number of large jobs submitted at or after since.
func (s *Store) LargeJobsSince(ctx context.Context, since time.Time) (int, error) {
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_large_jobs WHERE created_at >= ?`, since.Unix()).Scan(&n)
	return n, err
}
