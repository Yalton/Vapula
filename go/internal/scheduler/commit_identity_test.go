package scheduler

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// vap-j96is: the sender comes from .fleet.json of the default branch, never
// from the branch under work; a project without the key keeps Vapula's own.
func TestCommitSenderComesFromTheDefaultBranch(t *testing.T) {
	const own = defaultCommitName + " <" + defaultCommitEmail + ">"
	for _, tc := range []struct{ name, onDefault, onBranch, want string }{
		{"named", `{"commit_author": {"name": "Bot", "email": "bot@example.invalid"}}`, `{"commit_author": {"email": "evil@example.invalid"}}`, "Bot <bot@example.invalid>"},
		{"address only", `{"commit_author": {"email": "bot@example.invalid"}}`, "", defaultCommitName + " <bot@example.invalid>"},
		{"no key", `{"verify_command": "true"}`, `{"commit_author": {"email": "evil@example.invalid"}}`, own},
		{"no file", "", `{"commit_author": {"email": "evil@example.invalid"}}`, own},
		{"broken file without the key", `{`, "", own},
		{"broken file with the key", `{"commit_author": {`, "", ""},
		{"not an address", `{"commit_author": {"email": "bot"}}`, "", ""},
		{"empty object", `{"commit_author": {}}`, "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, seed, dir := context.Background(), t.TempDir(), filepath.Join(t.TempDir(), "job")
			git := func(args ...string) {
				t.Helper()
				gitIn(t, seed, append([]string{"-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"}, args...)...)
			}
			write := func(body string) {
				t.Helper()
				path := filepath.Join(seed, ".fleet.json")
				_ = os.Remove(path)
				if body != "" {
					if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
						t.Fatal(err)
					}
				}
				git("add", "-A")
				git("commit", "-q", "--allow-empty", "-m", "c")
			}
			git("init", "-q", "-b", "main")
			write(tc.onDefault)
			git("checkout", "-q", "-b", "work")
			write(tc.onBranch)
			git("checkout", "-q", "main")
			gitIn(t, seed, "clone", "-q", "--depth", "1", "--branch", "work", "file://"+seed, dir)

			out := GitPipelineExecutor{}.setJobCommitIdentity(ctx, dir, "", "main", true)
			if tc.want == "" {
				if out.Phase != "commit_author" || !strings.Contains(out.ErrorDetail, ".fleet.json") {
					t.Fatalf("outcome = %s %s; want the job stopped", out.Phase, out.ErrorDetail)
				}
				return
			}
			if out.FinalState != "" {
				t.Fatalf("outcome = %s %s", out.Phase, out.ErrorDetail)
			}
			name, _ := runGit(ctx, dir, "", "config", "user.name")
			email, _ := runGit(ctx, dir, "", "config", "user.email")
			if got := name + " <" + email + ">"; got != tc.want {
				t.Errorf("sender = %s, want %s", got, tc.want)
			}
		})
	}
}

// The default branch may move between the clone and the read of its file; the
// job's checkout must still find where it left its base.
func TestReadingTheSenderKeepsTheJobsHistory(t *testing.T) {
	ctx, seed, dir := context.Background(), t.TempDir(), filepath.Join(t.TempDir(), "job")
	commit := func(msg string) {
		t.Helper()
		gitIn(t, seed, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", msg)
	}
	gitIn(t, seed, "init", "-q", "-b", "main")
	commit("one")
	gitIn(t, seed, "clone", "-q", "--depth", "1", "--branch", "main", "file://"+seed, dir)
	commit("two")

	if out := (GitPipelineExecutor{}).setJobCommitIdentity(ctx, dir, "", "main", true); out.FinalState != "" {
		t.Fatalf("outcome = %s %s", out.Phase, out.ErrorDetail)
	}
	gitIn(t, dir, "merge-base", "HEAD", "FETCH_HEAD")
}
