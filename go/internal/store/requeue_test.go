package store

import (
	"context"
	"testing"
	"time"
)

func TestRequeueWorkItemForThread(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)

	if err := st.EnqueueWorkItem(ctx, WorkItem{
		ID:          "bead:games/InNetwork:InNetwork-m87y",
		SourceKind:  "bead",
		Repo:        "games/InNetwork",
		ExternalID:  "InNetwork-m87y",
		AgentID:     "local",
		Priority:    1,
		PayloadJSON: `{"title":"Replace async void"}`,
	}, t0); err != nil {
		t.Fatalf("EnqueueWorkItem: %v", err)
	}
	if _, err := st.TransitionWorkItem(ctx, "bead:games/InNetwork:InNetwork-m87y", WorkStateNeedsOwner, "env_blocked", "env_error", "boom", t0.Add(time.Second)); err != nil {
		t.Fatalf("TransitionWorkItem: %v", err)
	}

	requeued, err := st.RequeueWorkItemForThread(ctx, "bead-innetwork-m87y", "games/InNetwork", "InNetwork-m87y", t0.Add(2*time.Second))
	if err != nil {
		t.Fatalf("RequeueWorkItemForThread: %v", err)
	}
	if !requeued {
		t.Fatalf("expected requeued=true")
	}

	got, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, t0.Add(3*time.Second))
	if err != nil || !ok || got.ExternalID != "InNetwork-m87y" {
		t.Fatalf("ClaimNextWorkItem after requeue = (%+v, %v, %v)", got, ok, err)
	}
}

func TestReconcileInterruptedWorkItems(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)

	_ = st.EnqueueWorkItem(ctx, WorkItem{
		ID: "bead:games/InNetwork:InNetwork-y712", SourceKind: "bead", Repo: "games/InNetwork",
		ExternalID: "InNetwork-y712", AgentID: "local", Priority: 1, LockKeys: []string{"repo:games/InNetwork"},
	}, t0)
	if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, 5*time.Minute, t0); err != nil || !ok {
		t.Fatalf("claim: ok=%v err=%v", ok, err)
	}
	_, _ = st.TransitionWorkItem(ctx, "bead:games/InNetwork:InNetwork-y712", WorkStateRunning, "running", "", "", t0.Add(time.Second))

	n, err := st.ReconcileInterruptedWorkItems(ctx, "vapulad", t0.Add(2*time.Second))
	if err != nil || n != 1 {
		t.Fatalf("ReconcileInterruptedWorkItems = (%d, %v), want (1, nil)", n, err)
	}
	got, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, 5*time.Minute, t0.Add(3*time.Second))
	if err != nil || !ok || got.ExternalID != "InNetwork-y712" {
		t.Fatalf("expected immediate reclaim after reconcile, got (%+v, %v, %v)", got, ok, err)
	}
}

func TestReassignWorkItemAndThreadHandoff(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)

	_ = st.CreateThread(ctx, Thread{
		ID: "bead-innetwork-boc6", Kind: "ticket", Contact: "local",
		Repo: "games/InNetwork", Title: "InNetwork-boc6: Fix async void", State: "failed",
	})
	_ = st.EnqueueWorkItem(ctx, WorkItem{
		ID: "bead:games/InNetwork:InNetwork-boc6", SourceKind: "bead", Repo: "games/InNetwork",
		ExternalID: "InNetwork-boc6", AgentID: "local", Priority: 1,
	}, t0)
	_, _ = st.TransitionWorkItem(ctx, "bead:games/InNetwork:InNetwork-boc6", WorkStateFailed, "ci_failed", "ci_failed", "red", t0.Add(time.Second))

	ok, err := st.ReassignWorkItemForThread(ctx, "bead-innetwork-boc6", "games/InNetwork", "InNetwork-boc6", "claude", t0.Add(2*time.Second))
	if err != nil || !ok {
		t.Fatalf("ReassignWorkItemForThread = (%v, %v), want (true, nil)", ok, err)
	}
	if err := st.ReassignThread(ctx, "bead-innetwork-boc6", "claude", "queued", ""); err != nil {
		t.Fatalf("ReassignThread: %v", err)
	}
	th, err := st.GetThread(ctx, "bead-innetwork-boc6")
	if err != nil || th == nil || th.Contact != "claude" || th.State != "queued" {
		t.Fatalf("unexpected thread after handoff: %+v err=%v", th, err)
	}
	got, claimed, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"claude": 4}, time.Minute, t0.Add(3*time.Second))
	if err != nil || !claimed || got.AgentID != "claude" {
		t.Fatalf("expected claude claim after handoff, got (%+v, %v, %v)", got, claimed, err)
	}
}

// Items whose workers are reattached after a restart keep running, with
// their locks; the rest go back to the queue.
func TestReconcileKeepsReattachedItems(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)
	for _, id := range []string{"a", "b"} {
		_ = st.EnqueueWorkItem(ctx, WorkItem{ID: id, SourceKind: "bead", Repo: "o/" + id, ExternalID: id, AgentID: "local", LockKeys: []string{"repo:o/" + id}}, t0)
		if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 2}, 5*time.Minute, t0); err != nil || !ok {
			t.Fatalf("claim %s: ok=%v err=%v", id, ok, err)
		}
		_, _ = st.TransitionWorkItem(ctx, id, WorkStateRunning, "running", "", "", t0)
	}
	items, err := st.ListInterruptedWorkItems(ctx, "vapulad")
	if err != nil || len(items) != 2 {
		t.Fatalf("ListInterruptedWorkItems = %d items, %v", len(items), err)
	}
	if n, err := st.ReconcileInterruptedWorkItems(ctx, "vapulad", t0.Add(time.Second), "a"); err != nil || n != 1 {
		t.Fatalf("reconcile = %d, %v; want 1", n, err)
	}
	items, _ = st.ListInterruptedWorkItems(ctx, "vapulad")
	if len(items) != 1 || items[0].ID != "a" {
		t.Fatalf("still running = %+v, want only a", items)
	}
	if err := st.HeartbeatWorkItem(ctx, "a", "vapulad", 5*time.Minute, t0.Add(2*time.Second)); err != nil {
		t.Fatalf("heartbeat on kept item: %v", err)
	}
}
