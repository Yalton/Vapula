package store

import (
	"context"
	"testing"
	"time"
)

func TestWorkItemByID(t *testing.T) {
	st := openTestStore(t)
	ctx := context.Background()
	if _, found, err := st.WorkItemByID(ctx, "bead:a/b:x-1"); err != nil || found {
		t.Fatalf("missing item: found=%v err=%v", found, err)
	}
	item := WorkItem{ID: "bead:a/b:x-1", SourceKind: "bead", Repo: "a/b", ExternalID: "x-1", AgentID: "local", Priority: 2, PayloadJSON: "{}"}
	if err := st.EnqueueWorkItem(ctx, item, time.Now()); err != nil {
		t.Fatal(err)
	}
	got, found, err := st.WorkItemByID(ctx, item.ID)
	if err != nil || !found || got.State != WorkStateQueued || got.ExternalID != "x-1" || got.Repo != "a/b" {
		t.Fatalf("got %+v found=%v err=%v", got, found, err)
	}
}
