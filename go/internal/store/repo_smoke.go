package store

import (
	"context"
	"database/sql"
	"time"
)

// RepoSmokeRecord stores the latest per-repo worker smoke check result for one runtime.
type RepoSmokeRecord struct {
	Repo       string
	Runtime    string
	ConfigHash string
	Passed     bool
	Detail     string
	CheckedAt  int64
}

// GetRepoSmoke loads the last smoke check result for (repo, runtime).
func (s *Store) GetRepoSmoke(ctx context.Context, repo, runtime string) (RepoSmokeRecord, bool, error) {
	var rec RepoSmokeRecord
	var passed int
	err := s.db.QueryRowContext(ctx, `
		SELECT repo, runtime, config_hash, passed, detail, checked_at
		FROM repo_smoke_state WHERE repo = ? AND runtime = ?`,
		repo, runtime,
	).Scan(&rec.Repo, &rec.Runtime, &rec.ConfigHash, &passed, &rec.Detail, &rec.CheckedAt)
	if err == sql.ErrNoRows {
		return RepoSmokeRecord{}, false, nil
	}
	if err != nil {
		return RepoSmokeRecord{}, false, err
	}
	rec.Passed = passed != 0
	return rec, true, nil
}

// RecordRepoSmoke upserts the latest worker smoke result for (repo, runtime).
func (s *Store) RecordRepoSmoke(ctx context.Context, rec RepoSmokeRecord, now time.Time) error {
	p := 0
	if rec.Passed {
		p = 1
	}
	_, err := s.db.ExecContext(ctx, `
		INSERT INTO repo_smoke_state (repo, runtime, config_hash, passed, detail, checked_at)
		VALUES (?, ?, ?, ?, ?, ?)
		ON CONFLICT(repo, runtime) DO UPDATE SET
			config_hash = excluded.config_hash,
			passed = excluded.passed,
			detail = excluded.detail,
			checked_at = excluded.checked_at`,
		rec.Repo, rec.Runtime, rec.ConfigHash, p, rec.Detail, now.Unix(),
	)
	return err
}
