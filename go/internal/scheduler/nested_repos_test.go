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

// makeNestedRepo makes sub/ in the checkout a repository with one commit,
// the way an agent's git init or git clone would.
func makeNestedRepo(gitDir string) {
	sub := filepath.Join(filepath.Dir(gitDir), "sub")
	_ = exec.Command("git", "init", "-q", sub).Run()
	_ = os.WriteFile(filepath.Join(sub, "lib.txt"), []byte("x\n"), 0o644)
	_ = exec.Command("git", "-C", sub, "add", "lib.txt").Run()
	_ = exec.Command("git", "-C", sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x").Run()
}

func runNestedJob(t *testing.T, files map[string]string) (ExecutionOutcome, *fakePublishForge, string) {
	t.Helper()
	root, bare := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	pub := &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}
	d := &plantDriver{ciDriver: ciDriver{files: map[string]map[string]string{"": files}}, plant: makeNestedRepo}
	g := GitPipelineExecutor{ForgeURL: root, Forge: &baseForge{fakePublishForge: pub}, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work","description":"Add it."}`,
	})
	return out, pub, bare
}

// A repository the agent makes inside the checkout is not published as a
// bare gitlink; the PR says it was left out (vap-xl72).
func TestARepositoryMadeInsideTheCheckoutIsLeftOutOfThePR(t *testing.T) {
	out, pub, bare := runNestedJob(t, map[string]string{"work.txt": "x\n"})
	if out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want the job's own work merged", out)
	}
	tree, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "vapula/r-1").Output()
	if strings.Contains(string(tree), "160000") || strings.Contains(string(tree), "sub") || !strings.Contains(string(tree), "work.txt") {
		t.Fatalf("published tree:\n%s\nwant work.txt and no sub gitlink", tree)
	}
	if len(pub.prBodies) == 0 || !strings.Contains(pub.prBodies[0], "Not published:") || !strings.Contains(pub.prBodies[0], "`sub`") {
		t.Fatalf("PR bodies = %q; want sub named as not published", pub.prBodies)
	}
}

// When the nested repository is the only change, the job says so.
func TestANestedRepositoryAloneIsNoChange(t *testing.T) {
	out, _, _ := runNestedJob(t, map[string]string{})
	if out.Phase != "no_changes" || !strings.Contains(out.ErrorDetail, "separate git repository") {
		t.Fatalf("outcome = %+v; want no_changes naming the nested repository", out)
	}
}
