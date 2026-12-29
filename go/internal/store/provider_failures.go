package store

import (
	"context"
	"encoding/json"
)

// ProviderFailuresKey is the payload key of the provider failures a job has
// met (scheduler.recordProviderFailure, vap-m8ue): its agent leaves a failed
// provider out of the job's next start, and a job every provider failed
// reports what each one said.
const ProviderFailuresKey = "provider_failures"

// maxProviderFailures bounds the list, oldest dropped first.
const maxProviderFailures = 20

// AddProviderFailure appends failure (any JSON value) to item id's provider
// failures and returns the item's new payload.
func (s *Store) AddProviderFailure(ctx context.Context, id string, failure any) (string, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer func() { _ = tx.Rollback() }()
	var payload string
	if err := tx.QueryRowContext(ctx, `SELECT payload_json FROM work_items WHERE id = ?`, id).Scan(&payload); err != nil {
		return "", err
	}
	m := map[string]any{}
	if json.Unmarshal([]byte(payload), &m) != nil || m == nil {
		m = map[string]any{}
	}
	list, _ := m[ProviderFailuresKey].([]any)
	list = append(list, failure)
	if len(list) > maxProviderFailures {
		list = list[len(list)-maxProviderFailures:]
	}
	m[ProviderFailuresKey] = list
	raw, err := json.Marshal(m)
	if err != nil {
		return "", err
	}
	if _, err := tx.ExecContext(ctx, `UPDATE work_items SET payload_json = ? WHERE id = ?`, string(raw), id); err != nil {
		return "", err
	}
	return string(raw), tx.Commit()
}
