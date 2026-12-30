package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// blockedFixture seeds one direct thread whose worker made no change and left
// no pull request: the job ends blocked with the worker's answer (CIT-215),
// which owners and supervisors must see instead of done.
func blockedFixture(t *testing.T) (*Server, *httptest.Server, *store.Store) {
	t.Helper()
	srv, ts, st := newTestServer(t)
	ctx := context.Background()
	const reason = "No change made: the smoke test passed."
	if err := st.CreateThread(ctx, store.Thread{
		ID: "d-blocked", Kind: "direct", Contact: "local", Repo: "org/a",
		State: store.WorkStateBlocked, Reason: reason, Instruction: "Run the smoke test; change nothing.",
	}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-blocked", SourceKind: "direct", Repo: "org/a",
		ExternalID: "d-blocked", AgentID: "local", PayloadJSON: `{"thread_id":"d-blocked","instruction":"Run the smoke test; change nothing."}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	if _, err := st.TransitionWorkItem(ctx, "direct:d-blocked", store.WorkStateBlocked, "no_change_needed", "", reason, time.Now()); err != nil {
		t.Fatal(err)
	}
	return srv, ts, st
}

// The blocked job is not done and does not pretend to be: the v1 list says
// state blocked with done true and the worker's reason (CIT-215).
func TestBlockedDirectJobIsListedAsBlockedNotDone(t *testing.T) {
	_, ts, st := blockedFixture(t)

	code, listed, _ := apiCall(t, "GET", ts.URL+"/api/v1/jobs", "", nil)
	if code != http.StatusOK {
		t.Fatalf("GET /api/v1/jobs = %d", code)
	}
	jobs, _ := listed["jobs"].([]any)
	var found map[string]any
	for _, raw := range jobs {
		j, _ := raw.(map[string]any)
		if j["id"] == "d-blocked" {
			found = j
		}
	}
	if found == nil {
		t.Fatalf("the blocked job is missing from the list: %v", listed["jobs"])
	}
	if found["state"] != store.WorkStateBlocked || found["done"] != true {
		t.Fatalf("job = state %v done %v; want blocked, done", found["state"], found["done"])
	}
	if found["reason"] != "No change made: the smoke test passed." {
		t.Fatalf("job reason = %v; want the worker's own answer", found["reason"])
	}

	// The owner's thread view says the same, and the work item itself carries
	// the terminal state.
	var th map[string]any
	getJSON(t, ts.URL+"/api/threads/d-blocked", &th)
	if th["state"] != store.WorkStateBlocked || th["reason"] == "" {
		t.Fatalf("thread = state %v reason %v; want blocked with a reason", th["state"], th["reason"])
	}
	item, ok, err := st.WorkItemByID(context.Background(), "direct:d-blocked")
	if err != nil || !ok || item.State != store.WorkStateBlocked || item.Phase != "no_change_needed" {
		t.Fatalf("work item = %+v ok=%v err=%v; want blocked no_change_needed", item, ok, err)
	}
}

// A message sent to a blocked job runs it again: the thread goes back to
// queued and the next attempt carries the message (CIT-215).
func TestAMessageToABlockedJobRunsItAgain(t *testing.T) {
	_, ts, st := blockedFixture(t)

	if code := postMessage(t, ts.URL+"/api/threads/d-blocked/messages", "actually make the change"); code != http.StatusOK {
		t.Fatalf("POST message = %d, want 200", code)
	}
	th, err := st.GetThread(context.Background(), "d-blocked")
	if err != nil || th == nil {
		t.Fatalf("GetThread: %v %v", th, err)
	}
	if th.State != store.WorkStateQueued {
		t.Fatalf("thread state = %q; want queued so the message runs again", th.State)
	}
	got, ok, err := st.ClaimNextWorkItem(context.Background(), "test", map[string]int{"local": 1}, time.Minute, time.Now())
	if err != nil || !ok || got.ID != "direct:d-blocked" || !strings.Contains(got.PayloadJSON, "actually make the change") {
		t.Fatalf("after the message the job claims as %+v ok=%v err=%v", got, ok, err)
	}
}

// MCP supervisors see it too: job_status reports state blocked with the
// worker's answer and done true (CIT-215).
func TestJobStatusMCPReportsBlocked(t *testing.T) {
	srv, ts, _ := blockedFixture(t)
	writeAgents(t, srv.cfg.StateDir)

	c := &mcpClient{t: t, url: ts.URL + "/mcp", token: "tok-1"}
	job, text, isErr := c.call("job_status", map[string]any{"job_id": "d-blocked"})
	if isErr {
		t.Fatalf("job_status: %s", text)
	}
	if job["state"] != store.WorkStateBlocked || job["done"] != true || job["reason"] == "" {
		t.Fatalf("job_status = state %v done %v reason %v; want blocked, done, with the answer", job["state"], job["done"], job["reason"])
	}
	listed, text, isErr := c.call("list_jobs", map[string]any{"repo": "org/a"})
	if isErr {
		t.Fatalf("list_jobs: %s", text)
	}
	jobs, _ := listed["jobs"].([]any)
	found := false
	for _, raw := range jobs {
		j, _ := raw.(map[string]any)
		if j["job_id"] == "d-blocked" && j["state"] == store.WorkStateBlocked {
			found = true
		}
	}
	if !found {
		t.Fatalf("list_jobs does not show the blocked job: %v", listed["jobs"])
	}
}

// A blocked job waits on a person, so the inbox offers it like needs-you.
func TestBlockedJobAppearsInInbox(t *testing.T) {
	_, ts, _ := blockedFixture(t)

	var inbox map[string]any
	getJSON(t, ts.URL+"/api/inbox", &inbox)
	items, _ := inbox["items"].([]any)
	for _, raw := range items {
		m, _ := raw.(map[string]any)
		th, _ := m["thread"].(map[string]any)
		if th != nil && th["id"] == "d-blocked" {
			if th["state"] != store.WorkStateBlocked {
				t.Fatalf("inbox thread state = %v; want blocked", th["state"])
			}
			return
		}
	}
	t.Fatalf("the inbox does not offer the blocked job: %v", items)
}
