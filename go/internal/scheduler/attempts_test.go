package scheduler

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// vap-dqju.11: a job's agent run is recorded with its agent and model; while
// its work is checked the record says so with the verify command, and it
// ends with the job's outcome. A restart goes on with the same record.
func TestAJobsRunIsRecordedWithItsModelStageAndEnd(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	f := newRestartFixture(t, "test -f work.txt && sleep 1", d)
	f.g.Store = f.st
	f.js.Model, f.js.ThreadID = "deep-coder", "t-run"
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	threadID := f.js.ThreadID
	if threadID == "" {
		t.Fatal("the fixture's job has no thread")
	}

	done := make(chan struct{})
	go func() { defer close(done); f.restart(t) }()
	var checking *store.Attempt
	for deadline := time.Now().Add(20 * time.Second); checking == nil && time.Now().Before(deadline); {
		if a, err := f.st.LatestAttempt(ctx, threadID); err == nil && a != nil && a.Stage == "launched" && a.VerifyCommand != "" {
			checking = a
			break
		}
		select {
		case <-done:
			deadline = time.Now()
		case <-time.After(20 * time.Millisecond):
		}
	}
	<-done
	if checking == nil {
		t.Fatal("the run was never recorded as checking the work")
	}
	if checking.VerifyCommand != "test -f work.txt && sleep 1" {
		t.Fatalf("verify command recorded as %q", checking.VerifyCommand)
	}
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s, want done", got.State, got.Phase, got.ErrorDetail)
	}
	a, err := f.st.LatestAttempt(ctx, threadID)
	if err != nil || a == nil {
		t.Fatalf("latest attempt = %+v, %v", a, err)
	}
	if a.ID != checking.ID || a.Agent != "local" || a.Model != "deep-coder" || a.Status != store.WorkStateDone || a.FinishedAt == "" {
		t.Fatalf("finished attempt = %+v, want the same run, local/deep-coder, done", a)
	}
	if _, err := os.Stat(filepath.Join(f.dir, "job.json")); !os.IsNotExist(err) {
		t.Fatalf("job directory left behind: %v", err)
	}
}
