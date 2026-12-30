package server

import (
	"context"
	"net/http"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// A job whose end went to an agent as a fault bead, or a drill, is not in
// the owner's Inbox while it stays in that state (vap-i355).
func TestFaultAndDrillEndsStayOutOfTheInbox(t *testing.T) {
	_, ts, st := newTestServer(t)
	ctx := context.Background()
	for _, c := range []struct{ id, route string }{{"d-fault", notify.RouteFault}, {"d-drill", notify.RouteDrill}, {"d-owner", ""}} {
		if err := st.CreateThread(ctx, store.Thread{ID: c.id, Kind: "direct", Contact: "local", Repo: "acme/app", Title: "x",
			Instruction: "x", State: store.WorkStateNeedsOwner}); err != nil {
			t.Fatal(err)
		}
		if c.route != "" {
			if err := st.SetThreadStopRoute(ctx, c.id, store.ThreadStopRoute{Route: c.route, State: store.WorkStateNeedsOwner}, time.Now()); err != nil {
				t.Fatal(err)
			}
		}
	}
	var inbox map[string]any
	getJSON(t, ts.URL+"/api/inbox", &inbox)
	listed := map[string]bool{}
	items, _ := inbox["items"].([]any)
	for _, raw := range items {
		m, _ := raw.(map[string]any)
		if th, _ := m["thread"].(map[string]any); th != nil {
			listed[th["id"].(string)] = true
		}
	}
	if listed["d-fault"] || listed["d-drill"] || !listed["d-owner"] {
		t.Fatalf("inbox lists %v; want only d-owner", listed)
	}
}

// The job API takes drill and carries it to the work item.
func TestTheJobAPITakesDrill(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	code, job, _ := apiCall(t, http.MethodPost, url+"/api/v1/jobs", "tok-owner", map[string]any{
		"contact": "claude", "repo": "ancilla/hermes-ancilla", "instruction": "Drill", "drill": true})
	if code != http.StatusCreated {
		t.Fatalf("submit: %d %v", code, job)
	}
	w, _, err := st.WorkItemByID(context.Background(), "direct:"+job["id"].(string))
	if err != nil || !strings.Contains(w.PayloadJSON, `"drill":true`) || !store.IsDrill(w.PayloadJSON) {
		t.Fatalf("payload %s err %v", w.PayloadJSON, err)
	}
}
