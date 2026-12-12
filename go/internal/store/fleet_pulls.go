package store

import (
	"context"
	"database/sql"
	"strings"
	"time"
)

// FleetPull is one pull request the fleet opened (vap-dqju.10).
type FleetPull struct {
	Repo   string
	Number int
	// Source is fleet-bead, vapula-direct or another job kind's source.
	Source  string
	WorkRef string
	Agent   string
	Model   string
	// Tier is local or frontier.
	Tier         string
	Risk         string
	LinesChanged int
	Evidence     bool
	// FleetSHA is the last commit the fleet pushed to the PR.
	FleetSHA string
	OpenedAt string
	// Outcome is "" while the PR is open, then merged_unchanged,
	// merged_owner_commits, changes_requested, closed_unmerged or withdrawn.
	Outcome      string
	ClosedAt     string
	MergeSeconds *int64
}

// NoteFleetPull records a pull request the fleet opened, or, for one already
// noted and still open, the run that pushed to it last. A settled PR is
// never changed.
func (s *Store) NoteFleetPull(ctx context.Context, p FleetPull, now time.Time) error {
	if p.Risk == "" {
		p.Risk = "unrated"
	}
	evidence := 0
	if p.Evidence {
		evidence = 1
	}
	_, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_fleet_pulls (repo, number, source, work_ref, agent, model, tier, risk, lines_changed, evidence, fleet_sha, opened_at)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT (repo, number) DO UPDATE SET
			agent = excluded.agent, model = excluded.model, tier = excluded.tier,
			lines_changed = CASE WHEN excluded.lines_changed >= 0 THEN excluded.lines_changed ELSE lines_changed END,
			evidence = MAX(evidence, excluded.evidence),
			fleet_sha = CASE WHEN excluded.fleet_sha != '' THEN excluded.fleet_sha ELSE fleet_sha END
		WHERE outcome = ''`,
		strings.ToLower(p.Repo), p.Number, p.Source, p.WorkRef, p.Agent, p.Model, p.Tier, p.Risk, p.LinesChanged,
		evidence, p.FleetSHA, now.UTC().Format(time.RFC3339))
	return err
}

// OpenFleetPulls are the noted pull requests not settled yet.
func (s *Store) OpenFleetPulls(ctx context.Context) ([]FleetPull, error) {
	return s.fleetPulls(ctx, `outcome = ''`)
}

// SettledFleetPulls are the noted pull requests that merged or closed.
func (s *Store) SettledFleetPulls(ctx context.Context) ([]FleetPull, error) {
	return s.fleetPulls(ctx, `outcome != ''`)
}

func (s *Store) fleetPulls(ctx context.Context, where string) ([]FleetPull, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT repo, number, source, work_ref, agent, model, tier, risk, lines_changed, evidence, fleet_sha,
			opened_at, outcome, closed_at, merge_seconds
		FROM vap_fleet_pulls WHERE `+where+` ORDER BY opened_at, repo, number`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []FleetPull
	for rows.Next() {
		var p FleetPull
		var evidence int
		var secs sql.NullInt64
		if err := rows.Scan(&p.Repo, &p.Number, &p.Source, &p.WorkRef, &p.Agent, &p.Model, &p.Tier, &p.Risk,
			&p.LinesChanged, &evidence, &p.FleetSHA, &p.OpenedAt, &p.Outcome, &p.ClosedAt, &secs); err != nil {
			return nil, err
		}
		p.Evidence = evidence != 0
		if secs.Valid {
			v := secs.Int64
			p.MergeSeconds = &v
		}
		out = append(out, p)
	}
	return out, rows.Err()
}

// SettleFleetPull records how a noted pull request ended, once; mergeSeconds
// is nil when it did not merge. It reports whether this call settled it.
func (s *Store) SettleFleetPull(ctx context.Context, repo string, number int, outcome string, mergeSeconds *int64, now time.Time) (bool, error) {
	res, err := s.db.ExecContext(ctx, `UPDATE vap_fleet_pulls SET outcome = ?, closed_at = ?, merge_seconds = ?
		WHERE repo = ? AND number = ? AND outcome = ''`,
		outcome, now.UTC().Format(time.RFC3339), mergeSeconds, strings.ToLower(repo), number)
	if err != nil {
		return false, err
	}
	n, err := res.RowsAffected()
	return n > 0, err
}
