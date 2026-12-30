package store

import (
	"context"
	"testing"
	"time"
)

// A job that ends blocked is terminal like done: it releases its locks so
// other jobs needing them can run (CIT-215).
func TestBlockedWorkItemReleasesItsLocks(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)

	for _, id := range []string{"a", "b"} {
		if err := st.EnqueueWorkItem(ctx, WorkItem{ID: id, SourceKind: "direct", Repo: "o/r", ExternalID: id, AgentID: "local", LockKeys: []string{"repo:o/r"}}, t0); err != nil {
			t.Fatalf("EnqueueWorkItem %s: %v", id, err)
		}
	}
	if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 2}, 5*time.Minute, t0); err != nil || !ok {
		t.Fatalf("claim a: ok=%v err=%v", ok, err)
	}
	// b waits for a's lock; once a ends blocked, b claims.
	if _, ok, _ := st.ClaimNextWorkItem(ctx, "other", map[string]int{"local": 2}, 5*time.Minute, t0); ok {
		t.Fatal("b claimed while a holds the repo lock")
	}
	if _, err := st.TransitionWorkItem(ctx, "a", WorkStateBlocked, "no_change_needed", "", "No change made.", t0.Add(time.Second)); err != nil {
		t.Fatalf("TransitionWorkItem: %v", err)
	}
	got, ok, err := st.ClaimNextWorkItem(ctx, "other", map[string]int{"local": 2}, 5*time.Minute, t0.Add(2*time.Second))
	if err != nil || !ok || got.ID != "b" {
		t.Fatalf("claim after a ended blocked = (%+v, %v, %v), want b", got, ok, err)
	}
}

// An owner's message requeues a blocked item (CIT-215): RequeueWorkItemForThread
// and ReassignWorkItemForThread both treat blocked as parked, not finished.
func TestBlockedWorkItemIsRequeuedAndReassigned(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)

	if err := st.EnqueueWorkItem(ctx, WorkItem{
		ID: "direct:d-blocked", SourceKind: "direct", Repo: "org/a", ExternalID: "d-blocked", AgentID: "local",
		PayloadJSON: `{"thread_id":"d-blocked"}`,
	}, t0); err != nil {
		t.Fatal(err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-blocked", WorkStateBlocked, "no_change_needed", "", "No change made.", t0.Add(time.Second)); err != nil {
		t.Fatal(err)
	}

	requeued, err := st.RequeueWorkItemForThread(ctx, "d-blocked", "org/a", "d-blocked", t0.Add(2*time.Second))
	if err != nil || !requeued {
		t.Fatalf("RequeueWorkItemForThread = (%v, %v), want (true, nil)", requeued, err)
	}
	got, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, t0.Add(3*time.Second))
	if err != nil || !ok || got.ID != "direct:d-blocked" {
		t.Fatalf("claim after requeue = (%+v, %v, %v)", got, ok, err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-blocked", WorkStateBlocked, "no_change_needed", "", "No change made.", t0.Add(4*time.Second)); err != nil {
		t.Fatal(err)
	}

	ok, err = st.ReassignWorkItemForThread(ctx, "d-blocked", "org/a", "d-blocked", "claude", t0.Add(5*time.Second))
	if err != nil || !ok {
		t.Fatalf("ReassignWorkItemForThread = (%v, %v), want (true, nil)", ok, err)
	}
	got2, claimed, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 4}, time.Minute, t0.Add(6*time.Second))
	if err != nil || !claimed || got2.AgentID != "claude" {
		t.Fatalf("claim after reassign = (%+v, %v, %v), want claude", got2, claimed, err)
	}
}