package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

// QueueWait says why a queued work item has not started yet. It applies the
// same tests, in the same order, as ClaimNextWorkItem.
type QueueWait struct {
	ItemID  string `json:"item_id"`
	Agent   string `json:"agent"`
	Running int    `json:"running"` // the agent's jobs running now
	Slots   int    `json:"slots"`   // the agent's slot limit; 0 means no limit
	Ahead   int    `json:"ahead"`   // queued items for the same agent that go first
	// Blocker is "slots", "dependencies", "lock", "usage", "" (starts on the next
	// tick), or the work item's own state when the thread says queued but its
	// item is no longer queued (it will not start on its own).
	Blocker string `json:"blocker"`
	Reason  string `json:"reason"`
}

// QueueWaitForThread explains the queued work item of a thread, matched the
// same way as StopQueuedWorkItemForThread. It returns nil when the thread has
// no queued item.
func (s *Store) QueueWaitForThread(ctx context.Context, threadID, repo, externalID string, agentSlots map[string]int, holds UsageHolds, now time.Time) (*QueueWait, error) {
	tx, err := s.db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback() }()

	candidates, err := queuedWorkItemsTx(ctx, tx)
	if err != nil {
		return nil, err
	}
	pos := -1
	for i, c := range candidates {
		if c.ExternalID == threadID || (c.Repo == repo && equalFoldID(c.ExternalID, externalID)) || payloadThread(c.PayloadJSON) == threadID {
			pos = i
			break
		}
	}
	if pos < 0 {
		return stuckItemTx(ctx, tx, threadID, repo, externalID)
	}
	item := candidates[pos]
	active, err := activeAgentCountsTx(ctx, tx)
	if err != nil {
		return nil, err
	}
	done, err := doneItemIDsTx(ctx, tx)
	if err != nil {
		return nil, err
	}
	lockHolders, err := lockHoldersTx(ctx, tx, now.Unix())
	if err != nil {
		return nil, err
	}
	gates, err := threadGatesTx(ctx, tx, holds)
	if err != nil {
		return nil, err
	}

	w := &QueueWait{ItemID: item.ID, Agent: item.AgentID, Running: active[item.AgentID]}
	limit, ok := agentSlots[item.AgentID]
	if !ok {
		limit = agentSlots["*"]
	}
	if limit > 0 {
		w.Slots = limit
	}
	for _, c := range candidates[:pos] {
		if c.AgentID == item.AgentID {
			w.Ahead++
		}
	}
	ahead := ""
	if w.Ahead > 0 {
		ahead = fmt.Sprintf("; %d queued ahead of it", w.Ahead)
	}
	var pending []string
	for _, d := range item.DependsOn {
		if !done[d] {
			pending = append(pending, d)
		}
	}
	held := ""
	for _, k := range item.LockKeys {
		if h, ok := lockHolders[k]; ok {
			held = fmt.Sprintf("%s (held by %s)", k, h)
			break
		}
	}
	usage := holds.reason(&item, gates)
	switch {
	case w.Slots > 0 && w.Running >= w.Slots:
		w.Blocker = "slots"
		w.Reason = fmt.Sprintf("waiting for a slot on agent %s: %d of %d in use%s", item.AgentID, w.Running, w.Slots, ahead)
	case len(pending) > 0:
		w.Blocker = "dependencies"
		w.Reason = fmt.Sprintf("waiting for %d earlier work item(s) to finish: %v", len(pending), pending)
	case held != "":
		w.Blocker = "lock"
		w.Reason = "waiting for a lock another job holds: " + held
	case usage != "":
		w.Blocker = "usage"
		w.Reason = usage
	default:
		w.Reason = "nothing blocks it; it starts on the scheduler's next pass" + ahead
	}
	return w, nil
}

// lockHoldersTx maps each live resource lock to the work item holding it.
func lockHoldersTx(ctx context.Context, tx *sql.Tx, nowUnix int64) (map[string]string, error) {
	rows, err := tx.QueryContext(ctx, `SELECT lock_key, work_item_id FROM resource_locks WHERE leased_until > ?`, nowUnix)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make(map[string]string)
	for rows.Next() {
		var k, id string
		if err := rows.Scan(&k, &id); err != nil {
			return nil, err
		}
		out[k] = id
	}
	return out, rows.Err()
}

func equalFoldID(a, b string) bool { return a != "" && strings.EqualFold(a, b) }

// payloadThread reads the thread_id a direct job's payload names.
func payloadThread(raw string) string {
	var p struct {
		ThreadID string `json:"thread_id"`
	}
	_ = json.Unmarshal([]byte(raw), &p)
	return p.ThreadID
}

// stuckItemTx explains a thread that says queued but whose work item is not
// (vap-kr0t): held, failed or needs_owner items are never retried on their
// own. It returns nil when the thread has no unfinished item at all.
func stuckItemTx(ctx context.Context, tx *sql.Tx, threadID, repo, externalID string) (*QueueWait, error) {
	var w QueueWait
	var kind, detail string
	err := tx.QueryRowContext(ctx, `
		SELECT id, agent_id, state, error_kind, error_detail FROM work_items
		WHERE state IN (?, ?, ?)
		  AND (external_id = ? OR (repo = ? AND LOWER(external_id) = LOWER(?)) OR payload_json LIKE ?)
		ORDER BY updated_at DESC LIMIT 1
	`, WorkStateHeld, WorkStateFailed, WorkStateNeedsOwner,
		threadID, repo, externalID, `%"thread_id":"`+threadID+`"%`).Scan(&w.ItemID, &w.Agent, &w.Blocker, &kind, &detail)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	w.Reason = fmt.Sprintf("its work item is %s (%s) and will not start on its own: %s", w.Blocker, kind, detail)
	return &w, nil
}
