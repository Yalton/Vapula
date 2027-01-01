package scheduler

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Private values are joined at run time: this file is published too.
var (
	scanIP    = strings.Join([]string{"192", "168", "7", "9"}, ".")
	scanHome  = "/ho" + "me/somebody/notes"
	scanLAN   = "nas" + ".lan"
	scanEmail = "somebody" + "@" + "mail.invalid-host.io"
)

func TestAPushWithPrivateDataIsRefused(t *testing.T) {
	cases := []struct {
		name, file, message string
		private             bool
		want                string
		other               string // a second, empty file
		held, gone          bool
		merged              string // a file added by a merge commit itself
		payload             string
		scan                PrivateScan
	}{
		{name: "address", file: "dial " + scanIP, want: "private address in notes.txt"},
		{name: "home folder", file: scanHome, want: "home folder in notes.txt"},
		{name: "lan name", file: "http://" + scanLAN, want: ".lan name in notes.txt"},
		{name: "email", file: scanEmail, want: "email address in notes.txt"},
		{name: "file name", file: "clean", other: "host-" + scanIP, want: "private address in a file name"},
		{name: "a private name is not repeated for another kind", file: scanLAN, other: "host-" + scanIP, want: "private address in a file name"},
		{name: "a folder called home", file: "clean", other: "app/ho" + "me/page.tsx"},
		{name: "a published private name may be deleted", file: "clean", gone: true},
		{name: "a name added by a merge", file: "clean", merged: "host-" + scanIP, want: "private address in a file name"},
		{name: "held checkout", file: scanIP, held: true, want: "private address in notes.txt"},
		{name: "message", file: "clean", message: "see " + scanLAN, want: ".lan name in a commit message"},
		{name: "documentation examples", file: "a@example.com git@host.org " + "/ho" + "me/user/x 192.0.2.1 icon@2x.png", message: "Co-Authored-By: A <noreply@anthropic.com>"},
		{name: "repair in a private repository", file: scanIP, private: true, payload: `{"red_repair":true}`, want: "private address in notes.txt"},
		{name: "private repository", file: scanIP, private: true},
		// A custom pattern that matches empty text must not stop vapulad.
		{name: "empty match", file: "clean", scan: PrivateScan{Patterns: map[string]string{"x": "^$"}}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			ctx, root := context.Background(), t.TempDir()
			origin, repo := filepath.Join(root, "origin.git"), filepath.Join(root, "repo")
			gitIn(t, root, "init", "-q", "--bare", "-b", "main", origin)
			gitIn(t, root, "clone", "-q", origin, repo)
			// The author line is not part of the scan.
			gitIn(t, repo, "config", "user.email", scanEmail)
			gitIn(t, repo, "config", "user.name", "t")
			// Already published lines are not scanned either.
			write := func(name, text string) {
				if err := os.WriteFile(filepath.Join(repo, name), []byte(text+"\n"), 0o600); err != nil {
					t.Fatal(err)
				}
				gitIn(t, repo, "add", name)
			}
			write("old.txt", scanIP)
			write("old-"+scanIP, "published")
			gitIn(t, repo, "commit", "-q", "-m", "base")
			gitIn(t, repo, "push", "-q", "origin", "HEAD:refs/heads/main")
			if err := isolateGitDir(ctx, repo); err != nil {
				t.Fatal(err)
			}
			if err := c.scan.mark(repo, "main", c.payload, c.private); err != nil {
				t.Fatal(err)
			}
			run := func(args ...string) {
				if out, err := runGit(ctx, repo, "", args...); err != nil {
					t.Fatal(out)
				}
			}
			notes := "notes.txt"
			if c.scan.Patterns != nil {
				notes = "old.txt" // only a change to a published file: no name is added
			}
			write(notes, c.file)
			run("add", notes) // the job's own git directory
			if c.other != "" {
				if err := errors.Join(os.MkdirAll(filepath.Join(repo, filepath.Dir(c.other)), 0o700), os.WriteFile(filepath.Join(repo, c.other), nil, 0o600)); err != nil {
					t.Fatal(err)
				}
				run("add", c.other)
			}
			run("commit", "-q", "-m", "work "+c.message)
			if c.gone {
				run("rm", "-q", "old-"+scanIP)
				run("commit", "-q", "-m", "drop")
			}
			if c.merged != "" {
				run("checkout", "-q", "-b", "side", "HEAD~1")
				run("commit", "-q", "--allow-empty", "-m", "side")
				run("checkout", "-q", "-")
				run("merge", "-q", "--no-ff", "--no-commit", "side")
				if err := os.WriteFile(filepath.Join(repo, c.merged), nil, 0o600); err != nil {
					t.Fatal(err)
				}
				run("add", c.merged)
				run("commit", "-q", "-m", "merge")
			}
			// Removing it again does not unpublish it.
			write(notes, "gone")
			run("add", notes)
			run("commit", "-q", "-m", "tidy")
			if c.held { // as holdCheckout leaves it for the owner's release
				for _, step := range []error{os.RemoveAll(filepath.Join(repo, ".git")),
					os.Rename(hostGitDir(repo), filepath.Join(repo, ".git")), os.Rename(repo, filepath.Join(root, "job-1"))} {
					if step != nil {
						t.Fatal(step)
					}
				}
				repo = filepath.Join(root, "job-1")
			}
			out, err := runGit(ctx, repo, "", "push", "-q", "origin", "HEAD:refs/heads/job")
			if c.want == "" {
				if err != nil {
					t.Fatalf("push refused: %s", out)
				}
				return
			}
			if err == nil || out != "not pushed: "+c.want {
				t.Fatalf("got %q, %v; want %q", out, err, c.want)
			}
		})
	}
}

// A release pushes held work from a fresh clone, which no job marked.
func TestAReleaseOfHeldWorkWithPrivateDataIsRefused(t *testing.T) {
	f, _ := heldFixture(t, map[string]string{"work.txt": "dial " + scanIP + "\n"})
	f.attempt()
	items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
	_, err := f.g.Release(context.Background(), &items[0], "d-5")
	if err == nil || !strings.Contains(err.Error(), "private address in work.txt") {
		t.Fatalf("release err = %v; want a private-data refusal", err)
	}
	if pushed := releasedBranches(t, f.bare); pushed != "" || len(heldBundles(f.state)) != 1 {
		t.Fatalf("pushed %q, bundles %v; want nothing pushed and the bundle kept", pushed, heldBundles(f.state))
	}
}

func TestAMistakeInPrivateScanLeavesTheBuiltIns(t *testing.T) {
	for _, raw := range []string{
		`[]`, `"on"`, `{"patterns":["x"]}`, `{"pattern":{}}`, `{"allow":1}`,
		`{"patterns":{"x":"("}}`, `{"patterns":{"x":""}}`, `{"patterns":{"x":"^$"}}`, `{"allow":"x*"}`,
	} {
		p, err := ParsePrivateScan([]byte(raw))
		if err == nil || p.Patterns != nil || p.Allow != "" {
			t.Errorf("%s: %+v, %v; want the built-ins and an error", raw, p, err)
		}
	}
	for _, raw := range []string{``, `null`, `{}`, `{"patterns":{"x":"secret"},"allow":"^ok$"}`} {
		if _, err := ParsePrivateScan([]byte(raw)); err != nil {
			t.Errorf("%s: %v", raw, err)
		}
	}
}
