package scheduler

import (
	"context"
	"errors"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

type fakeBeadsSource struct {
	mu       sync.Mutex
	ready    map[string][]adapters.SourceBead
	errFor   map[string]error
	claimed  []string
	closed   []string
	released []string
	claimErr error
}

func (f *fakeBeadsSource) ListReady(_ context.Context, db string) ([]adapters.SourceBead, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.errFor[db]; err != nil {
		return nil, err
	}
	return f.ready[db], nil
}

func (f *fakeBeadsSource) Claim(_ context.Context, _, id, _ string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.claimErr != nil {
		return f.claimErr
	}
	f.claimed = append(f.claimed, id)
	return nil
}

func (f *fakeBeadsSource) Release(_ context.Context, _, id string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.released = append(f.released, id)
	return nil
}

func (f *fakeBeadsSource) Close(_ context.Context, _, id, _ string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.closed = append(f.closed, id)
	return nil
}

func (f *fakeBeadsSource) ReclaimExpired(_ context.Context, _ string, _ time.Duration) error {
	return nil
}

type stubWorkExecutor struct {
	mu      sync.Mutex
	started []string
	fn      func(item *store.WorkItem) ExecutionOutcome
}

func (s *stubWorkExecutor) ExecuteWorkItem(_ context.Context, item *store.WorkItem) ExecutionOutcome {
	s.mu.Lock()
	s.started = append(s.started, item.ExternalID)
	s.mu.Unlock()
	return s.fn(item)
}

func TestOneFailingRepoNeverBlocksOthersAndClaimOnlyWhenSlotAndLockFree(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "sched.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	fb := &fakeBeadsSource{
		errFor: map[string]error{"broken_db": errors.New("connection refused")},
		ready: map[string][]adapters.SourceBead{
			"sample_db": {
				{ID: "h-1", Title: "Register tables", Description: "Files: .arch/registry.yaml", Priority: 2, Labels: []string{"agent:local"}},
				{ID: "h-2", Title: "Register env", Description: "Files: .arch/registry.yaml", Priority: 2, Labels: []string{"agent:local"}},
			},
		},
	}

	w := intake.Watcher{Beads: fb, Store: st}
	rep := w.PollOnce(ctx, []intake.EnrolledRepo{
		{Repo: "org/broken", Database: "broken_db"},
		{Repo: "org/sample", Database: "sample_db", DefaultAgent: "local"},
		{Repo: "org/archived", Database: "arch_db", Archived: true},
	})
	if rep.Enqueued != 2 || rep.RepoErrors["org/broken"] == nil {
		t.Fatalf("unexpected PollReport: %+v", rep)
	}
	// Intake MUST NOT claim any source beads before slot+lock reservation.
	if len(fb.claimed) != 0 {
		t.Fatalf("intake claimed beads prematurely: %v", fb.claimed)
	}

	releaseH1 := make(chan struct{})
	exec := &stubWorkExecutor{fn: func(item *store.WorkItem) ExecutionOutcome {
		if item.ExternalID == "h-1" {
			<-releaseH1
			// Simulate h-1 getting parked/failed: MUST release .arch/registry.yaml lock for h-2!
			return ExecutionOutcome{FinalState: store.WorkStateHeld, Phase: "held"}
		}
		return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged", PRNumber: 42}
	}}

	sched := &Scheduler{
		OwnerID:    "vapulad-1",
		Store:      st,
		Beads:      fb,
		Executor:   exec,
		AgentSlots: map[string]int{"local": 2},
		LeaseTTL:   time.Minute,
	}

	// First tick claims ONLY h-1 because h-2 shares .arch/registry.yaml.
	n1, err := sched.Tick(ctx, 4)
	if err != nil || n1 != 1 {
		close(releaseH1)
		t.Fatalf("tick 1 = (%d, %v), want 1", n1, err)
	}
	close(releaseH1)
	sched.Wait()

	// Second tick immediately picks up h-2 because holding h-1 freed its lock!
	n2, err := sched.Tick(ctx, 4)
	if err != nil || n2 != 1 {
		t.Fatalf("tick 2 = (%d, %v), want 1", n2, err)
	}
	sched.Wait()

	if len(fb.released) != 1 || fb.released[0] != "h-1" {
		t.Fatalf("released = %v, want [h-1]", fb.released)
	}
	if len(fb.closed) != 1 || fb.closed[0] != "h-2" {
		t.Fatalf("closed = %v, want [h-2]", fb.closed)
	}
}

func TestSchedulerStopsRetryingAfterMaxLaunchFailures(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{
		ID: "b-launch", SourceKind: "bead", ExternalID: "b-launch", Repo: "org/r", EpicID: "ep-launch", AgentID: "local", Priority: 1,
	}, time.Now()); err != nil {
		t.Fatalf("enqueue: %v", err)
	}
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		return ExecutionOutcome{
			FinalState:  store.WorkStateQueued,
			Phase:       "launch_failed",
			ErrorKind:   "startup_env_error",
			ErrorDetail: "opencode initialize timed out (container: status=exited exit=1)",
		}
	}}
	sched := &Scheduler{
		OwnerID:           "vapulad-1",
		Store:             st,
		Executor:          exec,
		AgentSlots:        map[string]int{"local": 1},
		LeaseTTL:          time.Minute,
		MaxLaunchFailures: 3,
	}
	for i := 1; i <= 3; i++ {
		n, err := sched.Tick(ctx, 1)
		if err != nil || n != 1 {
			t.Fatalf("tick %d = (%d, %v), want 1", i, n, err)
		}
		sched.Wait()
	}
	// 4th tick must NOT re-claim because 3 consecutive launch failures transitioned it to needs_owner.
	n4, err := sched.Tick(ctx, 1)
	if err != nil || n4 != 0 {
		t.Fatalf("tick 4 = (%d, %v), want 0 (stopped retrying)", n4, err)
	}
	items, err := st.ListWorkItemsByEpic(ctx, "ep-launch")
	if err != nil || len(items) != 1 || items[0].State != store.WorkStateNeedsOwner || items[0].Phase != "launch_failed_exhausted" {
		t.Fatalf("final items = (%+v, %v), want needs_owner / launch_failed_exhausted", items, err)
	}
}

func TestSchedulerStopsRequeuingWhenModelStaysDown(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{
		ID: "b-model", SourceKind: "bead", ExternalID: "b-model", Repo: "org/r", EpicID: "ep-model", AgentID: "local", Priority: 1,
	}, time.Now()); err != nil {
		t.Fatalf("enqueue: %v", err)
	}
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		return ExecutionOutcome{
			FinalState:  store.WorkStateQueued,
			Phase:       "model_unavailable",
			ErrorKind:   "model_unavailable",
			ErrorDetail: "model server unavailable: model server kept failing for 20m0s",
		}
	}}
	sched := &Scheduler{
		OwnerID:           "vapulad-1",
		Store:             st,
		Executor:          exec,
		AgentSlots:        map[string]int{"local": 1},
		LeaseTTL:          time.Minute,
		MaxLaunchFailures: 3,
	}
	for i := 1; i <= 3; i++ {
		n, err := sched.Tick(ctx, 1)
		if err != nil || n != 1 {
			t.Fatalf("tick %d = (%d, %v), want 1", i, n, err)
		}
		sched.Wait()
	}
	// 4th tick must NOT re-claim because 3 model-unavailable requeues transitioned it to needs_owner.
	n4, err := sched.Tick(ctx, 1)
	if err != nil || n4 != 0 {
		t.Fatalf("tick 4 = (%d, %v), want 0 (stopped retrying)", n4, err)
	}
	items, err := st.ListWorkItemsByEpic(ctx, "ep-model")
	if err != nil || len(items) != 1 || items[0].State != store.WorkStateNeedsOwner || items[0].Phase != "model_unavailable_exhausted" {
		t.Fatalf("final items = (%+v, %v), want needs_owner / model_unavailable_exhausted", items, err)
	}
}

// Requeues for other reasons (a vapulad restart) must not use up the
// model-unavailable allowance.
func TestModelRequeueCapIgnoresOtherAttempts(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{
		ID: "b-mix", SourceKind: "bead", ExternalID: "b-mix", Repo: "org/r", EpicID: "ep-mix", AgentID: "local", Priority: 1,
	}, time.Now()); err != nil {
		t.Fatalf("enqueue: %v", err)
	}
	calls := 0
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		calls++
		if calls <= 3 {
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "restart_requeue"}
		}
		return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable", ErrorKind: "model_unavailable"}
	}}
	sched := &Scheduler{OwnerID: "vapulad-1", Store: st, Executor: exec, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute}
	for i := 0; i < 4; i++ {
		if n, err := sched.Tick(ctx, 1); err != nil || n != 1 {
			t.Fatalf("tick %d = (%d, %v)", i, n, err)
		}
		sched.Wait()
	}
	items, _ := st.ListWorkItemsByEpic(ctx, "ep-mix")
	if len(items) != 1 || items[0].State != store.WorkStateQueued || items[0].Phase != "model_unavailable" {
		t.Fatalf("item = %+v, want still queued after its first model_unavailable", items)
	}
}

// vap-dqju.1: a tick does not start a job whose agent waits for its
// provider's usage; it starts once the hold is gone.
func TestTickDoesNotStartAJobThatWaitsForUsage(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-u", SourceKind: "direct", ExternalID: "d-u", Repo: "org/r", AgentID: "claude", Priority: 1,
		PayloadJSON: `{"thread_id":"d-u"}`}, time.Now()); err != nil {
		t.Fatalf("enqueue: %v", err)
	}
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged"}
	}}
	holds := store.UsageHolds{"claude": {Reason: "claude is over"}}
	sched := &Scheduler{OwnerID: "vapulad-1", Store: st, Executor: exec, LeaseTTL: time.Minute,
		UsageHolds: func() store.UsageHolds { return holds }}
	if n, err := sched.Tick(ctx, 4); err != nil || n != 0 {
		t.Fatalf("tick while over the gate = (%d, %v), want 0", n, err)
	}
	holds = nil
	if n, err := sched.Tick(ctx, 4); err != nil || n != 1 {
		t.Fatalf("tick after the reset = (%d, %v), want 1", n, err)
	}
	sched.Wait()
}
