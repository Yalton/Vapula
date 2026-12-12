package scheduler

import (
	"context"
	"os/exec"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

func walkJob(t *testing.T, files map[string]string) (ExecutionOutcome, *ciDriver, *fakePublishForge, string) {
	t.Helper()
	// verify_command false: a walk that ran verify would fail.
	root, bare := seedRepo(t, `{"verify_command": "false", "try_command": "./run --demo", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forge := &fakePublishForge{prs: map[int]adapters.PullRequest{}}
	d := &ciDriver{files: map[string]map[string]string{"": files}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir()}
	payload, err := intake.WalkItemPayload(intake.WalkPayload{Database: "r", Round: 2,
		Epic:     intake.WalkBead{ID: "r-9", Title: "Quizzes", Description: "Take a quiz."},
		Children: []intake.WalkBead{{ID: "r-9.1", Title: "Quiz page"}}, Previous: []string{"Quiz errors"}})
	if err != nil {
		t.Fatal(err)
	}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "walk:org/r:r-9:3", SourceKind: SourceKindWalk, ExternalID: "r-9-walk-3", EpicID: "r-9", Repo: "org/r", PayloadJSON: payload,
	})
	branches, _ := exec.Command("git", "-C", bare, "branch", "--list").Output()
	return out, d, forge, string(branches)
}

// vap-ygek.5.5: a walk runs the walk prompt, is never verified or published,
// and ends with the judged result.
func TestAWalkJudgesItsResultAndPublishesNothing(t *testing.T) {
	out, d, forge, branches := walkJob(t, map[string]string{
		intake.WalkResultFile: `{"journeys": [{"name": "take a quiz", "result": "fail", "observed": "500"}],
			"bugs": [{"title": "Quiz page errors", "body": "open /quiz: 500"}]}`,
		"scratch.txt": "the walker changed a file it was told not to\n",
	})
	if out.FinalState != store.WorkStateDone || out.Phase != PhaseWalked || out.ErrorKind != intake.WalkBugs {
		t.Fatalf("outcome = %+v; want done %s %s", out, PhaseWalked, intake.WalkBugs)
	}
	if out.Walk == nil || len(out.Walk.Bugs) != 1 || out.Walk.Bugs[0].Title != "Quiz page errors" {
		t.Fatalf("walk = %+v; want the one bug", out.Walk)
	}
	if !strings.Contains(out.ErrorDetail, "Journey walk 2: 0 of 1 journeys passed; 1 bug filed.") {
		t.Fatalf("detail = %q", out.ErrorDetail)
	}
	prompt := d.runs[0].Prompt
	for _, want := range []string{"Epic r-9: Quizzes", "r-9.1: Quiz page", "Quiz errors", "This repository starts its program with: ./run --demo", intake.WalkResultFile} {
		if !strings.Contains(prompt, want) {
			t.Fatalf("prompt lacks %q:\n%s", want, prompt)
		}
	}
	if strings.Contains(prompt, "Try what you built") {
		t.Fatal("a walk was given the try-it instruction")
	}
	if len(d.runs) != 1 {
		t.Fatalf("agent runs = %d; want 1 (no repair turn)", len(d.runs))
	}
	if len(forge.prBodies) != 0 || strings.Contains(branches, "vapula/") {
		t.Fatalf("a walk published: PRs %v, branches %q", forge.prBodies, branches)
	}
}

func TestAWalkWithoutAResultIsInvalid(t *testing.T) {
	out, _, _, _ := walkJob(t, map[string]string{"notes.txt": "forgot the result\n"})
	if out.FinalState != store.WorkStateDone || out.ErrorKind != intake.WalkInvalid ||
		!strings.Contains(out.ErrorDetail, "no "+intake.WalkResultFile+" was written") {
		t.Fatalf("outcome = %+v; want done invalid, no result", out)
	}
}

func TestACleanWalk(t *testing.T) {
	out, _, _, _ := walkJob(t, map[string]string{
		intake.WalkResultFile: `{"journeys": [{"name": "take a quiz", "result": "pass"}], "bugs": []}`,
	})
	if out.ErrorKind != intake.WalkClean || out.Walk == nil || out.Walk.Outcome != intake.WalkClean {
		t.Fatalf("outcome = %+v; want clean", out)
	}
}
