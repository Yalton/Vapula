package scheduler

import (
	"context"
	"os/exec"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// elfCoreBytes is the start of a 64-bit little-endian ELF core file.
var elfCoreBytes = "\x7fELF\x02\x01\x01" + strings.Repeat("\x00", 9) + "\x04\x00" + strings.Repeat("\x00", 46)

func coreJob(t *testing.T, files map[string]string) (ExecutionOutcome, string) {
	t.Helper()
	root, bare := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	d := &ciDriver{files: map[string]map[string]string{"": files}}
	g := GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), JobsDir: t.TempDir(), ResolveAgent: frontierAuthor}
	out := g.ExecuteWorkItem(context.Background(), &store.WorkItem{AgentID: "nova",
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r",
		PayloadJSON: `{"title":"Add work.txt","description":"Add it."}`,
	})
	tree, _ := exec.Command("git", "-C", bare, "ls-tree", "-r", "--name-only", "vapula/r-1").Output()
	return out, string(tree)
}

// A core dump a crash left in the checkout is never published (vap-ygek.5).
func TestACoreDumpIsNotPublished(t *testing.T) {
	out, tree := coreJob(t, map[string]string{"work.txt": "x\n", "core.1234": "dump", "x.bin": elfCoreBytes})
	if out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged", out)
	}
	if !strings.Contains(tree, "work.txt") || strings.Contains(tree, "core.1234") || strings.Contains(tree, "x.bin") {
		t.Fatalf("published files = %q; want work.txt without the core dumps", tree)
	}
}

// A change that is only a core dump is no change, and says so.
func TestAChangeThatIsOnlyACoreDumpIsNoChange(t *testing.T) {
	out, _ := coreJob(t, map[string]string{"core": "dump"})
	if out.FinalState != store.WorkStateFailed || out.ErrorKind != "no_changes" || !strings.Contains(out.ErrorDetail, "core dumps or generated files (core)") {
		t.Fatalf("outcome = %+v; want failed no_changes naming the core dump", out)
	}
}

// Bytecode and packaging metadata a run leaves beside the source are not
// published when the repository has no .gitignore for them (vap-ygek.33).
func TestGeneratedFilesAreNotPublished(t *testing.T) {
	out, tree := coreJob(t, map[string]string{
		"work.txt": "x\n", "tests/__pycache__/test_a.cpython-313.pyc": "bc", "lib/old.pyc": "bc",
		"pkg.egg-info/PKG-INFO": "Name: pkg\n",
	})
	if out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged", out)
	}
	if !strings.Contains(tree, "work.txt") || strings.Contains(tree, "pyc") || strings.Contains(tree, "egg-info") {
		t.Fatalf("published files = %q; want work.txt without generated files", tree)
	}
}
