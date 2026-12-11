package scheduler

import (
	"context"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

type noopDriver struct{}

func (noopDriver) Runtime() string { return "opencode" }
func (noopDriver) Run(context.Context, harnesses.RunSpec, harnesses.EventSink) harnesses.RunResult {
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted}
}

// A bead sent to a repository that lacks the files it names (Ancilla-Suite-sgo1d
// queued for ancilla/Ancilla-Suite instead of ancilla/beelze) says so, instead
// of looking like the model did nothing.
func TestNoChangesForBeadWhoseFilesAreMissingSaysSo(t *testing.T) {
	root := t.TempDir()
	bare := filepath.Join(root, "org", "r.git")
	seed := filepath.Join(root, "seed")
	for _, args := range [][]string{
		{"init", "-q", "--bare", "-b", "main", bare},
		{"init", "-q", "-b", "main", seed},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"},
		{"-C", seed, "push", "-q", bare, "main"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	g := GitPipelineExecutor{ForgeURL: root, Forge: &fakePublishForge{}, Driver: noopDriver{}, Containers: newHostContainers(), JobsDir: t.TempDir()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:Ancilla-Suite-sgo1d", SourceKind: "bead", ExternalID: "Ancilla-Suite-sgo1d", Repo: "org/r",
		PayloadJSON: `{"title":"Register browser runner","description":"Files: beelze/browser_runner.py"}`,
	})
	if out.ErrorKind != "files_missing" || !strings.Contains(out.ErrorDetail, "beelze/browser_runner.py") || !strings.Contains(out.ErrorDetail, "another repository") {
		t.Fatalf("outcome = %+v, want files_missing naming beelze/browser_runner.py", out)
	}
}
