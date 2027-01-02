package store

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

// The state TransitionWorkItem returns is the one stored, and the thread is
// written from the stored item: a waiting message turns a needs-owner end into
// queued for both (vap-96by2).
func TestTransitionReturnsAndWritesTheStoredState(t *testing.T) {
	ctx := context.Background()
	now := time.Now()
	st, err := Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	stamp := now.UTC().Format(time.RFC3339)
	if err := st.CreateThread(ctx, Thread{ID: "d-1", Kind: "direct", Contact: "local", Repo: "org/r", Instruction: "i",
		State: "running", CreatedAt: stamp, UpdatedAt: stamp}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, WorkItem{ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		AgentID: "local", PayloadJSON: `{"thread_id":"d-1"}`}, now); err != nil {
		t.Fatal(err)
	}
	if _, ok, err := st.ClaimNextWorkItemHolding(ctx, "o", nil, nil, time.Hour, now, func(id string) bool { return id == "direct:d-1" }); ok || err != nil {
		t.Fatalf("a skipped item was claimed: ok=%v err=%v", ok, err)
	}
	end := func(want, wantThread string) {
		t.Helper()
		got, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateNeedsOwner, "stopped_early", "env_error", "why", now)
		if err != nil || got != want {
			t.Fatalf("stored %q %v, want %q", got, err, want)
		}
		th, err := st.GetThread(ctx, "d-1")
		if err != nil || th.State != wantThread || th.PRNumber != 3 || th.PRURL != "u3" {
			t.Fatalf("thread %+v %v, want %s", th, err, wantThread)
		}
	}
	if err := st.SetWorkItemPR(ctx, "direct:d-1", 3, "u3", now); err != nil {
		t.Fatal(err)
	}
	end(WorkStateNeedsOwner, WorkStateNeedsOwner)

	if _, ok, err := st.ClaimNextWorkItemHolding(ctx, "o", nil, nil, time.Hour, now); ok || err != nil {
		t.Fatalf("claimed a job that waits for the owner: %v", err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-1", WorkStateRunning, "running", "", "", now); err != nil {
		t.Fatal(err)
	}
	if _, ok, err := st.AddFollowUpForThread(ctx, "d-1", "org/r", "d-1", "more", now); !ok || err != nil {
		t.Fatalf("message not taken: ok=%v err=%v", ok, err)
	}
	end(WorkStateQueued, WorkStateQueued)
}

// Following the owner's pull request leaves the thread and its reason alone.
func TestFollowingAPullRequestKeepsTheThread(t *testing.T) {
	ctx := context.Background()
	now := time.Now()
	st, err := Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.CreateThread(ctx, Thread{ID: "d-1", Kind: "direct", Repo: "org/r", State: "pr", Reason: "kept"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, WorkItem{ID: "w", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		PayloadJSON: `{"thread_id":"d-1"}`}, now); err != nil {
		t.Fatal(err)
	}
	for _, end := range [][3]string{{PhasePRMerged, "", ""}, {PhasePRClosed, "", ""}, {PhasePROpened, ErrKindOwnerPRRed, "abc123"}} {
		if _, err := st.TransitionWorkItem(ctx, "w", WorkStateDone, end[0], end[1], end[2], now); err != nil {
			t.Fatal(err)
		}
		if th, err := st.GetThread(ctx, "d-1"); err != nil || th.State != "pr" || th.Reason != "kept" {
			t.Fatalf("%v: thread %+v %v, want it unchanged", end, th, err)
		}
	}
}
