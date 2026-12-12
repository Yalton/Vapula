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

// pushEarlierAttempt puts an earlier attempt's commit on the job's branch of bare.
func pushEarlierAttempt(t *testing.T, root, bare, job string) {
	t.Helper()
	seed := filepath.Join(root, "seed")
	_ = os.WriteFile(filepath.Join(seed, "earlier.txt"), []byte("earlier work\n"), 0o644)
	for _, args := range [][]string{
		{"-C", seed, "checkout", "-q", "-b", BranchName(job)},
		{"-C", seed, "add", "."},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "earlier attempt"},
		{"-C", seed, "push", "-q", bare, BranchName(job)},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
}

// A job that runs again after opening a pull request, on a retry or an owner's
// follow-up message, continues from its branch: the earlier work stays in the PR
// instead of being force-pushed away (vap-ygek.36).
func TestARerunContinuesTheJobsOpenBranch(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "true"}`)
	pushEarlierAttempt(t, root, bare, "r-1")
	forge := &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}
	d := &ciDriver{files: map[string]map[string]string{"": {"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir()}

	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r", PRNumber: 7,
		PayloadJSON: `{"title":"Add work.txt","description":"Add it."}`,
	})
	if out.FinalState != store.WorkStateDone {
		t.Fatalf("outcome = %+v; want done", out)
	}
	ref := "refs/heads/main"
	if _, err := exec.Command("git", "-C", bare, "rev-parse", "--verify", "refs/heads/"+BranchName("r-1")).CombinedOutput(); err == nil {
		ref = "refs/heads/" + BranchName("r-1")
	}
	files, err := exec.Command("git", "-C", bare, "ls-tree", "--name-only", ref).CombinedOutput()
	if err != nil || !strings.Contains(string(files), "earlier.txt") || !strings.Contains(string(files), "work.txt") {
		t.Fatalf("%s holds %q (%v); want the earlier work and the new", ref, files, err)
	}
	if !strings.Contains(d.runs[0].Prompt, "already holds the earlier work") {
		t.Fatalf("the agent was not told it continues its branch: %q", d.runs[0].Prompt)
	}
}

// A rerun whose agent changes nothing, because the fix was outside the repository
// (a tool missing from the worker, say), still verifies and publishes the branch's
// earlier work rather than ending with no change (vap-ygek.36).
func TestARerunThatChangesNothingStillPublishesTheBranch(t *testing.T) {
	root, bare := seedRepo(t, `{"verify_command": "test -f earlier.txt"}`)
	pushEarlierAttempt(t, root, bare, "d-9")
	forge := &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}
	d := &ciDriver{files: map[string]map[string]string{}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir()}

	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "direct:d-9", SourceKind: "direct", ExternalID: "d-9", Repo: "org/r", PRNumber: 7,
		PayloadJSON: `{"thread_id":"d-9","instruction":"Make the check pass","follow_ups":["Docker is installed now"]}`,
	})
	if out.FinalState != store.WorkStateDone || out.Phase == "no_change_needed" {
		t.Fatalf("outcome = %+v; want the earlier work verified and published", out)
	}
	if !strings.Contains(d.runs[0].Prompt, "Docker is installed now") {
		t.Fatalf("the follow-up is not in the prompt: %q", d.runs[0].Prompt)
	}
}
