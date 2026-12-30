package server

import (
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Every way to start a job takes start_from, a branch of the job's
// repository the forge knows, and carries it in the work item; an unknown
// branch is refused (vap-oedy).
func TestStartFromReachesTheWorkItem(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	ctx := context.Background()
	payloadOf := func(id string) string {
		t.Helper()
		w, _, err := st.WorkItemByID(ctx, "direct:"+id)
		if err != nil {
			t.Fatal(err)
		}
		return w.PayloadJSON
	}

	code, job, _ := apiCall(t, http.MethodPost, url+"/api/v1/jobs", "tok-owner", map[string]any{
		"contact": "claude", "repo": "ancilla/hermes-ancilla", "instruction": "Carry on", "start_from": "main"})
	if code != http.StatusCreated || !strings.Contains(payloadOf(job["id"].(string)), `"start_from":"main"`) {
		t.Fatalf("job API: %d %v payload %s", code, job, payloadOf(job["id"].(string)))
	}
	code, out, _ := apiCall(t, http.MethodPost, url+"/api/v1/jobs", "tok-owner", map[string]any{
		"contact": "claude", "repo": "ancilla/hermes-ancilla", "instruction": "Carry on", "start_from": "saved/gone"})
	if code != http.StatusBadRequest || !strings.Contains(out["error"].(string), "start_from branch") {
		t.Fatalf("unknown start_from: %d %v", code, out)
	}

	code, th, _ := apiCall(t, http.MethodPost, url+"/api/contacts/local/threads", "tok-owner", map[string]any{
		"repo": "ancilla/hermes-ancilla", "instruction": "Carry on", "start_from": "main"})
	if code != http.StatusOK || !strings.Contains(payloadOf(th["id"].(string)), `"start_from":"main"`) {
		t.Fatalf("contact thread: %d %v", code, th)
	}

	// Retry with a start_from: the stopped job runs again from that branch.
	id := th["id"].(string)
	if _, err := st.TransitionWorkItem(ctx, "direct:"+id, store.WorkStateNeedsOwner, "no_change_needed", "blocked", "x", time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := st.StartedFrom(ctx, "direct:"+id, "0123456789abcdef0123456789abcdef01234567"); err != nil {
		t.Fatal(err)
	}
	if code, out, _ := apiCall(t, http.MethodPost, url+"/api/threads/"+id+"/retry", "tok-owner", `{"start_from":"saved/gone"}`); code != http.StatusBadRequest {
		t.Fatalf("retry from an unknown branch: %d %v", code, out)
	}
	if code, out, _ := apiCall(t, http.MethodPost, url+"/api/threads/"+id+"/retry", "tok-owner", `{"start_from":"main"}`); code != http.StatusOK {
		t.Fatalf("retry: %d %v", code, out)
	}
	if p := payloadOf(id); !strings.Contains(p, `"start_from":"main"`) {
		t.Fatalf("after retry payload %s", p)
	}
	if code, _, _ := apiCall(t, http.MethodPost, url+"/api/threads/"+id+"/retry", "tok-owner", `{}`); code != http.StatusOK {
		t.Fatalf("plain retry: %d", code)
	}
}
