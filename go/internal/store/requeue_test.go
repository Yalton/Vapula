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
	if err := st.TransitionWorkItem(ctx, "bead:games/InNetwork:InNetwork-m87y", WorkStateNeedsOwner, "env_blocked", "env_error", "boom", t0.Add(time.Second)); err != nil {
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
