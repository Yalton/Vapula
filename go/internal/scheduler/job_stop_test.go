package scheduler

import (
	"context"
	"os"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Stopping a thread whose job is past the agent (here in a long verify run)
// ends the job: it records the stop, opens no PR, removes its job directory,
// and leaves nothing for a restart to reattach.
func TestStopEndsAJobDuringVerify(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	f := newRestartFixture(t, "sleep 30", d)
	stops := NewJobStops()
	sched := &Scheduler{OwnerID: "vapulad", Store: f.st, Executor: f.g, AgentSlots: map[string]int{"local": 1},
		LeaseTTL: time.Minute, Stops: stops}
	if _, err := sched.ReattachInterrupted(context.Background()); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(20 * time.Second)
	for {
		js, err := loadJobState(f.dir)
		if err == nil && js.Stage == stageVerify {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("job never reached verify (stage %v, err %v)", js, err)
		}
		time.Sleep(50 * time.Millisecond)
	}
	start := time.Now()
	if !stops.Stop("bead-r-1") {
		t.Fatal("Stop found no running job for the thread")
	}
	sched.Wait()
	if waited := time.Since(start); waited > 10*time.Second {
		t.Fatalf("job took %s to end after the stop", waited)
	}
	if got := f.state(t); got.State != store.WorkStateNeedsOwner || got.Phase != PhaseStopped {
		t.Fatalf("item = %s/%s; want needs_owner/%s", got.State, got.Phase, PhaseStopped)
	}
	if len(f.forge.prTitles) != 0 {
		t.Fatalf("a stopped job opened PRs %v", f.forge.prTitles)
	}
	if _, err := os.Stat(f.dir); !os.IsNotExist(err) {
		t.Fatalf("job dir left after the stop: %v", err)
	}
	if workers := f.restart(t); len(workers) != 0 {
		t.Fatalf("restart reattached %v after the stop", workers)
	}
	if stops.Stop("bead-r-1") {
		t.Fatal("the stopped job is still registered")
	}
}

// Stop on a thread with no running job reports false.
func TestStopWithoutARunningJob(t *testing.T) {
	if NewJobStops().Stop("nope") {
		t.Fatal("Stop reported a job that does not exist")
	}
	var nilStops *JobStops
	if nilStops.Stop("x") {
		t.Fatal("nil JobStops reported a job")
	}
}
