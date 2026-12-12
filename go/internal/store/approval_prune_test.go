package store

import (
	"context"
	"path/filepath"
	"testing"
	"time"
)

// A withdrawn batch goes a day after it was withdrawn, with its questions;
// an open one stays; one whose notice is still due stays until the notice
// is sent (vap-ygek.19).
func TestFinishedApprovalBatchesArePrunedAfterADay(t *testing.T) {
	ctx := context.Background()
	st, err := Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	now := time.Now()
	for _, id := range []string{"gone", "open", "noticed"} {
		if err := st.CreateApprovalBatch(ctx, ApprovalBatch{ID: id, SessionID: "s", PrincipalID: "p", CreatedAt: now.Add(-3 * time.Hour).Unix(),
			Items: []ApprovalItem{{ID: id + "-q", Title: "Q"}}}); err != nil {
			t.Fatal(err)
		}
	}
	_ = st.WithdrawApprovalBatch(ctx, "gone", now.Add(-2*time.Hour))
	_ = st.WithdrawApprovalBatch(ctx, "noticed", now.Add(-2*time.Hour))
	if _, err := st.db.ExecContext(ctx, `INSERT INTO vap_approval_notices (batch_id, due_at) VALUES ('noticed', ?)`, now.Add(48*time.Hour).Unix()); err != nil {
		t.Fatal(err)
	}

	if ids, err := st.pruneApprovals(ctx, now); err != nil || len(ids) != 0 {
		t.Fatalf("pruned %v, %v two hours after; want none", ids, err)
	}
	ids, err := st.pruneApprovals(ctx, now.Add(23*time.Hour))
	if err != nil || len(ids) != 1 || ids[0] != "gone" {
		t.Fatalf("pruned %v, %v a day after; want [gone]", ids, err)
	}
	if _, found, _ := st.GetApprovalBatch(ctx, "gone"); found {
		t.Fatal("pruned batch still found")
	}
	var items int
	_ = st.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM vap_approval_items WHERE batch_id = 'gone'`).Scan(&items)
	if items != 0 {
		t.Fatalf("%d questions of the pruned batch left", items)
	}
	for _, id := range []string{"open", "noticed"} {
		if _, found, _ := st.GetApprovalBatch(ctx, id); !found {
			t.Fatalf("batch %s was pruned", id)
		}
	}
}
