package scheduler

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// stopAfterEditDriver edits files on each run and ends it with that run's
// outcome; it records which files were already there when a run began.
type stopAfterEditDriver struct {
	edits    []map[string]string
	outcomes []harnesses.RunResult
	runs     []harnesses.RunSpec
	found    []map[string]bool
}

func (d *stopAfterEditDriver) Run(ctx context.Context, spec harnesses.RunSpec, _ harnesses.EventSink) harnesses.RunResult {
	n := len(d.runs)
	d.runs = append(d.runs, spec)
	seen := map[string]bool{}
	entries, _ := os.ReadDir(spec.WorkspaceDir)
	for _, e := range entries {
		seen[e.Name()] = true
	}
	d.found = append(d.found, seen)
	for name, body := range d.edits[n] {
		_ = os.MkdirAll(filepath.Dir(filepath.Join(spec.WorkspaceDir, name)), 0o755)
		_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, name), []byte(body), 0o644)
	}
	if d.outcomes[n].Outcome == harnesses.OutcomeCompleted && spec.AfterTurn != nil {
		spec.AfterTurn(ctx, func(harnesses.Event) {})
	}
	return d.outcomes[n]
}

// keepWorkFixture is a job on a seeded repository with a real store, run
// attempt by attempt as the scheduler would: each attempt reads the item
// from the store, and its cleanup runs before the next.
type keepWorkFixture struct {
	t     *testing.T
	g     GitPipelineExecutor
	st    *store.Store
	bare  string
	state string
	id    string
}

func newKeepWorkFixture(t *testing.T, d harnesses.Driver) *keepWorkFixture {
	t.Helper()
	root, bare := seedRepo(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	f := &keepWorkFixture{t: t, st: st, bare: bare, state: t.TempDir(), id: "direct:d-5"}
	if err := st.EnqueueWorkItem(context.Background(), store.WorkItem{ID: f.id, SourceKind: "direct", ExternalID: "d-5", Repo: "org/r",
		EpicID: "ep", AgentID: "frontier", Priority: 1, PayloadJSON: `{"thread_id":"d-5","instruction":"Add the work files"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	forge := &baseForge{fakePublishForge: &fakePublishForge{prs: map[int]adapters.PullRequest{7: {State: "open"}}}}
	f.g = GitPipelineExecutor{ForgeURL: root, Forge: forge, Driver: d, Containers: newHostContainers(), Store: st,
		JobsDir: filepath.Join(f.state, "jobs"), PublishRetryWindow: -1}
	return f
}

// attempt runs the job once and cleans up after it.
func (f *keepWorkFixture) attempt() ExecutionOutcome {
	f.t.Helper()
	items, err := f.st.ListWorkItemsByEpic(context.Background(), "ep")
	if err != nil || len(items) != 1 {
		f.t.Fatalf("items %v %v", items, err)
	}
	out := f.g.ExecuteWorkItem(context.Background(), &items[0])
	if out.Cleanup != nil {
		out.Cleanup(out.FinalState)
	}
	return out
}

// branchFiles lists the files on the job's branch in the forge.
func (f *keepWorkFixture) branchFiles() string {
	out, err := exec.Command("git", "-C", f.bare, "ls-tree", "-r", "--name-only", "refs/heads/"+BranchName("d-5")).CombinedOutput()
	if err != nil {
		return ""
	}
	return string(out)
}

// A job whose provider stops it after it edited files goes back to the
// queue with the edits saved on its branch; the next attempt starts from
// them, is told so, and publishes both attempts' work (vap-ozfn).
func TestAJobThatLeavesItsProviderMidWorkKeepsItsEdits(t *testing.T) {
	for name, stop := range map[string]harnesses.RunResult{
		"usage limit":   {Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "The usage limit has been reached"},
		"model refused": {Outcome: harnesses.OutcomeModelRefused, ErrorDetail: "the model is not supported"},
	} {
		t.Run(name, func(t *testing.T) {
			d := &stopAfterEditDriver{
				edits:    []map[string]string{{"first.txt": "first attempt\n"}, {"second.txt": "second attempt\n"}},
				outcomes: []harnesses.RunResult{stop, {Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}},
			}
			f := newKeepWorkFixture(t, d)
			f.g.ResolveAgent = func(string) harnesses.AgentEngine {
				return harnesses.AgentEngine{Runtime: "antigravity", Provider: "antigravity", Model: "gemini-3.8-flash-medium"}
			}
			out := f.attempt()
			if out.FinalState != store.WorkStateQueued || !strings.Contains(out.ErrorDetail, "unfinished work is saved on branch") {
				t.Fatalf("first attempt: %+v; want queued with the work saved", out)
			}
			if files := f.branchFiles(); !strings.Contains(files, "first.txt") {
				t.Fatalf("the branch holds %q; want the first attempt's edit", files)
			}
			items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
			if store.SavedWork(items[0].PayloadJSON) == "" {
				t.Fatalf("the saved commit is not recorded: %s", items[0].PayloadJSON)
			}

			if out := f.attempt(); out.FinalState != store.WorkStateDone {
				t.Fatalf("second attempt: %+v; want done", out)
			}
			if !d.found[1]["first.txt"] {
				t.Fatal("the second attempt did not start from the first attempt's edit")
			}
			if !strings.Contains(d.runs[1].Prompt, "already holds the earlier work") {
				t.Fatalf("the second attempt was not told it continues: %q", d.runs[1].Prompt)
			}
			if files := f.branchFiles(); !strings.Contains(files, "first.txt") || !strings.Contains(files, "second.txt") {
				t.Fatalf("the published branch holds %q; want both attempts' work", files)
			}
		})
	}
}

// A job that goes back to the queue with no edits saves nothing, and its
// next attempt starts fresh.
func TestAJobWithNoEditsStillStartsFresh(t *testing.T) {
	d := &stopAfterEditDriver{
		edits: []map[string]string{{}, {"work.txt": "x\n"}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "usage limit reached"},
			{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}},
	}
	f := newKeepWorkFixture(t, d)
	if out := f.attempt(); out.FinalState != store.WorkStateQueued || strings.Contains(out.ErrorDetail, "saved") {
		t.Fatalf("first attempt: %+v", out)
	}
	if files := f.branchFiles(); files != "" {
		t.Fatalf("a branch was pushed with nothing to save: %q", files)
	}
	if out := f.attempt(); out.FinalState != store.WorkStateDone {
		t.Fatalf("second attempt: %+v", out)
	}
	if strings.Contains(d.runs[1].Prompt, "already holds the earlier work") {
		t.Fatal("a job with nothing saved was told it continues")
	}
}

// Edits a publication guard stops are kept on the host, never pushed.
func TestStoppedEditsOfARequeuedJobAreHeldNotPushed(t *testing.T) {
	needPython(t)
	d := &stopAfterEditDriver{
		edits:    []map[string]string{{"tests/test_x.py": hashlibFake}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "usage limit reached"}},
	}
	f := newKeepWorkFixture(t, d)
	out := f.attempt()
	if out.FinalState != store.WorkStateQueued || !strings.Contains(out.ErrorDetail, "was not pushed") {
		t.Fatalf("outcome %+v; want queued with the work held", out)
	}
	if files := f.branchFiles(); files != "" {
		t.Fatalf("stopped edits were pushed: %q", files)
	}
	held, _ := filepath.Glob(filepath.Join(f.state, "held-checkouts", "*"))
	if len(held) != 1 {
		t.Fatalf("held checkouts %v; want the job's", held)
	}
	if b, err := os.ReadFile(filepath.Join(held[0], "tests", "test_x.py")); err != nil || string(b) != hashlibFake {
		t.Fatalf("the stopped edit is not in the kept checkout: %v", err)
	}
	items, _ := f.st.ListWorkItemsByEpic(context.Background(), "ep")
	if store.SavedWork(items[0].PayloadJSON) != "" {
		t.Fatal("held work was recorded as saved on the branch")
	}
}

// A saved commit the branch no longer points at is not continued from.
func TestABranchThatMovedSinceTheSaveStartsOver(t *testing.T) {
	d := &stopAfterEditDriver{
		edits:    []map[string]string{{"work.txt": "x\n"}},
		outcomes: []harnesses.RunResult{{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}},
	}
	f := newKeepWorkFixture(t, d)
	root := filepath.Dir(filepath.Dir(f.bare))
	pushEarlierAttempt(t, root, f.bare, "d-5")
	if err := f.st.SetSavedWork(context.Background(), f.id, "0123456789abcdef0123456789abcdef01234567"); err != nil {
		t.Fatal(err)
	}
	if out := f.attempt(); out.FinalState != store.WorkStateDone {
		t.Fatalf("outcome %+v", out)
	}
	if d.found[0]["earlier.txt"] || strings.Contains(d.runs[0].Prompt, "already holds the earlier work") {
		t.Fatal("the job continued from a branch that moved since its work was saved")
	}
}
