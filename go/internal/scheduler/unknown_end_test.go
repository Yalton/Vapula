package scheduler

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// unknownEnd is the outcome of a run on provider whose program ended for a
// reason no text rule knows: here, a sign-in worded anew.
func unknownEnd(provider string) ExecutionOutcome {
	return providerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeUnknown,
		ErrorDetail: "agent CLI failed (log: Your session has ended, sign in again)"}, provider, "")
}

// One other provider, then the job stops: no local model, nothing marked for
// the fleet, and the raw text filed from the first such end.
func TestAnUnknownEndTriesOneOtherProviderThenStops(t *testing.T) {
	for _, agent := range []string{"picks", "claude"} {
		provider := "claude"
		sched, st, exec := startCapJob(t, store.WorkItem{ID: "direct:d-u", SourceKind: "direct", ExternalID: "d-u", Repo: "org/r",
			AgentID: agent, PayloadJSON: `{"thread_id":"d-u"}`},
			func(*store.WorkItem) ExecutionOutcome {
				out := unknownEnd(provider)
				provider = "codex"
				return out
			})
		sched.AgentSlots["picks"], sched.AgentSlots["claude"], sched.AgentSlots["codex"] = 1, 1, 1
		sched.NextAgent = func(a string, localOK bool) string {
			if localOK {
				t.Errorf("%s: the local model was offered", agent)
			}
			if a == "claude" {
				return "codex"
			}
			return a
		}
		sched.ProviderRefused = func(p string) { t.Errorf("%s: %s marked out of usage", agent, p) }
		sched.ProviderSignedOut = func(p string) { t.Errorf("%s: %s marked signed out", agent, p) }
		var filed []AgentFault
		sched.FileAgentFault = func(_ context.Context, f AgentFault) error { filed = append(filed, f); return nil }
		tickFor(t, sched, 10)

		got := capItem(t, st)
		if len(exec.started) != 2 || got.State != store.WorkStateNeedsOwner || got.Phase != PhaseProviderFailed+"_exhausted" {
			t.Fatalf("%s: %d starts, item %s/%s %s; want two starts and needs_owner", agent, len(exec.started), got.State, got.Phase, got.ErrorDetail)
		}
		if len(filed) < 1 || !strings.Contains(filed[0].Detail, "sign in again") {
			t.Fatalf("%s: faults = %+v, want the raw text filed", agent, filed)
		}
	}
}

// On the local model an unknown end is a failure as before, so the bead
// ladder still takes it.
func TestAnUnknownEndOnTheLocalModelIsAFailureAsBefore(t *testing.T) {
	if out := unknownEnd("local"); out.FinalState != store.WorkStateFailed || !failedOnTheModel(out) {
		t.Fatalf("outcome = %+v", out)
	}
}

// A job safe for the local model still does not go there once an unknown
// end has left its agent no paid provider.
func TestAnUnknownEndNeverFallsToTheLocalModel(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	g := GitPipelineExecutor{Store: st, ResolveAgent: func(string) harnesses.AgentEngine {
		return harnesses.AgentEngine{Runtime: "auto", Provider: "frontier", Models: map[string]string{"claude": "opus"}, FallbackModel: "deep"}
	}}
	item := &store.WorkItem{ID: "w-1", AgentID: "nova", ExternalID: "d-1",
		PayloadJSON: `{"provider_failures":[{"provider":"claude","outcome":"unknown","at":"` + time.Now().UTC().Format(time.RFC3339) + `"}]}`}
	if !st.WorkItemSafeForLocal(ctx, item) {
		t.Skip("fixture job is not safe for local")
	}
	_, _, err := g.prepareAgentRuntime(ctx, item, "img", t.TempDir(), "d-1")
	if !errors.Is(err, errAllProvidersFailed) {
		t.Fatalf("err = %v, want every provider failed", err)
	}
}

// A queued job moved off a provider over its usage gate is not offered the
// local model after an unknown end either; a retry gives it every provider.
func TestAnUnknownEndBarsTheUsageMoveUntilARetry(t *testing.T) {
	ctx := context.Background()
	sched, st, _ := startCapJob(t, store.WorkItem{ID: "direct:d-h", SourceKind: "direct", ExternalID: "d-h", Repo: "org/r", AgentID: "claude",
		PayloadJSON: `{"thread_id":"d-h","provider_failures":[{"provider":"codex","outcome":"unknown"}]}`},
		func(*store.WorkItem) ExecutionOutcome { return ExecutionOutcome{} })
	asked := 0
	sched.NextAgent = func(_ string, localOK bool) string {
		asked++
		if localOK {
			t.Error("the local model was offered")
		}
		return ""
	}
	sched.moveUsageHeld(ctx, store.UsageHolds{"claude": {Reason: "claude is over"}}, time.Now())
	if asked == 0 {
		t.Fatal("no next agent was asked for")
	}

	if _, err := st.TransitionWorkItem(ctx, "direct:d-h", store.WorkStateNeedsOwner, "x", "x", "x", time.Now()); err != nil {
		t.Fatal(err)
	}
	if ok, err := st.RequeueWorkItemForThread(ctx, "d-h", "org/r", "d-h", time.Now()); err != nil || !ok {
		t.Fatalf("retry = %v, %v", ok, err)
	}
	if got := capItem(t, st); unknownEnds(got.PayloadJSON) != 0 {
		t.Fatalf("payload after a retry = %s", got.PayloadJSON)
	}
}
