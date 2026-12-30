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

// restartFixture is a job the previous vapulad started and was running when
// it stopped: its state is saved, its worker "container" runs, and the store
// still has the item running under the old process's owner id.
type restartFixture struct {
	st        *store.Store
	g         GitPipelineExecutor
	ctrs      *hostContainers
	forge     *fakePublishForge
	forgeRoot string
	item      *store.WorkItem
	js        *jobState
	dir       string
	// beforeRestart, when set, configures the Scheduler restart builds —
	// a test captures the agent faults it files with it.
	beforeRestart func(*Scheduler)
}

func newRestartFixture(t *testing.T, verifyCmd string, d *turnDriver) *restartFixture {
	t.Helper()
	return newRestartFixtureWithFleet(t, `{"verify_command": "`+verifyCmd+`"}`, d)
}

// newRestartFixtureWithFleet is newRestartFixture for a repo with the given
// .fleet.json.
func newRestartFixtureWithFleet(t *testing.T, fleetJSON string, d *turnDriver) *restartFixture {
	t.Helper()
	ctx := context.Background()
	f := &restartFixture{ctrs: newHostContainers(), forge: &fakePublishForge{}, forgeRoot: newForgeWithFleet(t, fleetJSON)}
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	t.Cleanup(func() { st.Close() })
	f.st = st
	f.g = GitPipelineExecutor{ForgeURL: f.forgeRoot, Forge: f.forge, Driver: d, MaxRepairs: 2, Containers: f.ctrs, JobsDir: t.TempDir()}
	f.item = &store.WorkItem{
		ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r", AgentID: "local",
		PayloadJSON: `{"title":"Do the thing","description":"x"}`, LockKeys: []string{"repo:org/r"},
	}
	if err := st.EnqueueWorkItem(ctx, *f.item, time.Now()); err != nil {
		t.Fatalf("enqueue: %v", err)
	}
	if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, time.Now()); !ok || err != nil {
		t.Fatalf("claim: %v %v", ok, err)
	}
	_, _ = st.TransitionWorkItem(ctx, f.item.ID, store.WorkStateRunning, "running", "", "", time.Now())

	target, err := adapters.ParseRepoTarget(f.item.Repo, f.forgeRoot, "", "")
	if err != nil {
		t.Fatalf("target: %v", err)
	}
	dir, _ := f.g.jobDir(f.item)
	// The job runs on a frontier provider, so its PR may merge without a
	// frontier review (local_hold.go); localJob makes it a local one.
	f.g.ResolveAgent = frontierAuthor
	js, out, ok := f.g.startJob(ctx, f.item, target, target.ForgeOwner(), target.Name, dir)
	f.g.ResolveAgent = nil
	if !ok {
		t.Fatalf("startJob: %+v", out)
	}
	f.js, f.dir = js, dir
	return f
}

// commitWIP commits the checkout the way a verify run does before it starts.
func (f *restartFixture) commitWIP(t *testing.T) {
	t.Helper()
	for _, args := range [][]string{{"add", "-A"}, {"commit", "-q", "-m", "vapula: work in progress"}} {
		if out, err := hostGitCommand(f.repo(), args...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
}

func (f *restartFixture) repo() string { return filepath.Join(f.dir, "repo") }

// hostGitCommand is git as vapulad runs it on a job's checkout: with the
// host git directory, not the worker's copy.
func hostGitCommand(repo string, args ...string) *exec.Cmd {
	cmd := exec.Command("git", append([]string{"-C", repo}, args...)...)
	cmd.Env = append(os.Environ(), hostGitCmdEnv(repo)...)
	return cmd
}

// restart runs what a new vapulad does on startup and waits for the jobs.
func (f *restartFixture) restart(t *testing.T) []string {
	t.Helper()
	sched := &Scheduler{OwnerID: "vapulad", Store: f.st, Executor: f.g, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute}
	if f.beforeRestart != nil {
		f.beforeRestart(sched)
	}
	workers, err := sched.ReattachInterrupted(context.Background())
	if err != nil {
		t.Fatalf("ReattachInterrupted: %v", err)
	}
	sched.Wait()
	return workers
}

func (f *restartFixture) state(t *testing.T) store.WorkItem {
	t.Helper()
	items, err := f.st.ListWorkItemsByEpic(context.Background(), "")
	if err != nil || len(items) != 1 {
		t.Fatalf("items = %+v, %v", items, err)
	}
	return items[0]
}

func (f *restartFixture) publishedFiles() string {
	out, _ := exec.Command("git", "-C", filepath.Join(f.forgeRoot, "org", "r.git"), "ls-tree", "-r", "--name-only", "vapula/r-1").CombinedOutput()
	return string(out)
}

// A job interrupted by a vapulad restart carries on in the same container
// and checkout, keeps what the agent did before the restart, and finishes.
func TestRestartedJobCarriesOn(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"more.txt": "after\n"}}}
	f := newRestartFixture(t, "test -f before.txt && test -f more.txt", d)
	_ = os.WriteFile(filepath.Join(f.repo(), "before.txt"), []byte("before the restart\n"), 0o644)

	workers := f.restart(t)
	if len(workers) != 1 || workers[0] != f.js.WorkerName {
		t.Fatalf("reattached workers = %v, want [%s]", workers, f.js.WorkerName)
	}
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s, want done", got.State, got.Phase, got.ErrorDetail)
	}
	files := f.publishedFiles()
	if !strings.Contains(files, "before.txt") || !strings.Contains(files, "more.txt") {
		t.Fatalf("published files = %q, want the work from before and after the restart", files)
	}
	if len(f.ctrs.removed) != 1 || f.ctrs.removed[0] != f.js.WorkerName {
		t.Fatalf("removed containers = %v, want the job's worker once it finished", f.ctrs.removed)
	}
	if _, err := os.Stat(f.dir); !os.IsNotExist(err) {
		t.Fatalf("job directory left behind: %v", err)
	}
}

// A job whose worker container is gone cannot carry on: it is requeued and
// its directory removed, so the next claim starts it fresh.
func TestRestartRequeuesJobWithoutWorker(t *testing.T) {
	f := newRestartFixture(t, "true", &turnDriver{})
	f.ctrs.Remove(f.js.WorkerName)

	if workers := f.restart(t); len(workers) != 0 {
		t.Fatalf("reattached workers = %v, want none", workers)
	}
	if got := f.state(t); got.State != store.WorkStateQueued {
		t.Fatalf("item state = %s, want queued", got.State)
	}
	if _, err := os.Stat(f.dir); !os.IsNotExist(err) {
		t.Fatalf("job directory of a requeued job left behind: %v", err)
	}
}

// vapulad stopped during a verify run: the run is stopped, its byproducts
// removed, the saved repair count kept, and the job carries on.
func TestRestartDuringVerifyRestoresTheCheckout(t *testing.T) {
	d := &turnDriver{}
	f := newRestartFixture(t, "test -f work.txt", d)
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.commitWIP(t)
	_ = os.MkdirAll(filepath.Join(f.repo(), "build"), 0o755)
	_ = os.WriteFile(filepath.Join(f.repo(), "build", "out.bin"), []byte("junk"), 0o644)
	f.js.Stage, f.js.Verify.Repairs = stageVerify, 1
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}

	f.restart(t)
	if f.ctrs.stops != 1 {
		t.Fatalf("StopRun calls = %d, want 1 (the interrupted verify run)", f.ctrs.stops)
	}
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s, want done", got.State, got.Phase, got.ErrorDetail)
	}
	if files := f.publishedFiles(); !strings.Contains(files, "work.txt") || strings.Contains(files, "build/") {
		t.Fatalf("published files = %q, want the work without the verify run's byproducts", files)
	}
}

// vapulad stopped after the agent finished: the job goes straight to
// publishing, without running the agent again.
func TestRestartDuringPublishDoesNotRerunTheAgent(t *testing.T) {
	d := &turnDriver{}
	f := newRestartFixture(t, "true", d)
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.js.Stage = stagePublish
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}

	f.restart(t)
	if len(d.prompts) != 0 {
		t.Fatalf("agent ran again with %q", d.prompts)
	}
	if got := f.state(t); got.State != store.WorkStateDone || len(f.forge.prTitles) != 1 {
		t.Fatalf("item = %s/%s, PRs %v; want done with one PR", got.State, got.Phase, f.forge.prTitles)
	}
}

// ctxExecutor records whether its context was cancelled during the run.
type ctxExecutor struct {
	started   chan struct{}
	cancelled chan bool
}

func (e ctxExecutor) ExecuteWorkItem(ctx context.Context, _ *store.WorkItem) ExecutionOutcome {
	close(e.started)
	time.Sleep(100 * time.Millisecond)
	e.cancelled <- ctx.Err() != nil
	return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "done"}
}

// Stopping vapulad (its context cancelled by SIGTERM) does not cancel jobs.
func TestShutdownDoesNotCancelRunningJobs(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	_ = st.EnqueueWorkItem(ctx, store.WorkItem{ID: "a", SourceKind: "bead", ExternalID: "a", Repo: "o/r", AgentID: "local"}, time.Now())
	ex := ctxExecutor{started: make(chan struct{}), cancelled: make(chan bool, 1)}
	sched := &Scheduler{OwnerID: "vapulad", Store: st, Executor: ex, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute}
	if n, err := sched.Tick(ctx, 1); n != 1 || err != nil {
		t.Fatalf("tick = %d, %v", n, err)
	}
	<-ex.started
	cancel()
	if <-ex.cancelled {
		t.Fatal("job's context was cancelled when vapulad's was")
	}
	sched.Wait()
}

// vapulad stopped while the work of an idle-stopped agent was being checked:
// the agent is not run again, and the work is kept and published.
func TestRestartDuringFinalCheckKeepsTheWork(t *testing.T) {
	d := &turnDriver{}
	f := newRestartFixture(t, "test -f work.txt", d)
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.commitWIP(t)
	_ = os.WriteFile(filepath.Join(f.repo(), ".git", "index.lock"), nil, 0o644) // git killed mid-command
	f.js.AgentResult = &harnesses.RunResult{Outcome: harnesses.OutcomeIdleTimeout, ErrorDetail: "idle"}
	f.js.Stage, f.js.VerifyFrom = stageVerify, stageAgentDone
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}

	f.restart(t)
	if len(d.prompts) != 0 {
		t.Fatalf("agent ran again with %q", d.prompts)
	}
	if got := f.state(t); got.State != store.WorkStateDone || got.Phase != "pr_opened" {
		t.Fatalf("item = %s/%s %s, want done/pr_opened", got.State, got.Phase, got.ErrorDetail)
	}
	if files := f.publishedFiles(); !strings.Contains(files, "work.txt") {
		t.Fatalf("published files = %q, want the idle-stopped agent's work", files)
	}
}

// snoopContainers saves a copy of job.json when the n-th command runs.
type snoopContainers struct {
	*hostContainers
	dir   string
	n     int
	runs  int
	saved *jobState
}

func (s *snoopContainers) Run(ctx context.Context, name string, argv []string, emit func(harnesses.Event)) (harnesses.ExecResult, error) {
	s.runs++
	if s.runs == s.n {
		s.saved, _ = loadJobState(s.dir)
	}
	return s.hostContainers.Run(ctx, name, argv, emit)
}

// The state saved during the base comparison has neither used up the repair
// nor marked the comparison done, so a restart there loses neither.
func TestStateSavedDuringBaseComparisonKeepsTheRepair(t *testing.T) {
	d := &turnDriver{turns: []map[string]string{{"work.txt": "x\n"}, {"fixed.txt": "x\n"}}}
	f := newRestartFixture(t, "test -f fixed.txt", d)
	// The worker's run is the main verify (StartVerify); the base run is
	// the first plain Run.
	snoop := &snoopContainers{hostContainers: f.ctrs, dir: f.dir, n: 1}
	f.g.Containers = snoop

	f.restart(t)
	if snoop.saved == nil {
		t.Fatal("no base run happened")
	}
	if snoop.saved.Stage != stageVerify || snoop.saved.Verify.Repairs != 0 || snoop.saved.Verify.BaseChecked {
		t.Fatalf("saved during the base run: stage %s, repairs %d, base checked %v; want verify, 0, false",
			snoop.saved.Stage, snoop.saved.Verify.Repairs, snoop.saved.Verify.BaseChecked)
	}
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s, want done", got.State, got.Phase, got.ErrorDetail)
	}
}

// vapulad stopped after the job ended but before its outcome was recorded:
// the next vapulad records the saved outcome and runs nothing again.
func TestRestartAfterTheJobEndedRecordsItsOutcome(t *testing.T) {
	d := &turnDriver{}
	f := newRestartFixture(t, "true", d)
	f.js.Stage = stageFinished
	f.js.Outcome = &ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: "ci_wait_failed", PRNumber: 9, PRURL: "u"}
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
	f.ctrs.Remove(f.js.WorkerName) // the outcome is applied even when the worker is gone

	f.restart(t)
	if len(d.prompts) != 0 || len(f.forge.prTitles) != 0 {
		t.Fatalf("job ran again: prompts %q, PRs %v", d.prompts, f.forge.prTitles)
	}
	if got := f.state(t); got.State != store.WorkStateNeedsOwner || got.Phase != "ci_wait_failed" {
		t.Fatalf("item = %s/%s; want the saved outcome", got.State, got.Phase)
	}
	if _, err := os.Stat(f.dir); !os.IsNotExist(err) {
		t.Fatalf("job dir left after the outcome was recorded: %v", err)
	}
}

// vapulad stopped while the main verify run was going: the restarted
// vapulad follows that run to its end instead of stopping it and running
// the command again (vap-yvf0).
func TestRestartDuringVerifyFollowsTheRunningVerify(t *testing.T) {
	count := filepath.Join(t.TempDir(), "runs")
	f := newRestartFixture(t, "echo run >> "+count+"; sleep 2; test -f work.txt", &turnDriver{})
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.commitWIP(t)
	head, err := hostGitCommand(f.repo(), "rev-parse", "HEAD").Output()
	if err != nil {
		t.Fatal(err)
	}
	cmd, _ := detectVerifyCommand(f.repo())
	f.js.Verify.BaseCommand = cmd
	run := &verifyRun{ID: "run-1", Head: strings.TrimSpace(string(head)), Command: cmd}
	if err := f.ctrs.StartVerify(context.Background(), f.js.WorkerName, filepath.Join(f.dir, "ctl"), run.ID, cmd); err != nil {
		t.Fatal(err)
	}
	f.js.Stage, f.js.VerifyFrom, f.js.Verify.Pending = stageVerify, stageAgent, run
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}

	f.restart(t)
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s, want done", got.State, got.Phase, got.ErrorDetail)
	}
	b, _ := os.ReadFile(count)
	if n := strings.Count(string(b), "run"); n != 1 || f.ctrs.verifyStarts != 1 || f.ctrs.stops != 0 {
		t.Fatalf("verify ran %d times, %d started, %d stopped; want the one run followed; runs %q", n, f.ctrs.verifyStarts, f.ctrs.stops, f.ctrs.runs)
	}
	if files := f.publishedFiles(); !strings.Contains(files, "work.txt") {
		t.Fatalf("published files = %q", files)
	}
}

// A saved run for another commit is not followed: it is stopped and the
// verify runs again on what the branch holds.
func TestRestartDuringVerifyStopsARunForAnotherCommit(t *testing.T) {
	f := newRestartFixture(t, "test -f work.txt", &turnDriver{})
	_ = os.WriteFile(filepath.Join(f.repo(), "work.txt"), []byte("x\n"), 0o644)
	f.commitWIP(t)
	f.js.Stage, f.js.VerifyFrom = stageVerify, stageAgent
	cmd, _ := detectVerifyCommand(f.repo())
	f.js.Verify.Pending = &verifyRun{ID: "old", Head: "0000000000000000000000000000000000000000", Command: cmd}
	if err := f.js.save(f.dir); err != nil {
		t.Fatal(err)
	}
	f.restart(t)
	if f.ctrs.stops != 1 {
		t.Fatalf("StopRun calls = %d, want 1", f.ctrs.stops)
	}
	if got := f.state(t); got.State != store.WorkStateDone {
		t.Fatalf("item = %s/%s %s, want done", got.State, got.Phase, got.ErrorDetail)
	}
}
