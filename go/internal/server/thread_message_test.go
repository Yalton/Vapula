package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

func postMessage(t *testing.T, url, text string) int {
	t.Helper()
	resp, err := http.Post(url, "application/json", strings.NewReader(`{"text":"`+text+`"}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

// A message to a job parked for the owner is not lost: the job is queued again
// and its next attempt carries the message. (vap-ygek.36).
func TestAMessageToAParkedJobQueuesItAgain(t *testing.T) {
	_, ts, st := newTestServer(t)
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-p1", Kind: "direct", Contact: "local", Repo: "org/a", Instruction: "Fix it"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-p1", SourceKind: "direct", Repo: "org/a",
		ExternalID: "d-p1", AgentID: "local", PayloadJSON: `{"thread_id":"d-p1","instruction":"Fix it"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.TransitionWorkItem(ctx, "direct:d-p1", store.WorkStateNeedsOwner, "verify_failed_pr_open", "code_fail", "x", time.Now()); err != nil {
		t.Fatal(err)
	}
	if code := postMessage(t, ts.URL+"/api/threads/d-p1/messages", "Docker is there now"); code != http.StatusOK {
		t.Fatalf("message status = %d", code)
	}
	got, ok, err := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok || got.ID != "direct:d-p1" || !strings.Contains(got.PayloadJSON, "Docker is there now") {
		t.Fatalf("after the message the job claims as %+v ok=%v err=%v", got, ok, err)
	}
	if err := st.TransitionWorkItem(ctx, "direct:d-p1", store.WorkStateDone, "merged", "", "", time.Now()); err != nil {
		t.Fatal(err)
	}
	if code := postMessage(t, ts.URL+"/api/threads/d-nope/messages", "more"); code != http.StatusNotFound {
		t.Fatalf("message to a missing job: status %d, want 404", code)
	}
}

// A message to a job whose pull request closed is refused, not queued: the job's
// branch is spent and a rerun would redo it (vap-dk2e, vap-ygek.36).
func TestAMessageToAJobWhosePRClosedIsRefused(t *testing.T) {
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, `{"number":5,"state":"closed","merged":false}`)
	}))
	t.Cleanup(forge.Close)
	_, ts, st := newTestServer(t, WithForge(adapters.NewForgejoClient(forge.URL, "tok", 5*time.Second)))
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-c1", Kind: "direct", Contact: "local", Repo: "org/a", PRNumber: 5}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-c1", SourceKind: "direct", Repo: "org/a",
		ExternalID: "d-c1", AgentID: "local", PayloadJSON: `{"thread_id":"d-c1"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.TransitionWorkItem(ctx, "direct:d-c1", store.WorkStateDone, "pr_opened", "", "", time.Now()); err != nil {
		t.Fatal(err)
	}
	if code := postMessage(t, ts.URL+"/api/threads/d-c1/messages", "again"); code != http.StatusConflict {
		t.Fatalf("message to a job whose PR closed: status %d, want 409", code)
	}
	if _, ok, _ := st.ClaimNextWorkItem(ctx, "vapulad", map[string]int{"local": 1}, time.Minute, time.Now()); ok {
		t.Fatal("the closed job was queued again")
	}
}
