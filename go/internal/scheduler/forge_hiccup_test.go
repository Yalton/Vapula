package scheduler

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

func forge502() error {
	return &adapters.StatusError{Forge: "forgejo", Method: "GET", Path: "/repos/o/r", Code: http.StatusBadGateway, Body: "<html>502 Bad Gateway</html>"}
}

// One failed CI poll (the forge timing out or a proxy 502) does not end the
// wait: the job keeps polling and merges once CI passes.
func TestCIWaitRidesOutForgeHiccups(t *testing.T) {
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)
	forge := &fakePublishForge{
		hasCI:    true,
		ciErrors: []error{fmt.Errorf("get status: %w", context.DeadlineExceeded), forge502()},
		ciStates: []adapters.CIState{adapters.CIPending, adapters.CIPending, adapters.CISuccess},
	}
	g := GitPipelineExecutor{Forge: forge, CIPollInterval: 5 * time.Millisecond, CIWaitTimeout: time.Second}
	out := g.publishAndMergePR(context.Background(), &store.WorkItem{ExternalID: "b-1", Repo: "o/r"},
		repoDir, "", "o", "r", "vapula/b-1", "main", loadGitAuthority(repoDir),
		adapters.PullRequest{Number: 3, URL: "u", HeadSHA: "abc"}, nil, nil, nil, nil, "")
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" {
		t.Fatalf("outcome = %+v; want merged after the forge came back", out)
	}
}

// A CI poll the forge rejects (not a hiccup) still ends the wait.
func TestCIWaitStopsOnARejectedPoll(t *testing.T) {
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)
	forge := &fakePublishForge{hasCI: true, ciErrors: []error{&adapters.StatusError{Code: http.StatusNotFound}}}
	g := GitPipelineExecutor{Forge: forge, CIPollInterval: 5 * time.Millisecond, CIWaitTimeout: time.Second}
	out := g.publishAndMergePR(context.Background(), &store.WorkItem{ExternalID: "b-1", Repo: "o/r"},
		repoDir, "", "o", "r", "vapula/b-1", "main", loadGitAuthority(repoDir),
		adapters.PullRequest{Number: 3, URL: "u", HeadSHA: "abc"}, nil, nil, nil, nil, "")
	if out.Phase != "ci_wait_failed" {
		t.Fatalf("outcome = %+v; want ci_wait_failed", out)
	}
}

// Forge calls are retried while the forge is down, for API errors and for
// git commands alike, and stop at once on any other failure.
func TestRetryWhileForgeDown(t *testing.T) {
	defer func(p time.Duration) { forgeRetryPause = p }(forgeRetryPause)
	forgeRetryPause = time.Millisecond
	errs := []error{forge502(), gitOp("fatal: unable to access 'https://forge/o/r.git/': The requested URL returned error: 503", fmt.Errorf("exit 128")), nil}
	calls := 0
	err := retryWhileForgeDown(context.Background(), time.Minute, func() error { calls++; return errs[calls-1] })
	if err != nil || calls != 3 {
		t.Fatalf("err = %v after %d calls; want success on the third", err, calls)
	}
	calls = 0
	rejected := gitOp("error: failed to push some refs (non-fast-forward)", fmt.Errorf("exit 1"))
	err = retryWhileForgeDown(context.Background(), time.Minute, func() error { calls++; return rejected })
	if err == nil || calls != 1 {
		t.Fatalf("err = %v after %d calls; a rejected push must not be retried", err, calls)
	}
	calls = 0
	_ = retryWhileForgeDown(context.Background(), -1, func() error { calls++; return forge502() })
	if calls != 1 {
		t.Fatalf("negative window ran op %d times; want once", calls)
	}
}

// A clone that cannot reach the forge requeues the job.
func TestJobRequeuesWhenTheCloneCannotReachTheForge(t *testing.T) {
	g := GitPipelineExecutor{Forge: &fakePublishForge{}, ForgeRetryWindow: -1, Containers: newHostContainers(), JobsDir: t.TempDir()}
	item := &store.WorkItem{ID: "bead:o/r:b-1", SourceKind: "bead", ExternalID: "b-1", Repo: "o/r", AgentID: "local",
		PayloadJSON: `{"title":"t","description":"d"}`}
	target, err := adapters.ParseRepoTarget(item.Repo, "http://forge.invalid", "", "")
	if err != nil {
		t.Fatal(err)
	}
	dir, _ := g.jobDir(item)
	_, out, ok := g.startJob(context.Background(), item, target, target.ForgeOwner(), target.Name, dir)
	if ok || out.FinalState != store.WorkStateQueued || out.Phase != PhaseForgeUnavailable {
		t.Fatalf("outcome = %+v (ok %v); want queued/%s", out, ok, PhaseForgeUnavailable)
	}
}

// A forge still down when the job starts requeues the job instead of ending
// it with needs_owner.
func TestJobRequeuesWhenTheForgeIsDown(t *testing.T) {
	forge := &fakePublishForge{repoErrors: []error{forge502()}}
	g := GitPipelineExecutor{Forge: forge, ForgeRetryWindow: -1, Containers: newHostContainers(), JobsDir: t.TempDir()}
	item := &store.WorkItem{ID: "bead:o/r:b-1", SourceKind: "bead", ExternalID: "b-1", Repo: "o/r", AgentID: "local",
		PayloadJSON: `{"title":"t","description":"d"}`}
	target, err := adapters.ParseRepoTarget(item.Repo, "http://forge.invalid", "", "")
	if err != nil {
		t.Fatal(err)
	}
	dir, _ := g.jobDir(item)
	_, out, ok := g.startJob(context.Background(), item, target, target.ForgeOwner(), target.Name, dir)
	if ok || out.FinalState != store.WorkStateQueued || out.Phase != PhaseForgeUnavailable {
		t.Fatalf("outcome = %+v (ok %v); want queued/%s", out, ok, PhaseForgeUnavailable)
	}
}

// A job the forge is down for starts again until the forge answers: the wait
// uses up neither its requeues nor its starts, and a long one is one fault.
func TestSchedulerKeepsRequeuingWhileTheForgeIsDown(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "b", SourceKind: "bead", ExternalID: "b", Repo: "o/r", EpicID: "ep", AgentID: "local"}, time.Now()); err != nil {
		t.Fatal(err)
	}
	// A later job of a repository the forge serves, for the same slot.
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "c", SourceKind: "bead", ExternalID: "c", Repo: "o/fine", EpicID: "ep", AgentID: "local"}, time.Now().Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	var order []string
	defer func(d time.Duration) { forgeAwayFaultAfter = d }(forgeAwayFaultAfter)
	forgeAwayFaultAfter = 0
	var faults []AgentFault
	runs, down := 0, config.DefaultLimits().MaxStarts+3
	sched := &Scheduler{OwnerID: "v", Store: st, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute,
		FileAgentFault: func(_ context.Context, f AgentFault) error { faults = append(faults, f); return nil },
		Executor: &stubWorkExecutor{fn: func(it *store.WorkItem) ExecutionOutcome {
			if order = append(order, it.ID); it.ID == "c" {
				return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged"}
			}
			if runs++; runs > down {
				return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged"}
			}
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseForgeUnavailable, ErrorDetail: "get repo: 500"}
		}}}
	for i := 0; i <= down+1; i++ {
		if n, err := sched.Tick(ctx, 1); n != 1 || err != nil {
			t.Fatalf("tick %d = %d, %v", i, n, err)
		}
		sched.Wait()
	}
	items, _ := st.ListWorkItemsByEpic(ctx, "ep")
	if order[1] != "c" {
		t.Fatalf("order = %v; the waiting job holds up the other", order)
	}
	if len(items) != 2 || items[0].State != store.WorkStateDone || runs != down+1 {
		t.Fatalf("items = %+v after %d runs; want done once the forge answers", items, runs)
	}
	if len(faults) != 1 || faults[0].Title != forgeAwayTitle {
		t.Fatalf("faults = %+v; want one for the whole outage", faults)
	}
}

// max_infra_requeues in config.json sets the cap: with 1, the first requeue
// for a model server that is down already goes to the owner.
func TestConfiguredInfraRequeueCapApplies(t *testing.T) {
	ctx := context.Background()
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(cfgPath, []byte(`{"limits":{"max_infra_requeues":1}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	limits, err := config.LoadLimits(cfgPath)
	if err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "b", SourceKind: "bead", ExternalID: "b", Repo: "o/r", EpicID: "ep", AgentID: "local"}, time.Now()); err != nil {
		t.Fatal(err)
	}
	sched := &Scheduler{OwnerID: "v", Store: st, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute,
		MaxInfraRequeues: limits.Limits.MaxInfraRequeues,
		Executor: &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable", ErrorDetail: "502"}
		}}}
	if n, err := sched.Tick(ctx, 1); n != 1 || err != nil {
		t.Fatalf("tick = %d, %v", n, err)
	}
	sched.Wait()
	items, _ := st.ListWorkItemsByEpic(ctx, "ep")
	if len(items) != 1 || items[0].State != store.WorkStateNeedsOwner || items[0].Phase != "model_unavailable_exhausted" {
		t.Fatalf("items = %+v; want needs_owner/model_unavailable_exhausted after one requeue", items)
	}
}

// The CI and merge stage rides out a forge that is down too: the merge and
// the PR reads are retried, and a rejected merge still ends the stage (vap-poba).
func TestMergeStageRetriesWhileTheForgeIsDown(t *testing.T) {
	defer func(p time.Duration) { forgeRetryPause = p }(forgeRetryPause)
	forgeRetryPause = time.Millisecond
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)
	merge := func(forge *fakePublishForge) ExecutionOutcome {
		g := GitPipelineExecutor{Forge: forge, CIPollInterval: time.Millisecond, CIWaitTimeout: time.Second, PublishRetryWindow: time.Minute}
		return g.publishAndMergePR(context.Background(), &store.WorkItem{ExternalID: "b-1", Repo: "o/r"},
			repoDir, "", "o", "r", "vapula/b-1", "main", loadGitAuthority(repoDir), adapters.PullRequest{Number: 3, URL: "u", HeadSHA: "abc"}, nil, nil, nil, nil, "")
	}
	forge := &fakePublishForge{mergeErrors: []error{forge502(), forge502()}}
	if out := merge(forge); out.Phase != "merged" || len(forge.mergeReqs) != 3 {
		t.Fatalf("outcome = %+v after %d merge calls; want merged on the third", out, len(forge.mergeReqs))
	}
	// The merge went through but its reply was lost: the retry sees it merged and does not merge again.
	forge = &fakePublishForge{mergeErrors: []error{forge502()}, prs: map[int]adapters.PullRequest{3: {Merged: true}}}
	if out := merge(forge); out.Phase != "merged" || len(forge.mergeReqs) != 1 {
		t.Fatalf("outcome = %+v after %d merge calls; want merged without a second merge", out, len(forge.mergeReqs))
	}
	forge = &fakePublishForge{mergeErrors: []error{&adapters.StatusError{Code: http.StatusForbidden}}}
	if out := merge(forge); out.Phase == "merged" || len(forge.mergeReqs) != 1 {
		t.Fatalf("outcome = %+v after %d merge calls; a rejected merge must not be retried", out, len(forge.mergeReqs))
	}

	g := GitPipelineExecutor{PublishRetryWindow: time.Minute}
	forge = &fakePublishForge{prErrors: []error{forge502(), forge502()}, prs: map[int]adapters.PullRequest{3: {Merged: true}}}
	g.Forge = forge
	_, out, settled := g.resumeOpenedPR(context.Background(), adapters.PullRequest{Number: 3, URL: "u"}, "o", "r")
	if !settled || out.Phase != "merged" || forge.prCalls != 3 {
		t.Fatalf("resume = %+v settled=%v after %d reads; want merged on the third read", out, settled, forge.prCalls)
	}
}
