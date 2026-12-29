package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func gitT(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@example.org",
		"GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@example.org", "GIT_CONFIG_GLOBAL=/dev/null")
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

// vap-oz4l: homelab-ops PR 115's review stopped with "no merge base" because
// the job's checkout is a one-commit clone and master had moved on since.
func TestTheReviewFetchesTheHistoryAShallowCheckoutLacks(t *testing.T) {
	root := t.TempDir()
	src := filepath.Join(root, "src")
	bare := filepath.Join(root, "bare.git")
	gitT(t, root, "init", "-q", "-b", "master", src)
	for i := 0; i < 5; i++ {
		os.WriteFile(filepath.Join(src, "f"), []byte(strings.Repeat("x", i+1)), 0o644)
		gitT(t, src, "add", "f")
		gitT(t, src, "commit", "-q", "-m", "base")
	}
	gitT(t, src, "checkout", "-q", "-b", "job")
	for i := 0; i < 3; i++ {
		os.WriteFile(filepath.Join(src, "g"), []byte(strings.Repeat("y", i+1)), 0o644)
		gitT(t, src, "add", "g")
		gitT(t, src, "commit", "-q", "-m", "job work")
	}
	head := gitT(t, src, "rev-parse", "HEAD")
	gitT(t, src, "checkout", "-q", "master")
	for i := 0; i < 4; i++ {
		os.WriteFile(filepath.Join(src, "h"), []byte(strings.Repeat("z", i+1)), 0o644)
		gitT(t, src, "add", "h")
		gitT(t, src, "commit", "-q", "-m", "master moves on")
	}
	gitT(t, root, "clone", "-q", "--bare", src, bare)
	// The job's checkout: master at depth 1, plus the job's branch at depth 1.
	repo := filepath.Join(root, "repo")
	gitT(t, root, "clone", "-q", "--depth", "1", "--branch", "master", "file://"+bare, repo)
	gitT(t, repo, "fetch", "-q", "--depth", "1", "origin", "job")
	ctx := context.Background()
	if hasMergeBase(ctx, repo, "", "master", head) {
		t.Fatal("the fixture must start without a merge base")
	}
	if err := reviewHistory(ctx, repo, "", "master", head); err != nil {
		t.Fatalf("reviewHistory: %v", err)
	}
	if out, err := runGit(ctx, repo, "", "diff", "origin/master..."+head); err != nil || !strings.Contains(out, "+++ b/g") {
		t.Fatalf("review diff = %q, %v; want the job's change to g", out, err)
	}
}

func TestReviewHistoryLeavesAFullCheckoutAlone(t *testing.T) {
	root := t.TempDir()
	repo := filepath.Join(root, "repo")
	gitT(t, root, "init", "-q", "-b", "master", repo)
	os.WriteFile(filepath.Join(repo, "f"), []byte("x"), 0o644)
	gitT(t, repo, "add", "f")
	gitT(t, repo, "commit", "-q", "-m", "one")
	gitT(t, repo, "update-ref", "refs/remotes/origin/master", "HEAD")
	if err := reviewHistory(context.Background(), repo, "", "master", gitT(t, repo, "rev-parse", "HEAD")); err != nil {
		t.Fatalf("reviewHistory: %v", err)
	}
}
