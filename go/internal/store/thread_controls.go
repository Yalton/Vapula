package store

import (
	"context"
	"time"
)

// Thread controls from a job's page and the Inbox (vap-dqju.4).

// SetThreadPastGate sets threadID's past_gate ("inherit", "on" or "off");
// the scheduler's usage gate reads it at the next claim. It reports false
// when there is no such thread.
func (s *Store) SetThreadPastGate(ctx context.Context, threadID, gate string, now time.Time) (bool, error) {
	res, err := s.db.ExecContext(ctx, `
		UPDATE vap_threads SET past_gate = ?, updated_at = ?, version = version + 1 WHERE id = ?`,
		gate, now.UTC().Format(time.RFC3339), threadID)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// DismissThread keeps threadID out of the Inbox while its state and reason
// stay what they are now; a new stall or question brings it back. It
// reports false when there is no such thread.
func (s *Store) DismissThread(ctx context.Context, threadID string, now time.Time) (bool, error) {
	res, err := s.db.ExecContext(ctx, `
		INSERT INTO vap_thread_dismissals (thread_id, state, reason, dismissed_at)
		SELECT id, state, `+threadReason+`, ? FROM vap_threads WHERE id = ?
		ON CONFLICT (thread_id) DO UPDATE SET state = excluded.state, reason = excluded.reason, dismissed_at = excluded.dismissed_at`,
		now.UTC().Format(time.RFC3339), threadID)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

// DismissedThreads maps each dismissed thread to the state and reason it was
// dismissed at, joined by a NUL byte; DismissedNow compares a thread to it.
func (s *Store) DismissedThreads(ctx context.Context) (map[string]string, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT thread_id, state, reason FROM vap_thread_dismissals`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]string{}
	for rows.Next() {
		var id, state, reason string
		if err := rows.Scan(&id, &state, &reason); err != nil {
			return nil, err
		}
		out[id] = state + "\x00" + reason
	}
	return out, rows.Err()
}

// DismissedNow reports whether th is still as it was when dismissed.
func DismissedNow(dismissed map[string]string, th Thread) bool {
	at, ok := dismissed[th.ID]
	return ok && at == th.State+"\x00"+th.Reason
}

// WorkItemPastGate is the past_gate of item's thread when it is set to "on"
// or "off", else "" (inherit), the value UsageHolds.ReasonFor takes.
func (s *Store) WorkItemPastGate(ctx context.Context, item *WorkItem) string {
	th, err := s.GetThread(ctx, workItemThreadID(item))
	if err != nil || th == nil {
		return ""
	}
	switch th.PastGate {
	case "on", "off":
		return th.PastGate
	}
	return ""
}
