package intake

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

type stubBeadsSource struct {
	adapters.BeadsSource
	ready map[string][]adapters.SourceBead
}

func (s stubBeadsSource) ListReady(_ context.Context, database string) ([]adapters.SourceBead, error) {
	return s.ready[database], nil
}

func TestWatcherFiltersByProjectEpicsAndSkipsPlanPending(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	src := stubBeadsSource{
		ready: map[string][]adapters.SourceBead{
			"/beads/demo": {
				{ID: "ep-1.1", Parent: "ep-1", Title: "In-scope child", Priority: 1},
				{ID: "ep-1.2", Parent: "ep-1", Title: "Pending approval", Priority: 1, Labels: []string{"plan:pending"}},
				{ID: "ep-2.1", Parent: "ep-2", Title: "Other epic child", Priority: 1},
			},
		},
	}

	w := Watcher{Beads: src, Store: st, Now: time.Now}
	rep := w.PollOnce(context.Background(), []EnrolledRepo{
		{Repo: "org/demo", Database: "/beads/demo", DefaultAgent: "local", Epics: []string{"ep-1"}},
	})
	if rep.Enqueued != 1 {
		t.Fatalf("Enqueued = %d, want 1", rep.Enqueued)
	}
	item, ok, err := st.ClaimNextWorkItem(context.Background(), "vapulad", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok || item.ExternalID != "ep-1.1" {
		t.Fatalf("ClaimNextWorkItem = (%+v, %v, %v), want ep-1.1", item, ok, err)
	}
}
