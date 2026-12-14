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

// answerDriver finishes without touching the checkout and gives an answer.
type answerDriver struct{ answer string }

func (d answerDriver) Run(context.Context, harnesses.RunSpec, harnesses.EventSink) harnesses.RunResult {
	return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: d.answer}
}

// A direct job whose agent decides no change is needed ends blocked with the
// agent's answer, not done: owners and supervisors read done as finished and
// would never act on it (CIT-215; d-dc555c4c7a5f was told to change nothing,
// did so, and showed as failed before that, and d-870a1f8f038a showed done).
// A bead sent to change something still fails, quoting the agent.
func TestNoChangeDirectJobEndsBlockedWithTheAgentsAnswer(t *testing.T) {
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
	const answer = "No change is needed. The smoke test passed."
	g := GitPipelineExecutor{ForgeURL: root, Forge: &fakePublishForge{}, Driver: answerDriver{answer}, Containers: newHostContainers(), JobsDir: t.TempDir()}

	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "direct:d-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		PayloadJSON: `{"instruction":"Reply that no change is needed and make no commit."}`,
	})
	if out.FinalState != store.WorkStateBlocked || out.Phase != PhaseNoChangeNeeded || out.ErrorDetail != "No change made: "+answer || out.PRNumber != 0 {
		t.Fatalf("direct job outcome = %+v, want blocked, %s, with the agent's answer and no PR", out, PhaseNoChangeNeeded)
	}

	out = g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Fix the thing","description":"Fix it."}`,
	})
	if out.FinalState != store.WorkStateFailed || out.ErrorKind != "no_changes" || !strings.HasSuffix(out.ErrorDetail, "the agent said: "+answer) {
		t.Fatalf("bead outcome = %+v, want failed no_changes quoting the agent", out)
	}
}
