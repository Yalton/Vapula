package server

import (
	"context"
	"testing"
	"time"
)

// vap-1diy8: vapulad sets no clock, and its first red-branch repair panicked
// on the nil one. This runs a red spell from first sight to green on a server
// whose clock was never set, with the wait made too short to matter.
func TestARepairStartsOnAServerWithNoClockSet(t *testing.T) {
	r := newRepairRigWith(t)
	r.srv.vapulaCfg.Signals.RepairAfterMinutes = 1e-9
	pass := func() {
		time.Sleep(time.Millisecond)
		r.srv.checkDefaultBranches(context.Background())
	}

	r.red("aaa111")
	pass()
	pass()
	r.wantJobs(1, "red past the wait")
	job := r.jobs()[0]
	if job.State != "queued" || job.CreatedAt == "" {
		t.Fatalf("job = %+v", job)
	}
	if b := r.beads.bead(0); b.Assignee != repairClient {
		t.Fatalf("the fault is not claimed for the job: %+v", b)
	}

	// Every later pass settles the hand-off it made.
	pass()
	r.wantJobs(1, "job unfinished")
	if err := r.srv.store.UpdateThreadResult(context.Background(), job.ID, "blocked", "no change made", 0, ""); err != nil {
		t.Fatal(err)
	}
	pass()
	if b := r.beads.bead(0); b.Assignee != "" {
		t.Fatalf("the claim was not released: %+v", b)
	}
	r.green("bbb222")
	pass()
	r.wantJobs(1, "green again")
	if b := r.beads.bead(0); b.Status != "closed" {
		t.Fatalf("green again leaves the bead open: %+v", b)
	}
}
