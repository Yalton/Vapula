package server

import (
	"context"
	"net/http"
	"testing"

	"vapula.dev/vapula/internal/store"
)

type recordingStopper struct{ stopped []string }

func (r *recordingStopper) Stop(id string) bool { r.stopped = append(r.stopped, id); return true }

// POST /api/threads/{id}/stop ends the thread's running job through the
// scheduler, not only a live agent session.
func TestThreadStopStopsTheJob(t *testing.T) {
	stops := &recordingStopper{}
	_, ts, st := newTestServer(t, WithJobStopper(stops))
	if err := st.CreateThread(context.Background(), store.Thread{ID: "bead-x-1", Kind: "direct", Contact: "local", Repo: "org/a"}); err != nil {
		t.Fatal(err)
	}
	resp, err := http.Post(ts.URL+"/api/threads/bead-x-1/stop", "application/json", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("stop status = %d", resp.StatusCode)
	}
	if len(stops.stopped) != 1 || stops.stopped[0] != "bead-x-1" {
		t.Fatalf("job stops = %v; want [bead-x-1]", stops.stopped)
	}
}
