package projects

import (
	"context"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

type stubBeads struct {
	items []adapters.SourceBead
}

func (s stubBeads) ListReady(_ context.Context, _ string) ([]adapters.SourceBead, error) {
	return s.items, nil
}
func (s stubBeads) Claim(_ context.Context, _, _, _ string) error                   { return nil }
func (s stubBeads) Release(_ context.Context, _, _ string) error                    { return nil }
func (s stubBeads) Close(_ context.Context, _, _, _ string) error                   { return nil }
func (s stubBeads) ReclaimExpired(_ context.Context, _ string, _ time.Duration) error { return nil }

func TestBuildRepoViewProjectsReadyAndHeldBeads(t *testing.T) {
	svc := Service{Beads: stubBeads{items: []adapters.SourceBead{
		{ID: "p-1", Title: "Task 1", Status: "open", Labels: []string{"agent:local"}},
		{ID: "p-2", Title: "Task 2", Status: "open", Labels: []string{"fleet:held"}},
	}}}
	rv := svc.BuildRepoView(context.Background(), "org/app", "app_db")
	if rv.State != "ok" || rv.View == nil || len(rv.View.Beads) != 2 {
		t.Fatalf("unexpected RepoView: %+v", rv)
	}
	if rv.View.Beads[0].State != "ready" || rv.View.Beads[1].State != "held" {
		t.Fatalf("unexpected bead states: %+v", rv.View.Beads)
	}
}

// vap-ca3i: a finished child of an open epic stays in the graph as done and
// counts toward the epic; a finished epic and its children leave it.
func TestBuildRepoViewCountsFinishedChildrenOfOpenEpics(t *testing.T) {
	svc := Service{Beads: stubBeads{items: []adapters.SourceBead{
		{ID: "e-1", Title: "Epic", Status: "open", IssueType: "epic"},
		{ID: "e-1.1", Title: "Open child", Status: "open"},
		{ID: "e-1.2", Title: "Done child", Status: "closed", Labels: []string{"fleet:held"}},
		{ID: "e-2", Title: "Finished epic", Status: "closed", IssueType: "epic"},
		{ID: "e-2.1", Title: "Its child", Status: "closed"},
		{ID: "s-1", Title: "Finished standalone", Status: "closed"},
	}}}
	rv := svc.BuildRepoView(context.Background(), "org/app", "app_db")
	if rv.View == nil || len(rv.View.Beads) != 2 {
		t.Fatalf("beads = %+v", rv.View)
	}
	if len(rv.View.Epics) != 1 || rv.View.Epics[0].Counts["total"] != 2 || rv.View.Epics[0].Counts["done"] != 1 {
		t.Fatalf("epics = %+v", rv.View.Epics)
	}
	if rv.View.Beads[1].State != "done" || rv.View.Totals["open"] != 1 || rv.View.Totals["closed"] != 1 || rv.View.Complete {
		t.Fatalf("view = %+v", rv.View)
	}
}
