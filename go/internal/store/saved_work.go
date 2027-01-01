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

// WithSavedWork is payloadJSON with sha as its saved work.
func WithSavedWork(payloadJSON, sha string) string {
	p := map[string]any{}
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	p[SavedWorkKey] = sha
	b, _ := json.Marshal(p)
	return string(b)
}

// StartFromKey is the payload key of a branch of the job's repository its
// next attempt starts from, such as work saved by hand on another branch
// (vap-oedy). vapulad fetches it with its own forge access, since the worker
// has none; once the job branch holds it, it becomes saved work.
const StartFromKey = "start_from"

// StartFrom is the branch the job's next attempt starts from ("" when none).
func StartFrom(payloadJSON string) string {
	var p map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	b, _ := p[StartFromKey].(string)
	return b
}

// StartedFrom records that item id's branch now holds sha, taken from its
// start_from branch: sha becomes the job's saved work and start_from is
// dropped, so later attempts continue the job's own branch.
func (s *Store) StartedFrom(ctx context.Context, id, sha string) error {
	_, err := s.db.ExecContext(ctx, `
		UPDATE work_items SET payload_json = json_remove(json_set(
			CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END, '$.`+SavedWorkKey+`', ?), '$.`+StartFromKey+`')
		WHERE id = ?`, sha, id)
	return err
}

// SetStartFromForThread makes the queued work item of threadID (matched as
// RequeueWorkItemForThread matches it) start from branch.
func (s *Store) SetStartFromForThread(ctx context.Context, threadID, repo, externalID, branch string) error {
	_, err := s.db.ExecContext(ctx, `
		UPDATE work_items SET payload_json = json_set(
			CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END, '$.`+StartFromKey+`', ?)
		WHERE state = ?
		  AND (
		    external_id = ?
		    OR (repo = ? AND LOWER(external_id) = LOWER(?))
		    OR payload_json LIKE ?
		  )`, branch, WorkStateQueued, threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`)
	return err
}

// DrillKey marks a job as a drill: a test run whose end reaches no Inbox,
// page, feed or fault bead, only the session that submitted it, which reads
// it through the job API (vap-i355).
const DrillKey = "drill"

// IsDrill reports whether the job's payload marks it a drill.
func IsDrill(payloadJSON string) bool {
	var p map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	d, _ := p[DrillKey].(bool)
	return d
}
