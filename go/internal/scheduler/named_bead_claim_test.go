package scheduler

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// claimingBeads is a beads database that records who claimed and released
// each bead, and refuses a claim on a bead someone else holds, as bd's
// --if-assignee does.
type claimingBeads struct {
	namedBeads
	cmu      sync.Mutex
	holder   map[string]string // bead id -> assignee
	released []string
}

func (c *claimingBeads) Claim(_ context.Context, _, id, assignee string) error {
	c.cmu.Lock()
	defer c.cmu.Unlock()
	if h := c.holder[id]; h != "" && h != assignee {
		return fmt.Errorf("assignee mismatch: %s is held by %q, expected %q", id, h, "")
	}
	c.holder[id] = assignee
	c.namedBeads.mu.Lock()
	c.status[id] = "in_progress"
	c.namedBeads.mu.Unlock()
	return nil
}

func (c *claimingBeads) heldBy(id string) string {
	c.cmu.Lock()
	defer c.cmu.Unlock()
	return c.holder[id]
}

func (c *claimingBeads) Release(_ context.Context, _, id string) error {
	c.cmu.Lock()
	defer c.cmu.Unlock()
	c.holder[id] = ""
	c.released = append(c.released, id)
	c.namedBeads.mu.Lock()
	c.status[id] = "open"
	c.namedBeads.mu.Unlock()
	return nil
}

// vap-7cnf: a direct job that names a bead claims it before it runs, so the
// same bead is never built twice; someone else's hold ends the job for the
// owner; a failed or stopped job, or one that changed nothing, gives the
// bead back; a merged one closes it, and an open PR keeps it.
func TestADirectJobClaimsTheBeadItNames(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	jobs := map[string]ExecutionOutcome{
		"d-merge": {FinalState: store.WorkStateDone, Phase: "merged", PRNumber: 9, PRURL: "https://forge/org/r/pulls/9"},
		"d-fail":  {FinalState: store.WorkStateFailed, Phase: "worker_failed", ErrorDetail: "agent process gone"},
		"d-stop":  {FinalState: store.WorkStateNeedsOwner, Phase: PhaseStopped, ErrorKind: "stopped"},
		"d-taken": {FinalState: store.WorkStateDone, Phase: "merged", PRNumber: 10},
		"d-done":  {FinalState: store.WorkStateDone, Phase: "merged", PRNumber: 11},
		"d-plain": {FinalState: store.WorkStateFailed, Phase: "worker_failed"},
		"d-none":  {FinalState: store.WorkStateBlocked, Phase: PhaseNoChangeNeeded, ErrorDetail: "nothing to change"},
		"d-open":  {FinalState: store.WorkStateDone, Phase: store.PhasePROpened, PRNumber: 12},
	}
	instr := map[string]string{"d-merge": "bead: r-merge", "d-fail": "bead: r-fail", "d-stop": "bead: r-stop",
		"d-taken": "bead: r-taken", "d-done": "bead: r-done", "d-plain": "no bead here",
		"d-none": "bead: r-none", "d-open": "bead: r-open"}
	for id := range jobs {
		if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Repo: "org/r", State: "queued"}); err != nil {
			t.Fatal(err)
		}
		if err := st.EnqueueWorkItem(ctx, directItem(t, id, "Do it.\n"+instr[id]), time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	fb := &claimingBeads{namedBeads: namedBeads{status: map[string]string{
		"r-merge": "open", "r-fail": "open", "r-stop": "open", "r-taken": "in_progress", "r-done": "closed",
		"r-none": "open", "r-open": "open"}},
		holder: map[string]string{"r-taken": "DaltonBailey/claude"}}
	exec := &stubWorkExecutor{fn: func(item *store.WorkItem) ExecutionOutcome {
		if h := fb.heldBy(namedBead(item)); namedBead(item) != "" && h != NamedBeadAssignee(item.ExternalID) {
			t.Errorf("%s ran while its bead is held by %q", item.ExternalID, h)
		}
		return jobs[item.ExternalID]
	}}
	sched := &Scheduler{OwnerID: "vapulad", Store: st, Beads: fb, AgentSlots: map[string]int{"local": 8}, LeaseTTL: time.Minute,
		BeadsDirFor: func(string) string { return "/beads/server-r" }, Executor: exec}
	if _, err := sched.Tick(ctx, 8); err != nil {
		t.Fatal(err)
	}
	sched.Wait()

	ran := strings.Join(exec.started, ",")
	for _, id := range []string{"d-taken", "d-done"} {
		if strings.Contains(ran, id) {
			t.Fatalf("%s ran (started %s); its bead was held or closed", id, ran)
		}
	}
	if th, _ := st.GetThread(ctx, "d-taken"); th == nil || th.State != store.WorkStateNeedsOwner || !strings.Contains(th.Reason, "could not claim bead r-taken") {
		t.Fatalf("d-taken thread = %+v; want needs_owner naming the claim", th)
	}
	if th, _ := st.GetThread(ctx, "d-done"); th == nil || th.State != "stopped" {
		t.Fatalf("d-done thread = %+v; want stopped, nothing left to do", th)
	}
	if fb.holder["r-taken"] != "DaltonBailey/claude" || fb.status["r-done"] != "closed" {
		t.Fatalf("someone else's beads changed: holder %q, r-done %q", fb.holder["r-taken"], fb.status["r-done"])
	}
	if !strings.Contains(fb.reasons["r-merge"], "d-merge") {
		t.Fatalf("r-merge close reason = %q", fb.reasons["r-merge"])
	}
	for _, id := range []string{"r-fail", "r-stop", "r-none"} {
		if fb.status[id] != "open" || fb.holder[id] != "" || len(fb.notes[id]) == 0 {
			t.Fatalf("%s = %q held by %q notes %v; want released with a note", id, fb.status[id], fb.holder[id], fb.notes[id])
		}
	}
	if fb.holder["r-open"] != NamedBeadAssignee("d-open") {
		t.Fatalf("r-open held by %q; a PR waiting for the owner keeps the claim", fb.holder["r-open"])
	}
	if !strings.Contains(fb.notes["r-fail"][0], "agent process gone") {
		t.Fatalf("r-fail note = %q; want the reason", fb.notes["r-fail"][0])
	}
	for _, id := range fb.released {
		if id != "r-fail" && id != "r-stop" && id != "r-none" {
			t.Fatalf("released %s", id)
		}
	}
}
