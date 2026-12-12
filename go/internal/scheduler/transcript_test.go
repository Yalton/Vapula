package scheduler

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// ctlDriver writes agent output into the job's control directory the way
// the Docker backend does, then does the job's work.
type ctlDriver struct{ ciDriver }

func (d *ctlDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	_ = os.MkdirAll(spec.ControlDir, 0o755)
	_ = os.WriteFile(filepath.Join(spec.ControlDir, "agent.out"), []byte(strings.Repeat("x", 3<<20)+"\nlast line\n"), 0o644)
	_ = os.WriteFile(filepath.Join(spec.ControlDir, "agent.err"), []byte("boom\n"), 0o644)
	_ = os.WriteFile(filepath.Join(spec.ControlDir, "agent.pid"), []byte("7\n"), 0o644)
	return d.ciDriver.Run(ctx, spec, sink)
}

// The agent's output outlives the job directory (vap-ygek.15.1).
func TestAFinishedJobKeepsItsAgentsOutput(t *testing.T) {
	root, _ := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	state := t.TempDir()
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: &ctlDriver{ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}},
		Containers: newHostContainers(), JobsDir: filepath.Join(state, "jobs")}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work","description":"Add it."}`,
	})
	if out.Cleanup == nil {
		t.Fatalf("outcome %+v has no Cleanup", out)
	}
	out.Cleanup()
	if left, _ := os.ReadDir(g.JobsDir); len(left) != 0 {
		t.Fatalf("job directories left: %v", left)
	}
	kept, _ := filepath.Glob(filepath.Join(state, "worker-transcripts", "*", "*"))
	names := map[string]string{}
	for _, k := range kept {
		b, _ := os.ReadFile(k)
		names[filepath.Base(k)] = string(b)
	}
	if !strings.HasSuffix(names["agent.out"], "last line\n") || len(names["agent.out"]) != transcriptOutBytes || names["agent.err"] != "boom\n" {
		t.Fatalf("kept %d files: out %d bytes, err %q; want the last 2 MB of agent.out and agent.err", len(kept), len(names["agent.out"]), names["agent.err"])
	}
	if _, ok := names["agent.pid"]; ok {
		t.Fatal("kept agent.pid")
	}
}

func TestKeptTranscriptsArePrunedAndTheGrantRemoved(t *testing.T) {
	state := t.TempDir()
	g := GitPipelineExecutor{JobsDir: filepath.Join(state, "jobs")}
	root := g.transcriptsDir()
	for i := 0; i < transcriptKeep+2; i++ {
		d := filepath.Join(root, "old-"+strings.Repeat("a", i%5)+string(rune('a'+i%26))+time.Duration(i).String())
		_ = os.MkdirAll(d, 0o700)
		_ = os.Chtimes(d, time.Now().Add(-time.Duration(i)*time.Minute), time.Now().Add(-time.Duration(i)*time.Minute))
	}
	stale := filepath.Join(root, "stale")
	_ = os.MkdirAll(stale, 0o700)
	_ = os.Chtimes(stale, time.Now().Add(-15*24*time.Hour), time.Now().Add(-15*24*time.Hour))
	job := filepath.Join(g.JobsDir, "j-1")
	_ = os.MkdirAll(filepath.Join(job, "ctl"), 0o755)
	_ = os.WriteFile(filepath.Join(job, "ctl", "agent.out"), []byte("token sk-grant-123 used\n"), 0o644)
	g.keepTranscript(job, "sk-grant-123")
	b, _ := os.ReadFile(filepath.Join(root, "j-1", "agent.out"))
	if string(b) != "token [redacted] used\n" {
		t.Fatalf("kept %q", b)
	}
	if _, err := os.Stat(stale); err == nil {
		t.Fatal("a transcript older than 14 days was kept")
	}
	if left, _ := os.ReadDir(root); len(left) != transcriptKeep {
		t.Fatalf("%d transcripts kept, want %d", len(left), transcriptKeep)
	}
}

// One job's kept transcript is capped as a whole, keeping the newest files
// (vap-ygek.15.5).
func TestAKeptTranscriptIsCappedPerJob(t *testing.T) {
	state := t.TempDir()
	g := GitPipelineExecutor{JobsDir: filepath.Join(state, "jobs")}
	job := filepath.Join(g.JobsDir, "j-1")
	_ = os.MkdirAll(filepath.Join(job, "ctl"), 0o755)
	// Five runs of 2 MB tails each is 10 MB, past the 8 MB cap.
	for i, name := range []string{"run1.out", "run2.out", "run3.out", "run4.out", "run5.out"} {
		p := filepath.Join(job, "ctl", name)
		_ = os.WriteFile(p, []byte(strings.Repeat("x", 3<<20)), 0o644)
		at := time.Now().Add(time.Duration(i-5) * time.Minute)
		_ = os.Chtimes(p, at, at)
	}
	g.keepTranscript(job, "")
	var total int64
	sizes := map[string]int64{}
	kept, _ := filepath.Glob(filepath.Join(g.transcriptsDir(), "j-1", "*"))
	for _, k := range kept {
		st, _ := os.Stat(k)
		total += st.Size()
		sizes[filepath.Base(k)] = st.Size()
	}
	if total > transcriptJobBytes {
		t.Fatalf("kept %d bytes, cap %d", total, transcriptJobBytes)
	}
	if sizes["run5.out"] != transcriptOutBytes || sizes["run2.out"] != transcriptOutBytes || sizes["run1.out"] != 0 {
		t.Fatalf("kept %v; want the four newest whole and the oldest dropped", sizes)
	}
}
