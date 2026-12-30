package scheduler

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A requeued job's directory is removed before the job is queued again: a
// cleanup after the requeue deleted the next attempt's clone half way
// ("cannot write keep file", vap-iexu). A finished job is still recorded
// before its cleanup.
func TestRequeuedJobIsCleanedUpBeforeItIsQueued(t *testing.T) {
	for _, c := range []struct {
		state, wantAtCleanup string
	}{
		{store.WorkStateQueued, store.WorkStateRunning},
		{store.WorkStateFailed, store.WorkStateFailed},
	} {
		ctx := context.Background()
		st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
		if err != nil {
			t.Fatal(err)
		}
		if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
			EpicID: "ep", AgentID: "local", Priority: 1}, time.Now()); err != nil {
			t.Fatal(err)
		}
		var atCleanup string
		exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: c.state, Phase: "model_unavailable", Cleanup: func(string) {
				items, _ := st.ListWorkItemsByEpic(ctx, "ep")
				atCleanup = items[0].State
			}}
		}}
		sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute}
		if n, err := sched.Tick(ctx, 1); err != nil || n != 1 {
			t.Fatalf("tick = %d, %v", n, err)
		}
		sched.Wait()
		if atCleanup != c.wantAtCleanup {
			t.Errorf("outcome %s: item state at cleanup = %q, want %q", c.state, atCleanup, c.wantAtCleanup)
		}
		st.Close()
	}
}
