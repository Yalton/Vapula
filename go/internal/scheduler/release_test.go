package scheduler

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/store"
)

// releaseFixture is a forge with main and a working clone positioned at base.
func releaseFixture(t *testing.T) (GitPipelineExecutor, *store.WorkItem, string, string, string) {
	t.Helper()
	root, origin := seedRepo(t, `{}`)
	g := GitPipelineExecutor{JobsDir: filepath.Join(root, "jobs"), ForgeURL: root, Forge: &baseForge{fakePublishForge: &fakePublishForge{}}, ForgeToken: "tok"}
	item := &store.WorkItem{ID: "direct:d-g", SourceKind: "direct", Repo: "org/r", ExternalID: "d-g"}
	work := filepath.Join(root, "work")
	gitIn(t, root, "clone", "-q", origin, work)
	gitIn(t, work, "config", "user.name", "t")
	gitIn(t, work, "config", "user.email", "t@example.com")
	return g, item, work, gitIn(t, work, "rev-parse", "HEAD"), origin
}

// holdTestBundle stores work's current changes as a held bundle for item.
func holdTestBundle(t *testing.T, g GitPipelineExecutor, item *store.WorkItem, work, fork string) {
	t.Helper()
	gitIn(t, work, "add", "-A")
	gitIn(t, work, "commit", "-q", "-m", "held work")
	tree := gitIn(t, work, "rev-parse", "HEAD^{tree}")
	gitIn(t, work, "update-ref", heldRef, "HEAD")
	dir := g.heldDir("held-work")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	gitIn(t, work, "bundle", "create", "-q", filepath.Join(dir, filepath.Base(g.namedJobDir(item))+"@"+fork+"@"+tree+".bundle"), fork+".."+heldRef)
}

func releasedBranches(t *testing.T, origin string) string {
	out, _ := exec.Command("git", "--git-dir", origin, "branch", "--list", "vapula/*").Output()
	return strings.TrimSpace(string(out))
}

// vap-qu5n: a release squashes the job's own commits with its uncommitted
// work, and leaves out the try-it evidence and generated files, as a
// published change does.
func TestReleaseLeavesOutWhatPublishingDrops(t *testing.T) {
	g, item, work, fork, origin := releaseFixture(t)
	writeFiles(t, work, map[string]string{"a.txt": "first turn\n"})
	gitIn(t, work, "add", "a.txt")
	gitIn(t, work, "commit", "-q", "-m", "wip: verify turn 1")
	writeFiles(t, work, map[string]string{
		"a.txt": "the agent's work\n", "b.txt": "new\n",
		tryItRoot + "/record.md": "tried it\n", "pkg/__pycache__/m.cpython-312.pyc": "bytecode",
	})
	holdTestBundle(t, g, item, work, fork)
	branch, err := g.Release(context.Background(), item, "d-g")
	if err != nil {
		t.Fatal(err)
	}
	files := gitIn(t, work, "--git-dir", origin, "ls-tree", "-r", "--name-only", branch)
	if files != ".fleet.json\na.txt\nb.txt" {
		t.Fatalf("released files:\n%s\nwant .fleet.json, a.txt and b.txt only", files)
	}
	if got := gitIn(t, work, "--git-dir", origin, "show", branch+":a.txt"); got != "the agent's work" {
		t.Fatalf("a.txt = %q", got)
	}
	if n := gitIn(t, work, "--git-dir", origin, "rev-list", "--count", "main.."+branch); n != "1" {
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
	g, item, work, fork, origin := releaseFixture(t)
	writeFiles(t, work, map[string]string{"tests/test_x.py": hashlibFake})
	holdTestBundle(t, g, item, work, fork)
	if _, err := g.Release(context.Background(), item, "d-g"); !errors.Is(err, ErrReleaseRefused) || !strings.Contains(err.Error(), "tamper with the standard library") {
		t.Fatalf("err = %v; want the tamper guard's refusal", err)
	}
	if b := releasedBranches(t, origin); b != "" {
		t.Fatalf("pushed %s", b)
	}

	g, item, work, fork, origin = releaseFixture(t)
	writeFiles(t, work, map[string]string{tryItRoot + "/record.md": "tried it\n"})
	holdTestBundle(t, g, item, work, fork)
	if _, err := g.Release(context.Background(), item, "d-g"); !errors.Is(err, ErrNothingToRelease) {
		t.Fatalf("evidence only: err = %v; want nothing to release", err)
	}
	if b := releasedBranches(t, origin); b != "" {
		t.Fatalf("pushed %s", b)
	}
}
