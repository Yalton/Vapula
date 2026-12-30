package scheduler

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// heldBundles lists the bundles held under the state directory.
func heldBundles(state string) []string {
	held, _ := filepath.Glob(filepath.Join(state, "held-work", "*.bundle"))
	return held
}

// restoreBundle checks the held work out on a fresh clone of the forge.
func restoreBundle(t *testing.T, bare, bundle string) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "restored")
	gitIn(t, filepath.Dir(dir), "clone", "-q", bare, dir)
	gitIn(t, dir, "fetch", "-q", bundle, heldRef)
	gitIn(t, dir, "checkout", "-q", "FETCH_HEAD")
	return dir
}

// heldFixture is a job on a shallow clone, as production's are, whose agent
// writes files and then runs out of usage with a change the push refuses.
func heldFixture(t *testing.T, files map[string]string) (*keepWorkFixture, *stopAfterEditDriver) {
	t.Helper()
	d := &stopAfterEditDriver{
		edits:    []map[string]string{files},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "usage limit reached"}},
	}
	f := newKeepWorkFixture(t, d)
	f.g.ForgeURL = "file://" + f.g.ForgeURL // a plain path ignores --depth
	f.g.Containers = &shallowCheck{hostContainers: newHostContainers(), t: t}
	return f, d
}

// shallowCheck fails the test when a job's checkout is not a shallow clone.
type shallowCheck struct {
	*hostContainers
	t *testing.T
}

func (c *shallowCheck) Start(ctx context.Context, spec harnesses.RunSpec) error {
	if got := gitIn(c.t, spec.WorkspaceDir, "rev-parse", "--is-shallow-repository"); got != "true" {
		c.t.Errorf("shallow = %s; the fixture is not like production", got)
	}
	return c.hostContainers.Start(ctx, spec)
}

// Held work is a bundle: no ignored file and no credential is in it, and a
// release pushes it even after the base branch has moved on.
func TestHeldWorkIsABundleWithoutIgnoredFilesOrCredentials(t *testing.T) {
	const token = "ya29.abcdefghijklmnopqrstuvwxyz012345"
	f, _ := heldFixture(t, map[string]string{
		".gitignore": ".env\n!/.scratch/\n", ".scratch/notes.md": "job notes\n", ".env": "IGNORED=1\n", "work.txt": "the work\n",
		"oauth_creds.json": `{"t":"signin-file-body"}` + "\n", "my notes.txt": "key " + token + "\n",
	})
	out := f.attempt()
	if files := f.branchFiles(); files != "" {
		t.Fatalf("work with a credential was pushed:\n%s", files)
	}
	held := heldBundles(f.state)
	if len(held) != 1 || !strings.Contains(out.ErrorDetail, held[0]) {
		t.Fatalf("bundles %v; outcome should name one: %q", held, out.ErrorDetail)
	}
	for _, want := range []string{"Left out because they hold a credential", "oauth_creds.json", "my notes.txt"} {
		if !strings.Contains(out.ErrorDetail, want) {
			t.Fatalf("the record does not say %q: %q", want, out.ErrorDetail)
		}
	}
	if strings.Contains(out.ErrorDetail, token) {
		t.Fatal("the record holds the credential")
	}
	restored := restoreBundle(t, f.bare, held[0])
	if files := gitIn(t, restored, "ls-tree", "-r", "--name-only", "HEAD"); files != ".fleet.json\n.gitignore\nwork.txt" {
		t.Fatalf("held files:\n%s", files)
	}
	for _, secret := range []string{token, "signin-file-body", "IGNORED=1"} {
		// Every object the bundle brought, reachable or not.
		out, err := exec.Command("sh", "-c", `git -C "$1" cat-file --batch-all-objects --batch`, "sh", restored).Output()
		if err != nil || strings.Contains(string(out), secret) {
			t.Fatalf("%q is in the bundle (%v)", secret, err)
		}
	}

	moved := filepath.Join(t.TempDir(), "moved")
	gitIn(t, f.state, "clone", "-q", f.bare, moved)
	writeFiles(t, moved, map[string]string{"later.txt": "later\n"})
	gitIn(t, moved, "add", "-A")
	gitIn(t, moved, "commit", "-q", "-m", "later")
	gitIn(t, moved, "push", "-q", "origin", "HEAD:main")
	items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
	branch, err := f.g.Release(context.Background(), &items[0], "d-5")
	if err != nil {
		t.Fatal(err)
	}
	if files := gitIn(t, moved, "--git-dir", f.bare, "ls-tree", "-r", "--name-only", branch); files != ".fleet.json\n.gitignore\nwork.txt" {
		t.Fatalf("released files:\n%s", files)
	}
	if _, err := f.g.Release(context.Background(), &items[0], "d-5"); !errors.Is(err, ErrNothingToRelease) {
		t.Fatalf("second release err = %v; want nothing to release", err)
	}
}

// Work over the size limit is not kept, and the record names its files.
func TestHeldWorkOverTheByteLimitIsNotKept(t *testing.T) {
	needPython(t)
	defer func(n int64) { heldMaxBytes = n }(heldMaxBytes)
	heldMaxBytes = 100
	f, _ := heldFixture(t, map[string]string{"tests/test_x.py": hashlibFake})
	out := f.attempt()
	if held := heldBundles(f.state); len(held) != 0 {
		t.Fatalf("bundles %v; want none", held)
	}
	if !strings.Contains(out.ErrorDetail, "Nothing was kept") || !strings.Contains(out.ErrorDetail, "tests/test_x.py") {
		t.Fatalf("record %q; want it to say nothing was kept and name the file", out.ErrorDetail)
	}
}

// The oldest bundles go first: past the age, the total size or the number.
func TestPruneHeldRemovesTheOldestFirst(t *testing.T) {
	state := t.TempDir()
	g := GitPipelineExecutor{JobsDir: filepath.Join(state, "jobs")}
	now := time.Now()
	add := func(name string, age time.Duration) {
		p := filepath.Join(state, "held-work", name+".bundle")
		writeFiles(t, filepath.Dir(p), map[string]string{filepath.Base(p): "0123456789"})
		if err := os.Chtimes(p, now.Add(-age), now.Add(-age)); err != nil {
			t.Fatal(err)
		}
	}
	add("expired", 15*24*time.Hour)
	add("older", 2*time.Hour)
	add("newer", time.Hour)
	add("newest", 0)
	// A bundle being written takes no one's room; a crash's leftover goes.
	writeFiles(t, filepath.Join(state, "held-work"), map[string]string{"new.tmp": strings.Repeat("x", 100), "old.tmp": "x"})
	old := now.Add(-2 * time.Hour)
	if err := os.Chtimes(filepath.Join(state, "held-work", "old.tmp"), old, old); err != nil {
		t.Fatal(err)
	}
	defer func(n int64) { heldTotalBytes = n }(heldTotalBytes)
	heldTotalBytes = 25
	g.PruneHeld(now)
	var left []string
	for _, p := range heldBundles(state) {
		left = append(left, filepath.Base(p))
	}
	if strings.Join(left, " ") != "newer.bundle newest.bundle" {
		t.Fatalf("left %v", left)
	}
	if tmp, _ := filepath.Glob(filepath.Join(state, "held-work", "*.tmp")); len(tmp) != 1 || filepath.Base(tmp[0]) != "new.tmp" {
		t.Fatalf("partial files left %v; want only the one being written", tmp)
	}
}

// A direct job that ends unfinished keeps its work, and running it again does
// not start on it. A benchmark's or a walk's changes are not kept.
func TestAFailedJobKeepsItsWorkAndARetryStartsFromBase(t *testing.T) {
	d := &stopAfterEditDriver{
		edits: []map[string]string{{"work.txt": "half done\n"}, {}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeFailed, ErrorDetail: "the agent failed"},
			{Outcome: harnesses.OutcomeFailed, ErrorDetail: "the agent failed"}},
	}
	f := newKeepWorkFixture(t, d)
	out := f.attempt()
	held := heldBundles(f.state)
	if out.FinalState != store.WorkStateFailed || len(held) != 1 || !strings.Contains(out.ErrorDetail, held[0]) {
		t.Fatalf("outcome %+v, bundles %v; want failed with the work held", out, held)
	}
	if files := gitIn(t, restoreBundle(t, f.bare, held[0]), "ls-files"); files != ".fleet.json\nwork.txt" {
		t.Fatalf("held files:\n%s", files)
	}
	f.attempt()
	if d.found[1]["work.txt"] || f.branchFiles() != "" {
		t.Fatal("the retry started on the failed attempt's work")
	}

	for kind, payload := range map[string]string{"bead": `{}`, SourceKindBench: `{"bench":{}}`, SourceKindWalk: `{"walk":{}}`} {
		item := &store.WorkItem{SourceKind: kind, PayloadJSON: payload}
		if got := holdsWork(item, store.WorkStateFailed); got != (kind == "bead") {
			t.Errorf("holdsWork(%s) = %v", kind, got)
		}
		if holdsWork(item, store.WorkStateDone) || holdsWork(item, store.WorkStateQueued) {
			t.Errorf("%s: a done or queued job holds nothing", kind)
		}
	}
}

// A later save that has nothing, or cannot be kept, leaves the job's earlier
// bundle as it was.
func TestAnEmptyOrFailedSaveKeepsTheEarlierBundle(t *testing.T) {
	defer func(n int64) { heldMaxBytes = n }(heldMaxBytes)
	oom := harnesses.RunResult{Outcome: harnesses.OutcomeOOM, ErrorDetail: "out of memory"}
	d := &stopAfterEditDriver{
		edits:    []map[string]string{{"work.txt": "good\n"}, {}, {"big.txt": strings.Repeat("x\n", 100)}},
		outcomes: []harnesses.RunResult{oom, oom, oom},
	}
	f := newKeepWorkFixture(t, d)
	f.attempt()
	first := heldBundles(f.state)
	if len(first) != 1 {
		t.Fatalf("bundles %v", first)
	}
	want, _ := os.ReadFile(first[0])
	check := func(when string) {
		t.Helper()
		got, err := os.ReadFile(first[0])
		if err != nil || string(got) != string(want) || len(heldBundles(f.state)) != 1 {
			t.Fatalf("%s: the first bundle changed (%v, %v)", when, err, heldBundles(f.state))
		}
	}
	f.attempt()
	check("an empty save")
	heldMaxBytes = 10
	if out := f.attempt(); !strings.Contains(out.ErrorDetail, "Nothing was kept") {
		t.Fatalf("record %q", out.ErrorDetail)
	}
	check("a save over the limit")
}

// The byte limit stops the writing; it is not checked afterwards.
func TestABundleStopsBeingWrittenAtTheLimit(t *testing.T) {
	_, bare := seedRepo(t, `{}`)
	path := filepath.Join(t.TempDir(), "b")
	defer func(n int64) { heldMaxBytes = n }(heldMaxBytes)
	for limit, want := range map[int64]bool{10: true, 1 << 20: false} {
		heldMaxBytes = limit
		over, err := writeBundle(context.Background(), bare, path, "main")
		st, statErr := os.Stat(path)
		if err != nil || over != want || statErr != nil || st.Size() > limit {
			t.Fatalf("limit %d: over=%v err=%v size=%v", limit, over, err, st)
		}
	}
}
