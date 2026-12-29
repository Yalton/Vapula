package store

import (
	"context"
	"encoding/json"
)

// SavedWorkKey is the payload key of the commit a job's branch holds from an
// attempt that went back to the queue mid-work (scheduler keep_work.go,
// vap-ozfn): the next attempt continues from that commit instead of starting
// over, even when the job has no pull request yet.
const SavedWorkKey = "saved_work"

// SetSavedWork records sha as the commit item id's branch holds from its
// earlier attempt.
func (s *Store) SetSavedWork(ctx context.Context, id, sha string) error {
	_, err := s.db.ExecContext(ctx, `
		UPDATE work_items SET payload_json = json_set(
			CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END, '$.`+SavedWorkKey+`', ?)
		WHERE id = ?`, sha, id)
	return err
}

// SavedWork is the commit an earlier attempt of the job saved on its branch
// ("" when none did).
func SavedWork(payloadJSON string) string {
	var p map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	sha, _ := p[SavedWorkKey].(string)
	return sha
}
