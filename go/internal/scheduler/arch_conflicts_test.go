package scheduler

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// fakeArcChecks stands in for the job's worker: regenerateArch writes the
// block arc would, from the files in the tree.
type fakeArcChecks struct {
	repoDir             string
	regenerated, verify int
	fail                bool
}

func (f *fakeArcChecks) reverify(context.Context) error { f.verify++; return nil }
func (f *fakeArcChecks) canRegenerateArch() bool        { return true }
func (f *fakeArcChecks) regenerateArch(context.Context) error {
	f.regenerated++
	if f.fail {
		_ = os.WriteFile(filepath.Join(f.repoDir, "architecture", "half.c4"), []byte("partial"), 0o644)
		return errors.New("arc: boom")
	}
	entries, _ := os.ReadDir(filepath.Join(f.repoDir, "src"))
	return os.WriteFile(filepath.Join(f.repoDir, "architecture", "app.c4"), []byte(arcMap(len(entries), "notes\n")), 0o644)
}

func arcMap(files int, notes string) string {
	return "// arc:likec4:begin\nmodel { app = component 'app' { technology '" + strings.Repeat("I", files) + " files' } }\n// arc:likec4:end\n" + notes
}

func git(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@x", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@x")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v: %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func write(t *testing.T, dir, name, text string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(filepath.Join(dir, name)), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, name), []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
}

// archConflictRepo is a job checkout on branch job, whose base (main) moved
// on: both added a source file and so changed the map's generated block.
// prNotes is the job's hand-written text outside the block.
func archConflictRepo(t *testing.T, prNotes string, fixture ...bool) string {
	t.Helper()
	t.Setenv("GIT_AUTHOR_NAME", "t")
	t.Setenv("GIT_AUTHOR_EMAIL", "t@x")
	t.Setenv("GIT_COMMITTER_NAME", "t")
	t.Setenv("GIT_COMMITTER_EMAIL", "t@x")
	origin := t.TempDir()
	git(t, origin, "init", "-q", "--bare", "-b", "main")
	dir := t.TempDir()
	git(t, dir, "init", "-q", "-b", "main")
	git(t, dir, "remote", "add", "origin", origin)
	write(t, dir, "src/a.go", "package a\n")
	write(t, dir, "architecture/app.c4", arcMap(1, "notes\n"))
	quoted := len(fixture) > 0 && fixture[0] // a test fixture that quotes arc's markers
	if quoted {
		write(t, dir, "src/x_test.go", arcMap(1, ""))
	}
	git(t, dir, "add", "-A")
	git(t, dir, "commit", "-q", "-m", "base")
	git(t, dir, "push", "-q", "origin", "main")
	git(t, dir, "checkout", "-q", "-b", "job")
	write(t, dir, "src/job.go", "package a\n")
	write(t, dir, "architecture/app.c4", arcMap(2, prNotes))
	if quoted {
		write(t, dir, "src/x_test.go", arcMap(9, ""))
	}
	git(t, dir, "add", "-A")
	git(t, dir, "commit", "-q", "-m", "job")
	git(t, dir, "push", "-q", "origin", "job")
	// Two files merged on main meanwhile.
	git(t, dir, "checkout", "-q", "main")
	write(t, dir, "src/other.go", "package a\n")
	write(t, dir, "src/other2.go", "package a\n")
	write(t, dir, "architecture/app.c4", arcMap(3, "notes\n"))
	if quoted {
		write(t, dir, "src/x_test.go", arcMap(7, ""))
	}
	git(t, dir, "add", "-A")
	git(t, dir, "commit", "-q", "-m", "other")
	git(t, dir, "push", "-q", "origin", "main")
	git(t, dir, "checkout", "-q", "job")
	git(t, dir, "reset", "-q", "--hard", "origin/job")
	return dir
}

// A rebase that conflicts only in arc's generated block finishes, arc
// rewrites the block from the rebased tree, and the branch is pushed
// (vap-h959).
func TestRebaseResolvesAnArcOnlyConflict(t *testing.T) {
	dir := archConflictRepo(t, "notes\n")
	checks := &fakeArcChecks{repoDir: dir}
	sha, err := GitPipelineExecutor{}.rebaseAndReverify(context.Background(), dir, "", "job", "main", "origin/job", checks)
	if err != nil {
		t.Fatalf("rebase: %v", err)
	}
	if checks.regenerated != 1 || checks.verify != 1 {
		t.Fatalf("regenerated %d, verified %d; want 1, 1", checks.regenerated, checks.verify)
	}
	got, _ := os.ReadFile(filepath.Join(dir, "architecture", "app.c4"))
	if string(got) != arcMap(4, "notes\n") {
		t.Fatalf("map = %q", got)
	}
	if remote := git(t, dir, "rev-parse", "origin/job"); remote != sha {
		t.Fatalf("pushed %s, rebased %s", remote, sha)
	}
	if log := git(t, dir, "log", "--format=%s", "origin/main..job"); log != "chore(arch): regenerate the architecture map after rebasing onto main\njob" {
		t.Fatalf("log = %q", log)
	}
	if git(t, dir, "status", "--porcelain") != "" {
		t.Fatal("the checkout is not clean")
	}
}

// A job that also changed the hand-written text of the map is not resolved:
// the rebase is aborted and left for the owner, as before.
func TestRebaseLeavesAConflictOutsideTheArcBlock(t *testing.T) {
	dir := archConflictRepo(t, "notes\nthe job's own notes\n")
	before := git(t, dir, "rev-parse", "HEAD")
	checks := &fakeArcChecks{repoDir: dir}
	_, err := GitPipelineExecutor{}.rebaseAndReverify(context.Background(), dir, "", "job", "main", "origin/job", checks)
	if err == nil || !strings.Contains(err.Error(), "conflicted") {
		t.Fatalf("err = %v, want the conflict", err)
	}
	if checks.regenerated != 0 || rebaseInProgress(context.Background(), dir, "") || git(t, dir, "rev-parse", "HEAD") != before {
		t.Fatal("the rebase was not aborted cleanly")
	}
}

// Without a worker to run arc in, nothing is resolved.
func TestRebaseWithoutChecksAbortsAnArcConflict(t *testing.T) {
	dir := archConflictRepo(t, "notes\n")
	if _, err := (GitPipelineExecutor{}).rebaseAndReverify(context.Background(), dir, "", "job", "main", "origin/job", nil); err == nil {
		t.Fatal("want the conflict")
	}
	if rebaseInProgress(context.Background(), dir, "") {
		t.Fatal("the rebase was left in progress")
	}
}

func TestWithoutArcBlock(t *testing.T) {
	for _, c := range []struct {
		in, want string
		ok       bool
	}{
		{"a\n// arc:likec4:begin\nx\n// arc:likec4:end\nb\n", "a\n\nb\n", true},
		{"no block\n", "no block\n", false},
		{"// arc:likec4:begin\nunterminated\n", "// arc:likec4:begin\nunterminated\n", false},
	} {
		if got, ok := withoutArcBlock(c.in, likeC4Block); got != c.want || ok != c.ok {
			t.Errorf("withoutArcBlock(%q) = %q, %v", c.in, got, ok)
		}
	}
}

// A job commit that changed only the map is left empty by taking the base's
// version, and is skipped.
func TestRebaseSkipsACommitThatOnlyRegeneratedTheMap(t *testing.T) {
	dir := archConflictRepo(t, "notes\n")
	write(t, dir, "architecture/app.c4", arcMap(5, "notes\n"))
	git(t, dir, "commit", "-q", "-am", "arc sync")
	checks := &fakeArcChecks{repoDir: dir}
	if _, err := (GitPipelineExecutor{}).rebaseAndReverify(context.Background(), dir, "", "job", "main", "origin/job", checks); err != nil {
		t.Fatalf("rebase: %v", err)
	}
	if log := git(t, dir, "log", "--format=%s", "origin/main..job"); log != "chore(arch): regenerate the architecture map after rebasing onto main\njob" {
		t.Fatalf("log = %q", log)
	}
}

func TestArcBlockOnlyInArcsOwnFiles(t *testing.T) {
	for path, want := range map[string]bool{"architecture/app.c4": true, "ARCHITECTURE.md": true,
		"src/x_test.go": false, "docs/ARCHITECTURE.md": false, "architecture/sub/x.c4": false, "architecture/notes.md": false} {
		if _, ok := arcBlockOf(path); ok != want {
			t.Errorf("arcBlockOf(%s) = %v", path, ok)
		}
	}
}

// A conflicted file outside arc's own, even one that quotes the markers, is
// never resolved: with the map conflicting too, the rebase still aborts.
func TestRebaseLeavesAConflictInAFileThatQuotesTheMarkers(t *testing.T) {
	dir := archConflictRepo(t, "notes\n", true)
	before := git(t, dir, "rev-parse", "HEAD")
	checks := &fakeArcChecks{repoDir: dir}
	if _, err := (GitPipelineExecutor{}).rebaseAndReverify(context.Background(), dir, "", "job", "main", "origin/job", checks); err == nil {
		t.Fatal("want the conflict")
	}
	if checks.regenerated != 0 || git(t, dir, "rev-parse", "HEAD") != before || rebaseInProgress(context.Background(), dir, "") {
		t.Fatal("the rebase was not aborted cleanly")
	}
}

// A regeneration that fails puts the checkout back on the unrebased branch,
// clean, and nothing is pushed.
func TestRebaseUndoesAFailedRegeneration(t *testing.T) {
	dir := archConflictRepo(t, "notes\n")
	before := git(t, dir, "rev-parse", "HEAD")
	checks := &fakeArcChecks{repoDir: dir, fail: true}
	if _, err := (GitPipelineExecutor{}).rebaseAndReverify(context.Background(), dir, "", "job", "main", "origin/job", checks); err == nil || !strings.Contains(err.Error(), "boom") {
		t.Fatalf("err = %v", err)
	}
	if git(t, dir, "rev-parse", "HEAD") != before || git(t, dir, "status", "--porcelain") != "" || git(t, dir, "rev-parse", "origin/job") != before {
		t.Fatal("the checkout was not put back")
	}
}
