package scheduler

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// longRunDriver is an agent that edits a file and then keeps working: it
// emits a tool call every few milliseconds (finished ones when boundaries is
// true) until it is stopped, or ends its turn after turns events.
type longRunDriver struct {
	boundaries bool
	turns      int
	runs       []harnesses.RunSpec
	events     atomic.Int32
}

func (d *longRunDriver) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	d.runs = append(d.runs, spec)
	if len(d.runs) > 1 {
		_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, "second.txt"), []byte("second\n"), 0o644)
		if spec.AfterTurn != nil {
			spec.AfterTurn(ctx, func(harnesses.Event) {})
		}
		return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: "done"}
	}
	_ = os.WriteFile(filepath.Join(spec.WorkspaceDir, "first.txt"), []byte("first\n"), 0o644)
	status := "in_progress"
	if d.boundaries {
		status = "completed"
	}
	text, _ := json.Marshal(map[string]any{"type": "tool_call", "status": status})
	tick := time.NewTicker(5 * time.Millisecond)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return harnesses.RunResult{Outcome: harnesses.OutcomeCancelled}
		case <-tick.C:
			if n := d.events.Add(1); d.turns > 0 && int(n) >= d.turns && spec.AfterTurn != nil {
				if next := spec.AfterTurn(ctx, func(harnesses.Event) {}); next == "" {
					return harnesses.RunResult{Outcome: harnesses.OutcomeCompleted, FinalMessage: "turn over"}
				}
			}
			sink(harnesses.Event{Kind: "acp_tool_call", Text: string(text), Timestamp: time.Now()})
		}
	}
}

func fastHandover(t *testing.T, grace time.Duration) {
	t.Helper()
	every, g := usageCheckEvery, handoverGrace
	usageCheckEvery, handoverGrace = 10*time.Millisecond, grace
	t.Cleanup(func() { usageCheckEvery, handoverGrace = every, g })
}

// frontierEngine runs on a frontier provider that needs no broker grant in
// a test; which provider it is does not matter to the handover.
func frontierEngine(string) harnesses.AgentEngine {
	return harnesses.AgentEngine{Runtime: "antigravity", Provider: "antigravity", Model: "gemini-3.8-flash-medium"}
}

// A job whose provider passes the usage gate while it runs is stopped at the
// next finished tool call, goes back to the queue with its work saved on its
// branch, and the next attempt continues from that work (vap-lgmp).
func TestAJobPastTheUsageGateHandsOverWithItsWork(t *testing.T) {
	fastHandover(t, time.Hour)
	d := &longRunDriver{boundaries: true}
	f := newKeepWorkFixture(t, d)
	f.g.ResolveAgent = frontierEngine
	var asked atomic.Int32
	f.g.UsageHandover = func(_ context.Context, item *store.WorkItem, provider string) string {
		if item.ID != f.id || provider != "antigravity" {
			t.Errorf("asked about %s on %q", item.ID, provider)
		}
		if asked.Add(1) < 2 {
			return ""
		}
		return "codex is at 72% of its five-hour window (gate 70%)"
	}
	out := f.attempt()
	if out.FinalState != store.WorkStateQueued || out.Phase != PhaseUsageHandover || out.Provider != "antigravity" {
		t.Fatalf("outcome %+v; want queued for a usage handover on antigravity", out)
	}
	if !strings.Contains(out.ErrorDetail, "72% of its five-hour window") || !strings.Contains(out.ErrorDetail, "unfinished work is saved on branch") {
		t.Fatalf("detail %q; want the reason and the saved work", out.ErrorDetail)
	}
	if files := f.branchFiles(); !strings.Contains(files, "first.txt") {
		t.Fatalf("the branch holds %q; want the first run's edit", files)
	}
	f.g.UsageHandover = func(context.Context, *store.WorkItem, string) string { return "" }
	if out := f.attempt(); out.FinalState != store.WorkStateDone {
		t.Fatalf("second attempt: %+v; want done", out)
	}
	if files := f.branchFiles(); !strings.Contains(files, "first.txt") || !strings.Contains(files, "second.txt") {
		t.Fatalf("the published branch holds %q; want both runs' work", files)
	}
}

// With no finished tool call to stop at, the handover still happens once its
// grace has passed, so a model that only writes keeps nothing running.
func TestAHandoverWithNoBoundaryStopsAfterItsGrace(t *testing.T) {
	fastHandover(t, 30*time.Millisecond)
	f := newKeepWorkFixture(t, &longRunDriver{boundaries: false})
	f.g.ResolveAgent = frontierEngine
	f.g.UsageHandover = func(context.Context, *store.WorkItem, string) string { return "codex is at 90%" }
	if out := f.attempt(); out.Phase != PhaseUsageHandover {
		t.Fatalf("outcome %+v; want a usage handover", out)
	}
}

// A turn that ends while a handover is due ends the run there, without the
// verify and repair prompt that would start another turn.
func TestAHandoverDueAtTheEndOfATurnEndsTheRun(t *testing.T) {
	fastHandover(t, time.Hour)
	d := &longRunDriver{boundaries: false, turns: 8}
	f := newKeepWorkFixture(t, d)
	f.g.ResolveAgent = frontierEngine
	f.g.UsageHandover = func(context.Context, *store.WorkItem, string) string { return "codex is at 90%" }
	if out := f.attempt(); out.Phase != PhaseUsageHandover {
		t.Fatalf("outcome %+v; want a usage handover", out)
	}
}

// Under the gate, or on the local model, the job runs to its end.
func TestAJobUnderTheGateIsNotHandedOver(t *testing.T) {
	fastHandover(t, 20*time.Millisecond)
	for name, eng := range map[string]func(string) harnesses.AgentEngine{
		"under the gate": frontierEngine,
		"local": func(string) harnesses.AgentEngine {
			return harnesses.AgentEngine{Runtime: "opencode", Provider: "local", Model: "deep"}
		},
	} {
		t.Run(name, func(t *testing.T) {
			d := &longRunDriver{boundaries: true, turns: 20}
			f := newKeepWorkFixture(t, d)
			f.g.ResolveAgent = eng
					f.g.UsageHandover = func(_ context.Context, _ *store.WorkItem, provider string) string {
				if name == "local" {
					return "asked for a local run"
				}
				return ""
			}
			if out := f.attempt(); out.Phase == PhaseUsageHandover {
				t.Fatalf("outcome %+v; want the job to run on", out)
			}
		})
	}
}

// The scheduler moves a handed-over job on as after a usage limit, but the
// provider is not counted out for the fleet nor recorded against the job:
// it refused nothing.
func TestAHandedOverJobMovesOnWithoutCountingItsProviderOut(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	if err := st.CreateThread(ctx, store.Thread{ID: "d-1", Kind: "direct", Contact: "vector", Repo: "org/r"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-h", AgentID: "vector", Priority: 1, PayloadJSON: `{"thread_id":"d-1","instruction":"x"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	res := harnesses.RunResult{Outcome: harnesses.OutcomeUsageHandover, ErrorDetail: "codex is at 72%"}
	exec := &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome { return providerFailureOutcome(res, "codex", "gpt-6.1-terra") }}
	var refused []string
	sched := &Scheduler{OwnerID: "v", Store: st, Executor: exec, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		NextAgent:       func(string, bool) string { return "clio" },
		ProviderRefused: func(p string) { refused = append(refused, p) }}
	if _, err := sched.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	item, _, _ := st.WorkItemByID(ctx, "w-1")
	if item.State != store.WorkStateQueued || item.AgentID != "clio" {
		t.Fatalf("item %s on %s; want queued on clio", item.State, item.AgentID)
	}
	if len(refused) != 0 || len(providerFailures(item.PayloadJSON)) != 0 {
		t.Fatalf("codex was counted out (%v) or recorded against the job (%s)", refused, item.PayloadJSON)
	}
}
