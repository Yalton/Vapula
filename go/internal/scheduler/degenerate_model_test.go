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

func degenerateOutcome() ExecutionOutcome {
	return workerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeModelDegenerate,
		ErrorDetail: `opencode on model deep: the model's output degenerated: in a fresh session too, the model repeated "/////" 500 times in a row`}, "")
}

// degenerateDirectRun runs one direct job on agent whose model degenerates,
// then ticks again, and returns the item, its thread and how many runs began.
func degenerateDirectRun(t *testing.T, agent string, next func(string, bool) string) (*store.Store, store.WorkItem, *store.Thread, int) {
	t.Helper()
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: agent, Repo: "org/r"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-d", AgentID: agent, Priority: 1, PayloadJSON: `{"thread_id":"d-1","instruction":"x"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	runs := 0
	exec := &stubWorkExecutor{fn: func(it *store.WorkItem) ExecutionOutcome {
		runs++
		if it.AgentID != agent {
			return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged"}
		}
		return degenerateOutcome()
	}}
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute, NextAgent: next}
	if n, err := sched.Tick(ctx, 1); err != nil || n != 1 {
		t.Fatalf("tick = %d, %v", n, err)
	}
	sched.Wait()
	items, _ := st.ListWorkItemsByEpic(ctx, "ep-d")
	th, _ := st.GetThread(ctx, "d-1")
	if len(items) != 1 || th == nil {
		t.Fatalf("items %+v thread %v", items, th)
	}
	return st, items[0], th, runs
}

// A local direct job whose model degenerates fails with the reason and is
// never run on that model again: a local agent has no fallback, and moving
// it to a paid one is the owner's call (vap-39xd).
func TestADegenerateLocalJobFailsWithTheReasonAndIsNotRequeued(t *testing.T) {
	st, item, _, _ := degenerateDirectRun(t, "local", func(string, bool) string { return "" })
	if item.State != store.WorkStateFailed || item.Phase != PhaseModelDegenerate || item.AgentID != "local" {
		t.Fatalf("item = %s / %s on %s; want failed / %s on local", item.State, item.Phase, item.AgentID, PhaseModelDegenerate)
	}
	for _, want := range []string{"local's model produced degenerate output", `"/////"`, "model deep", "not run again"} {
		if !strings.Contains(item.ErrorDetail, want) {
			t.Fatalf("reason %q lacks %q", item.ErrorDetail, want)
		}
	}
	if n, _ := st.BumpInfraAttempts(context.Background(), item.ID); n != 1 {
		t.Fatalf("infra attempts before = %d, want 0: degenerate output is not a server outage", n-1)
	}
	ev, _ := st.LatestThreadEvent(context.Background(), "d-1")
	if ev == nil || !strings.Contains(ev.BodyJSON, "degenerate output") {
		t.Fatalf("thread event = %+v, want the reason", ev)
	}
}

// A job on a provider with a fallback moves to the next provider's agent
// once, instead of running again on the model that degenerated.
func TestADegenerateJobMovesToTheNextAgent(t *testing.T) {
	_, item, th, _ := degenerateDirectRun(t, "claude", func(a string, _ bool) string {
		if a == "claude" {
			return "codex"
		}
		return ""
	})
	if item.State != store.WorkStateQueued || item.AgentID != "codex" || th.Contact != "codex" {
		t.Fatalf("item = %s on %s, thread contact %s; want queued on codex", item.State, item.AgentID, th.Contact)
	}
	if !strings.Contains(item.ErrorDetail, "moves to codex") {
		t.Fatalf("reason %q", item.ErrorDetail)
	}
}

// A bead whose model degenerates skips the second try on the same agent and
// moves straight up its ladder; at the top it is labelled for the owner.
func TestADegenerateBeadMovesStraightUpItsLadder(t *testing.T) {
	seen, beads, agents := ladderRun(t, `{"database":"db","title":"t","ladder":["local","frontier"]}`, degenerateOutcome(), 2)
	if seen[0].State != store.WorkStateQueued || seen[0].AgentID != "frontier" || seen[0].Phase != "escalated" {
		t.Fatalf("round 0: %s on %s (%s); want queued on frontier (escalated)", seen[0].State, seen[0].AgentID, seen[0].Phase)
	}
	if seen[1].State != store.WorkStateFailed || seen[1].Phase != PhaseModelDegenerate {
		t.Fatalf("round 1: %s (%s); want failed (%s)", seen[1].State, seen[1].Phase, PhaseModelDegenerate)
	}
	if strings.Join(agents, ",") != "local,frontier" {
		t.Fatalf("jobs ran on %v, want once on each", agents)
	}
	if len(beads.labels) != 1 || beads.labels[0] != "b-1=fleet:failed" {
		t.Fatalf("labels %v", beads.labels)
	}
}
