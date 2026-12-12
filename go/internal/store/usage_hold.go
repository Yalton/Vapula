package store

import (
	"context"
	"database/sql"
)

// UsageHold is why an agent's queued jobs wait for its provider's usage: the
// agent is pinned to a frontier provider whose measured usage is at or over
// the fleet's usage threshold (vap-dqju.1). The server works these out from
// the broker before each claim, because the claim runs in a transaction on
// the store's one connection and must not call out.
type UsageHold struct {
	// Reason is shown while a job waits, e.g. "claude is at 72% of its
	// seven-day usage (gate 70%) ...".
	Reason string
	// AtLimit is true when the usage is at 100%: then even a job allowed
	// past the gate waits.
	AtLimit bool
	// PastGate is the agent's own past_usage_gate, used by a job whose
	// past_gate is "inherit".
	PastGate bool
}

// UsageHolds are the agents that hold their jobs, by agent ID. A nil or
// empty map holds nothing.
type UsageHolds map[string]UsageHold

// reason is why item waits for usage, or "" when it may start. gates maps a
// thread to its past_gate when that is "on" or "off".
func (h UsageHolds) reason(item *WorkItem, gates map[string]string) string {
	hold, ok := h[item.AgentID]
	if !ok {
		return ""
	}
	past := hold.PastGate
	switch gates[workItemThreadID(item)] {
	case "on":
		past = true
	case "off":
		past = false
	}
	if past && !hold.AtLimit {
		return ""
	}
	return hold.Reason
}

// workItemThreadID is the thread a work item reports to: the thread_id its
// payload names, else the bead thread of a bead or journey-walk item
// (scheduler.itemThreadID).
func workItemThreadID(item *WorkItem) string {
	if id := payloadThread(item.PayloadJSON); id != "" {
		return id
	}
	if item.SourceKind == "bead" || item.SourceKind == "walk" {
		return BeadThreadID(item.ExternalID)
	}
	return item.ExternalID
}

// threadGatesTx maps each thread whose past_gate is set to "on" or "off" to
// that value; it is read only when some agent holds its jobs.
func threadGatesTx(ctx context.Context, tx *sql.Tx, holds UsageHolds) (map[string]string, error) {
	if len(holds) == 0 {
		return nil, nil
	}
	rows, err := tx.QueryContext(ctx, `SELECT id, past_gate FROM vap_threads WHERE past_gate IN ('on', 'off')`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]string{}
	for rows.Next() {
		var id, gate string
		if err := rows.Scan(&id, &gate); err != nil {
			return nil, err
		}
		out[id] = gate
	}
	return out, rows.Err()
}
