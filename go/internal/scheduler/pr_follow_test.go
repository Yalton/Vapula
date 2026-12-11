package scheduler

import (
	"context"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

type notingBeads struct {
	fakeBeadsSource
	nmu    sync.Mutex
	labels map[string][]string
	notes  map[string][]string
}

func (n *notingBeads) AddLabel(_ context.Context, _, id, label string) error {
	n.nmu.Lock()
	defer n.nmu.Unlock()
	if n.labels == nil {
		n.labels = map[string][]string{}
	}
	n.labels[id] = append(n.labels[id], label)
	return nil
}

func (n *notingBeads) Note(_ context.Context, _, id, text string) error {
	n.nmu.Lock()
	defer n.nmu.Unlock()
	if n.notes == nil {
		n.notes = map[string][]string{}
	}
	n.notes[id] = append(n.notes[id], text)
	return nil
}

type fakePRs map[int]adapters.PullRequest

func (f fakePRs) GetPR(_ context.Context, _, _ string, number int) (adapters.PullRequest, error) {
	return f[number], nil
}

func openTestStore(t *testing.T) *store.Store {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	t.Cleanup(func() { st.Close() })
	return st
}

// A job whose PR waits for the owner must not close its bead as merged.
func TestPROpenedForOwnerKeepsTheBeadClaimed(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{
		ID: "bead:org/r:b-1", SourceKind: "bead", ExternalID: "b-1", Repo: "org/r", EpicID: "ep", AgentID: "local", Priority: 1,
	}, time.Now()); err != nil {
		t.Fatal(err)
	}
	fb := &notingBeads{}
	sched := &Scheduler{
		OwnerID: "vapulad", Store: st, Beads: fb, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute,
		Executor: &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: store.PhasePROpened, PRNumber: 7, PRURL: "https://forge/org/r/pulls/7"}
		}},
	}
	if n, err := sched.Tick(ctx, 1); err != nil || n != 1 {
		t.Fatalf("tick = %d, %v", n, err)
	}
	sched.Wait()
	if len(fb.closed) != 0 || len(fb.released) != 0 {
		t.Fatalf("bead closed=%v released=%v; it must stay claimed while the PR waits", fb.closed, fb.released)
	}
	items, err := st.ListAwaitingOwnerMerge(ctx)
	if err != nil || len(items) != 1 || items[0].PRNumber != 7 {
		t.Fatalf("awaiting = %+v, %v; want the item with PR 7", items, err)
	}
}

// The sweep closes the beads of merged PRs, hands back those of PRs closed
// unmerged, leaves open ones, and finds the PR of older items on their thread.
func TestFollowOwnerPRsSettlesMergedAndClosedPRs(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	add := func(id string, pr int, payload string) {
		t.Helper()
		if err := st.EnqueueWorkItem(ctx, store.WorkItem{
			ID: "bead:org/r:" + id, SourceKind: "bead", ExternalID: id, Repo: "org/r", AgentID: "local",
			State: store.WorkStateDone, Phase: store.PhasePROpened, PayloadJSON: payload,
		}, time.Now()); err != nil {
			t.Fatal(err)
		}
		if pr > 0 {
			_ = st.SetWorkItemPR(ctx, "bead:org/r:"+id, pr, "u", time.Now())
		}
	}
	add("merged", 1, "")
	add("closed", 2, "")
	add("open", 3, "")
	// Older bead items name no thread; their job reported to "bead-<id>".
	add("old.1", 0, `{"title":"t","database":"db"}`)
	if err := st.CreateThread(ctx, store.Thread{ID: "bead-old-1", Repo: "org/r", Title: "old", State: "done"}); err != nil {
		t.Fatal(err)
	}
	if err := st.UpdateThreadResult(ctx, "bead-old-1", "done", "", 4, "u4"); err != nil {
		t.Fatal(err)
	}
	fb := &notingBeads{}
	sched := &Scheduler{Store: st, Beads: fb, PRs: fakePRs{
		1: {Number: 1, State: "closed", Merged: true},
		2: {Number: 2, State: "closed"},
		3: {Number: 3, State: "open"},
		4: {Number: 4, State: "closed", Merged: true},
	}}
	n, err := sched.FollowOwnerPRs(ctx)
	if err != nil || n != 3 {
		t.Fatalf("settled = %d, %v; want 3", n, err)
	}
	slices.Sort(fb.closed)
	if !slices.Equal(fb.closed, []string{"merged", "old.1"}) || !slices.Equal(fb.released, []string{"closed"}) {
		t.Fatalf("closed=%v released=%v", fb.closed, fb.released)
	}
	if !slices.Contains(fb.labels["closed"], "needs-owner") {
		t.Fatalf("a bead whose PR was closed unmerged must be marked needs-owner: %v", fb.labels)
	}
	left, _ := st.ListAwaitingOwnerMerge(ctx)
	if len(left) != 1 || left[0].ExternalID != "open" {
		t.Fatalf("still awaiting = %+v; want only the open PR", left)
	}
	// A second pass settles nothing more.
	if n, _ := sched.FollowOwnerPRs(ctx); n != 0 {
		t.Fatalf("second pass settled %d", n)
	}
}
