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

// claimDriver changes nothing, writes the already-done note naming commit,
// and answers; it records whether its prompt asked for the note.
type claimDriver struct {
	commit string
	asked  *bool
}

func (d claimDriver) Run(_ context.Context, spec harnesses.RunSpec, _ harnesses.EventSink) harnesses.RunResult {
	*d.asked = strings.Contains(spec.Prompt, "Already done: <commit>")
	dir := filepath.Join(spec.WorkspaceDir, tryItRoot)
	_ = os.MkdirAll(dir, 0o755)
	_ = os.WriteFile(filepath.Join(dir, "already-done.md"), []byte("Already done: "+d.commit+"\nThe fix is in the main branch already.\n"), 0o644)
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: "The work is already on main."}
}

// seedMainRepo makes org/r.git under root with one commit on main and returns
// that commit.
func seedMainRepo(t *testing.T, root string) string {
	t.Helper()
	bare := filepath.Join(root, "org", "r.git")
	seed := filepath.Join(root, "seed")
	for _, args := range [][]string{
		{"init", "-q", "--bare", "-b", "main", bare},
		{"init", "-q", "-b", "main", seed},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "the fix"},
		{"-C", seed, "push", "-q", bare, "main"},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	out, err := exec.Command("git", "-C", seed, "rev-parse", "HEAD").Output()
	if err != nil {
		t.Fatal(err)
	}
	return strings.TrimSpace(string(out))
}

// A direct job whose agent names the commit on the default branch that
// already has the work ends done, so its order closes; a commit Vapula
// cannot find there leaves the job with the owner, saying so (vap-9jlf).
func TestADirectJobWhoseWorkIsAlreadyThereEndsDone(t *testing.T) {
	root := t.TempDir()
	head := seedMainRepo(t, root)
	run := func(commit string) (ExecutionOutcome, bool) {
		asked := false
		g := GitPipelineExecutor{ForgeURL: root, Forge: &fakePublishForge{}, Driver: claimDriver{commit, &asked}, Containers: newHostContainers(), JobsDir: t.TempDir()}
		out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
			ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
			PayloadJSON: `{"instruction":"Fix the thing."}`,
		})
		return out, asked
	}

	out, asked := run(head[:10])
	if !asked {
		t.Fatal("the direct job's prompt does not ask for the already-done note")
	}
	if out.FinalState != store.WorkStateDone || out.Phase != PhaseAlreadyDone || out.PRNumber != 0 ||
		out.ErrorDetail != "Already done on main at "+head[:12]+". The fix is in the main branch already." {
		t.Fatalf("verified claim outcome = %+v, want done, %s", out, PhaseAlreadyDone)
	}

	out, _ = run("deadbeefcafe")
	if out.FinalState != store.WorkStateBlocked || out.Phase != PhaseNoChangeNeeded ||
		!strings.Contains(out.ErrorDetail, "could not find that commit on main") ||
		!strings.HasSuffix(out.ErrorDetail, "The agent said: The work is already on main.") {
		t.Fatalf("unverified claim outcome = %+v, want blocked for the owner, saying what could not be found", out)
	}
}
