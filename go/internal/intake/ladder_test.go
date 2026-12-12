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

// The repository's ladder goes in each bead's payload, except for a bead
// pinned to an agent, which never moves (vap-ygek.27).
func TestTheLadderTravelsWithUnpinnedBeadsOnly(t *testing.T) {
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	src := stubBeadsSource{ready: map[string][]adapters.SourceBead{"/b": {
		{ID: "b-1", Title: "free"},
		{ID: "b-2", Title: "pinned", Labels: []string{"agent:local"}},
	}}}
	(Watcher{Beads: src, Store: st, Now: time.Now}).PollOnce(context.Background(), []EnrolledRepo{
		{Repo: "org/r", Database: "/b", DefaultAgent: "local", Ladder: []string{"local", "frontier"}},
	})
	got := map[string]string{}
	for i := 0; i < 2; i++ {
		it, ok, err := st.ClaimNextWorkItem(context.Background(), "v", map[string]int{"local": 2}, time.Minute, time.Now())
		if err != nil || !ok {
			t.Fatalf("claim: %v %v", ok, err)
		}
		got[it.ExternalID] = it.PayloadJSON
	}
	if !strings.Contains(got["b-1"], `"ladder":["local","frontier"]`) || strings.Contains(got["b-2"], "ladder") {
		t.Fatalf("payloads %v", got)
	}
}
