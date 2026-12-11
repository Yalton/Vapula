package verify

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
)

func TestRepoWorkerSmokeCachesPassAndRerunsOnConfigChange(t *testing.T) {
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	repoDir := filepath.Join(tmp, "repo")
	_ = os.MkdirAll(filepath.Join(repoDir, ".opencode"), 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, ".opencode", "plugin.js"), []byte("export default {}"), 0o644)

	rr := &recordingRunner{}
	// 1. First run executes offline readonly smoke check.
	ok, detail := CheckRepoWorkerSmoke(context.Background(), rr, st, "org/demo", "opencode", "fleet-worker:latest", repoDir)
	if !ok || detail != "" || len(rr.specs) != 1 {
		t.Fatalf("first smoke = (%v, %q, runs=%d), want pass & 1 run", ok, detail, len(rr.specs))
	}
	if rr.specs[0].Config.Network != "none" || !rr.specs[0].ReadOnlyWork {
		t.Fatalf("expected offline readonly smoke container, got %+v", rr.specs[0])
	}

	// 2. Second run with unchanged agent config hits cache -> 0 new container runs.
	ok2, _ := CheckRepoWorkerSmoke(context.Background(), rr, st, "org/demo", "opencode", "fleet-worker:latest", repoDir)
	if !ok2 || len(rr.specs) != 1 {
		t.Fatalf("expected cache hit (1 total run), got ok=%v runs=%d", ok2, len(rr.specs))
	}

	// 3. Modifying .opencode/ invalidates hash -> reruns and records failure for that repo only.
	_ = os.WriteFile(filepath.Join(repoDir, ".opencode", "plugin.js"), []byte("broken()"), 0o644)
	failRR := &recordingRunner{results: []runner.ExecResult{{ExitCode: 1, Outcome: "exited", ErrorText: "plugin error"}}}
	ok3, detail3 := CheckRepoWorkerSmoke(context.Background(), failRR, st, "org/demo", "opencode", "fleet-worker:latest", repoDir)
	if ok3 || detail3 == "" || len(failRR.specs) != 1 {
		t.Fatalf("expected smoke failure on changed config, got (%v, %q, runs=%d)", ok3, detail3, len(failRR.specs))
	}
}

type slowSmokeRunner struct {
	calls atomic.Int32
}

func (s *slowSmokeRunner) Execute(_ context.Context, _ runner.ExecSpec, _, _ io.Writer) runner.ExecResult {
	s.calls.Add(1)
	time.Sleep(40 * time.Millisecond)
	return runner.ExecResult{ExitCode: 0, Outcome: "exited"}
}

func TestRepoWorkerSmokeSerializesConcurrentSiblings(t *testing.T) {
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	repoDir := filepath.Join(tmp, "repo")
	_ = os.MkdirAll(repoDir, 0o755)
	_ = os.WriteFile(filepath.Join(repoDir, "AGENTS.md"), []byte("# rules"), 0o644)

	sr := &slowSmokeRunner{}
	var wg sync.WaitGroup
	results := make([]bool, 3)
	for i := 0; i < 3; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			ok, _ := CheckRepoWorkerSmoke(context.Background(), sr, st, "games/InNetwork", "opencode", "fleet-worker:latest", repoDir)
			results[idx] = ok
		}(i)
	}
	wg.Wait()

	for i, ok := range results {
		if !ok {
			t.Fatalf("goroutine %d failed smoke check", i)
		}
	}
	if got := sr.calls.Load(); got != 1 {
		t.Fatalf("expected exactly 1 smoke container run for 3 concurrent siblings, got %d", got)
	}
}

// recordingRunner records each smoke run and returns scripted results.
type recordingRunner struct {
	specs   []runner.ExecSpec
	results []runner.ExecResult
}

func (r *recordingRunner) Execute(_ context.Context, spec runner.ExecSpec, _, _ io.Writer) runner.ExecResult {
	idx := len(r.specs)
	r.specs = append(r.specs, spec)
	if idx < len(r.results) {
		return r.results[idx]
	}
	return runner.ExecResult{ExitCode: 0, Outcome: "exited"}
}
