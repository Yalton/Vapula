package scheduler

import (
	"context"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// messageDuringRun sends the job a message while its first run is in flight.
type messageDuringRun struct {
	*stopAfterEditDriver
	st *store.Store
	t  *testing.T
}

func (d messageDuringRun) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	if len(d.runs) == 0 {
		if _, ok, err := d.st.AddFollowUpForThread(ctx, "d-5", "org/r", "d-5", "one more thing", time.Now()); !ok || err != nil {
			d.t.Errorf("the message was not taken: ok=%v err=%v", ok, err)
		}
	}
	return d.stopAfterEditDriver.Run(ctx, spec, sink)
}

func messagedJob(t *testing.T, d *stopAfterEditDriver) (*keepWorkFixture, *Scheduler, *[]AgentFault) {
	t.Helper()
	f := newKeepWorkFixture(t, nil)
	f.g.Driver = messageDuringRun{d, f.st, t}
	now := time.Now().UTC().Format(time.RFC3339)
	if err := f.st.CreateThread(context.Background(), store.Thread{ID: "d-5", Kind: "direct", Contact: "frontier", Repo: "org/r",
		Instruction: "Add the work files", State: "queued", CreatedAt: now, UpdatedAt: now}); err != nil {
		t.Fatal(err)
	}
	var faults []AgentFault
	s := &Scheduler{OwnerID: "o", Store: f.st, Executor: f.g, AgentSlots: map[string]int{"frontier": 1}, LeaseTTL: time.Minute,
		FileAgentFault: func(_ context.Context, a AgentFault) error { faults = append(faults, a); return nil }}
	return f, s, &faults
}

func tickOnce(t *testing.T, s *Scheduler) {
	t.Helper()
	if _, err := s.Tick(context.Background(), 1); err != nil {
		t.Fatal(err)
	}
	s.Wait()
}

func storedJob(t *testing.T, f *keepWorkFixture) (store.WorkItem, store.Thread) {
	t.Helper()
	items, err := f.st.ListWorkItemsByEpic(context.Background(), "ep")
	if err != nil || len(items) != 1 {
		t.Fatalf("items %v %v", items, err)
	}
	th, err := f.st.GetThread(context.Background(), "d-5")
	if err != nil {
		t.Fatal(err)
	}
	return items[0], *th
}

// A message sent while a job runs queues it again, whatever the run ended
// as. The thread must say the same, and the next run must find the edits.
func TestAMessageToARunningJobLeavesItQueuedWithItsEdits(t *testing.T) {
	for name, end := range map[string]harnesses.RunOutcome{
		"needs the owner": harnesses.OutcomeStartupEnvError,
		"failed":          harnesses.OutcomeFailed,
	} {
		t.Run(name, func(t *testing.T) {
			d := &stopAfterEditDriver{
				edits:    []map[string]string{{"work.txt": "x\n"}, {}},
				outcomes: []harnesses.RunResult{{Outcome: end, ErrorDetail: "stopped here"}, {Outcome: harnesses.OutcomeFailed}},
			}
			f, s, faults := messagedJob(t, d)
			tickOnce(t, s)
			item, th := storedJob(t, f)
			if item.State != store.WorkStateQueued || item.Phase != "follow_up" {
				t.Fatalf("item %s/%s, want queued/follow_up", item.State, item.Phase)
			}
			// A job that waited for the owner held its work, and still says where.
			kept := strings.HasPrefix(s.Store.ThreadKept(context.Background(), th.ID), "The job's unpublished work is kept on the Vapula host in ")
			if th.State != store.WorkStateQueued || (name == "needs the owner") != kept || th.Reason != "" {
				t.Errorf("thread %s %q, want queued and only what was kept", th.State, th.Reason)
			}
			t.Logf("fault beads filed for the overridden end: %d", len(*faults))
			tickOnce(t, s)
			if len(d.found) != 2 || !d.found[1]["work.txt"] {
				t.Errorf("the next run did not find the edit: %v", d.found)
			}
		})
	}
}

// A change a guard stopped is never pushed, message or no message: its
// work is held on the host instead.
func TestAMessageDoesNotPushAGuardStoppedChange(t *testing.T) {
	d := &stopAfterEditDriver{
		edits:    []map[string]string{{"test_x.py": "import hashlib\nsetattr(hashlib, 'sha256', None)\n"}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeCompleted}},
	}
	f, s, _ := messagedJob(t, d)
	tickOnce(t, s)
	item, th := storedJob(t, f)
	if item.State != store.WorkStateQueued || th.State != store.WorkStateQueued {
		t.Fatalf("item %s thread %s, want both queued", item.State, th.State)
	}
	if files := f.branchFiles(); files != "" {
		t.Errorf("a guard-stopped change was pushed: %s", files)
	}
	if held := heldBundles(f.state); len(held) != 1 {
		t.Errorf("the work was not kept: %v", held)
	}
}

// messagedExecutor takes an owner's message during the run and ends it as out.
type messagedExecutor struct {
	st  *store.Store
	t   *testing.T
	out ExecutionOutcome
}

func (e messagedExecutor) ExecuteWorkItem(ctx context.Context, item *store.WorkItem) ExecutionOutcome {
	if _, ok, err := e.st.AddFollowUpForThread(ctx, "t-9", "org/r", item.ExternalID, "one more thing", time.Now()); !ok || err != nil {
		e.t.Errorf("the message was not taken: ok=%v err=%v", ok, err)
	}
	return e.out
}

// The fault, the page, the alert and what happens to the bead follow the state
// that is stored, not the one the run ended in (vap-logpj).
func TestAMessagedJobIsNotReportedAsEnded(t *testing.T) {
	for name, end := range map[string]ExecutionOutcome{
		"gave up":          {FinalState: store.WorkStateNeedsOwner, Phase: "forge_unavailable_exhausted", ErrorDetail: "stopped here"},
		"no change needed": {FinalState: store.WorkStateBlocked, Phase: PhaseNoChangeNeeded, ErrorDetail: "a token is missing"},
	} {
		t.Run(name, func(t *testing.T) { messagedEndIsQueued(t, end) })
	}
}

func messagedEndIsQueued(t *testing.T, end ExecutionOutcome) {
	t.Helper()
	ctx := context.Background()
	f := newKeepWorkFixture(t, nil)
	if err := f.st.EnqueueWorkItem(ctx, store.WorkItem{ID: "bead:org/r:r-9", SourceKind: "bead", ExternalID: "r-9", Repo: "org/r",
		EpicID: "ep2", AgentID: "local", PayloadJSON: `{"thread_id":"t-9","title":"Add","description":"Add it."}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC().Format(time.RFC3339)
	if err := f.st.CreateThread(ctx, store.Thread{ID: "t-9", Kind: "direct", Contact: "local", Repo: "org/r",
		Instruction: "i", State: "queued", CreatedAt: now, UpdatedAt: now}); err != nil {
		t.Fatal(err)
	}
	beads := &labellingBeads{}
	var faults []AgentFault
	s := &Scheduler{OwnerID: "o", Store: f.st, Beads: beads, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute,
		Executor:       messagedExecutor{f.st, t, end},
		FileAgentFault: func(_ context.Context, a AgentFault) error { faults = append(faults, a); return nil }}
	tickOnce(t, s)
	if len(faults) != 0 {
		t.Errorf("a fault was filed for a job that is queued again: %+v", faults)
	}
	if alerts, err := f.st.ListAlerts(ctx); err != nil || len(alerts) != 0 {
		t.Errorf("alerts %v %v, want none", alerts, err)
	}
	if len(beads.notes) != 0 {
		t.Errorf("the bead carries a stop note: %v", beads.notes)
	}
	if len(beads.released) != 1 {
		t.Errorf("released %v, want once, as for any requeue", beads.released)
	}
}

// Each attempt keeps how its agent's run ended and the phase the job ended in.
func TestAnAttemptKeepsItsTypedOutcome(t *testing.T) {
	f := newKeepWorkFixture(t, &stopAfterEditDriver{edits: []map[string]string{{}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeFailed, ErrorDetail: "boom"}}})
	f.attempt()
	a, err := f.st.LatestAttempt(context.Background(), "d-5")
	if err != nil || a == nil || a.Outcome != "failed" || a.Phase != "worker_failed" {
		t.Fatalf("attempt %+v %v, want outcome failed, phase worker_failed", a, err)
	}
}
