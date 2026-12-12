package scheduler

import (
	"context"
	"errors"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/store"
)

// releaseFixture is a forge with main, and the checkout a stopped job left
// for item, one commit behind nothing.
func releaseFixture(t *testing.T) (GitPipelineExecutor, *store.WorkItem, string, string) {
	t.Helper()
	root := t.TempDir()
	g := GitPipelineExecutor{JobsDir: filepath.Join(root, "jobs"), ForgeURL: "http://forge.example", ForgeToken: "tok"}
	item := &store.WorkItem{ID: "direct:d-g", SourceKind: "direct", Repo: "org/a", ExternalID: "d-g"}
	origin := filepath.Join(root, "origin.git")
	gitIn(t, root, "init", "-q", "--bare", "-b", "main", origin)
	held := g.HeldCheckoutDir(item)
	gitIn(t, root, "clone", "-q", origin, held)
	gitIn(t, held, "config", "user.name", "t")
	gitIn(t, held, "config", "user.email", "t@example.com")
	writeFiles(t, held, map[string]string{"a.txt": "base\n"})
	gitIn(t, held, "add", "-A")
	gitIn(t, held, "commit", "-q", "-m", "base")
	gitIn(t, held, "push", "-q", "origin", "HEAD:main")
	gitIn(t, held, "fetch", "-q", "origin")
	return g, item, held, origin
}

func releasedBranches(t *testing.T, origin string) string {
	out, _ := exec.Command("git", "--git-dir", origin, "branch", "--list", "vapula/*").Output()
	return strings.TrimSpace(string(out))
}

// vap-qu5n: a release squashes the job's own commits with its uncommitted
// work, and leaves out the try-it evidence and generated files, as a
// published change does.
func TestReleaseLeavesOutWhatPublishingDrops(t *testing.T) {
	g, item, held, origin := releaseFixture(t)
	writeFiles(t, held, map[string]string{"a.txt": "first turn\n"})
	gitIn(t, held, "commit", "-q", "-am", "wip: verify turn 1")
	writeFiles(t, held, map[string]string{
		"a.txt": "the agent's work\n", "b.txt": "new\n",
		tryItRoot + "/record.md": "tried it\n", "pkg/__pycache__/m.cpython-312.pyc": "bytecode",
	})
	branch, err := g.Release(context.Background(), item, "d-g")
	if err != nil {
		t.Fatal(err)
	}
	files := gitIn(t, held, "--git-dir", origin, "ls-tree", "-r", "--name-only", branch)
	if files != "a.txt\nb.txt" {
		t.Fatalf("released files:\n%s\nwant a.txt and b.txt only", files)
	}
	if got := gitIn(t, held, "--git-dir", origin, "show", branch+":a.txt"); got != "the agent's work" {
		t.Fatalf("a.txt = %q", got)
	}
	if n := gitIn(t, held, "--git-dir", origin, "rev-list", "--count", "main.."+branch); n != "1" {
		t.Fatalf("%s commits on the released branch; want the work as one", n)
	}
	if _, err := g.Release(context.Background(), item, "d-g"); !errors.Is(err, ErrNothingToRelease) {
		t.Fatalf("second release err = %v; want nothing to release", err)
	}
}

// A change the tamper guard stops, or one that is only evidence, is not
// pushed.
func TestReleaseRefusesWhatTheGuardsStop(t *testing.T) {
	needPython(t)
	g, item, held, origin := releaseFixture(t)
	writeFiles(t, held, map[string]string{"tests/test_x.py": hashlibFake})
	if _, err := g.Release(context.Background(), item, "d-g"); !errors.Is(err, ErrReleaseRefused) || !strings.Contains(err.Error(), "tamper with the standard library") {
		t.Fatalf("err = %v; want the tamper guard's refusal", err)
	}
	if b := releasedBranches(t, origin); b != "" {
		t.Fatalf("pushed %s", b)
	}

	g, item, held, origin = releaseFixture(t)
	writeFiles(t, held, map[string]string{tryItRoot + "/record.md": "tried it\n"})
	if _, err := g.Release(context.Background(), item, "d-g"); !errors.Is(err, ErrNothingToRelease) {
		t.Fatalf("evidence only: err = %v; want nothing to release", err)
	}
	if b := releasedBranches(t, origin); b != "" {
		t.Fatalf("pushed %s", b)
	}
}
