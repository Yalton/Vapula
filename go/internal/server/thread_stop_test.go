package server

import (
	"context"
	"net/http"
	"testing"
	"time"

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

// Stopping a thread whose job is still waiting for a slot hands the work
// item back as stopped, so the scheduler never launches it.
func TestThreadStopStopsAQueuedJob(t *testing.T) {
	_, ts, st := newTestServer(t) // no job running: the stopper finds nothing
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-q1", Kind: "direct", Contact: "local", Repo: "org/a"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-q1", SourceKind: "direct", Repo: "org/a",
		ExternalID: "d-q1", AgentID: "local", PayloadJSON: `{"thread_id":"d-q1"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	resp, err := http.Post(ts.URL+"/api/threads/d-q1/stop", "application/json", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("stop status = %d", resp.StatusCode)
	}
	if _, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, time.Now()); ok || err != nil {
		t.Fatalf("a stopped queued job was still claimable (ok=%v err=%v)", ok, err)
	}
	th, _ := st.GetThread(ctx, "d-q1")
	if th == nil || th.State != "stopped" {
		t.Fatalf("thread = %+v; want stopped", th)
	}
}
