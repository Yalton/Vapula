package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// A bead run again keeps its one thread; GET /api/threads/{id} lists its
// runs, oldest first, each with its agent, model and how it ended
// (vap-ukce).
func TestAThreadListsItsRunsOldestFirst(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ctx := t.Context()
	if err := st.CreateThread(ctx, store.Thread{ID: "bead-r-1", Kind: "ticket", Contact: "claude", Repo: "org/r", Title: "r-1: Add work"}); err != nil {
		t.Fatal(err)
	}
	t0 := time.Date(2026, 12, 12, 9, 0, 0, 0, time.UTC)
	for i, r := range []struct{ agent, model, status, detail string }{
		{"local", "qwen", "queued", "verify failed"},
		{"claude", "opus", "done", ""},
	} {
		id, err := st.StartAttempt(ctx, store.Attempt{ThreadID: "bead-r-1", WorkItemID: "w", Agent: r.agent, Model: r.model}, t0.Add(time.Duration(i)*time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		if err := st.FinishAttempt(ctx, id, store.AttemptEnd{Status: r.status, Detail: r.detail}, t0.Add(time.Duration(i)*time.Hour+time.Minute)); err != nil {
			t.Fatal(err)
		}
	}
	srv := New(config.Config{StateDir: t.TempDir()}, st)
	w := httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, httptest.NewRequest("GET", "/api/threads/bead-r-1", nil))
	var got struct {
		Runs []struct{ Agent, Model, Status, Detail string } `json:"runs"`
	}
	if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &got) != nil {
		t.Fatalf("thread: %d %s", w.Code, w.Body.String())
	}
	if len(got.Runs) != 2 || got.Runs[0].Agent != "local" || got.Runs[0].Status != "queued" || got.Runs[0].Detail != "verify failed" ||
		got.Runs[1].Agent != "claude" || got.Runs[1].Model != "opus" || got.Runs[1].Status != "done" {
		t.Fatalf("runs = %+v", got.Runs)
	}
}
