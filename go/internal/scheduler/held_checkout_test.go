package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A change the tamper guard stopped is never pushed, so the owner can only
// look at it in the job's checkout. It is kept after the job ends, with
// vapulad's git directory, not the one the worker wrote (vap-ygek.15.4).
func TestAJobWaitingForTheOwnerKeepsItsCheckout(t *testing.T) {
	needPython(t)
	root, _ := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	state := t.TempDir()
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: &ciDriver{files: map[string]map[string]string{"": {
		"tests/test_x.py":       hashlibFake,
		".git/hooks/pre-commit": "#!/bin/sh\ntouch \"$HOME/planted\"\n",
	}}}, Containers: newHostContainers(), JobsDir: filepath.Join(state, "jobs")}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work","description":"Add it."}`,
	})
	if out.FinalState != store.WorkStateNeedsOwner || out.Cleanup == nil {
		t.Fatalf("outcome %+v; want needs_owner from the tamper guard", out)
	}
	out.Cleanup(out.FinalState)
	if left, _ := os.ReadDir(g.JobsDir); len(left) != 0 {
		t.Fatalf("job directories left: %v", left)
	}
	held, _ := filepath.Glob(filepath.Join(state, "held-checkouts", "*"))
	if len(held) != 1 || !strings.Contains(out.ErrorDetail, held[0]) {
		t.Fatalf("held %v; detail %q should name it", held, out.ErrorDetail)
	}
	if b, err := os.ReadFile(filepath.Join(held[0], "tests", "test_x.py")); err != nil || string(b) != hashlibFake {
		t.Fatalf("the stopped change is not in the kept checkout: %v", err)
	}
	if _, err := os.Stat(filepath.Join(held[0], ".git", "hooks", "pre-commit")); err == nil {
		t.Fatal("the kept checkout has the worker's git directory")
	}
	if b, err := exec.Command("git", "-C", held[0], "status", "--porcelain").CombinedOutput(); err != nil ||
		!strings.Contains(string(b), "tests/") {
		t.Fatalf("git status in the kept checkout: %v %s", err, b)
	}

	// A job that ends any other way keeps nothing.
	if g.holdsCheckout(ExecutionOutcome{FinalState: store.WorkStateDone}, held[0]) {
		t.Fatal("a done job would keep its checkout")
	}
}
