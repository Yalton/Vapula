package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// limitDriver writes a file into the workspace, then reports the run as
// stopped by a limit (or OOM), like a worker cut off right after finishing.
type limitDriver struct {
	outcome harnesses.RunOutcome
	write   bool
}

func (d limitDriver) Runtime() string { return "opencode" }

func (d limitDriver) Run(_ context.Context, spec harnesses.RunSpec, _ harnesses.EventSink) harnesses.RunResult {
	if d.write {
		_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, "done.txt"), []byte("finished work\n"), 0o644)
	}
	return harnesses.RunResult{Outcome: d.outcome, ErrorDetail: "worker was stopped after 30m0s with no activity (idle timeout) (stream ended: EOF)"}
}

// newLocalForge creates a bare repo at <root>/org/r.git with one commit on main.
func newLocalForge(t *testing.T) string {
	t.Helper()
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
	return root
}

func runLimitPipeline(t *testing.T, d limitDriver) (ExecutionOutcome, string) {
	t.Helper()
	forgeRoot := newLocalForge(t)
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: &fakePublishForge{}, Driver: d, MaxRepairs: 1, Containers: newHostContainers()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Do the thing","description":"x"}`,
	})
	branches, _ := exec.Command("git", "-C", filepath.Join(forgeRoot, "org", "r.git"), "branch", "--list").CombinedOutput()
	return out, string(branches)
}

func TestIdleStopKeepsFinishedWork(t *testing.T) {
	out, branches := runLimitPipeline(t, limitDriver{outcome: harnesses.OutcomeIdleTimeout, write: true})
	if out.Phase != "pr_opened" || out.FinalState != store.WorkStateDone {
		t.Fatalf("outcome = %+v, want pr_opened/done (work collected after the limit stop)", out)
	}
	if !strings.Contains(branches, "vapula/r-1") {
		t.Fatalf("branch with the worker's changes was not pushed: %q", branches)
	}
}

func TestIdleStopWithoutChangesReportsTheLimit(t *testing.T) {
	out, _ := runLimitPipeline(t, limitDriver{outcome: harnesses.OutcomeIdleTimeout})
	if out.ErrorKind != string(harnesses.OutcomeIdleTimeout) || out.FinalState != store.WorkStateFailed {
		t.Fatalf("outcome = %+v, want failed/idle_timeout", out)
	}
	if !strings.HasPrefix(out.ErrorDetail, "worker was stopped after") {
		t.Fatalf("detail must name the limit, got %q", out.ErrorDetail)
	}
}

func TestOOMHandsBackToOwnerNotModelFailure(t *testing.T) {
	out, branches := runLimitPipeline(t, limitDriver{outcome: harnesses.OutcomeOOM, write: true})
	if out.ErrorKind != "oom" || out.Phase != "worker_oom" || out.FinalState != store.WorkStateNeedsOwner {
		t.Fatalf("outcome = %+v, want needs_owner/worker_oom/oom", out)
	}
	if strings.Contains(branches, "vapula/r-1") {
		t.Fatalf("partial work of an OOM-killed worker must not be pushed: %q", branches)
	}
}

func TestModelUnavailableRequeuesInsteadOfFailing(t *testing.T) {
	out, _ := runLimitPipeline(t, limitDriver{outcome: harnesses.OutcomeModelUnavailable})
	if out.FinalState != store.WorkStateQueued || out.Phase != "model_unavailable" {
		t.Fatalf("outcome = %+v, want queued/model_unavailable", out)
	}
}
