package scheduler

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// namedBeads is a beads database holding beads by id, recording what was
// closed (with its reason and database) and noted.
type namedBeads struct {
	fakeBeadsSource
	mu      sync.Mutex
	status  map[string]string // bead id -> status; absent: not in this database
	reasons map[string]string // bead id -> close reason
	dbs     []string
	notes   map[string][]string
}

func (n *namedBeads) Get(_ context.Context, db, id string) (adapters.SourceBead, error) {
	n.mu.Lock()
	defer n.mu.Unlock()
	st, ok := n.status[id]
	if !ok {
		return adapters.SourceBead{}, errors.New("no issue found")
	}
	return adapters.SourceBead{ID: id, Status: st}, nil
}

func (n *namedBeads) Close(_ context.Context, db, id, reason string) error {
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.reasons == nil {
		n.reasons = map[string]string{}
	}
	n.reasons[id] = reason
	n.dbs = append(n.dbs, db)
	n.status[id] = "closed"
	return nil
}

func (n *namedBeads) Note(_ context.Context, _, id, text string) error {
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.notes == nil {
		n.notes = map[string][]string{}
	}
	n.notes[id] = append(n.notes[id], text)
	return nil
}

func directItem(t *testing.T, id, instruction string) store.WorkItem {
	t.Helper()
	payload, _ := json.Marshal(map[string]any{"thread_id": id, "instruction": instruction})
	return store.WorkItem{ID: "direct:" + id, SourceKind: "direct", ExternalID: id, Repo: "org/r", AgentID: "local", Priority: 1, PayloadJSON: string(payload)}
}

func TestNamedBeadTakesOnlyTheExactLine(t *testing.T) {
	for _, tc := range []struct{ instr, want string }{
		{"Do it.\n\nbead: r-12\n", "r-12"},
		{"Do it.\n  bead:r-1.2  \r\nmore", "r-1.2"},
		{"see bead: r-12 for context", ""},
		{"bead: r-12 and more", ""},
		{"no bead here", ""},
		{"bead: r-1\nbead: r-2", ""},
		{"bead: r-1\nbead: r-1", "r-1"},
	} {
		item := directItem(t, "d-1", tc.instr)
		if got := namedBead(&item); got != tc.want {
			t.Errorf("namedBead(%q) = %q, want %q", tc.instr, got, tc.want)
		}
	}
	bead := directItem(t, "d-1", "bead: r-1")
	bead.SourceKind = "bead"
	if got := namedBead(&bead); got != "" {
		t.Errorf("a bead job's task must not name a bead to settle: %q", got)
	}
}

// A direct job that Vapula merges closes the bead its task names, in the
// repository's own beads database, with the PR and job in the reason. A job
// whose task names no bead, or names one that is already closed, touches
// nothing.
func TestMergedDirectJobClosesTheBeadItNames(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	for _, it := range []store.WorkItem{
		directItem(t, "d-1", "Add /health.\n\nbead: r-1"),
		directItem(t, "d-2", "Add /health, no bead."),
		directItem(t, "d-3", "Again.\nbead: r-3"),
	} {
		if err := st.EnqueueWorkItem(ctx, it, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	fb := &namedBeads{status: map[string]string{"r-1": "in_progress", "r-3": "closed"}}
	var (
		mu    sync.Mutex // the claim (Tick) and the settle (runAsync) ask from different goroutines
		asked []string
	)
	sched := &Scheduler{
		OwnerID: "vapulad", Store: st, Beads: fb, AgentSlots: map[string]int{"local": 3}, LeaseTTL: time.Minute,
		BeadsDirFor: func(repo string) string {
			mu.Lock()
			defer mu.Unlock()
			asked = append(asked, repo)
			return "/beads/server-r"
		},
		Executor: &stubWorkExecutor{fn: func(item *store.WorkItem) ExecutionOutcome {
			return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged", PRNumber: 9, PRURL: "https://forge/org/r/pulls/9"}
		}},
	}
	if _, err := sched.Tick(ctx, 3); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	if len(fb.reasons) != 1 || !strings.Contains(fb.reasons["r-1"], "PR #9 (https://forge/org/r/pulls/9)") || !strings.Contains(fb.reasons["r-1"], "d-1") {
		t.Fatalf("closed = %v; want only r-1, naming the PR and job", fb.reasons)
	}
	if fb.dbs[0] != "/beads/server-r" {
		t.Fatalf("closed in %v, want the repository's database", fb.dbs)
	}
	mu.Lock()
	defer mu.Unlock()
	for _, r := range asked {
		if r != "org/r" {
			t.Fatalf("resolved beads of %q", r)
		}
	}
}

// A direct job whose PR waits for the owner settles its bead in the owner-PR
// sweep: merged closes it, closed unmerged leaves it open with a note, open
// waits. Direct jobs that name no bead are not read at all.
func TestFollowOwnerPRsSettlesTheBeadADirectJobNames(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	add := func(it store.WorkItem, pr int) {
		t.Helper()
		it.State, it.Phase = store.WorkStateDone, store.PhasePROpened
		if err := st.EnqueueWorkItem(ctx, it, time.Now()); err != nil {
			t.Fatal(err)
		}
		_ = st.SetWorkItemPR(ctx, it.ID, pr, "u", time.Now())
	}
	add(directItem(t, "d-m", "x\nbead: r-m"), 1)
	add(directItem(t, "d-c", "x\nbead: r-c"), 2)
	add(directItem(t, "d-o", "x\nbead: r-o"), 3)
	add(directItem(t, "d-n", "no bead"), 4)
	fb := &namedBeads{status: map[string]string{"r-m": "open", "r-c": "open", "r-o": "open"}}
	prs := fakePRs{
		1: {Number: 1, State: "closed", Merged: true},
		2: {Number: 2, State: "closed"},
		3: {Number: 3, State: "open"},
	}
	sched := &Scheduler{Store: st, Beads: fb, PRs: prs, BeadsDirFor: func(string) string { return "/beads/server-r" }}
	n, err := sched.FollowOwnerPRs(ctx)
	if err != nil || n != 2 {
		t.Fatalf("settled = %d, %v; want 2", n, err)
	}
	if len(fb.reasons) != 1 || fb.reasons["r-m"] == "" {
		t.Fatalf("closed = %v; want only r-m", fb.reasons)
	}
	if fb.status["r-c"] != "open" || len(fb.notes["r-c"]) != 1 || !strings.Contains(fb.notes["r-c"][0], "closed without merging") {
		t.Fatalf("r-c status=%s notes=%v; want open with a note", fb.status["r-c"], fb.notes["r-c"])
	}
	if strings.Join(fb.released, ",") != "r-c" {
		t.Fatalf("released = %v; want only r-c, the unmerged one (vap-7cnf)", fb.released)
	}
	left, _ := st.ListAwaitingOwnerMerge(ctx)
	ids := []string{}
	for _, it := range left {
		ids = append(ids, it.ExternalID)
	}
	if strings.Join(ids, ",") != "d-o,d-n" && strings.Join(ids, ",") != "d-n,d-o" {
		t.Fatalf("still awaiting = %v; want d-o and d-n", ids)
	}
	if n, _ := sched.FollowOwnerPRs(ctx); n != 0 {
		t.Fatalf("second pass settled %d", n)
	}
}
