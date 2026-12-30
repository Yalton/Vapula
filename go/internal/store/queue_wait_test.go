package store

import (
	"context"
	"strings"
	"testing"
	"time"
)

// vap-q350: a queued job says why it has not started, with the same tests
// ClaimNextWorkItem applies.
func TestQueueWaitForThread(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	t0 := time.Unix(1700000000, 0)
	enqueue := func(id, ext, agent string, at time.Time, deps, locks []string) {
		t.Helper()
		if err := st.EnqueueWorkItem(ctx, WorkItem{ID: id, SourceKind: "direct", Repo: "o/r", ExternalID: ext, AgentID: agent,
			Priority: 1, DependsOn: deps, LockKeys: locks, PayloadJSON: `{"thread_id":"` + ext + `"}`}, at); err != nil {
			t.Fatal(err)
		}
	}
	wait := func(thread string) *QueueWait {
		t.Helper()
		w, err := st.QueueWaitForThread(ctx, thread, "o/r", thread, map[string]int{"local": 1, "*": 2}, nil, t0.Add(time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		return w
	}

	enqueue("a", "d-a", "local", t0, nil, []string{"repo:o/r"})
	enqueue("b", "d-b", "local", t0.Add(time.Second), nil, nil)
	if w := wait("d-a"); w == nil || w.Blocker != "" || !strings.Contains(w.Reason, "next pass") {
		t.Fatalf("free item = %+v, want no blocker", w)
	}
	if w := wait("d-b"); w == nil || w.Ahead != 1 {
		t.Fatalf("second item = %+v, want 1 ahead", w)
	}

	// The first item runs: the local agent's only slot is taken.
	if _, ok, err := st.ClaimNextWorkItem(ctx, "test", map[string]int{"local": 1}, 2*time.Hour, t0.Add(time.Minute)); err != nil || !ok {
		t.Fatalf("claim: %v %v", ok, err)
	}
	w := wait("d-b")
	if w == nil || w.Blocker != "slots" || w.Running != 1 || w.Slots != 1 || w.Ahead != 0 ||
		w.Reason != "waiting for a slot on agent local: 1 of 1 in use" {
		t.Fatalf("slot-blocked item = %+v", w)
	}

	// Another agent's item needs the lock the running item holds.
	enqueue("c", "d-c", "claude", t0.Add(2*time.Second), nil, []string{"repo:o/r"})
	if w := wait("d-c"); w == nil || w.Blocker != "lock" || !strings.Contains(w.Reason, "repo:o/r (held by a)") {
		t.Fatalf("lock-blocked item = %+v", w)
	}
	// And one waits for an item that has not finished.
	enqueue("d", "d-d", "claude", t0.Add(3*time.Second), []string{"a"}, nil)
	if w := wait("d-d"); w == nil || w.Blocker != "dependencies" || !strings.Contains(w.Reason, "[a]") {
		t.Fatalf("dependency-blocked item = %+v", w)
	}
	// vap-kr0t: an item held after a claim conflict will never start; a
	// thread still saying queued must hear that, not nothing.
	enqueue("e", "d-e", "local", t0.Add(4*time.Second), nil, nil)
	if _, err := st.TransitionWorkItem(ctx, "e", WorkStateHeld, "claim-conflict", "claim_conflict", "assignee mismatch", t0.Add(5*time.Second)); err != nil {
		t.Fatal(err)
	}
	if w := wait("d-e"); w == nil || w.Blocker != "held" || !strings.Contains(w.Reason, "will not start on its own: assignee mismatch") {
		t.Fatalf("held item = %+v", w)
	}
	if w := wait("d-missing"); w != nil {
		t.Fatalf("thread with no queued item = %+v, want nil", w)
	}
}
