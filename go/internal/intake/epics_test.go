package intake

import (
	"path/filepath"
	"time"

	"context"
	"sort"
	"strings"
	"testing"
	"vapula.dev/vapula/internal/store"

	"vapula.dev/vapula/internal/adapters"
)

type epicSource struct {
	stubBeadsSource
	epics    []adapters.SourceBead
	children map[string][]adapters.SourceBead
	closed   map[string]string
}

func (s *epicSource) ListOpenEpics(context.Context, string) ([]adapters.SourceBead, error) {
	return s.epics, nil
}

func (s *epicSource) ListChildren(_ context.Context, _ string, id string) ([]adapters.SourceBead, error) {
	return s.children[id], nil
}

func (s *epicSource) Close(_ context.Context, _ string, id, reason string) error {
	s.closed[id] = reason
	return nil
}

// A fleet epic closes once every child and everything under them is closed; unmarked epics, held
// ones, empty ones and ones with open work stay open (vap-ygek.14).
func TestFinishedFleetEpicsAreClosed(t *testing.T) {
	done := func(ids ...string) []adapters.SourceBead {
		var out []adapters.SourceBead
		for _, id := range ids {
			out = append(out, adapters.SourceBead{ID: id, Status: "closed"})
		}
		return out
	}
	src := &epicSource{
		epics: []adapters.SourceBead{
			{ID: "e-fleet", Labels: []string{"fleet"}},
			{ID: "e-agent", Labels: []string{"agent:clio"}},
			{ID: "e-project"},
			{ID: "e-unmarked"},
			{ID: "e-held", Labels: []string{"fleet", "fleet:held"}},
			{ID: "e-open-child", Labels: []string{"fleet"}},
			{ID: "e-open-grandchild", Labels: []string{"fleet"}},
			{ID: "e-empty", Labels: []string{"fleet"}},
		},
		children: map[string][]adapters.SourceBead{
			"e-fleet":           done("e-fleet.2", "e-fleet.1"),
			"e-agent":           done("e-agent.1"),
			"e-project":         done("e-project.1"),
			"e-unmarked":        done("e-unmarked.1"),
			"e-held":            done("e-held.1"),
			"e-open-child":      append(done("x.1"), adapters.SourceBead{ID: "x.2", Status: "in_progress"}),
			"e-open-grandchild": done("y.1"),
			"y.1":               {{ID: "y.1.1", Status: "open"}},
		},
		closed: map[string]string{},
	}
	w := Watcher{Beads: src}
	n, errs := w.CloseFinishedEpics(context.Background(), []EnrolledRepo{
		{Repo: "org/a", Database: "/db", MarkedOnly: true},
		{Repo: "org/b", Database: "/db", Epics: []string{"e-project"}},
	})
	var got []string
	for id := range src.closed {
		got = append(got, id)
	}
	sort.Strings(got)
	if n != 3 || len(errs) != 0 || strings.Join(got, ",") != "e-agent,e-fleet,e-project" {
		t.Fatalf("closed %d %v (errs %v), want e-agent, e-fleet, e-project", n, got, errs)
	}
	if src.closed["e-fleet"] != "All 2 children closed: e-fleet.1, e-fleet.2" {
		t.Fatalf("reason = %q", src.closed["e-fleet"])
	}

	// In a repository that is only a project (not marked), a labelled epic it does not name stays open.
	src.closed = map[string]string{}
	w.CloseFinishedEpics(context.Background(), []EnrolledRepo{{Repo: "org/b", Database: "/db", Epics: []string{"e-project"}}})
	if len(src.closed) != 1 || src.closed["e-project"] == "" {
		t.Fatalf("project-only repo closed %v", src.closed)
	}
}

// The bug bead a journey walk files under the epic is taken by intake, in a
// marked repository and in a project that names the epic (vap-ygek.5.5).
func TestWalkBugBeadsAreTaken(t *testing.T) {
	bug := adapters.SourceBead{ID: "e.2", Parent: "e", Title: "Quiz page errors", IssueType: "bug", Status: "open",
		Labels: []string{"bug", "fleet"}, Description: WalkBugDescription(WalkBug{Body: "open /quiz"}, "e", 1, 1)}
	for _, er := range []EnrolledRepo{
		{Repo: "org/m", Database: "/db", MarkedOnly: true},
		{Repo: "org/p", Database: "/db", DefaultAgent: "local", Epics: []string{"e"}},
	} {
		st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
		if err != nil {
			t.Fatal(err)
		}
		w := Watcher{Beads: stubBeadsSource{ready: map[string][]adapters.SourceBead{"/db": {bug}}}, Store: st, Now: time.Now}
		if rep := w.PollOnce(context.Background(), []EnrolledRepo{er}); rep.Enqueued != 1 || len(rep.RepoErrors) != 0 {
			t.Fatalf("%s: enqueued %d (%v); want the walk's bug taken", er.Repo, rep.Enqueued, rep.RepoErrors)
		}
		items, _ := st.ListWorkItemsByEpic(context.Background(), "e")
		if len(items) != 1 || items[0].ExternalID != "e.2" || items[0].SourceKind != "bead" {
			t.Fatalf("%s: items %+v", er.Repo, items)
		}
		st.Close()
	}
}
