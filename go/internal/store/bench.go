package store

import (
	"context"
	"database/sql"
	"time"
)

// BenchResult is one task of one benchmark run (vap_bench_results).
type BenchResult struct {
	RunID         string `json:"run_id"`
	TaskID        string `json:"task_id"`
	Suite         string `json:"suite"`
	Configuration string `json:"configuration"`
	Agent         string `json:"agent"`
	Release       string `json:"release"`
	Model         string `json:"model"`
	Image         string `json:"image"`
	// Outcome is queued, passed (the accepted tests pass on the agent's
	// result), failed (they do not) or error (the run never got that far).
	Outcome     string `json:"outcome"`
	VerifyState string `json:"verify_state"`
	// FailToPassOK and PassToPassOK are nil until the tests have run.
	FailToPassOK *bool  `json:"fail_to_pass_ok"`
	PassToPassOK *bool  `json:"pass_to_pass_ok"`
	InputTokens  *int64 `json:"input_tokens"`
	OutputTokens *int64 `json:"output_tokens"`
	CreatedAt    int64  `json:"created_at"`
	StartedAt    int64  `json:"started_at"`
	EndedAt      int64  `json:"ended_at"`
	Detail       string `json:"detail"`
}

// Bench outcomes.
const (
	BenchQueued = "queued"
	BenchPassed = "passed"
	BenchFailed = "failed"
	BenchError  = "error"
)

// AddBenchResults records the tasks of a new run as queued.
func (s *Store) AddBenchResults(ctx context.Context, rows []BenchResult, now time.Time) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for _, r := range rows {
		if _, err := tx.ExecContext(ctx, `INSERT INTO vap_bench_results
			(run_id, task_id, suite, configuration, agent, release, image, outcome, created_at)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`,
			r.RunID, r.TaskID, r.Suite, r.Configuration, r.Agent, r.Release, r.Image, BenchQueued, now.Unix()); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// FinishBenchResult records how one task of a run ended. A row already
// finished keeps its first result.
func (s *Store) FinishBenchResult(ctx context.Context, r BenchResult) error {
	_, err := s.db.ExecContext(ctx, `UPDATE vap_bench_results SET
		outcome = ?, verify_state = ?, fail_to_pass_ok = ?, pass_to_pass_ok = ?,
		model = COALESCE(NULLIF(?, ''), model), image = COALESCE(NULLIF(?, ''), image),
		started_at = ?, ended_at = ?, detail = ?
		WHERE run_id = ? AND task_id = ? AND outcome = ?`,
		r.Outcome, r.VerifyState, nullBool(r.FailToPassOK), nullBool(r.PassToPassOK),
		r.Model, r.Image, r.StartedAt, r.EndedAt, r.Detail, r.RunID, r.TaskID, BenchQueued)
	return err
}

// BenchResults lists the results of the newest runs first; runID narrows
// it to one run.
func (s *Store) BenchResults(ctx context.Context, runID string, limit int) ([]BenchResult, error) {
	if limit <= 0 {
		limit = 500
	}
	rows, err := s.db.QueryContext(ctx, `SELECT run_id, task_id, suite, configuration, agent, release,
		model, image, outcome, verify_state, fail_to_pass_ok, pass_to_pass_ok, input_tokens, output_tokens,
		created_at, started_at, ended_at, detail
		FROM vap_bench_results WHERE (? = '' OR run_id = ?)
		ORDER BY created_at DESC, run_id, task_id LIMIT ?`, runID, runID, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []BenchResult
	for rows.Next() {
		var r BenchResult
		var f2p, p2p sql.NullBool
		var in, outTok sql.NullInt64
		if err := rows.Scan(&r.RunID, &r.TaskID, &r.Suite, &r.Configuration, &r.Agent, &r.Release,
			&r.Model, &r.Image, &r.Outcome, &r.VerifyState, &f2p, &p2p, &in, &outTok,
			&r.CreatedAt, &r.StartedAt, &r.EndedAt, &r.Detail); err != nil {
			return nil, err
		}
		if f2p.Valid {
			r.FailToPassOK = &f2p.Bool
		}
		if p2p.Valid {
			r.PassToPassOK = &p2p.Bool
		}
		if in.Valid {
			r.InputTokens = &in.Int64
		}
		if outTok.Valid {
			r.OutputTokens = &outTok.Int64
		}
		out = append(out, r)
	}
	return out, rows.Err()
}

func nullBool(b *bool) any {
	if b == nil {
		return nil
	}
	return *b
}
