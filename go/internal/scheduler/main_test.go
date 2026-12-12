package scheduler

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// TestMain gives every git the tests run a global config that turns off
// automatic maintenance. A push to a test's bare repository, or a fetch,
// otherwise starts a detached "git maintenance run --auto" that can still be
// writing in the repository when t.TempDir removes it (vap-u30h). The setting
// has to be global config: git drops GIT_CONFIG_COUNT for the receive-pack
// of a local push.
func TestMain(m *testing.M) {
	os.Exit(runWithQuietGit(m))
}

func runWithQuietGit(m *testing.M) int {
	dir, err := os.MkdirTemp("", "vapula-scheduler-test-git-")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	defer os.RemoveAll(dir)
	cfg := filepath.Join(dir, "gitconfig")
	if err := os.WriteFile(cfg, []byte("[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n"), 0o600); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	os.Setenv("GIT_CONFIG_GLOBAL", cfg)
	return m.Run()
}

// vapulad's own fetch leaves no detached maintenance behind in a job's
// checkout, whatever the host's git config says (vap-u30h).
func TestHostGitSafetyStartsNoBackgroundMaintenance(t *testing.T) {
	root := t.TempDir()
	run := func(env []string, dir string, args ...string) string {
		t.Helper()
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		cmd.Env = append(append(os.Environ(), "GIT_CONFIG_GLOBAL=/dev/null", "GIT_TRACE=1",
			"GIT_AUTHOR_NAME=t", "GIT_AUTHOR_EMAIL=t@example.com", "GIT_COMMITTER_NAME=t", "GIT_COMMITTER_EMAIL=t@example.com"), env...)
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v\n%s", args, err, out)
		}
		return string(out)
	}
	run(nil, root, "init", "-q", "--bare", "-b", "main", "o.git")
	run(nil, root, "-c", "maintenance.auto=false", "clone", "-q", "o.git", "c")
	c := filepath.Join(root, "c")
	if err := os.WriteFile(filepath.Join(c, "a"), []byte("a\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	run(nil, c, "add", "a")
	run(nil, c, "commit", "-q", "-m", "a")
	run([]string{"GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=maintenance.auto", "GIT_CONFIG_VALUE_0=false"}, c, "push", "-q", "origin", "HEAD:main")
	// Without the safety config this git starts one; the check is meaningful.
	if out := run(nil, c, "fetch", "-q", "origin"); !strings.Contains(out, "maintenance run --auto") {
		t.Skipf("this git starts no auto maintenance on fetch:\n%s", out)
	}
	if out := run(hostGitSafetyEnv(), c, "fetch", "-q", "origin"); strings.Contains(out, "maintenance run") {
		t.Fatalf("a fetch with hostGitSafety started maintenance:\n%s", out)
	}
}
