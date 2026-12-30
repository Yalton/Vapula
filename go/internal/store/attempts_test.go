package store

import (
	"context"
	"testing"
	"time"
)

// The job's shown state follows its latest attempt, so starting an attempt,
// moving its stage and finishing it each move the thread's updated_at
// (vap-j29d).
func TestAttemptChangesMoveTheThreadsUpdatedAt(t *testing.T) {
	st := openTestStore(t)
	ctx := context.Background()
	t0 := time.Date(2026, 12, 13, 4, 0, 0, 0, time.UTC)
	if err := st.CreateThread(ctx, Thread{ID: "d-1", Kind: "direct", State: "running",
		CreatedAt: t0.Format(time.RFC3339), UpdatedAt: t0.Format(time.RFC3339)}); err != nil {
		t.Fatal(err)
	}
	updated := func() string {
		th, err := st.GetThread(ctx, "d-1")
		if err != nil {
			t.Fatal(err)
		}
		return th.UpdatedAt
	}
	id, err := st.StartAttempt(ctx, Attempt{ThreadID: "d-1"}, t0.Add(time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	if got := updated(); got != t0.Add(time.Minute).Format(time.RFC3339) {
		t.Fatalf("after start: %s", got)
	}
	before := updated()
	if err := st.SetAttemptStage(ctx, id, "launched", "make test"); err != nil {
		t.Fatal(err)
	}
	afterStage := updated()
	if afterStage <= before {
		t.Fatalf("stage did not move updated_at: %s then %s", before, afterStage)
	}
	finish := time.Now().Add(time.Hour)
	if err := st.FinishAttempt(ctx, id, AttemptEnd{Status: "failed", Detail: "verify failed"}, finish); err != nil {
		t.Fatal(err)
	}
	if got := updated(); got != finish.UTC().Format(time.RFC3339) {
		t.Fatalf("after finish: %s", got)
	}
	// updated_at never goes back.
	if err := st.FinishAttempt(ctx, id, AttemptEnd{Status: "done"}, t0); err != nil {
		t.Fatal(err)
	}
	if got := updated(); got != finish.UTC().Format(time.RFC3339) {
		t.Fatalf("went back: %s", got)
	}
}
