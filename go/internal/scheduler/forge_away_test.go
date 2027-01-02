package scheduler

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
	"vapula.dev/vapula/internal/harnesses"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// outage is a forge that answers 502 for longer than any retry window.
func outage() []error {
	errs := make([]error, 8) // the pauses double, so this is long enough
	for i := range errs {
		errs[i] = forge502()
	}
	return errs
}

// A job that meets a forge that is away at its start, at its pull request, at
// its CI poll and at its merge waits there and finishes once the forge is
// back: one agent run, one pull request, never parked (homelab-v831).
func TestAJobWaitsOutAForgeThatIsAway(t *testing.T) {
	defer func(p time.Duration) { forgeRetryPause = p }(forgeRetryPause)
	forgeRetryPause = time.Millisecond
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	forge := &fakePublishForge{hasCI: true, repoErrors: outage(), openErrors: outage(), ciErrors: outage(), mergeErrors: outage(),
		prs: map[int]adapters.PullRequest{7: {State: "open"}}}
	forgeRoot := newForgeWithFleet(t, `{"verify_command": "true", "git_authority": {"merge": "agent", "default_branch": "main"}}`)
	driver := &turnDriver{turns: []map[string]string{{"work.txt": "work\n"}}}
	g := GitPipelineExecutor{Store: st, ForgeURL: forgeRoot, Forge: forge, Driver: driver, Containers: newHostContainers(), JobsDir: t.TempDir(),
		ResolveAgent: frontierAuthor, ForgeRetryWindow: time.Millisecond, PublishRetryWindow: time.Millisecond,
		CIPollInterval: time.Millisecond, CIWaitTimeout: 5 * time.Millisecond}
	item := store.WorkItem{ID: "bead:org/r:r-1", SourceKind: "bead", ExternalID: "r-1", Repo: "org/r", AgentID: "local",
		PayloadJSON: `{"title":"Do the thing","description":"x"}`}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	var faults []AgentFault
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: g, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute,
		FileAgentFault: func(_ context.Context, f AgentFault) error { faults = append(faults, f); return nil }}
	defer func(d time.Duration) { forgeAwayFaultAfter = d }(forgeAwayFaultAfter)
	forgeAwayFaultAfter = 0

	if n, err := sched.Tick(ctx, 1); n != 1 || err != nil {
		t.Fatalf("tick = %d, %v", n, err)
	}
	sched.Wait()

	items, err := st.ListWorkItemsByEpic(ctx, "")
	if err != nil || len(items) != 1 {
		t.Fatalf("items = %+v, %v", items, err)
	}
	if got := items[0]; got.State != store.WorkStateDone || got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s: %s; want done/merged", got.State, got.Phase, got.ErrorKind, got.ErrorDetail)
	}
	if len(driver.prompts) != 1 || len(forge.prTitles) != 1 {
		t.Errorf("agent runs = %d, pull requests = %d; want 1 and 1", len(driver.prompts), len(forge.prTitles))
	}
	if len(faults) == 0 {
		t.Fatal("no fault for the outage")
	}
	for _, f := range faults {
		if f.Title != forgeAwayTitle || f.Repo != "" {
			t.Errorf("fault = %+v; want the one outage fault", f)
		}
	}
}

// A forge that answers but fails or refuses is not away: retries end.
func TestAForgeThatAnswersIsNotAway(t *testing.T) {
	defer func(p time.Duration) { forgeRetryPause = p }(forgeRetryPause)
	forgeRetryPause = time.Millisecond
	for _, e := range []error{
		&adapters.StatusError{Code: http.StatusInternalServerError},
		&adapters.StatusError{Code: http.StatusTooManyRequests},
		&adapters.StatusError{Code: http.StatusNotFound},
		gitOp("fatal: unable to access 'https://forge/o/r.git/': The requested URL returned error: 500", context.Canceled),
		gitOp("remote: Forbidden\nfatal: unable to access 'https://forge/o/r.git/': The requested URL returned error: 403", context.Canceled),
	} {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		err := retryWhileForgeDown(ctx, 5*time.Millisecond, func() error { return e })
		if err == nil || ctx.Err() != nil {
			t.Errorf("%v: retried without end", e)
		}
		cancel()
	}
}

// git's own words for a forge nothing answers at count as away.
func TestGitCannotConnectIsAway(t *testing.T) {
	out, err := runGit(context.Background(), t.TempDir(), "", "ls-remote", "http://127.0.0.1:1/o/r.git")
	if err == nil || !forgeAway(gitOp(out, err)) {
		t.Fatalf("not taken as away: %q %v", out, err)
	}
	// A server that takes the connection and never answers ends this way.
	hung := "fatal: unable to access 'http://forge/o/r.git/': Operation timed out after 300000 milliseconds with 0 bytes received"
	if !forgeAway(&gitError{out: hung}) {
		t.Fatalf("not taken as away: %q", hung)
	}
}

// Taking up an earlier branch and starting from a named one wait for a forge
// that is away too; only the job ending (a stop) gives up.
func TestTheJobsBranchStepsWaitForAForgeThatIsAway(t *testing.T) {
	defer func(p time.Duration) { forgeRetryPause = p }(forgeRetryPause)
	forgeRetryPause = time.Millisecond
	repo := t.TempDir()
	for _, args := range [][]string{{"init", "-q"}, {"remote", "add", "origin", "http://127.0.0.1:1/o/r.git"}} {
		if out, err := runGit(context.Background(), repo, "", args...); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	g := GitPipelineExecutor{ForgeRetryWindow: time.Millisecond}
	item := &store.WorkItem{ExternalID: "r-1", PRNumber: 7, PayloadJSON: `{}`}
	steps := map[string]func(context.Context){
		"earlier branch": func(ctx context.Context) { _, _, _ = g.takeUpBranch(ctx, item, repo, "", "vapula/r-1", "main") },
		"start_from":     func(ctx context.Context) { _ = g.startFromBranch(ctx, item, repo, "", "vapula/r-1", "other") },
	}
	for name, step := range steps {
		ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
		step(ctx)
		if ctx.Err() == nil {
			t.Errorf("%s: gave up while the forge was away", name)
		}
		cancel()
	}
}

// refusePushes makes every push to bare fail as a forge that is away does, and
// returns the file that says a push was tried.
func refusePushes(t *testing.T, bare string) string {
	t.Helper()
	tried := filepath.Join(bare, "push-tried")
	hook := "#!/bin/sh\necho 'Connection refused' >&2\ntouch '" + tried + "'\nexit 1\n"
	if err := os.WriteFile(filepath.Join(bare, "hooks", "pre-receive"), []byte(hook), 0o755); err != nil {
		t.Fatal(err)
	}
	return tried
}

// The wait to save unfinished work ends where nothing else could end it: a
// stop ends the job for good, and a cleanup, which no stop reaches, gives up
// after its window and holds the work.
func TestSavingWorkDoesNotTrapAJob(t *testing.T) {
	defer func(p time.Duration) { forgeRetryPause = p }(forgeRetryPause)
	forgeRetryPause = time.Millisecond
	fixture := func(t *testing.T, outcome harnesses.RunOutcome) (*keepWorkFixture, *store.WorkItem, string) {
		f := newKeepWorkFixture(t, &stopAfterEditDriver{edits: []map[string]string{{"first.txt": "x\n"}},
			outcomes: []harnesses.RunResult{{Outcome: outcome, ErrorDetail: "it ended"}}})
		f.g.ResolveAgent = func(string) harnesses.AgentEngine {
			return harnesses.AgentEngine{Runtime: "antigravity", Provider: "antigravity", Model: "gemini-3.8-flash-medium"}
		}
		f.g.PublishRetryWindow = 10 * time.Millisecond
		items, err := f.st.ListWorkItemsByEpic(context.Background(), "ep")
		if err != nil || len(items) != 1 {
			t.Fatalf("items %v %v", items, err)
		}
		return f, &items[0], refusePushes(t, f.bare)
	}
	t.Run("stop", func(t *testing.T) {
		f, item, tried := fixture(t, harnesses.OutcomeUsageLimit)
		ctx, cancel := context.WithCancelCause(context.Background())
		go func() {
			for range 2000 {
				if _, err := os.Stat(tried); err == nil {
					break
				}
				time.Sleep(10 * time.Millisecond)
			}
			cancel(ErrJobStopped)
		}()
		if out := f.g.ExecuteWorkItem(ctx, item); out.FinalState != store.WorkStateNeedsOwner || out.Phase != PhaseStopped {
			t.Fatalf("stopped job ended %s/%s", out.FinalState, out.Phase)
		}
		tries, err := f.st.ListAttempts(context.Background(), "d-5")
		if err != nil || len(tries) != 1 || tries[0].Phase != PhaseStopped {
			t.Fatalf("the attempt history says %+v %v; want stopped", tries, err)
		}
	})
	t.Run("cleanup", func(t *testing.T) {
		f, item, _ := fixture(t, harnesses.OutcomeFailed)
		out := f.g.ExecuteWorkItem(context.Background(), item)
		done := make(chan struct{})
		go func() { out.Cleanup(store.WorkStateQueued); close(done) }()
		select {
		case <-done:
		case <-time.After(20 * time.Second):
			t.Fatalf("the cleanup still waits for the forge (job ended %s/%s)", out.FinalState, out.Phase)
		}
	})
}

// A request the client can never make is not a forge that is away.
func TestAPermanentRequestErrorIsNotAway(t *testing.T) {
	srv := httptest.NewTLSServer(http.NotFoundHandler()) // a certificate nobody trusts
	defer srv.Close()
	for _, address := range []string{srv.URL, "ftp://forge.invalid/x"} {
		_, err := http.Get(address)
		if err == nil || forgeAway(err) {
			t.Errorf("%s: %v taken as away", address, err)
		}
	}
	if _, err := http.Get("http://127.0.0.1:1"); err == nil || !forgeAway(err) {
		t.Errorf("a refused connection is not taken as away: %v", err)
	}
	if out := "The requested URL returned error: 526"; forgeAway(&gitError{out: out}) {
		t.Errorf("%q taken as away", out)
	}
}
