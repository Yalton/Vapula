package intake

import (
	"context"
	"fmt"
	"path/filepath"
	"sort"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// readerSource also answers bd show, for the parents of ready beads.
type readerSource struct {
	stubBeadsSource
	all map[string]adapters.SourceBead
}

func (s readerSource) Get(_ context.Context, _ string, id string) (adapters.SourceBead, error) {
	if b, ok := s.all[id]; ok {
		return b, nil
	}
	return adapters.SourceBead{}, fmt.Errorf("no bead %s", id)
}

// In a repository with beads.intake "marked", the fleet takes a bead marked fleet or agent:<id>,
// on itself or on an open bead above it; the nearest agent wins; team marks and beads naming
// both a team and an agent are left alone (vap-ygek.1).
func TestMarkedIntakeTakesBeadsMarkedOnThemselvesOrAnOpenEpic(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	all := map[string]adapters.SourceBead{
		"e-fleet":  {ID: "e-fleet", Status: "open", Labels: []string{"fleet"}},
		"e-agent":  {ID: "e-agent", Status: "open", Labels: []string{"agent:clio"}},
		"e-team":   {ID: "e-team", Status: "open", Labels: []string{"team:reporting"}},
		"e-closed": {ID: "e-closed", Status: "closed", Labels: []string{"fleet"}},
		"e-none":   {ID: "e-none", Status: "open"},
		"e-mid":    {ID: "e-mid", Status: "open", Parent: "e-fleet"},
	}
	ready := []adapters.SourceBead{
		{ID: "own-fleet", Labels: []string{"fleet"}},
		{ID: "own-agent", Labels: []string{"agent:nova"}},
		{ID: "unmarked"},
		{ID: "under-fleet", Parent: "e-fleet"},
		{ID: "under-fleet-deep", Parent: "e-mid"},
		{ID: "under-agent", Parent: "e-agent"},
		{ID: "own-agent-under-agent", Parent: "e-agent", Labels: []string{"agent:vector"}},
		{ID: "fleet-under-agent", Parent: "e-agent", Labels: []string{"fleet"}},
		{ID: "under-team", Parent: "e-team"},
		{ID: "both", Labels: []string{"agent:nova", "team:reporting"}},
		{ID: "under-closed", Parent: "e-closed"},
		{ID: "under-none", Parent: "e-none"},
		{ID: "under-missing", Parent: "e-gone"},
		{ID: "ready-epic", IssueType: "epic", Labels: []string{"fleet"}},
	}
	src := readerSource{stubBeadsSource{ready: map[string][]adapters.SourceBead{"/beads/x": ready}}, all}
	w := Watcher{Beads: src, Store: st, Now: time.Now}
	w.PollOnce(context.Background(), []EnrolledRepo{{Repo: "org/x", Database: "/beads/x", MarkedOnly: true}})

	got := map[string]string{}
	agents := map[string]int{"local": 99, "nova": 99, "clio": 99, "vector": 99}
	for {
		item, ok, err := st.ClaimNextWorkItem(context.Background(), "t", agents, time.Minute, time.Now())
		if err != nil {
			t.Fatal(err)
		}
		if !ok {
			break
		}
		got[item.ExternalID] = item.AgentID
	}
	want := map[string]string{
		"own-fleet": "local", "own-agent": "nova", "under-fleet": "local", "under-fleet-deep": "local",
		"under-agent": "clio", "own-agent-under-agent": "vector", "fleet-under-agent": "clio",
	}
	if fmt.Sprint(sorted(got)) != fmt.Sprint(sorted(want)) {
		t.Fatalf("taken = %v\nwant    %v", got, want)
	}
}

func sorted(m map[string]string) []string {
	out := make([]string, 0, len(m))
	for k, v := range m {
		out = append(out, k+"="+v)
	}
	sort.Strings(out)
	return out
}

// A repository's default agent (its .fleet.json tier) takes beads with the plain fleet mark; a
// bead naming its own agent keeps it (vap-ygek.6).
func TestAPlainFleetMarkGoesToTheRepositorysDefaultAgent(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ready := []adapters.SourceBead{
		{ID: "plain", Labels: []string{"fleet"}},
		{ID: "named", Labels: []string{"agent:clio"}},
	}
	src := readerSource{stubBeadsSource{ready: map[string][]adapters.SourceBead{"/beads/x": ready}}, nil}
	w := Watcher{Beads: src, Store: st, Now: time.Now}
	w.PollOnce(context.Background(), []EnrolledRepo{{Repo: "org/x", Database: "/beads/x", MarkedOnly: true, DefaultAgent: "nova"}})
	got := map[string]string{}
	for {
		item, ok, err := st.ClaimNextWorkItem(context.Background(), "t", map[string]int{"nova": 9, "clio": 9, "local": 9}, time.Minute, time.Now())
		if err != nil {
			t.Fatal(err)
		}
		if !ok {
			break
		}
		got[item.ExternalID] = item.AgentID
	}
	if got["plain"] != "nova" || got["named"] != "clio" {
		t.Fatalf("taken = %v; want plain=nova named=clio", got)
	}
}
