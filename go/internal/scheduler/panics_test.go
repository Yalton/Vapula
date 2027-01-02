package scheduler

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// panicExecutor panics on the job "bad" and finishes any other.
type panicExecutor struct{}

func (panicExecutor) ExecuteWorkItem(_ context.Context, item *store.WorkItem) ExecutionOutcome {
	if item.ID == "bad" {
		var m map[string]int
		m["x"]++
	}
	return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "done"}
}

func (panicExecutor) ResumableWorker(context.Context, *store.WorkItem) (string, bool) {
	return "", false
}
func (panicExecutor) SaveInterrupted(context.Context, *store.WorkItem) string {
	return "work was saved"
}
func (panicExecutor) CleanupJobs([]*store.WorkItem) {}

// vap-l88us: a panic ends its own job with one agent fault; the scheduler and
// the other jobs go on. A panic while the end is reported ends it the same way.
func TestAPanickingJobEndsAloneWithAFault(t *testing.T) {
	for _, tc := range []struct{ name, id, phase string }{
		{"in the executor", "bad", PhaseJobPanicked},
		{"while reporting its end", "good", "verify_failed"}, // the job's own end is kept
		{"after the scheduler changed the end", "away", "model_unavailable_exhausted"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
			if err != nil {
				t.Fatal(err)
			}
			defer st.Close()
			if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: tc.id, SourceKind: "bead", ExternalID: tc.id, Repo: "o/r", AgentID: "local"}, time.Now()); err != nil {
				t.Fatal(err)
			}
			if err := st.CreateThread(ctx, store.Thread{ID: store.BeadThreadID(tc.id), Kind: "bead", Repo: "o/r", State: "running"}); err != nil {
				t.Fatal(err)
			}
			var exec WorkExecutor = panicExecutor{}
			var faults []AgentFault
			sched := &Scheduler{OwnerID: "vapulad", Store: st, Executor: exec, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute}
			sched.FileAgentFault = func(_ context.Context, f AgentFault) error {
				faults = append(faults, f)
				return nil
			}
			if tc.id != "bad" { // a job that ends needs_owner, whose report panics
				sched.Executor = needsOwnerExecutor{}
				if tc.id == "away" {
					sched.Executor, sched.MaxInfraRequeues = modelGoneExecutor{}, 1
				}
				sched.FileAgentFault = func(_ context.Context, f AgentFault) error {
					if f.Phase != PhaseJobPanicked {
						panic("pager")
					}
					faults = append(faults, f)
					return nil
				}
			}
			if n, err := sched.Tick(ctx, 1); n != 1 || err != nil {
				t.Fatalf("tick = %d, %v", n, err)
			}
			sched.wg.Wait()
			items, err := st.ListWorkItemsByEpic(ctx, "")
			if err != nil || len(items) != 1 {
				t.Fatalf("items = %d, %v", len(items), err)
			}
			got := items[0]
			if got.State != store.WorkStateNeedsOwner || got.Phase != tc.phase {
				t.Fatalf("item = %s/%s, want needs_owner/%s", got.State, got.Phase, tc.phase)
			}
			if tc.id == "bad" && (len(faults) != 1 || faults[0].Phase != PhaseJobPanicked || !strings.Contains(faults[0].Detail, "panicExecutor") || !strings.Contains(faults[0].Detail, "work was saved")) {
				t.Errorf("faults = %+v, want one naming where it panicked", faults)
			}
			if th, err := st.GetThread(ctx, store.BeadThreadID(tc.id)); tc.id == "away" && (err != nil || th.State != store.WorkStateNeedsOwner) {
				t.Errorf("thread = %+v, %v; want it to say needs_owner", th, err)
			}
			if tc.id != "bad" && (len(faults) != 1 || !strings.Contains(faults[0].Detail, "pager")) {
				t.Errorf("faults = %+v, want one for the crash", faults)
			}
			if sched.ActiveCount() != 0 {
				t.Errorf("active = %d, want the slot free", sched.ActiveCount())
			}
		})
	}
}

type needsOwnerExecutor struct{}

func (needsOwnerExecutor) ExecuteWorkItem(context.Context, *store.WorkItem) ExecutionOutcome {
	return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "verify_failed"}
}

// modelGoneExecutor ends its job queued for a model server that is away.
type modelGoneExecutor struct{}

func (modelGoneExecutor) ExecuteWorkItem(context.Context, *store.WorkItem) ExecutionOutcome {
	return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable"}
}
