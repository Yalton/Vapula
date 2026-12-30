package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/store"
)

// pushBranch adds a branch holding file to the local forge's org/r.
func pushBranch(t *testing.T, forgeRoot, branch, file string) {
	t.Helper()
	bare := filepath.Join(forgeRoot, "org", "r.git")
	seed := t.TempDir()
	for _, args := range [][]string{
		{"clone", "-q", bare, seed},
		{"-C", seed, "checkout", "-q", "-b", branch},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	_ = os.WriteFile(filepath.Join(seed, file), []byte("saved\n"), 0o644)
	for _, args := range [][]string{
		{"-C", seed, "add", "-A"},
		{"-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "saved work"},
		{"-C", seed, "push", "-q", "origin", branch},
	} {
		if out, err := exec.Command("git", args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
}

// A job told to start from another branch of its repository starts from that
// branch's head, which vapulad fetches for the worker; its PR holds the saved
// work and the new work (vap-oedy).
func TestAJobStartsFromAnotherBranch(t *testing.T) {
	forgeRoot := newForgeWithVerify(t, "true")
	pushBranch(t, forgeRoot, "saved/d-1", "saved.txt")
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}}}
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: &fakePublishForge{}, Driver: d, MaxRepairs: 2, Containers: newHostContainers()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Carry on","description":"x","start_from":"saved/d-1"}`,
	})
	if out.Phase != "pr_opened" {
		t.Fatalf("outcome = %+v", out)
	}
	if len(d.prompts) == 0 || !strings.Contains(d.prompts[0], "already holds the earlier work") {
		t.Fatalf("first prompt = %q, want the continued-branch note", d.prompts)
	}
	files, _ := exec.Command("git", "-C", filepath.Join(forgeRoot, "org", "r.git"), "ls-tree", "-r", "--name-only", "vapula/r-1").CombinedOutput()
	if !strings.Contains(string(files), "saved.txt") || !strings.Contains(string(files), "work.txt") {
		t.Fatalf("published files = %q, want the saved and the new work", files)
	}
}

// A start_from branch the forge does not have stops the job before the agent
// runs, naming the branch.
func TestAMissingStartFromBranchStopsTheJob(t *testing.T) {
	forgeRoot := newForgeWithVerify(t, "true")
	d := &turnDriver{}
	g := GitPipelineExecutor{ForgeURL: forgeRoot, Forge: &fakePublishForge{}, Driver: d, MaxRepairs: 2, Containers: newHostContainers()}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Carry on","description":"x","start_from":"saved/gone"}`,
	})
	if len(d.prompts) != 0 || !strings.Contains(out.ErrorDetail, "saved/gone") {
		t.Fatalf("outcome = %+v after %d turns", out, len(d.prompts))
	}
}
