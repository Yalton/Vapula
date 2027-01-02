package store

import (
	"context"
	"database/sql"
	"encoding/json"
)

// UsageHold is why an agent's queued jobs wait for its provider's usage: the
// agent is pinned to a frontier provider whose measured usage is at or over
// the provider's usage lines (vap-dqju.1). The server works these out from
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
	// UnsafeOnly holds only the jobs not safe for the local model
	// (SafeForLocal): a frontier agent such as Nova, every one of whose
	// providers is out of usage, runs the others on its local fallback
	// model (vap-vvgh).
	UnsafeOnly bool
	// MarkedReason is why a job marked as asked for by the owner still waits
	// while the usage is under 100%, or "" when its mark lets it pass: the
	// mark passes only the weekly line (vap-3m4zc).
	MarkedReason string
}

// The marks of a job that the usage lines treat differently, both set in its
// payload when it is submitted.
const (
	// OwnerAskedKey holds why the owner asked for the job.
	OwnerAskedKey = "owner_asked"
	// BasicKey marks a job of a client the settings name as basic work; no
	// usage line holds it.
	BasicKey = "basic"
)

// UsageMark is a job's mark: BasicKey, OwnerAskedKey or "" for background
// work.
func UsageMark(payloadJSON string) string {
	var p map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	if basic, _ := p[BasicKey].(bool); basic {
		return BasicKey
	}
	if OwnerAskedReason(payloadJSON) != "" {
		return OwnerAskedKey
	}
	return ""
}

// OwnerAskedReason is why the owner asked for the job, or "" when it carries
// no such mark.
func OwnerAskedReason(payloadJSON string) string {
	var p map[string]any
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	reason, _ := p[OwnerAskedKey].(string)
	return reason
}

// UsageHolds are the agents that hold their jobs, by agent ID. A nil or
// empty map holds nothing.
type UsageHolds map[string]UsageHold

// reason is why item waits for usage, or "" when it may start.
func (h UsageHolds) reason(item *WorkItem, gates threadGates) string {
	thread := workItemThreadID(item)
	if hold, ok := h[item.AgentID]; ok && hold.UnsafeOnly {
		// past_gate lets a job use a provider past the gate, not run an
		// unsafe job on the local model, so it does not apply here.
		if SafeForLocal(item, gates.large[thread]) {
			return ""
		}
		return hold.markReason(UsageMark(item.PayloadJSON))
	}
	return h.ReasonFor(item.AgentID, gates.gate[thread], UsageMark(item.PayloadJSON))
}

// markReason is why a job with mark waits on this hold, or "".
func (hold UsageHold) markReason(mark string) string {
	switch {
	case hold.AtLimit || mark == "":
		return hold.Reason
	case mark == BasicKey:
		return ""
	}
	return hold.MarkedReason
}

// threadGates is what a usage hold reads about the queued jobs' threads:
// each past_gate set to "on" or "off", and the threads counted as large.
type threadGates struct {
	gate  map[string]string
	large map[string]bool
}

// ReasonFor is why a job on agentID whose thread's past_gate is gate ("on",
// "off" or "" for inherit) and whose mark is mark (UsageMark) waits for
// usage, or "" when it may start.
func (h UsageHolds) ReasonFor(agentID, gate, mark string) string {
	hold, ok := h[agentID]
	if !ok {
		return ""
	}
	past := hold.PastGate
	switch gate {
	case "on":
		past = true
	case "off":
		past = false
	}
	if past && !hold.AtLimit {
		return ""
	}
	return hold.markReason(mark)
}

// UsageHeld is a queued work item its agent holds for usage, with its
// thread's past_gate ("on", "off" or "" for inherit).
type UsageHeld struct {
	Item WorkItem
	Gate string
	Mark string
}

// UsageHeldWorkItems are the queued work items holds keeps waiting, so the
// scheduler can move them to another agent (the owner's 2026-12-12 answer).
func (s *Store) UsageHeldWorkItems(ctx context.Context, holds UsageHolds) ([]UsageHeld, error) {
	if len(holds) == 0 {
		return nil, nil
	}
	tx, err := s.db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		return nil, err
	}
	defer func() { _ = tx.Rollback() }()
	items, err := queuedWorkItemsTx(ctx, tx)
	if err != nil {
		return nil, err
	}
	gates, err := threadGatesTx(ctx, tx, holds)
	if err != nil {
		return nil, err
	}
	var out []UsageHeld
	for i := range items {
		if holds.reason(&items[i], gates) != "" {
			out = append(out, UsageHeld{Item: items[i], Gate: gates.gate[workItemThreadID(&items[i])],
				Mark: UsageMark(items[i].PayloadJSON)})
		}
	}
	return out, nil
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
// that value, and, when a hold is UnsafeOnly, lists the large threads; it
// is read only when some agent holds its jobs.
func threadGatesTx(ctx context.Context, tx *sql.Tx, holds UsageHolds) (threadGates, error) {
	out := threadGates{gate: map[string]string{}, large: map[string]bool{}}
	if len(holds) == 0 {
		return out, nil
	}
	rows, err := tx.QueryContext(ctx, `SELECT id, past_gate FROM vap_threads WHERE past_gate IN ('on', 'off')`)
	if err != nil {
		return out, err
	}
	defer rows.Close()
	for rows.Next() {
		var id, gate string
		if err := rows.Scan(&id, &gate); err != nil {
			return out, err
		}
		out.gate[id] = gate
	}
	if err := rows.Err(); err != nil {
		return out, err
	}
	unsafeOnly := false
	for _, h := range holds {
		unsafeOnly = unsafeOnly || h.UnsafeOnly
	}
	if !unsafeOnly {
		return out, nil
	}
	large, err := tx.QueryContext(ctx, `SELECT thread_id FROM vap_large_jobs`)
	if err != nil {
		return out, err
	}
	defer large.Close()
	for large.Next() {
		var id string
		if err := large.Scan(&id); err != nil {
			return out, err
		}
		out.large[id] = true
	}
	return out, large.Err()
}
