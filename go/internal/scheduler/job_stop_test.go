package scheduler

import (
	"context"
	"os"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"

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

// Stopping a job while it waits for CI on its opened PR ends the wait at
// once; the job keeps the PR on record and merges nothing.
func TestStopEndsAJobDuringTheCIWait(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	f := newRestartFixtureWithFleet(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`, d)
	f.forge.hasCI = true
	f.forge.ciStates = []adapters.CIState{adapters.CIPending}
	f.g.CIPollInterval = 20 * time.Millisecond
	f.g.CIWaitTimeout = time.Minute
	f.g.Store = f.st
	if err := f.st.CreateThread(context.Background(), store.Thread{ID: "bead-r-1", Kind: "bead", Repo: "org/r", State: "running"}); err != nil {
		t.Fatal(err)
	}
	stops := NewJobStops()
	sched := &Scheduler{OwnerID: "vapulad", Store: f.st, Executor: f.g, AgentSlots: map[string]int{"local": 1},
		LeaseTTL: time.Minute, Stops: stops}
	if _, err := sched.ReattachInterrupted(context.Background()); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(20 * time.Second)
	for {
		js, err := loadJobState(f.dir)
		if err == nil && js.Stage == stagePublish && js.Verify.PR != nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("job never opened its PR (state %+v, err %v)", js, err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	time.Sleep(100 * time.Millisecond) // into the CI wait
	start := time.Now()
	if !stops.Stop("bead-r-1") {
		t.Fatal("Stop found no running job")
	}
	sched.Wait()
	if waited := time.Since(start); waited > 5*time.Second {
		t.Fatalf("job took %s to end after the stop", waited)
	}
	if got := f.state(t); got.State != store.WorkStateNeedsOwner || got.Phase != PhaseStopped {
		t.Fatalf("item = %s/%s; want needs_owner/%s", got.State, got.Phase, PhaseStopped)
	}
	if len(f.forge.mergeReqs) != 0 {
		t.Fatalf("a stopped job merged: %v", f.forge.mergeReqs)
	}
	th, err := f.st.GetThread(context.Background(), "bead-r-1")
	if err != nil || th == nil || th.State != "stopped" || th.PRNumber == 0 {
		t.Fatalf("thread = %+v, %v; want stopped with its PR", th, err)
	}
}
