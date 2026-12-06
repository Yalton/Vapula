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
