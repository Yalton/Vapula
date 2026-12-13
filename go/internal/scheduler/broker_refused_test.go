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

func brokerRefusedRun(t *testing.T, outcome harnesses.RunOutcome, ticks int) store.WorkItem {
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
		EpicID: "ep-b", AgentID: "claude", Priority: 1, PayloadJSON: `{"thread_id":"d-1","instruction":"x"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	detail := `agent CLI failed (log: {"api_error_status":401,"api_error_type":"fleet_broker","result":"API Error: 401 unknown token"})`
	exec := &stubWorkExecutor{fn: func(_ *store.WorkItem) ExecutionOutcome {
		return workerFailureOutcome(harnesses.RunResult{Outcome: outcome, ErrorDetail: detail}, "")
	}}
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		MaxInfraRequeues: 3, NextAgent: func(string, bool) string { return "codex" }}
	for i := 0; i < ticks; i++ {
		if _, err := sched.Tick(ctx, 1); err != nil {
			t.Fatal(err)
		}
		sched.Wait()
	}
	items, _ := st.ListWorkItemsByEpic(ctx, "ep-b")
	if len(items) != 1 {
		t.Fatalf("items %+v", items)
	}
	return items[0]
}

// A refusal from Vapula's own broker runs the job again, on the same agent
// (it is not the provider's usage limit), and never fails it (vap-rzrq).
func TestBrokerRefusalRequeuesTheJob(t *testing.T) {
	item := brokerRefusedRun(t, harnesses.OutcomeBrokerRefused, 1)
	if item.State != store.WorkStateQueued || item.Phase != PhaseBrokerRefused || item.AgentID != "claude" {
		t.Fatalf("item state=%s phase=%s agent=%s; want queued / %s / claude", item.State, item.Phase, item.AgentID, PhaseBrokerRefused)
	}
}

// A broker that keeps refusing hands the job to the owner with the reason.
func TestBrokerThatKeepsRefusingGoesToTheOwner(t *testing.T) {
	item := brokerRefusedRun(t, harnesses.OutcomeBrokerRefused, 3)
	if item.State != store.WorkStateNeedsOwner || item.Phase != PhaseBrokerRefused+"_exhausted" ||
		!strings.Contains(item.ErrorDetail, "unknown token") {
		t.Fatalf("item state=%s phase=%s error=%q", item.State, item.Phase, item.ErrorDetail)
	}
}

// A request the broker never forwards goes to the owner at once.
func TestBrokerPolicyRefusalGoesToTheOwner(t *testing.T) {
	item := brokerRefusedRun(t, harnesses.OutcomeBrokerPolicy, 1)
	if item.State != store.WorkStateNeedsOwner || item.Phase != string(harnesses.OutcomeBrokerPolicy) {
		t.Fatalf("item state=%s phase=%s", item.State, item.Phase)
	}
}
