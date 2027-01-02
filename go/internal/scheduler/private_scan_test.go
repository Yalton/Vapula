package scheduler

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/hostconfig"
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
		scan                hostconfig.PrivateScan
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
		{name: "the worker's own home and a home before a period", file: "/ho" + "me/worker/.cache " + "/ho" + "me/user."},
		// A custom pattern that matches empty text must not stop vapulad.
		{name: "empty match", file: "clean", scan: hostconfig.PrivateScan{Patterns: map[string]string{"x": "^$"}}},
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
			if err := markPrivateScan(c.scan, repo, "main", c.payload, c.private); err != nil {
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
		`{"patterns":{"x":"("}}`, `{"patterns":{"x":""}}`, `{"patterns":{"x":"^$"}}`, `{"allow":"x*"}`, `{"public_list":"o/r"}`,
	} {
		p, err := hostconfig.ParsePrivateScan([]byte(raw))
		if err == nil || p.Patterns != nil || p.Allow != "" {
			t.Errorf("%s: %+v, %v; want the built-ins and an error", raw, p, err)
		}
	}
	for _, raw := range []string{``, `null`, `{}`, `{"patterns":{"x":"secret"},"allow":"^ok$","public_list":"o/r:a/b.json"}`} {
		if _, err := hostconfig.ParsePrivateScan([]byte(raw)); err != nil {
			t.Errorf("%s: %v", raw, err)
		}
	}
}

// listForge serves the one file the public-mirror list is read from.
type listForge struct {
	adapters.Forge
	list string
}

func (f listForge) FileContent(_ context.Context, owner, repo, path string) ([]byte, error) {
	if owner+"/"+repo+":"+path != "org/rules:fleet/visibility.json" || f.list == "" {
		return nil, errors.New("not found")
	}
	return []byte(f.list), nil
}

// vap-3gko6: a private repository with a public mirror is scanned too, and so
// is every private one while the list cannot be read.
func TestWhichRepositoriesAreUnpublished(t *testing.T) {
	const list = `{"repos":[{"repo":"org/Open","visibility":"public"},{"repo":"org/closed","visibility":"private"},` +
		`{"repo":"org/odd","visibility":"unknown"},{"repo":"org/two","visibility":"private"},{"repo":"org/two","visibility":"public"}]}`
	set := hostconfig.PrivateScan{PublicList: "org/rules:fleet/visibility.json"}
	for _, c := range []struct {
		scan          hostconfig.PrivateScan
		list, repo    string
		private, want bool
	}{
		{scan: hostconfig.PrivateScan{}, repo: "org/open", private: true, want: true}, // no list configured
		{scan: set, list: list, repo: "org/unlisted", private: true, want: true},
		{scan: set, list: list, repo: "org/closed", private: true, want: true},
		{scan: set, list: list, repo: "org/open", private: true},
		{scan: set, list: list, repo: "org/odd", private: true},
		{scan: set, list: list, repo: "org/two", private: true},
		{scan: set, list: list, repo: "org/unlisted"},
		{scan: set, list: "", repo: "org/closed", private: true},
		{scan: set, list: "<html>", repo: "org/closed", private: true},
		{scan: set, list: `{"repos":[]}`, repo: "org/closed", private: true},
		{scan: set, list: `{"repos":[{"repository":"org/closed"}]}`, repo: "org/closed", private: true},
		{scan: hostconfig.PrivateScan{ScanAll: true}, repo: "org/closed", private: true},
	} {
		g := GitPipelineExecutor{PrivateScan: c.scan, Forge: listForge{list: c.list}}
		if got := g.unpublished(context.Background(), c.repo, c.private); got != c.want {
			t.Errorf("unpublished(%q, private %v) with list %q = %v, want %v", c.repo, c.private, c.list, got, c.want)
		}
	}
}

// mirroredForge calls every repository private and lists org/r as mirrored to
// a public one.
type mirroredForge struct{ adapters.Forge }

func (f mirroredForge) GetRepo(ctx context.Context, owner, repo string) (adapters.RepoMeta, error) {
	meta, err := f.Forge.GetRepo(ctx, owner, repo)
	meta.Private = true
	return meta, err
}

func (f mirroredForge) FileContent(context.Context, string, string, string) ([]byte, error) {
	return []byte(`{"repos":[{"repo":"org/r","visibility":"public"}]}`), nil
}

// An ordinary job in a private, publicly mirrored repository: neither its own
// push nor a release of its held work publishes an address.
func TestAJobInAMirroredRepositoryIsScanned(t *testing.T) {
	for _, outcome := range []harnesses.RunOutcome{harnesses.OutcomeCompleted, harnesses.OutcomeOOM} {
		f := newKeepWorkFixture(t, &stopAfterEditDriver{
			edits:    []map[string]string{{"work.txt": "dial " + scanIP + "\n"}},
			outcomes: []harnesses.RunResult{{Outcome: outcome}},
		})
		f.g.ForgeURL = "file://" + f.g.ForgeURL
		f.g.Forge = mirroredForge{f.g.Forge}
		f.g.PrivateScan = hostconfig.PrivateScan{PublicList: "org/rules:list.json"}
		out := f.attempt()
		if files := f.branchFiles(); strings.Contains(files, "work.txt") {
			t.Fatalf("%s: the job pushed:\n%s", outcome, files)
		}
		items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
		_, err := f.g.Release(context.Background(), &items[0], "d-5")
		if err == nil || !strings.Contains(err.Error(), "private address in work.txt") {
			t.Fatalf("%s: release err = %v (job: %q); want a private-data refusal", outcome, err, out.ErrorDetail)
		}
		if pushed := releasedBranches(t, f.bare); pushed != "" {
			t.Fatalf("%s: released %q", outcome, pushed)
		}
	}
}
