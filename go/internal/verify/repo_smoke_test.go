package verify

import (
	"context"
	"os"
	"path/filepath"
	"testing"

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
