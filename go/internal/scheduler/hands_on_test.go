package scheduler

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A job queued for the hands-on agent, which the fleet does not have, is held
// without starting a worker and its bead released for a session that has the
// access (vap-9m7t: homelab-zc62 ran twice on a worker with no Jenkins
// access and failed both times).
func TestAHandsOnJobIsHeldWithoutStarting(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	beads := &notingBeads{}
	exec := &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome {
		return ExecutionOutcome{FinalState: store.WorkStateFailed, Phase: "no_changes"}
	}}
	item := store.WorkItem{ID: "bead:org/r:z-9", SourceKind: "bead", ExternalID: "z-9", Repo: "org/r", AgentID: "hands-on",
		PayloadJSON: `{"database":"vap","title":"Create the Jenkins credentials"}`}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	sched := &Scheduler{OwnerID: "vapulad", Store: st, Beads: beads, Executor: exec,
		AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute}
	if _, err := sched.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	sched.Wait()

	if len(exec.started) != 0 {
		t.Fatalf("the fleet started the hands-on job: %v", exec.started)
	}
	items, err := st.ListWorkItemsByEpic(ctx, "")
	if err != nil || len(items) != 1 {
		t.Fatalf("items = %+v, %v", items, err)
	}
	if got := items[0]; got.State != store.WorkStateHeld || got.Phase != PhaseHandsOn || !strings.Contains(got.ErrorDetail, "agent:hands-on") {
		t.Fatalf("item = %q %q %q, want held %s naming the label", got.State, got.Phase, got.ErrorDetail, PhaseHandsOn)
	}
	beads.mu.Lock()
	released := strings.Join(beads.released, ",")
	beads.mu.Unlock()
	if !strings.Contains(released, "z-9") {
		t.Fatalf("the bead was not released for the hands-on session (released: %s)", released)
	}
}
