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

func usageLimitRun(t *testing.T, next func(string) string) (*store.Store, store.WorkItem, *store.Thread) {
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
		return workerFailureOutcome(harnesses.RunResult{Outcome: harnesses.OutcomeUsageLimit, ErrorDetail: detail})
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
	st, item, th := usageLimitRun(t, func(a string) string {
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
	_, item, _ := usageLimitRun(t, func(string) string { return "" })
	if item.State != store.WorkStateNeedsOwner || item.Phase != PhaseUsageLimit+"_exhausted" || item.AgentID != "claude" {
		t.Fatalf("item = %+v, want needs_owner / usage_limit_exhausted on claude", item)
	}
}
