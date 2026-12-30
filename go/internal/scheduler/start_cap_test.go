package scheduler

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// startCapJob is one job on a scheduler whose executor ends every run as end
// says, ticked until nothing is left to claim or 40 times.
func startCapJob(t *testing.T, item store.WorkItem, end func(*store.WorkItem) ExecutionOutcome) (*Scheduler, *store.Store, *stubWorkExecutor) {
	t.Helper()
	st := openTestStore(t)
	item.EpicID = "cap"
	if err := st.EnqueueWorkItem(context.Background(), item, time.Now()); err != nil {
		t.Fatal(err)
	}
	exec := &stubWorkExecutor{fn: end}
	sched := &Scheduler{OwnerID: "vapulad", Store: st, Executor: exec, Beads: &notingBeads{},
		AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute}
	return sched, st, exec
}

func tickFor(t *testing.T, s *Scheduler, n int) {
	t.Helper()
	for range n {
		if _, err := s.Tick(context.Background(), 1); err != nil {
			t.Fatal(err)
		}
		s.Wait()
	}
}

func capItem(t *testing.T, st *store.Store) store.WorkItem {
	t.Helper()
	items, err := st.ListWorkItemsByEpic(context.Background(), "cap")
	if err != nil || len(items) != 1 {
		t.Fatalf("items = %+v, %v", items, err)
	}
	return items[0]
}

func wantCapped(t *testing.T, st *store.Store, exec *stubWorkExecutor, starts int) {
	t.Helper()
	if len(exec.started) != starts {
		t.Fatalf("the job was started %d times, want %d", len(exec.started), starts)
	}
	got := capItem(t, st)
	if got.State != store.WorkStateNeedsOwner || got.Phase != PhaseStartCap || !strings.Contains(got.ErrorDetail, "started") {
		t.Fatalf("item = %q %q %q, want needs_owner %s with a plain reason", got.State, got.Phase, got.ErrorDetail, PhaseStartCap)
	}
}

// A provider failure moves the job to the local model and a local failure
// climbs the ladder back: the round ends at the cap.
func TestAJobCannotGoRoundBetweenAProviderAndTheLocalModel(t *testing.T) {
	sched, st, exec := startCapJob(t, store.WorkItem{ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		AgentID: "local", PayloadJSON: `{"database":"vap","ladder":["local","claude"]}`},
		func(i *store.WorkItem) ExecutionOutcome {
			if i.AgentID == "claude" {
				return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseProviderFailed,
					ErrorKind: string(harnesses.OutcomeSignInFailed), Provider: "claude"}
			}
			return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "worker_failed", ErrorKind: string(harnesses.OutcomeFailed)}
		})
	var filed []AgentFault
	sched.NextAgent = func(string, bool) string { return "local" }
	sched.FileAgentFault = func(_ context.Context, f AgentFault) error { filed = append(filed, f); return nil }
	tickFor(t, sched, 40)

	wantCapped(t, st, exec, config.DefaultLimits().MaxStarts)
	if len(filed) != 1 || filed[0].Phase != PhaseStartCap {
		t.Fatalf("faults filed for an agent = %+v, want one for %s", filed, PhaseStartCap)
	}
}

// A held pull request whose review no provider finishes is queued again by
// ReviewHeldPRs: the reviews stop at the cap, and so does the job.
func TestAHeldReviewCannotBeQueuedForEver(t *testing.T) {
	ctx := context.Background()
	sched, st, exec := startCapJob(t, store.WorkItem{ID: "direct:d-held", SourceKind: "direct", ExternalID: "d-held", Repo: "org/r",
		AgentID: "frontier", PayloadJSON: `{"thread_id":"d-held"}`},
		func(*store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseProviderFailed,
				ErrorKind: string(harnesses.OutcomeModelUnavailable), Provider: "codex"}
		})
	sched.NextAgent = func(agent string, _ bool) string { return agent }
	sched.HeldReviewAgent = func() string { return "frontier" }
	now := time.Now()
	if _, err := st.TransitionWorkItem(ctx, "direct:d-held", store.WorkStateDone, store.PhasePROpened, store.ErrorKindHeldForReview, "held", now); err != nil {
		t.Fatal(err)
	}
	if err := st.SetWorkItemPR(ctx, "direct:d-held", 7, "http://forge/pulls/7", now); err != nil {
		t.Fatal(err)
	}
	for range 40 {
		if _, err := sched.ReviewHeldPRs(ctx); err != nil {
			t.Fatal(err)
		}
		tickFor(t, sched, 1)
	}
	wantCapped(t, st, exec, config.DefaultLimits().MaxStarts)
}

// A run lost to a restart is queued again and counts as a start.
func TestRestartRequeuesCountAsStarts(t *testing.T) {
	ctx := context.Background()
	sched, st, exec := startCapJob(t, store.WorkItem{ID: "direct:d-restart", SourceKind: "direct", ExternalID: "d-restart", Repo: "org/r", AgentID: "local"},
		func(*store.WorkItem) ExecutionOutcome { return ExecutionOutcome{FinalState: store.WorkStateDone} })
	for range config.DefaultLimits().MaxStarts {
		if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", sched.AgentSlots, time.Minute, time.Now()); err != nil || !ok {
			t.Fatalf("claim = %v, %v", ok, err)
		}
		if _, err := st.ReconcileInterruptedWorkItems(ctx, "vapulad", time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	tickFor(t, sched, 1)
	wantCapped(t, st, exec, 0)
}

// A run that ended waiting for a provider to come back does not count.
func TestAWaitForUsageIsNotAStart(t *testing.T) {
	sched, st, exec := startCapJob(t, store.WorkItem{ID: "direct:d-wait", SourceKind: "direct", ExternalID: "d-wait", Repo: "org/r", AgentID: "claude"},
		func(*store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseUsageLimit, ErrorKind: string(harnesses.OutcomeUsageLimit), Provider: "claude"}
		})
	sched.NextAgent = func(string, bool) string { return "" }
	sched.WaitsForProviders = func(string) bool { return true }
	tickFor(t, sched, 25)

	if len(exec.started) != 25 {
		t.Fatalf("the waiting job was started %d times, want 25: a wait was counted", len(exec.started))
	}
	if got := capItem(t, st); got.State != store.WorkStateQueued {
		t.Fatalf("item = %q %q, want it still waiting", got.State, got.Phase)
	}
}

// A person's retry gives a capped job its starts again.
func TestARetryStartsTheCountAgain(t *testing.T) {
	ctx := context.Background()
	sched, st, exec := startCapJob(t, store.WorkItem{ID: "direct:d-retry", SourceKind: "direct", ExternalID: "d-retry", Repo: "org/r",
		AgentID: "local", PayloadJSON: `{"thread_id":"d-retry"}`},
		func(*store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "requeued"}
		})
	sched.MaxStarts = 3
	tickFor(t, sched, 8)
	wantCapped(t, st, exec, 3)

	if ok, err := st.RequeueWorkItemForThread(ctx, "d-retry", "org/r", "d-retry", time.Now()); err != nil || !ok {
		t.Fatalf("retry = %v, %v", ok, err)
	}
	tickFor(t, sched, 8)
	wantCapped(t, st, exec, 6)
}
