package scheduler

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// readableBeads is a fakeBeadsSource that can also read one bead's status.
type readableBeads struct {
	*fakeBeadsSource
	status string
}

func (r readableBeads) Get(_ context.Context, _, id string) (adapters.SourceBead, error) {
	return adapters.SourceBead{ID: id, Status: r.status}, nil
}

// vap-kr0t: seen 2026-12-11 on devbox. Bead mac-0s2 was finished and closed
// by hand on Dec 9 while Vapula's job for it waited; when the job came up,
// bd refused the claim, the work item was held (never retried on its own),
// and its thread said "queued" for hours.
func TestClaimConflictEndsTheJob(t *testing.T) {
	for _, tc := range []struct {
		name, beadStatus      string
		reader                bool
		threadState, inReason string
		itemState             string
	}{
		{"bead closed elsewhere: nothing left to do", "closed", true, "stopped", "closed outside Vapula", store.WorkStateDone},
		{"bead held by someone else: the owner decides", "in_progress", true, store.WorkStateNeedsOwner, "could not claim bead mac-0s2", store.WorkStateHeld},
		{"source cannot read beads: the owner decides", "", false, store.WorkStateNeedsOwner, "assignee mismatch", store.WorkStateHeld},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
			if err != nil {
				t.Fatal(err)
			}
			defer st.Close()
			if err := st.CreateThread(ctx, store.Thread{ID: "bead-mac-0s2", Kind: "ticket", Repo: "agents/macerator", State: "queued"}); err != nil {
				t.Fatal(err)
			}
			if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "bead:agents/macerator:mac-0s2", SourceKind: "bead", Repo: "agents/macerator",
				ExternalID: "mac-0s2", AgentID: "local", Priority: 1, PayloadJSON: `{"database":"mac"}`}, time.Now()); err != nil {
				t.Fatal(err)
			}
			fb := &fakeBeadsSource{claimErr: errors.New(`assignee mismatch: mac-0s2 is held by "someone", expected ""`)}
			var beads adapters.BeadsSource = fb
			if tc.reader {
				beads = readableBeads{fb, tc.beadStatus}
			}
			s := &Scheduler{OwnerID: "vapulad", Store: st, Beads: beads, Executor: &stubWorkExecutor{}, AgentSlots: map[string]int{"local": 1}}
			if n, err := s.Tick(ctx, 5); err != nil || n != 0 {
				t.Fatalf("Tick = %d, %v; want nothing launched", n, err)
			}
			th, err := st.GetThread(ctx, "bead-mac-0s2")
			if err != nil || th == nil {
				t.Fatalf("GetThread: %v %v", th, err)
			}
			if th.State != tc.threadState || !strings.Contains(th.Reason, tc.inReason) {
				t.Fatalf("thread = %q %q, want %q containing %q", th.State, th.Reason, tc.threadState, tc.inReason)
			}
			// A held item still explains itself in job_status; a done one is gone.
			w, err := st.QueueWaitForThread(ctx, "bead-mac-0s2", "agents/macerator", "mac-0s2", nil, nil, time.Now())
			if err != nil {
				t.Fatal(err)
			}
			if got := (w != nil && w.Blocker == store.WorkStateHeld); got != (tc.itemState == store.WorkStateHeld) {
				t.Fatalf("work item wait = %+v, want item state %s", w, tc.itemState)
			}
		})
	}
}
