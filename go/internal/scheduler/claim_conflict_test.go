package scheduler

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// vap-kr0t: seen 2026-12-11 on devbox, bead-mac-0s2 said "queued" for hours
// because bd refused the claim (the bead was assigned to someone else): the
// work item was held, and a held item is never retried on its own, but its
// thread was never told.
func TestClaimConflictHandsTheJobToTheOwner(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	now := time.Now()
	if err := st.CreateThread(ctx, store.Thread{ID: "bead-mac-0s2", Kind: "ticket", Repo: "agents/macerator", State: "queued"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "bead:agents/macerator:mac-0s2", SourceKind: "bead", Repo: "agents/macerator",
		ExternalID: "mac-0s2", AgentID: "local", Priority: 1, PayloadJSON: `{"database":"mac"}`}, now); err != nil {
		t.Fatal(err)
	}
	fb := &fakeBeadsSource{claimErr: errors.New(`assignee mismatch: mac-0s2 is held by "someone", expected ""`)}
	exec := &stubWorkExecutor{}
	s := &Scheduler{OwnerID: "vapulad", Store: st, Beads: fb, Executor: exec, AgentSlots: map[string]int{"local": 1}}
	if n, err := s.Tick(ctx, 5); err != nil || n != 0 {
		t.Fatalf("Tick = %d, %v; want nothing launched", n, err)
	}
	th, err := st.GetThread(ctx, "bead-mac-0s2")
	if err != nil || th == nil {
		t.Fatalf("GetThread: %v %v", th, err)
	}
	if th.State != store.WorkStateNeedsOwner || !strings.Contains(th.Reason, "could not claim bead mac-0s2") || !strings.Contains(th.Reason, "assignee mismatch") {
		t.Fatalf("thread = %q %q, want needs_owner naming the claim error", th.State, th.Reason)
	}
}
