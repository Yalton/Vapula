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

func usageLimitRun(t *testing.T, next func(string, bool) string) (*store.Store, store.WorkItem, *store.Thread) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "claude", Repo: "org/r"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-u", AgentID: "claude", Priority: 1, PayloadJSON: `{"thread_id":"d-1","instruction":"x"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	detail := `agent CLI failed (log: {"api_error_status":429,"result":"API Error: Request rejected (429)"})`
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		return workerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: detail}, "")
	}}
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute, NextAgent: next}
	if n, err := sched.Tick(ctx, 1); err != nil || n != 1 {
		t.Fatalf("tick = %d, %v", n, err)
	}
	sched.Wait()
	items, _ := st.ListWorkItemsByEpic(ctx, "ep-u")
	th, _ := st.GetThread(ctx, "d-1")
	if len(items) != 1 || th == nil {
		t.Fatalf("items %+v thread %v", items, th)
	}
	return st, items[0], th
}

// A job its provider refuses for usage moves to the next provider's agent,
// queued, and the thread says so (vap-eg1v).
func TestUsageLimitMovesTheJobToTheNextAgent(t *testing.T) {
	st, item, th := usageLimitRun(t, func(a string, _ bool) string {
		if a == "claude" {
			return "codex"
		}
		return ""
	})
	if item.AgentID != "codex" || item.State != store.WorkStateQueued || th.Contact != "codex" {
		t.Fatalf("item agent=%s state=%s, thread contact=%s; want codex, queued, codex", item.AgentID, item.State, th.Contact)
	}
	ev, _ := st.LatestThreadEvent(context.Background(), "d-1")
	if ev == nil || !strings.Contains(ev.BodyJSON, "moves to codex") {
		t.Fatalf("thread event = %+v, want the move noted", ev)
	}
}

// With no agent left, the job goes to the owner, not to failed.
func TestUsageLimitWithNoAgentLeftGoesToTheOwner(t *testing.T) {
	_, item, _ := usageLimitRun(t, func(string, bool) string { return "" })
	if item.State != store.WorkStateNeedsOwner || item.Phase != PhaseUsageLimit+"_exhausted" || item.AgentID != "claude" {
		t.Fatalf("item = %+v, want needs_owner / usage_limit_exhausted on claude", item)
	}
}

// The fallback is told whether the job is safe for the local model: a plain
// direct job is, one counted as large is not (vap-vvgh).
func TestTheFallbackKnowsWhetherTheJobIsSafeForLocal(t *testing.T) {
	var saw []bool
	usageLimitRun(t, func(a string, localOK bool) string {
		saw = append(saw, localOK)
		return ""
	})
	if len(saw) != 1 || !saw[0] {
		t.Fatalf("localOK = %v; want true for a plain direct job", saw)
	}
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	item := store.WorkItem{ID: "w-2", SourceKind: "direct", ExternalID: "d-2", AgentID: "claude", PayloadJSON: `{"thread_id":"d-2"}`}
	if err := st.RecordLargeJob(ctx, "d-2", time.Now()); err != nil {
		t.Fatal(err)
	}
	if st.WorkItemSafeForLocal(ctx, &item) {
		t.Fatal("a large job counts as safe for local")
	}
}

// selfFallbackRun runs runs of a job on nova, an agent that picks its own
// provider (it is its own fallback), each refused by Antigravity for its
// usage limit, and returns the item and the providers marked out.
func selfFallbackRun(t *testing.T, payload string, runs int) (store.WorkItem, []string) {
	t.Helper()
	return runNovaJob(t, payload, runs, workerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: "RESOURCE_EXHAUSTED"}, "antigravity"))
}

// runNovaJob runs a job on nova runs times, each ending with outcome.
func runNovaJob(t *testing.T, payload string, runs int, outcome ExecutionOutcome) (store.WorkItem, []string) {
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
		EpicID: "ep-u", AgentID: "nova", Priority: 1, PayloadJSON: payload}, time.Now()); err != nil {
		t.Fatal(err)
	}
	var refused []string
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		return outcome
	}}
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		NextAgent:       func(a string, _ bool) string { return a },
		ProviderRefused: func(p string) { refused = append(refused, p) }}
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
	return got, refused
}

// An agent that picks its provider runs a refused job again itself, the
// refused provider marked out, and gives up to the owner after
// maxProviderSwitches (vap-vvgh).
func TestAProviderPickingAgentRunsARefusedJobAgain(t *testing.T) {
	item, refused := selfFallbackRun(t, `{"thread_id":"d-1","instruction":"x"}`, 1)
	if item.State != store.WorkStateQueued || item.AgentID != "nova" {
		t.Fatalf("after one refusal: item = %+v, want queued on nova", item)
	}
	if len(refused) != 1 || refused[0] != "antigravity" {
		t.Fatalf("refused = %v, want antigravity marked out", refused)
	}
	item, _ = selfFallbackRun(t, `{"thread_id":"d-1","instruction":"x"}`, maxProviderSwitches)
	if item.State != store.WorkStateNeedsOwner || item.Phase != PhaseUsageLimit+"_exhausted" {
		t.Fatalf("after %d refusals: item = %+v, want needs_owner", maxProviderSwitches, item)
	}
}

// A held PR's frontier review that no provider can run goes back to
// waiting as held, not to the owner, and the run is not counted.
func TestARefusedHeldReviewGoesBackToWaiting(t *testing.T) {
	payload := `{"thread_id":"d-1","instruction":"x","frontier_review":"review it","frontier_reviews":1}`
	item, _ := selfFallbackRun(t, payload, maxProviderSwitches)
	if item.State != store.WorkStateDone || item.Phase != store.PhasePROpened || item.ErrorKind != store.ErrorKindHeldForReview {
		t.Fatalf("item = %+v, want done / pr_opened / held_for_review", item)
	}
	if n := store.FrontierReviews(item.PayloadJSON); n != 0 {
		t.Fatalf("frontier reviews = %d, want the refused run not counted", n)
	}
}

// A job not safe for the local model that found no frontier provider at its
// start (PhaseNoFrontier) waits, and goes to the owner after
// maxProviderSwitches; a held PR's review goes back to waiting as held.
func TestAJobWithNoFrontierWaits(t *testing.T) {
	none := ExecutionOutcome{FinalState: store.WorkStateQueued, Phase: PhaseNoFrontier, ErrorKind: PhaseNoFrontier, ErrorDetail: "no frontier"}
	item, _ := runNovaJob(t, `{"thread_id":"d-1","instruction":"x"}`, 1, none)
	if item.State != store.WorkStateQueued {
		t.Fatalf("after one start: item = %+v, want queued", item)
	}
	item, _ = runNovaJob(t, `{"thread_id":"d-1","instruction":"x"}`, maxProviderSwitches, none)
	if item.State != store.WorkStateNeedsOwner || item.Phase != PhaseNoFrontier+"_exhausted" {
		t.Fatalf("after %d starts: item = %+v, want needs_owner", maxProviderSwitches, item)
	}
	item, _ = runNovaJob(t, `{"thread_id":"d-1","frontier_review":"review it","frontier_reviews":1}`, 1, none)
	if item.State != store.WorkStateDone || item.ErrorKind != store.ErrorKindHeldForReview {
		t.Fatalf("held review: item = %+v, want held again", item)
	}
}
