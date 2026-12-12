package store

import (
	"context"
	"testing"
	"time"
)

// vap-dqju.1: a queued item whose agent waits for its provider's usage is
// passed over, untouched, and the item behind it is claimed; the job's own
// past_gate beats the agent's, and at 100% even a job past the gate waits.
func TestClaimPassesOverAnItemThatWaitsForUsage(t *testing.T) {
	ctx := context.Background()
	t0 := time.Unix(1700000000, 0)
	cases := []struct {
		name       string
		threadGate string
		hold       UsageHold
		held       bool
	}{
		{"over the gate", "inherit", UsageHold{Reason: "claude is over"}, true},
		{"job allowed past the gate", "on", UsageHold{Reason: "claude is over"}, false},
		{"agent allowed past the gate", "inherit", UsageHold{Reason: "claude is over", PastGate: true}, false},
		{"job keeps the gate the agent waives", "off", UsageHold{Reason: "claude is over", PastGate: true}, true},
		{"at the limit even past the gate", "on", UsageHold{Reason: "claude is at 100%", AtLimit: true}, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			st := openTestStore(t)
			if err := st.CreateThread(ctx, Thread{ID: "d-a", Kind: "direct", Contact: "claude", Repo: "o/r", State: "queued", PastGate: c.threadGate}); err != nil {
				t.Fatal(err)
			}
			for i, it := range []struct{ id, agent string }{{"a", "claude"}, {"b", "local"}} {
				if err := st.EnqueueWorkItem(ctx, WorkItem{ID: it.id, SourceKind: "direct", Repo: "o/r", ExternalID: "d-" + it.id, AgentID: it.agent,
					Priority: 1, PayloadJSON: `{"thread_id":"d-` + it.id + `"}`}, t0.Add(time.Duration(i)*time.Second)); err != nil {
					t.Fatal(err)
				}
			}
			holds := UsageHolds{"claude": c.hold}
			w, err := st.QueueWaitForThread(ctx, "d-a", "o/r", "d-a", nil, holds, t0.Add(time.Minute))
			if err != nil {
				t.Fatal(err)
			}
			got, ok, err := st.ClaimNextWorkItemHolding(ctx, "test", nil, holds, time.Hour, t0.Add(time.Minute))
			if err != nil || !ok {
				t.Fatalf("claim: %v %v", ok, err)
			}
			if !c.held {
				if got.ID != "a" || w.Blocker != "" {
					t.Fatalf("claimed %s, wait %+v; want a, unblocked", got.ID, w)
				}
				return
			}
			if got.ID != "b" {
				t.Fatalf("claimed %s; want b, the item behind the held one", got.ID)
			}
			if w.Blocker != "usage" || w.Reason != c.hold.Reason {
				t.Fatalf("wait = %+v; want the usage blocker and its reason", w)
			}
			var state string
			var attempts int
			if err := st.db.QueryRowContext(ctx, `SELECT state, attempts FROM work_items WHERE id = 'a'`).Scan(&state, &attempts); err != nil || state != WorkStateQueued || attempts != 0 {
				t.Fatalf("held item = %s, %d attempts (%v); want queued with no attempt counted", state, attempts, err)
			}
			// Once usage is back under the gate, it is claimed.
			if got, ok, _ := st.ClaimNextWorkItemHolding(ctx, "test", nil, nil, time.Hour, t0.Add(2*time.Minute)); !ok || got.ID != "a" {
				t.Fatalf("after usage reset claimed %v %v; want a", got, ok)
			}
		})
	}
}
