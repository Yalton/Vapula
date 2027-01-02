package scheduler

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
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
// writes files and then runs out of memory, so it waits for the owner.
func heldFixture(t *testing.T, files map[string]string) (*keepWorkFixture, *stopAfterEditDriver) {
	t.Helper()
	d := &stopAfterEditDriver{
		edits:    []map[string]string{files},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeOOM, ErrorDetail: "out of memory"}},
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
	if len(held) != 1 || !strings.Contains(f.kept(), held[0]) {
		t.Fatalf("bundles %v; the record should name one: %q", held, f.kept())
	}
	for _, want := range []string{"Left out because they hold a credential", "oauth_creds.json", "my notes.txt"} {
		if !strings.Contains(f.kept(), want) {
			t.Fatalf("the record does not say %q: %q", want, f.kept())
		}
	}
	if strings.Contains(out.ErrorDetail, held[0]) || out.Kept != f.kept() {
		t.Fatalf("report %q, kept on the outcome %q", out.ErrorDetail, out.Kept)
	}
	if strings.Contains(f.kept(), token) {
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
	if !strings.Contains(f.kept(), "the bundle is removed") {
		t.Fatalf("after the release the job does not say the bundle is gone: %q", f.kept())
	}
	if _, err := f.g.Release(context.Background(), &items[0], "d-5"); !errors.Is(err, ErrNothingToRelease) || !strings.Contains(err.Error(), "the bundle is removed") {
		t.Fatalf("second release err = %v; want nothing to release", err)
	}
}

// Work over the size limit is not kept, and the record names its files.
func TestHeldWorkOverTheByteLimitIsNotKept(t *testing.T) {
	needPython(t)
	defer func(n int64) { heldMaxBytes = n }(heldMaxBytes)
	heldMaxBytes = 100
	f, _ := heldFixture(t, map[string]string{"tests/test_x.py": hashlibFake})
	f.attempt()
	if held := heldBundles(f.state); len(held) != 0 {
		t.Fatalf("bundles %v; want none", held)
	}
	if !strings.Contains(f.kept(), "Nothing was kept") || !strings.Contains(f.kept(), "tests/test_x.py") {
		t.Fatalf("record %q; want it to say nothing was kept and name the file", f.kept())
	}
}

// Bundles past the age go, and a crash's half-written file.
func TestPruneHeldRemovesOldWork(t *testing.T) {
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
	g.PruneHeld(now)
	var left []string
	for _, p := range heldBundles(state) {
		left = append(left, filepath.Base(p))
	}
	if strings.Join(left, " ") != "newer.bundle newest.bundle older.bundle" {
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
	if out.FinalState != store.WorkStateFailed || len(held) != 1 || !strings.Contains(out.Kept, held[0]) {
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

// killedDriver edits files and ends the goroutine running the job, which
// leaves the job as a vapulad that stopped mid-run would.
type killedDriver struct{ stopAfterEditDriver }

func (d *killedDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	if len(d.runs) == 0 {
		d.stopAfterEditDriver.Run(ctx, spec, sink)
		runtime.Goexit()
	}
	return d.stopAfterEditDriver.Run(ctx, spec, sink)
}

// A job a restart cut off, whose worker is gone, has its work pushed to its
// branch before it is queued again, without the credential in it, and its
// next attempt continues from it.
func TestWorkCutOffByARestartIsSavedAndContinued(t *testing.T) {
	const token = "ya29.abcdefghijklmnopqrstuvwxyz012345"
	d := &killedDriver{stopAfterEditDriver{
		edits:    []map[string]string{{"work.txt": "half done\n", "notes.txt": token + "\n"}, {}},
		outcomes: []harnesses.RunResult{{}, {Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}},
	}}
	f := newKeepWorkFixture(t, d)
	ctx := context.Background()
	item, ok, err := f.st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"*": 1}, time.Minute, time.Now())
	if !ok || err != nil {
		t.Fatalf("claim: %v %v", ok, err)
	}
	died := make(chan struct{})
	go func() {
		defer close(died)
		f.g.ExecuteWorkItem(ctx, item)
	}()
	<-died

	f.g.Containers = newHostContainers() // the worker did not survive
	s := &Scheduler{OwnerID: "vapulad", Store: f.st, Executor: f.g}
	if _, err := s.ReattachInterrupted(ctx); err != nil {
		t.Fatal(err)
	}
	items, _ := f.st.ListWorkItemsByEpic(ctx, "ep")
	if items[0].State != store.WorkStateQueued || store.SavedWork(items[0].PayloadJSON) == "" {
		t.Fatalf("item %+v; want queued with its work saved", items[0])
	}
	if !strings.Contains(f.kept(), "Left out because they hold a credential: notes.txt") {
		t.Fatalf("record %q; want the dropped file named", f.kept())
	}
	if files := f.branchFiles(); files != ".fleet.json\nwork.txt\n" {
		t.Fatalf("pushed:\n%s", files)
	}
	if out := f.attempt(); out.FinalState != store.WorkStateDone || !d.found[1]["work.txt"] {
		t.Fatalf("next attempt: %+v, saw the work: %v", out, d.found[1]["work.txt"])
	}
}

// A cut-off job is held, never pushed, once it may have a pull request; and a
// forge that is down does not hold up startup.
func TestACutOffJobIsHeldWhenItCannotBePushed(t *testing.T) {
	for name, cut := range map[string]func(*keepWorkFixture, *jobState, string){
		"its pull request is open": func(_ *keepWorkFixture, js *jobState, _ string) {
			js.Stage, js.Verify.PR = stageCIRepair, &adapters.PullRequest{Number: 7}
		},
		"it may be opening one": func(_ *keepWorkFixture, js *jobState, _ string) { js.Stage = stagePublish },
		"an earlier attempt published its branch": func(f *keepWorkFixture, js *jobState, dir string) {
			gitIn(f.t, dir, "--git-dir", "git", "push", "-q", "origin", "HEAD:refs/heads/"+js.Branch)
		},
		"the forge is down": func(f *keepWorkFixture, _ *jobState, dir string) {
			f.g.ForgeRetryWindow, f.g.PublishRetryWindow = 0, 0
			gitIn(f.t, dir, "--git-dir", "git", "config", "remote.origin.url", "http://127.0.0.1:1/r.git")
		},
		"the forge hangs": func(f *keepWorkFixture, _ *jobState, dir string) {
			release := make(chan struct{})
			forge := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { <-release }))
			f.t.Cleanup(func() { close(release); forge.Close() })
			gitIn(f.t, dir, "--git-dir", "git", "config", "remote.origin.url", forge.URL+"/r.git")
		},
	} {
		t.Run(name, func(t *testing.T) {
			defer func(d time.Duration) { restartSaveDeadline = d }(restartSaveDeadline)
			restartSaveDeadline = 3 * time.Second
			d := &killedDriver{stopAfterEditDriver{edits: []map[string]string{{"work.txt": "half done\n"}},
				outcomes: []harnesses.RunResult{{}}}}
			f := newKeepWorkFixture(t, d)
			items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
			died := make(chan struct{})
			go func() {
				defer close(died)
				f.g.ExecuteWorkItem(context.Background(), &items[0])
			}()
			<-died
			dir := f.g.namedJobDir(&items[0])
			js, err := loadJobState(dir)
			if err != nil {
				t.Fatal(err)
			}
			cut(f, js, dir)
			if err := js.save(dir); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
			defer cancel()
			note := f.g.SaveInterrupted(ctx, &items[0])
			if ctx.Err() != nil {
				t.Fatal("saving waited for the forge")
			}
			if strings.Contains(f.branchFiles(), "work.txt") || len(heldBundles(f.state)) != 1 {
				t.Fatalf("pushed %q, held %v, note %q", f.branchFiles(), heldBundles(f.state), note)
			}
		})
	}
}

// Work saved twice is one commit each time: the second save keeps the first
// attempt's edit, and the third attempt starts from both.
func TestWorkSavedTwiceKeepsBothAttempts(t *testing.T) {
	d := &stopAfterEditDriver{
		edits: []map[string]string{{"first.txt": "1\n"}, {"second.txt": "2\n"}, {}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "usage limit reached"},
			{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "usage limit reached"},
			{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}},
	}
	f := newKeepWorkFixture(t, d)
	saved := func() string {
		items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
		return store.SavedWork(items[0].PayloadJSON)
	}
	f.attempt()
	first := saved()
	f.attempt()
	if files := f.branchFiles(); files != ".fleet.json\nfirst.txt\nsecond.txt\n" || saved() == first || first == "" {
		t.Fatalf("branch:\n%ssaved %q then %q", files, first, saved())
	}
	if out := f.attempt(); out.FinalState != store.WorkStateDone || !d.found[2]["first.txt"] || !d.found[2]["second.txt"] {
		t.Fatalf("third attempt: %+v, saw %v", out, d.found[2])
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
	if f.attempt(); !strings.Contains(f.kept(), "Nothing was kept") {
		t.Fatalf("record %q", f.kept())
	}
	check("a save over the limit")
}

// Every attempt's work keeps its own bundle (fault: a second failure replaced
// the first one's work).
func TestASecondFailedAttemptKeepsTheFirstOnesWork(t *testing.T) {
	oom := harnesses.RunResult{Outcome: harnesses.OutcomeOOM, ErrorDetail: "out of memory"}
	d := &stopAfterEditDriver{edits: []map[string]string{{"work.txt": "real\n"}, {"other.txt": "one line\n"}},
		outcomes: []harnesses.RunResult{oom, oom}}
	f := newKeepWorkFixture(t, d)
	f.attempt()
	f.attempt()
	var kept []string
	for _, b := range heldBundles(f.state) {
		kept = append(kept, gitIn(t, restoreBundle(t, f.bare, b), "ls-tree", "-r", "--name-only", "HEAD"))
	}
	sort.Strings(kept)
	if strings.Join(kept, ";") != ".fleet.json\nother.txt;.fleet.json\nwork.txt" {
		t.Fatalf("kept %q", kept)
	}
}

// A file over the limit is left out by name; the rest is kept.
func TestALargeFileDoesNotLoseTheRest(t *testing.T) {
	defer func(n int64) { heldMaxFile = n }(heldMaxFile)
	heldMaxFile = 4000
	f, _ := heldFixture(t, map[string]string{"small.go": "package x\n", "huge.log": strings.Repeat("x\n", 4000),
		"keys/ya29.abcdefghijklmnopqrstuvwxyz012345": ""})
	f.attempt()
	held := heldBundles(f.state)
	if len(held) != 1 || !strings.Contains(f.kept(), "huge.log") {
		t.Fatalf("held %v, record %q", held, f.kept())
	}
	// The empty file whose name is a credential is neither kept nor repeated.
	if files := gitIn(t, restoreBundle(t, f.bare, held[0]), "ls-tree", "-r", "--name-only", "HEAD"); files != ".fleet.json\nsmall.go" {
		t.Fatalf("held files:\n%s", files)
	}
	if strings.Contains(f.kept(), "ya29.") {
		t.Fatalf("the record holds the credential: %q", f.kept())
	}
}

// A file git cannot read is named, and the others are kept.
func TestAnUnreadableFileDoesNotLoseTheRest(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads every file")
	}
	f, d := heldFixture(t, map[string]string{"small.go": "package x\n", "locked.txt": "x\n"})
	f.g.Driver = &lockingDriver{d, "locked.txt"}
	f.attempt()
	held := heldBundles(f.state)
	if len(held) != 1 || !strings.Contains(f.kept(), "locked.txt") {
		t.Fatalf("held %v, record %q", held, f.kept())
	}
	if files := gitIn(t, restoreBundle(t, f.bare, held[0]), "ls-tree", "-r", "--name-only", "HEAD"); files != ".fleet.json\nsmall.go" {
		t.Fatalf("held files:\n%s", files)
	}
}

// A folder git cannot open is named too.
func TestAnUnreadableFolderIsNamed(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root reads every folder")
	}
	// Whatever language git speaks where vapulad runs.
	t.Setenv("LC_ALL", "de_DE.UTF-8")
	t.Setenv("LANGUAGE", "de")
	f := newKeepWorkFixture(t, &stopAfterEditDriver{})
	repo := filepath.Join(t.TempDir(), "repo")
	gitIn(t, f.bare, "clone", "-q", f.bare, repo)
	sealed := filepath.Join(repo, "sealed")
	if err := os.Mkdir(sealed, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sealed, "work.txt"), []byte("x\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(sealed, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(sealed, 0o755) })
	if _, note, err := stageWork(context.Background(), repo, "", 0, nil); err != nil || !strings.Contains(note, "sealed") {
		t.Fatalf("note %q (%v)", note, err)
	}
}

// lockingDriver takes away the read permission of one file the agent wrote.
type lockingDriver struct {
	*stopAfterEditDriver
	name string
}

func (d *lockingDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	res := d.stopAfterEditDriver.Run(ctx, spec, sink)
	_ = os.Chmod(filepath.Join(spec.WorkspaceDir, d.name), 0)
	return res
}

// The reviewer's grant stays out of held work, as the job's own does.
func TestTheReviewersGrantIsNotKept(t *testing.T) {
	js := &jobState{BrokerToken: "job-grant-0123456789", Review: &reviewState{GrantToken: "review-grant-0123456789"}}
	got := jobSecrets(js)
	if len(got) != 2 || !holdsSecret("x=review-grant-0123456789", got) {
		t.Fatalf("secrets %v", got)
	}
}

// What was kept stands first in the reason the job page and the job API read,
// also after the job was queued and run again.
func TestTheJobSaysWhatWasKeptAfterItRunsAgain(t *testing.T) {
	needPython(t)
	f, _ := heldFixture(t, map[string]string{"tests/test_x.py": hashlibFake})
	ctx := context.Background()
	if err := f.st.CreateThread(ctx, store.Thread{ID: "d-5", Kind: "direct", Repo: "org/r", State: "queued"}); err != nil {
		t.Fatal(err)
	}
	f.attempt()
	if err := f.st.UpdateThreadResult(ctx, "d-5", "running", "", 0, ""); err != nil {
		t.Fatal(err)
	}
	th, err := f.st.GetThread(ctx, "d-5")
	if err != nil || !strings.HasPrefix(f.kept(), "The job's unpublished work is kept on the Vapula host in ") {
		t.Fatalf("reason %q, kept %q (%v)", th.Reason, f.kept(), err)
	}
}

func (f *keepWorkFixture) kept() string { return f.st.ThreadKept(context.Background(), "d-5") }

// The bead note carries the record after the report, however long that is.
func TestTheBeadNoteSaysWhatWasKept(t *testing.T) {
	note := failureNote(ExecutionOutcome{FinalState: store.WorkStateFailed,
		ErrorDetail: strings.Repeat("x", 900), Kept: "kept in x."}, time.Now())
	if !strings.HasSuffix(note, " kept in x.") {
		t.Fatalf("note %q", note)
	}
}

// A second restart save replaces what the first one saved. Once the branch
// holds anything else, the work is held and the branch is left alone.
func TestARestartSaveReplacesOnlyTheCommitSavedEarlier(t *testing.T) {
	d := &killedDriver{stopAfterEditDriver{edits: []map[string]string{{"first.txt": "1\n"}},
		outcomes: []harnesses.RunResult{{}}}}
	f := newKeepWorkFixture(t, d)
	ctx := context.Background()
	items, _ := f.st.ListWorkItemsByEpic(ctx, "ep")
	died := make(chan struct{})
	go func() {
		defer close(died)
		f.g.ExecuteWorkItem(ctx, &items[0])
	}()
	<-died
	dir := f.g.namedJobDir(&items[0])
	save := func(file string) string {
		if err := os.WriteFile(filepath.Join(dir, "repo", file), []byte("x\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		now, _ := f.st.ListWorkItemsByEpic(ctx, "ep")
		return f.g.SaveInterrupted(ctx, &now[0])
	}
	save("second.txt")
	if note := save("third.txt"); !strings.Contains(f.branchFiles(), "third.txt") {
		t.Fatalf("second save did not reach the branch: %q", note)
	}
	gitIn(t, dir, "--git-dir", "git", "push", "-q", "--force", "origin", "HEAD~1:refs/heads/"+BranchName("d-5"))
	if note := save("fourth.txt"); strings.Contains(f.branchFiles(), "fourth.txt") || len(heldBundles(f.state)) != 1 {
		t.Fatalf("a moved branch: files %q, held %v, note %q", f.branchFiles(), heldBundles(f.state), note)
	}
}

// A job stored as queued after its work was held saves it again for the next
// attempt; the record must still name the bundle.
func TestALateSaveKeepsTheRecordOfTheBundle(t *testing.T) {
	f, _ := heldFixture(t, map[string]string{"work.txt": "x\n", "oauth_creds.json": "{}\n"})
	f.g.Driver.(*stopAfterEditDriver).outcomes[0] = harnesses.RunResult{Outcome: harnesses.OutcomeFailed, ErrorDetail: "boom"}
	items, err := f.st.ListWorkItemsByEpic(context.Background(), "ep")
	if err != nil {
		t.Fatal(err)
	}
	out := f.g.ExecuteWorkItem(context.Background(), &items[0])
	held := heldBundles(f.state)
	if len(held) != 1 || !strings.Contains(f.kept(), held[0]) {
		t.Fatalf("held %v, kept %q", held, f.kept())
	}
	out.Cleanup(store.WorkStateQueued)
	if !strings.Contains(f.kept(), held[0]) {
		t.Fatalf("after the late save the record lost the bundle: %q", f.kept())
	}
}

// vap-eyul2: a restart reads the item's pull request, so the work of a job
// that has one is held and not pushed, as at any other stop.
func TestARestartHoldsTheWorkOfAnItemThatHasAPullRequest(t *testing.T) {
	d := &killedDriver{stopAfterEditDriver{edits: []map[string]string{{"work.txt": "half done\n"}},
		outcomes: []harnesses.RunResult{{}}}}
	f := newKeepWorkFixture(t, d)
	ctx := context.Background()
	item, ok, err := f.st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"frontier": 1}, time.Minute, time.Now())
	if err != nil || !ok {
		t.Fatalf("claim: %v %v", ok, err)
	}
	died := make(chan struct{})
	go func() {
		defer close(died)
		f.g.ExecuteWorkItem(ctx, item)
	}()
	<-died
	if err := f.st.SetWorkItemPR(ctx, f.id, 7, "https://forge.example/org/r/pulls/7", time.Now()); err != nil {
		t.Fatal(err)
	}
	// Its worker is gone, so the restart saves rather than reattaches.
	js, err := loadJobState(f.g.namedJobDir(item))
	if err != nil {
		t.Fatal(err)
	}
	f.g.containers().Remove(js.WorkerName)
	s := &Scheduler{Store: f.st, Executor: f.g, OwnerID: "vapulad"}
	if _, err := s.ReattachInterrupted(ctx); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(f.branchFiles(), "work.txt") || len(heldBundles(f.state)) != 1 {
		t.Fatalf("branch %q, held %v; want the work held and not pushed", f.branchFiles(), heldBundles(f.state))
	}
}
