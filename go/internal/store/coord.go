package store

import (
	"context"
	"time"
)

// CoordSession tracks a connected workstation or worker agent session.
type CoordSession struct {
	ID               string `json:"sessionId"`
	PrincipalID      string `json:"agentId"`
	InstanceID       string `json:"instanceId"`
	Generation       int    `json:"generation"`
	TokenHash        string `json:"-"`
	Runtime          string `json:"runtime"`
	ModelProvider    string `json:"modelProvider"`
	ModelID          string `json:"modelId"`
	Repo             string `json:"repository"`
	Status           string `json:"status"`
	BeadID           string `json:"beadId"`
	CapabilitiesJSON string `json:"capabilitiesJson"`
	StartedAt        int64  `json:"startedAt"`
	LastHeartbeatAt  int64  `json:"lastHeartbeatAt"`
	ExpiresAt        int64  `json:"expiresAt"`
}

// UpsertCoordSession registers or updates a connected agent session.
func (s *Store) UpsertCoordSession(ctx context.Context, sess CoordSession) error {
	if sess.CapabilitiesJSON == "" {
		sess.CapabilitiesJSON = "{}"
	}
	_, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_coord_sessions (
			id, principal_id, instance_id, generation, token_hash, runtime,
			model_provider, model_id, repo, status, bead_id, capabilities_json,
			started_at, last_heartbeat_at, expires_at
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT (id) DO UPDATE SET
			status = excluded.status,
			bead_id = excluded.bead_id,
			repo = excluded.repo,
			last_heartbeat_at = excluded.last_heartbeat_at,
			expires_at = excluded.expires_at
	`, sess.ID, sess.PrincipalID, sess.InstanceID, sess.Generation, sess.TokenHash,
		sess.Runtime, sess.ModelProvider, sess.ModelID, sess.Repo, sess.Status,
		sess.BeadID, sess.CapabilitiesJSON, sess.StartedAt, sess.LastHeartbeatAt, sess.ExpiresAt)
	return err
}

// ListLiveCoordSessions returns active sessions whose lease has not expired.
func (s *Store) ListLiveCoordSessions(ctx context.Context, now time.Time) ([]CoordSession, error) {
	rows, err := s.db.QueryContext(ctx, `
		SELECT id, principal_id, instance_id, generation, runtime,
			model_provider, model_id, repo, status, bead_id, capabilities_json,
			started_at, last_heartbeat_at, expires_at
		FROM vap_coord_sessions
		WHERE ended_at = 0 AND expires_at > ?
		ORDER BY last_heartbeat_at DESC
	`, now.Unix())
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []CoordSession
	for rows.Next() {
		var cs CoordSession
		if err := rows.Scan(&cs.ID, &cs.PrincipalID, &cs.InstanceID, &cs.Generation,
			&cs.Runtime, &cs.ModelProvider, &cs.ModelID, &cs.Repo, &cs.Status,
			&cs.BeadID, &cs.CapabilitiesJSON, &cs.StartedAt, &cs.LastHeartbeatAt, &cs.ExpiresAt); err != nil {
			return nil, err
		}
		out = append(out, cs)
	}
	return out, rows.Err()
}
