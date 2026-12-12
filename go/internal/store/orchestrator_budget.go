package store

import (
	"context"
	"database/sql"
	"errors"
	"math"
	"time"
)

// The orchestrator's daily brake (vap-ygek.12, ported from the retired
// Python controller's orchestrator_budget.py): each provider's 7-day usage
// at the start of the orchestrator's day, so the day's burn is the usage
// since then.

// OrchestratorBaseline records provider's current usage percent for day and
// returns the day's baseline: the first reading of the day, or 0 once the
// provider's window has reset during the day (usage went down, or its reset
// time moved by more than an hour while usage did not rise).
func (s *Store) OrchestratorBaseline(ctx context.Context, day, provider string, current float64, resetAt *float64, now time.Time) (float64, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer func() { _ = tx.Rollback() }()
	var baseline, last float64
	var storedReset sql.NullFloat64
	err = tx.QueryRowContext(ctx, `SELECT baseline_pct, reset_at, last_pct FROM vap_orchestrator_baselines WHERE day = ? AND provider = ?`,
		day, provider).Scan(&baseline, &storedReset, &last)
	var reset any
	if resetAt != nil {
		reset = *resetAt
	}
	switch {
	case errors.Is(err, sql.ErrNoRows):
		baseline = current
		// Two first readings at once: the later one keeps the earlier row.
		_, err = tx.ExecContext(ctx, `INSERT INTO vap_orchestrator_baselines (day, provider, baseline_pct, reset_at, last_pct, updated_at) VALUES (?, ?, ?, ?, ?, ?)
			ON CONFLICT (day, provider) DO NOTHING`,
			day, provider, baseline, reset, current, now.Unix())
	case err != nil:
		return 0, err
	default:
		resetMoved := resetAt != nil && storedReset.Valid && math.Abs(*resetAt-storedReset.Float64) > 3600 && current <= last
		if current < baseline || current < last || resetMoved {
			baseline = 0
		}
		_, err = tx.ExecContext(ctx, `UPDATE vap_orchestrator_baselines SET baseline_pct = ?, reset_at = ?, last_pct = ?, updated_at = ? WHERE day = ? AND provider = ?`,
			baseline, reset, current, now.Unix(), day, provider)
	}
	if err != nil {
		return 0, err
	}
	return baseline, tx.Commit()
}

// HandoffJobsSince counts the orchestrator handoff jobs created at or after
// since on any of agents: the orchestrator's frontier starts that day.
func (s *Store) HandoffJobsSince(ctx context.Context, since time.Time, agents []string) (int, error) {
	if len(agents) == 0 {
		return 0, nil
	}
	q := `SELECT COUNT(*) FROM vap_thread_api a JOIN vap_threads t ON t.id = a.thread_id
		WHERE a.handoff = 1 AND t.created_at >= ? AND t.contact IN (?` + repeatPlaceholders(len(agents)-1) + `)`
	args := []any{since.UTC().Format(time.RFC3339)}
	for _, a := range agents {
		args = append(args, a)
	}
	var n int
	err := s.db.QueryRowContext(ctx, q, args...).Scan(&n)
	return n, err
}

func repeatPlaceholders(n int) string {
	out := ""
	for i := 0; i < n; i++ {
		out += ", ?"
	}
	return out
}
