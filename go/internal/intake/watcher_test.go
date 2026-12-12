package intake

import (
	"context"
	"path/filepath"
	"strings"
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

func TestSharedDatabaseBeadsGoToTheRepoThatHoldsTheirFiles(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()
	src := stubBeadsSource{ready: map[string][]adapters.SourceBead{
		"/beads/Ancilla_Suite": {
			// Ancilla-Suite-sgo1d: a beelze bead in the shared database.
			{ID: "Ancilla-Suite-sgo1d", Title: "Register browser runner", Description: "Files: beelze/browser_runner.py, .arch/registry.yaml", Labels: []string{"agent:local"}},
			{ID: "Ancilla-Suite-own", Title: "Fix planner", Description: "Files: hermes/planner.py", Labels: []string{"agent:local"}},
			{ID: "Ancilla-Suite-plain", Title: "Tidy docs", Labels: []string{"agent:local"}},
			{ID: "Ancilla-Suite-lbl", Title: "Bump deps", Labels: []string{"agent:local", "repo:beelze"}},
		},
	}}
	repos := []EnrolledRepo{
		{Repo: "ancilla/Ancilla-Suite", Database: "/beads/Ancilla_Suite", MarkedOnly: true, OwnsDatabase: true,
			RootEntries: map[string]bool{"hermes": true, ".arch": true, ".fleet.json": true}},
		{Repo: "ancilla/beelze", Database: "/beads/Ancilla_Suite", MarkedOnly: true,
			RootEntries: map[string]bool{"beelze": true, ".arch": true, ".fleet.json": true}},
	}
	rep := (Watcher{Beads: src, Store: st, Now: time.Now}).PollOnce(context.Background(), repos)
	if rep.Enqueued != 4 {
		t.Fatalf("Enqueued = %d, want 4", rep.Enqueued)
	}
	want := map[string]string{
		"Ancilla-Suite-sgo1d": "ancilla/beelze",
		"Ancilla-Suite-own":   "ancilla/Ancilla-Suite",
		"Ancilla-Suite-plain": "ancilla/Ancilla-Suite",
		"Ancilla-Suite-lbl":   "ancilla/beelze",
	}
	for bead, repo := range want {
		items, err := st.ListWorkItemsByEpic(context.Background(), "")
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for _, it := range items {
			if it.ExternalID == bead {
				found = true
				if it.Repo != repo || it.ID != "bead:"+repo+":"+bead {
					t.Errorf("%s queued for %s (%s), want %s", bead, it.Repo, it.ID, repo)
				}
			}
		}
		if !found {
			t.Errorf("%s not queued", bead)
		}
	}
}

func TestSharedDatabaseBeadWithNoOwnerIsHeldWithReason(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()
	src := stubBeadsSource{ready: map[string][]adapters.SourceBead{
		"/beads/shared": {{ID: "x-1", Title: "Tidy", Labels: []string{"agent:local"}}},
	}}
	repos := []EnrolledRepo{
		{Repo: "org/a", Database: "/beads/shared", RootEntries: map[string]bool{"a": true}},
		{Repo: "org/b", Database: "/beads/shared", RootEntries: map[string]bool{"b": true}},
	}
	(Watcher{Beads: src, Store: st, Now: time.Now}).PollOnce(context.Background(), repos)
	items, _ := st.ListWorkItemsByEpic(context.Background(), "")
	if len(items) != 1 || items[0].State != store.WorkStateHeld || items[0].Phase != "repo_unresolved" ||
		!strings.Contains(items[0].PayloadJSON, "add a repo:") {
		t.Fatalf("items = %+v, want one held repo_unresolved item with the reason", items)
	}
}

// A second poll of the same ready bead adds nothing and says so (vap-yotc).
func TestPollingTheSameBeadAgainCountsNothingNew(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	src := stubBeadsSource{ready: map[string][]adapters.SourceBead{"/b": {{ID: "b-1", Title: "t"}}}}
	w := Watcher{Beads: src, Store: st, Now: time.Now}
	repos := []EnrolledRepo{{Repo: "org/r", Database: "/b", DefaultAgent: "local"}}
	if n := w.PollOnce(context.Background(), repos).Enqueued; n != 1 {
		t.Fatalf("first poll enqueued %d, want 1", n)
	}
	if n := w.PollOnce(context.Background(), repos).Enqueued; n != 0 {
		t.Fatalf("second poll enqueued %d, want 0", n)
	}
}
