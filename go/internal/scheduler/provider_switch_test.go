package scheduler

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// providerFailureRun runs a job on nova (an agent that picks its provider)
// runs times, each run failed by provider/model with outcome, and returns
// the item, the providers marked out for usage and those marked signed out.
func providerFailureRun(t *testing.T, runs int, outcome harnesses.RunOutcome, provider, model string, waits bool) (store.WorkItem, []string, []string) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "nova", Repo: "org/r"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-p", AgentID: "nova", Priority: 1, PayloadJSON: `{"thread_id":"d-1","instruction":"x"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	res := harnesses.RunResult{Outcome: outcome, ErrorDetail: "the provider said no"}
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome { return providerFailureOutcome(res, provider, model) }}
	var usage, signedOut []string
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		NextAgent:         func(a string, _ bool) string { return a },
		ProviderRefused:   func(p string) { usage = append(usage, p) },
		ProviderSignedOut: func(p string) { signedOut = append(signedOut, p) },
		WaitsForSignIn:    func(string) bool { return waits }}
	for i := 0; i < runs; i++ {
		if _, err := sched.Tick(ctx, 1); err != nil {
			t.Fatal(err)
		}
		sched.Wait()
	}
	got, ok, err := st.WorkItemByID(ctx, "w-1")
	if err != nil || !ok {
		t.Fatalf("item: %v", err)
	}
	return got, usage, signedOut
}

// Every kind of provider failure moves Nova's job on at once: it is
// requeued on Nova, which leaves the failed provider out of the next start,
// and the failure is saved with what the provider said (vap-m8ue).
func TestEveryProviderFailureMovesTheAuthorOn(t *testing.T) {
	for _, o := range []harnesses.RunOutcome{harnesses.OutcomeModelRefused, harnesses.OutcomeSignInFailed, harnesses.OutcomeModelUnavailable, harnesses.OutcomeUsageLimit} {
		item, usage, signedOut := providerFailureRun(t, 1, o, "codex", "gpt-5.6-terra", false)
		if item.State != store.WorkStateQueued || item.AgentID != "nova" {
			t.Fatalf("%s: item = %s/%s on %s, want queued on nova", o, item.State, item.Phase, item.AgentID)
		}
		fails := providerFailures(item.PayloadJSON)
		if len(fails) != 1 || fails[0].Provider != "codex" || fails[0].Model != "gpt-5.6-terra" || fails[0].Outcome != o || fails[0].Detail != "the provider said no" {
			t.Fatalf("%s: saved failures = %+v", o, fails)
		}
		if got := strings.Join(signedOut, ","); (o == harnesses.OutcomeSignInFailed) != (got == "codex") {
			t.Fatalf("%s: signed out = %q", o, got)
		}
		if got := strings.Join(usage, ","); (o == harnesses.OutcomeUsageLimit) != (got == "codex") {
			t.Fatalf("%s: marked out of usage = %q", o, got)
		}
		eng := harnesses.AgentEngine{Runtime: "auto", Provider: "frontier", Models: map[string]string{"codex": "gpt-5.6-terra", "claude": "opus"}}
		_, prov, _ := harnesses.ResolveRuntime(harnesses.AgentEngine{Runtime: "auto", Order: []string{"codex", "claude"},
			Models: eng.WithoutFailed(fails, time.Now()).Models}, "deep", true)
		left := o == harnesses.OutcomeModelRefused || o == harnesses.OutcomeModelUnavailable
		if left != (prov == "claude") {
			t.Fatalf("%s: next start runs on %s", o, prov)
		}
	}
}

// A job every provider failed goes to the owner with what each one said,
// not with the last raw error.
func TestAJobEveryProviderFailedSaysWhatEachSaid(t *testing.T) {
	item, _, _ := providerFailureRun(t, maxProviderSwitches, harnesses.OutcomeModelRefused, "codex", "gpt-5.6-terra", false)
	if item.State != store.WorkStateNeedsOwner || !strings.Contains(item.ErrorDetail, "every provider nova may use failed the job") ||
		!strings.Contains(item.ErrorDetail, "codex (gpt-5.6-terra): refused the model (the provider said no)") {
		t.Fatalf("item = %s/%s %q", item.State, item.Phase, item.ErrorDetail)
	}
}

// The local model server failing keeps its old handling: requeued as
// model_unavailable, not switched.
func TestTheLocalModelServerFailingIsNotAProviderSwitch(t *testing.T) {
	out := providerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeModelUnavailable, ErrorDetail: "down"}, "local", "deep")
	if out.Phase != "model_unavailable" || out.FinalState != store.WorkStateQueued {
		t.Fatalf("outcome = %+v", out)
	}
	if out := providerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeModelRefused}, "local", "deep"); out.FinalState != store.WorkStateFailed {
		t.Fatalf("local refused model: %+v", out)
	}
}

// A job whose agent has only signed-out providers left waits for the owner
// to sign in again, uncounted, instead of ending (vap-m8ue).
func TestAJobWithOnlySignedOutProvidersWaits(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-s", AgentID: "nova", Priority: 1, PayloadJSON: `{"thread_id":"d-1"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	none := ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseNoFrontier, ErrorKind: PhaseNoFrontier, ErrorDetail: "no frontier"}
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome { return none }},
		AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute, WaitsForSignIn: func(a string) bool { return a == "nova" }}
	for i := 0; i < maxProviderSwitches+2; i++ {
		if _, err := sched.Tick(ctx, 1); err != nil {
			t.Fatal(err)
		}
		sched.Wait()
	}
	got, _, _ := st.WorkItemByID(ctx, "w-1")
	if got.State != store.WorkStateQueued {
		t.Fatalf("item = %s/%s %s, want still queued, waiting for the sign-in", got.State, got.Phase, got.ErrorDetail)
	}
}

// Each kind of provider failure moves a review to the reviewer's next
// provider, which finishes it.
func TestEveryProviderFailureMovesTheReviewOn(t *testing.T) {
	for _, o := range []harnesses.RunOutcome{harnesses.OutcomeModelRefused, harnesses.OutcomeSignInFailed, harnesses.OutcomeModelUnavailable} {
		f, d, _ := novaFixture(t, o, harnesses.OutcomeCompleted)
		var signedOut []string
		f.g.ProviderSignedOut = func(p string) { signedOut = append(signedOut, p) }
		f.restart(t)
		// A refused sign-in counts the provider out for the fleet, so the
		// next review leaves it out without a turn (vap-tbsm).
		if got := strings.Join(signedOut, ","); (o == harnesses.OutcomeSignInFailed) != (got == "claude") {
			t.Fatalf("%s: signed out %q", o, got)
		}
		if got := f.state(t); got.Phase != "merged" {
			t.Fatalf("%s: item = %s/%s %s; want merged after the next provider approved", o, got.State, got.Phase, got.ErrorDetail)
		}
		if got := d.reviewModels(); got != "opus,gpt-x" {
			t.Fatalf("%s: review runs on %s; want claude then codex", o, got)
		}
	}
}

// The model that wrote the work does not review it: Nova's work on Claude
// is reviewed on Codex, and work on its only provider falls to local.
func TestTheAuthorsModelDoesNotReviewItsWork(t *testing.T) {
	nova := harnesses.AgentEngine{AgentID: "nova", Name: "Nova", Runtime: "auto", Provider: "frontier",
		Models: map[string]string{"claude": "opus", "codex": "gpt-x"}, FallbackModel: "deep"}
	for _, c := range []struct {
		authorProv, authorModel string
		models                  map[string]string
		want                    string
	}{
		{"claude", "opus", nil, "codex/gpt-x"},
		{"codex", "gpt-x", nil, "claude/opus"},
		{"codex", "gpt-x", map[string]string{"codex": "gpt-x"}, "local/deep"},
		{"codex", "gpt-other", map[string]string{"codex": "gpt-x"}, "codex/gpt-x"}, // another model of the same provider may
	} {
		eng := nova
		if c.models != nil {
			eng.Models = c.models
		}
		g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep",
			ResolveAgent: func(string) harnesses.AgentEngine { return eng }}
		run := &jobRun{item: &store.WorkItem{AgentID: "nova"}, vs: &verifySession{}, dir: t.TempDir(),
			js: &jobState{Engine: eng, Provider: c.authorProv, Model: c.authorModel}}
		rs := &reviewState{Reviewer: "nova"}
		if _, _, err := g.reviewerSpec(run, rs); err != nil {
			t.Fatal(err)
		}
		if got := rs.Provider + "/" + rs.Model; got != c.want {
			t.Errorf("author %s/%s: reviewer runs on %s, want %s", c.authorProv, c.authorModel, got, c.want)
		}
	}
}

// A job the executor requeued that goes to the owner here shows that on its
// page, not "queued" (vap-rsir: d-f4658bbc0b04 said queued for hours).
func TestAJobThatGoesToTheOwnerDoesNotStillSayQueued(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "nova", Repo: "org/r", State: "queued"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-q", AgentID: "nova", Priority: 1, PayloadJSON: `{"thread_id":"d-1"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	down := ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: "model_unavailable", ErrorKind: "model_unavailable", ErrorDetail: "down"}
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome { return down }},
		AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute, MaxInfraRequeues: 2}
	for i := 0; i < 2; i++ {
		if _, err := sched.Tick(ctx, 1); err != nil {
			t.Fatal(err)
		}
		sched.Wait()
	}
	item, _, _ := st.WorkItemByID(ctx, "w-1")
	th, err := st.GetThread(ctx, "d-1")
	if err != nil || th == nil {
		t.Fatalf("thread: %v", err)
	}
	if item.State != store.WorkStateNeedsOwner || th.State != store.WorkStateNeedsOwner {
		t.Fatalf("item %s, thread %s; want both needs_owner", item.State, th.State)
	}
}

// pinnedUsageRun runs a job on clio, pinned to one provider with no agent to
// move to, once, failed with outcome, and returns the item and the agent
// faults filed.
func pinnedUsageRun(t *testing.T, outcome harnesses.RunOutcome, providersOut bool) (store.WorkItem, []AgentFault) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "bead", ExternalID: "b-1", Repo: "org/r",
		AgentID: "clio", Priority: 1, PayloadJSON: `{"title":"Fix it"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	res := harnesses.RunResult{Outcome: outcome, ErrorDetail: "the provider said no"}
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome { return providerFailureOutcome(res, "claude", "opus") }}
	var faults []AgentFault
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		NextAgent:         func(string, bool) string { return "" },
		WaitsForProviders: func(string) bool { return providersOut },
		FileAgentFault:    func(_ context.Context, f AgentFault) error { faults = append(faults, f); return nil }}
	if _, err := sched.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	got, ok, err := st.WorkItemByID(ctx, "w-1")
	if err != nil || !ok {
		t.Fatalf("item: %v", err)
	}
	return got, faults
}

// vap-i6ch: a job whose every provider is out of usage waits queued and
// starts by itself, with no page and no agent bead. When the providers are
// not all out, it goes to an agent, named for its cause: a usage limit, or
// a provider failure such as a refused model.
func TestAJobWaitsForUsageAndOtherwiseGoesToAnAgent(t *testing.T) {
	item, faults := pinnedUsageRun(t, harnesses.OutcomeUsageLimit, true)
	if item.State != store.WorkStateQueued || len(faults) != 0 {
		t.Fatalf("every provider out: item %s/%s, faults %+v; want queued and none", item.State, item.Phase, faults)
	}
	for o, phase := range map[harnesses.RunOutcome]string{
		harnesses.OutcomeUsageLimit:   "usage_limit_exhausted",
		harnesses.OutcomeModelRefused: "provider_failed_exhausted",
	} {
		item, faults := pinnedUsageRun(t, o, false)
		if item.State != store.WorkStateNeedsOwner || item.Phase != phase || len(faults) != 1 || faults[0].Phase != phase {
			t.Fatalf("%s: item %s/%s, faults %+v; want %s for an agent", o, item.State, item.Phase, faults, phase)
		}
	}
}
