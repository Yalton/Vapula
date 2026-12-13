package store

import (
	"context"
	"testing"
	"time"
)

// A size:l bead, a large job, or a bead that moved up its ladder is not safe
// for the local model; other jobs are (vap-vvgh).
func TestSafeForLocal(t *testing.T) {
	for name, tc := range map[string]struct {
		agent, payload string
		large, want    bool
	}{
		"plain bead":          {"nova", `{"labels":["fleet"]}`, false, true},
		"size:l bead":         {"nova", `{"labels":["fleet","size:l"]}`, false, false},
		"large job":           {"nova", `{"thread_id":"d-1"}`, true, false},
		"flagged large":       {"nova", `{"large":true}`, false, false},
		"bottom of ladder":    {"local", `{"ladder":["local","nova"]}`, false, true},
		"stepped up a ladder": {"nova", `{"ladder":["local","nova"]}`, false, false},
		"held PR's review":    {"nova", `{"frontier_review":"review it"}`, false, false},
	} {
		item := WorkItem{AgentID: tc.agent, PayloadJSON: tc.payload}
		if got := SafeForLocal(&item, tc.large); got != tc.want {
			t.Errorf("%s: SafeForLocal = %v, want %v", name, got, tc.want)
		}
	}
}

// An UnsafeOnly hold keeps waiting only the jobs not safe for the local
// model: a frontier agent with every provider out still runs the rest on
// its local fallback.
func TestAnUnsafeOnlyHoldWaitsOnlyForUnsafeJobs(t *testing.T) {
	ctx := context.Background()
	t0 := time.Unix(1700000000, 0)
	st := openTestStore(t)
	for i, it := range []struct{ id, payload string }{
		{"big", `{"thread_id":"d-big"}`},
		{"sizel", `{"thread_id":"d-sizel","labels":["size:l"]}`},
		{"easy", `{"thread_id":"d-easy"}`},
	} {
		if err := st.EnqueueWorkItem(ctx, WorkItem{ID: it.id, SourceKind: "direct", Repo: "o/r", ExternalID: "d-" + it.id, AgentID: "nova",
			Priority: 1, PayloadJSON: it.payload}, t0.Add(time.Duration(i)*time.Second)); err != nil {
			t.Fatal(err)
		}
	}
	if err := st.RecordLargeJob(ctx, "d-big", t0); err != nil {
		t.Fatal(err)
	}
	holds := UsageHolds{"nova": {Reason: "every frontier provider is out", UnsafeOnly: true}}
	got, ok, err := st.ClaimNextWorkItemHolding(ctx, "test", nil, holds, time.Hour, t0.Add(time.Minute))
	if err != nil || !ok || got.ID != "easy" {
		t.Fatalf("claimed %+v %v %v; want easy, past the unsafe ones", got, ok, err)
	}
	if _, ok, _ := st.ClaimNextWorkItemHolding(ctx, "test", nil, holds, time.Hour, t0.Add(time.Minute)); ok {
		t.Fatal("an unsafe job was claimed")
	}
	// past_gate lets a job past the usage gate, not onto the local model.
	gated := UsageHolds{"nova": {Reason: "every frontier provider is out", UnsafeOnly: true, PastGate: true}}
	if _, ok, _ := st.ClaimNextWorkItemHolding(ctx, "test", nil, gated, time.Hour, t0.Add(time.Minute)); ok {
		t.Fatal("past_gate let an unsafe job onto the local model")
	}
	if large, _ := st.IsLargeJob(ctx, "d-big"); !large {
		t.Fatal("IsLargeJob(d-big) = false")
	}
}
