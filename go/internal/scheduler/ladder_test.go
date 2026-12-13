package scheduler

import (
	"context"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// labellingBeads records labels and notes as well.
type labellingBeads struct {
	fakeBeadsSource
	lmu    sync.Mutex
	labels []string
	notes  []string
}

func (f *labellingBeads) AddLabel(_ context.Context, _, id, label string) error {
	f.lmu.Lock()
	defer f.lmu.Unlock()
	f.labels = append(f.labels, id+"="+label)
	return nil
}

func (f *labellingBeads) Note(_ context.Context, _, id, note string) error {
	f.lmu.Lock()
	defer f.lmu.Unlock()
	f.notes = append(f.notes, id+": "+note)
	return nil
}

// ladderRun enqueues bead b-1 on agent local with payload, fails its job with
// fail every time, and returns the item after each of rounds ticks. Between
// ticks it enqueues the bead again, as each intake poll does.
func ladderRun(t *testing.T, payload string, fail ExecutionOutcome, rounds int) ([]store.WorkItem, *labellingBeads, []string) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	item := store.WorkItem{ID: "bead:org/r:b-1", SourceKind: "bead", ExternalID: "b-1", Repo: "org/r",
		EpicID: "ep-l", AgentID: "local", PayloadJSON: payload}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	beads := &labellingBeads{}
	var agents []string
	exec := &stubWorkExecutor{fn: func(it *store.WorkItem) ExecutionOutcome {
		agents = append(agents, it.AgentID)
		return fail
	}}
	sched := &Scheduler{OwnerID: "v", Store: st, Beads: beads, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute}
	var seen []store.WorkItem
	for i := 0; i < rounds; i++ {
		if _, err := sched.Tick(ctx, 1); err != nil {
			t.Fatal(err)
		}
		sched.Wait()
		_ = st.EnqueueWorkItem(ctx, item, time.Now())
		items, _ := st.ListWorkItemsByEpic(ctx, "ep-l")
		if len(items) != 1 {
			t.Fatalf("round %d: %d work items, want 1", i, len(items))
		}
		seen = append(seen, items[0])
	}
	return seen, beads, agents
}

func workerFailed() ExecutionOutcome {
	return workerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeFailed, ErrorDetail: "tests still fail"}, "")
}

// A failing bead is tried twice on each agent of its ladder, moving up, and
// is labelled fleet:failed for the owner at the top (vap-ygek.27).
func TestAFailingBeadMovesUpItsLadderThenGoesToTheOwner(t *testing.T) {
	seen, beads, agents := ladderRun(t, `{"database":"db","title":"t","ladder":["local","frontier"]}`, workerFailed(), 5)
	want := []struct{ state, agent, phase string }{
		{store.WorkStateQueued, "local", "retry"},
		{store.WorkStateQueued, "frontier", "escalated"},
		{store.WorkStateQueued, "frontier", "retry"},
		{store.WorkStateFailed, "frontier", "worker_failed"},
		{store.WorkStateFailed, "frontier", "worker_failed"},
	}
	for i, w := range want {
		if got := seen[i]; got.State != w.state || got.AgentID != w.agent || got.Phase != w.phase {
			t.Fatalf("round %d: %s on %s (%s); want %s on %s (%s)", i, got.State, got.AgentID, got.Phase, w.state, w.agent, w.phase)
		}
	}
	if strings.Join(agents, ",") != "local,local,frontier,frontier" {
		t.Fatalf("jobs ran on %v", agents)
	}
	if len(beads.labels) != 1 || beads.labels[0] != "b-1=fleet:failed" {
		t.Fatalf("labels %v, want fleet:failed once", beads.labels)
	}
	if !strings.Contains(seen[3].ErrorDetail, "failed 2 times on frontier") || !strings.Contains(seen[3].ErrorDetail, "tests still fail") {
		t.Fatalf("detail %q", seen[3].ErrorDetail)
	}
	if len(beads.notes) < 3 || !strings.Contains(strings.Join(beads.notes, "\n"), "moving up the ladder to frontier") {
		t.Fatalf("notes %v", beads.notes)
	}
}

// With no ladder (or a pinned bead) it is retried once on its own agent.
func TestAFailingBeadWithNoLadderIsRetriedOnceThenGoesToTheOwner(t *testing.T) {
	seen, beads, agents := ladderRun(t, `{"database":"db","title":"t"}`, workerFailed(), 3)
	if seen[0].State != store.WorkStateQueued || seen[1].State != store.WorkStateFailed || strings.Join(agents, ",") != "local,local" {
		t.Fatalf("states %s, %s; agents %v", seen[0].State, seen[1].State, agents)
	}
	if len(beads.labels) != 1 {
		t.Fatalf("labels %v", beads.labels)
	}
}

// Failures that are not the model's do not count and move nothing.
func TestAnEnvironmentFailureNeverMovesABead(t *testing.T) {
	oom := workerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeOOM, ErrorDetail: "oom"}, "")
	gitErr := ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "git_commit", ErrorKind: "git", ErrorDetail: "x"}
	for _, o := range []ExecutionOutcome{oom, gitErr} {
		seen, beads, _ := ladderRun(t, `{"database":"db","ladder":["local","frontier"]}`, o, 1)
		if seen[0].AgentID != "local" || seen[0].Phase == "retry" || seen[0].Phase == "escalated" || len(beads.labels) != 0 {
			t.Fatalf("%s: %+v labels %v", o.Phase, seen[0], beads.labels)
		}
	}
}
