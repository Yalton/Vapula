package intake

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// A bead labelled for a session with hands on a host is not the fleet's: its
// workers have no such access, and such beads used to start there and fail
// after a long run (vap-9m7t, homelab-zc62).
func TestHandsOnBeadsAreLeftForASessionWithAccess(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	src := stubBeadsSource{ready: map[string][]adapters.SourceBead{"/b": {
		{ID: "b-1", Title: "fleet work"},
		{ID: "b-2", Title: "create the Jenkins credentials", Labels: []string{"agent:hands-on"}},
	}}}
	rep := (Watcher{Beads: src, Store: st, Now: time.Now, HandsOnLabel: func() string { return "agent:hands-on" }}).PollOnce(
		context.Background(), []EnrolledRepo{{Repo: "org/r", Database: "/b", DefaultAgent: "local"}})
	if rep.Enqueued != 1 {
		t.Fatalf("enqueued %d, want only the fleet bead", rep.Enqueued)
	}
	it, ok, err := st.ClaimNextWorkItem(context.Background(), "v", map[string]int{"local": 2, "*": 2}, time.Minute, time.Now())
	if err != nil || !ok || it.ExternalID != "b-1" {
		t.Fatalf("claimed %+v %v %v, want b-1", it, ok, err)
	}
}
