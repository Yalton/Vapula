package scheduler

import (
	"context"
	"os"
	"path/filepath"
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
			if th.State != store.WorkStateQueued || th.Reason != "" {
				t.Errorf("thread %s %q, want queued with no reason", th.State, th.Reason)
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
// checkout is kept on the host instead.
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
	held, _ := filepath.Glob(filepath.Join(f.state, "held-checkouts", "*", "test_x.py"))
	if len(held) != 1 {
		entries, _ := os.ReadDir(filepath.Join(f.state, "held-checkouts"))
		t.Errorf("the checkout was not kept: %v", entries)
	}
}
