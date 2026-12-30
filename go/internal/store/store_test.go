package store

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

func openTestStore(t *testing.T) *Store {
	t.Helper()
	st, err := Open(filepath.Join(t.TempDir(), "vapula.db"))
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	t.Cleanup(func() { _ = st.Close() })
	return st
}

func TestExpireAndReleaseResourceLocks(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)
	lockKey := "repo:path:org/repo:.arch/registry.yaml"

	for _, id := range []string{"w1", "w2", "w3"} {
		if err := st.EnqueueWorkItem(ctx, WorkItem{
			ID:         id,
			SourceKind: "bead",
			Repo:       "org/repo",
			ExternalID: id,
			AgentID:    "local",
			Priority:   2,
			LockKeys:   []string{lockKey},
		}, t0); err != nil {
			t.Fatalf("enqueue %s: %v", id, err)
		}
	}

	slots := map[string]int{"local": 2}
	// Claim w1: acquires lockKey.
	got1, ok, err := st.ClaimNextWorkItem(ctx, "sched-1", slots, 60*time.Second, t0)
	if err != nil || !ok || got1.ID != "w1" {
		t.Fatalf("claim 1 = (%v, %v, %v), want w1", got1, ok, err)
	}

	// w2 cannot claim while w1 holds lockKey, even though local has 2 slots.
	_, ok, err = st.ClaimNextWorkItem(ctx, "sched-1", slots, 60*time.Second, t0.Add(5*time.Second))
	if err != nil || ok {
		t.Fatalf("claim while locked = (%v, %v), want false", ok, err)
	}

	// Transition w1 to held: MUST release lockKey immediately (vap-8lo2 regression guard).
	if _, err := st.TransitionWorkItem(ctx, "w1", WorkStateHeld, "held", "", "owner held", t0.Add(10*time.Second)); err != nil {
		t.Fatalf("hold w1: %v", err)
	}

	got2, ok, err := st.ClaimNextWorkItem(ctx, "sched-1", slots, 60*time.Second, t0.Add(11*time.Second))
	if err != nil || !ok || got2.ID != "w2" {
		t.Fatalf("claim after hold = (%v, %v, %v), want w2", got2, ok, err)
	}

	// Advance past w2 lease expiry without heartbeat: w2 requeues & lock frees for next claim.
	expired, err := st.ExpireStaleLeases(ctx, t0.Add(120*time.Second))
	if err != nil || expired != 1 {
		t.Fatalf("ExpireStaleLeases = (%d, %v), want 1", expired, err)
	}
	got3, ok, err := st.ClaimNextWorkItem(ctx, "sched-1", slots, 60*time.Second, t0.Add(121*time.Second))
	if err != nil || !ok || got3 == nil {
		t.Fatalf("claim after expiry = (%v, %v, %v), want item", got3, ok, err)
	}
}

func TestClaimRespectsAgentSlotsAndDependencies(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)

	_ = st.EnqueueWorkItem(ctx, WorkItem{
		ID: "parent", SourceKind: "bead", Repo: "org/a", ExternalID: "a-1", AgentID: "local", Priority: 1,
	}, t0)
	_ = st.EnqueueWorkItem(ctx, WorkItem{
		ID: "child", SourceKind: "bead", Repo: "org/a", ExternalID: "a-2", AgentID: "local", Priority: 0,
		DependsOn: []string{"parent"},
	}, t0)

	// Even though child has higher priority (0), parent must claim first.
	got, ok, err := st.ClaimNextWorkItem(ctx, "sched", map[string]int{"local": 1}, time.Minute, t0)
	if err != nil || !ok || got.ID != "parent" {
		t.Fatalf("first claim = (%v, %v, %v), want parent", got, ok, err)
	}
	if _, err := st.TransitionWorkItem(ctx, "parent", WorkStateDone, "merged", "", "", t0.Add(time.Second)); err != nil {
		t.Fatalf("complete parent: %v", err)
	}

	got2, ok, err := st.ClaimNextWorkItem(ctx, "sched", map[string]int{"local": 1}, time.Minute, t0.Add(2*time.Second))
	if err != nil || !ok || got2.ID != "child" {
		t.Fatalf("second claim = (%v, %v, %v), want child", got2, ok, err)
	}
}

// A paused agent's queued jobs are not claimed; other agents' still are.
func TestAPausedAgentStartsNoJobs(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)
	_ = st.EnqueueWorkItem(ctx, WorkItem{ID: "l", SourceKind: "bead", Repo: "org/a", ExternalID: "a-1", AgentID: "local", Priority: 0}, t0)
	_ = st.EnqueueWorkItem(ctx, WorkItem{ID: "c", SourceKind: "bead", Repo: "org/b", ExternalID: "b-1", AgentID: "claude", Priority: 1}, t0)
	slots := map[string]int{"local": SlotsPaused, "claude": 4}
	got, ok, err := st.ClaimNextWorkItem(ctx, "sched", slots, time.Minute, t0)
	if err != nil || !ok || got.ID != "c" {
		t.Fatalf("claim = (%v, %v, %v), want the claude job", got, ok, err)
	}
	if got, ok, _ := st.ClaimNextWorkItem(ctx, "sched", slots, time.Minute, t0); ok {
		t.Fatalf("claimed %s from a paused agent", got.ID)
	}
	slots["local"] = 1
	if got, ok, _ := st.ClaimNextWorkItem(ctx, "sched", slots, time.Minute, t0); !ok || got.ID != "l" {
		t.Fatalf("unpaused: claim = %v %v, want the local job", got, ok)
	}
}

func TestThreadsEventsAndCoordSessions(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	if err := st.Ping(ctx); err != nil {
		t.Fatalf("Ping: %v", err)
	}

	if err := st.CreateThread(ctx, Thread{ID: "d-1", Kind: "direct", Contact: "local", Repo: "org/a", Instruction: "fix"}); err != nil {
		t.Fatalf("CreateThread: %v", err)
	}
	th, err := st.GetThread(ctx, "d-1")
	if err != nil || th == nil || th.Contact != "local" {
		t.Fatalf("GetThread = (%+v, %v)", th, err)
	}
	seq, err := st.AddEvent(ctx, ThreadEvent{ThreadID: "d-1", EventID: "ev-1", BodyJSON: `{"kind":"text"}`})
	if err != nil || seq <= 0 {
		t.Fatalf("AddEvent = (%d, %v)", seq, err)
	}
	evs, err := st.ListEventsAfter(ctx, "d-1", 0)
	if err != nil || len(evs) != 1 || evs[0].EventID != "ev-1" {
		t.Fatalf("ListEventsAfter = (%+v, %v)", evs, err)
	}

	now := time.Unix(1700000000, 0)
	if err := st.UpsertCoordSession(ctx, CoordSession{
		ID: "s-1", PrincipalID: "agent-a", InstanceID: "inst-1", Generation: 1,
		TokenHash: "hash-1", Runtime: "opencode", Repo: "org/a", Status: "idle",
		StartedAt: now.Unix(), LastHeartbeatAt: now.Unix(), ExpiresAt: now.Add(time.Minute).Unix(),
	}); err != nil {
		t.Fatalf("UpsertCoordSession: %v", err)
	}
	live, err := st.ListLiveCoordSessions(ctx, now.Add(10*time.Second))
	if err != nil || len(live) != 1 || live[0].ID != "s-1" {
		t.Fatalf("ListLiveCoordSessions = (%+v, %v)", live, err)
	}
	latest, err := st.LatestThreadEvent(ctx, "d-1")
	if err != nil || latest == nil || latest.EventID != "ev-1" {
		t.Fatalf("LatestThreadEvent = (%+v, %v)", latest, err)
	}
	_ = st.UpdateThreadResult(ctx, "d-1", "running", "", 0, "")
	if err := st.ReconcileInterruptedThreads(ctx); err != nil {
		t.Fatalf("ReconcileInterruptedThreads: %v", err)
	}
	th2, _ := st.GetThread(ctx, "d-1")
	if th2 == nil || th2.State != "queued" {
		t.Fatalf("expected reconciled state=queued, got %+v", th2)
	}
}
