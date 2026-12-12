package store

import (
	"context"
	"time"
)

// Disabled compute pool hosts (vap-no9n): `vapula pool disable` keeps a host
// out of scheduling until `vapula pool enable`, across vapulad restarts
// (server/compute_manage.go).

// SetComputeHostDisabled records host as disabled for reason, or clears it
// when disabled is false.
func (s *Store) SetComputeHostDisabled(ctx context.Context, host string, disabled bool, reason string) error {
	if !disabled {
		_, err := s.db.ExecContext(ctx, `DELETE FROM vap_compute_disabled WHERE host = ?`, host)
		return err
	}
	_, err := s.db.ExecContext(ctx, `INSERT INTO vap_compute_disabled (host, reason, disabled_at) VALUES (?, ?, ?)
		ON CONFLICT (host) DO UPDATE SET reason = excluded.reason, disabled_at = excluded.disabled_at`,
		host, reason, time.Now().Unix())
	return err
}

// DisabledComputeHosts maps each disabled host to its reason.
func (s *Store) DisabledComputeHosts(ctx context.Context) (map[string]string, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT host, reason FROM vap_compute_disabled`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]string{}
	for rows.Next() {
		var host, reason string
		if err := rows.Scan(&host, &reason); err != nil {
			return nil, err
		}
		out[host] = reason
	}
	return out, rows.Err()
}
