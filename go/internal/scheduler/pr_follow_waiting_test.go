package scheduler

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// waitingItem adds a job that opened PR pr and ended done/pr_opened, then
// sends a follow-up on its thread, which queues it to run again.
func waitingItem(t *testing.T, st *store.Store, kind, ext string, pr int) store.WorkItem {
	t.Helper()
	ctx := context.Background()
	thread := "th-" + ext
	it := store.WorkItem{
		ID: kind + ":org/r:" + ext, SourceKind: kind, ExternalID: ext, Repo: "org/r", AgentID: "local", EpicID: "ep",
		State: store.WorkStateDone, Phase: store.PhasePROpened,
		PayloadJSON: `{"title":"t","database":"db","thread_id":"` + thread + `"}`,
	}
	if err := st.EnqueueWorkItem(ctx, it, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.SetWorkItemPR(ctx, it.ID, pr, "https://forge/org/r/pulls/"+ext, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.CreateThread(ctx, store.Thread{ID: thread, Repo: "org/r", Title: "t", State: "pr"}); err != nil {
		t.Fatal(err)
	}
	prior, taken, err := st.AddFollowUpForThread(ctx, thread, "org/r", ext, "also fix the typo", time.Now())
	if err != nil || !taken || prior != store.WorkStateDone {
		t.Fatalf("follow-up: prior=%q taken=%v err=%v", prior, taken, err)
	}
	return it
}

func itemByID(t *testing.T, st *store.Store, id string) store.WorkItem {
	t.Helper()
	items, err := st.ListWorkItemsByEpic(context.Background(), "ep")
	if err != nil {
		t.Fatal(err)
	}
	for _, it := range items {
		if it.ID == id {
			return it
		}
	}
	t.Fatalf("no item %s", id)
	return store.WorkItem{}
}

func threadSays(t *testing.T, st *store.Store, thread, text string) bool {
	t.Helper()
	evs, err := st.ListEventsAfter(context.Background(), thread, 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, ev := range evs {
		if strings.Contains(ev.BodyJSON, text) {
			return true
		}
	}
	return false
}

// A follow-up requeued a finished job; its PR was then merged or closed
// while it waited. The sweep ends the job instead of leaving it queued (and
// counted as open) with its bead never settled (vap-l19j).
func TestAWaitingFollowUpWhosePRMergedOrClosedIsSettled(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	merged := waitingItem(t, st, "bead", "b-merged", 5)
	closed := waitingItem(t, st, "bead", "b-closed", 6)
	open := waitingItem(t, st, "bead", "b-open", 7)
	direct := waitingItem(t, st, "direct", "d-nobead", 8)
	if got := itemByID(t, st, merged.ID); got.State != store.WorkStateQueued {
		t.Fatalf("after the follow-up the item is %s; want queued", got.State)
	}
	fb := &notingBeads{}
	sched := &Scheduler{Store: st, Beads: fb, PRs: fakePRs{
		5: {Number: 5, State: "closed", Merged: true},
		6: {Number: 6, State: "closed"},
		7: {Number: 7, State: "open"},
		8: {Number: 8, State: "closed", Merged: true},
	}}
	n, err := sched.FollowOwnerPRs(ctx)
	if err != nil || n != 3 {
		t.Fatalf("settled = %d, %v; want 3", n, err)
	}
	if !slices.Equal(fb.closed, []string{"b-merged"}) || !slices.Equal(fb.released, []string{"b-closed"}) {
		t.Fatalf("closed=%v released=%v", fb.closed, fb.released)
	}
	if !slices.Contains(fb.labels["b-closed"], "needs-owner") || len(fb.labels["b-open"]) != 0 {
		t.Fatalf("labels = %v", fb.labels)
	}
	for id, phase := range map[string]string{merged.ID: phasePRMerged, closed.ID: phasePRClosed, direct.ID: phasePRMerged} {
		if got := itemByID(t, st, id); got.State != store.WorkStateDone || got.Phase != phase {
			t.Fatalf("%s = %s/%s; want done/%s", id, got.State, got.Phase, phase)
		}
	}
	if got := itemByID(t, st, open.ID); got.State != store.WorkStateQueued {
		t.Fatalf("an item whose PR is still open must stay queued: %s/%s", got.State, got.Phase)
	}
	for _, th := range []string{"th-b-merged", "th-d-nobead"} {
		if !threadSays(t, st, th, "follow-up message was not acted on") {
			t.Fatalf("thread %s was not told the follow-up was not acted on", th)
		}
		if got, _ := st.GetThread(ctx, th); got == nil || got.State == "queued" {
			t.Fatalf("thread %s still shows queued", th)
		}
	}
	// Settled items are not visited again; the open one still is.
	if left, _ := st.ListAwaitingOwnerMerge(ctx); len(left) != 1 || left[0].ID != open.ID {
		t.Fatalf("still awaiting = %+v", left)
	}
	if n, _ := sched.FollowOwnerPRs(ctx); n != 0 {
		t.Fatalf("second pass settled %d", n)
	}
	// A further message on a settled job is refused rather than redoing it.
	if _, taken, _ := st.AddFollowUpForThread(ctx, "th-b-merged", "org/r", "b-merged", "more", time.Now()); taken {
		t.Fatal("a follow-up on a job whose PR merged was taken")
	}
}

// When the job is claimed before the sweep sees its PR merged, it ends at
// claim instead of running again on its spent branch.
func TestAWaitingJobWhosePRMergedEndsAtClaim(t *testing.T) {
	ctx := context.Background()
	st := openTestStore(t)
	it := waitingItem(t, st, "bead", "b-late", 9)
	fb := &notingBeads{}
	exec := &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome {
		t.Error("the job ran again on a merged PR")
		return ExecutionOutcome{FinalState: store.WorkStateDone, Phase: "merged"}
	}}
	sched := &Scheduler{
		OwnerID: "vapulad", Store: st, Beads: fb, AgentSlots: map[string]int{"local": 1}, LeaseTTL: time.Minute,
		Executor: exec, PRs: fakePRs{9: {Number: 9, State: "closed", Merged: true}},
	}
	if n, err := sched.Tick(ctx, 1); err != nil || n != 0 {
		t.Fatalf("tick launched %d, %v; want 0", n, err)
	}
	sched.Wait()
	if got := itemByID(t, st, it.ID); got.State != store.WorkStateDone || got.Phase != phasePRMerged {
		t.Fatalf("item = %s/%s; want done/%s", got.State, got.Phase, phasePRMerged)
	}
	if !slices.Equal(fb.closed, []string{"b-late"}) || len(fb.claimed) != 0 {
		t.Fatalf("closed=%v claimed=%v", fb.closed, fb.claimed)
	}
}
