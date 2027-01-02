package server

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
)

// Only an owner token may mark a job as one the owner asked for; a scoped
// client is refused on both submit routes (vap-lgbbb).
func TestOnlyAnOwnerTokenMarksAJobOwnerAsked(t *testing.T) {
	_, url, st := jobAPIFixture(t)
	for _, route := range []struct {
		path   string
		status int
	}{
		{"/api/v1/jobs", http.StatusCreated},
		{"/api/contacts/local/threads", http.StatusOK},
	} {
		body := map[string]any{"contact": "local", "repo": "ancilla/x", "instruction": "x",
			"owner_asked": "the owner asked for this fix"}
		code, out, _ := apiCall(t, http.MethodPost, url+route.path, "tok-orch", body)
		if code != http.StatusForbidden || !strings.Contains(fmt.Sprint(out), "owner_asked is the owner's") {
			t.Errorf("%s scoped = %d %v, want 403", route.path, code, out)
		}
		code, out, _ = apiCall(t, http.MethodPost, url+route.path, "tok-owner", body)
		if code != route.status {
			t.Fatalf("%s owner = %d %v", route.path, code, out)
		}
		w, _, err := st.WorkItemByID(context.Background(), "direct:"+out["id"].(string))
		if err != nil || !strings.Contains(w.PayloadJSON, `"owner_asked":"the owner asked for this fix"`) {
			t.Errorf("%s owner payload %s err %v", route.path, w.PayloadJSON, err)
		}
	}
	threads, err := st.ThreadIDsOfClient(context.Background(), "orchestrator")
	if err != nil || len(threads) != 0 {
		t.Errorf("refused submits created %v, err %v", threads, err)
	}
}

// past_usage_gate "on" is the owner's on every route a scoped client can set
// it through (vap-ryau9).
func TestOnlyAnOwnerTokenSetsPastUsageGateOn(t *testing.T) {
	_, ts, _ := newTestServer(t, WithPassword("s3cr3t"), WithAPIClients(
		hostconfig.VapulaAPIClient{Name: "me", TokenSHA256: tokenHash("tok-owner"), Owner: true},
		hostconfig.VapulaAPIClient{Name: "bot", TokenSHA256: tokenHash("tok-bot"), Contacts: []string{"local"},
			Repos: []string{"ancilla/*"}, MayHandOffProjects: true},
	))
	for _, path := range []string{"/api/contacts/local/threads", "/api/projects"} {
		body := map[string]any{"repo": "ancilla/x", "instruction": "x", "past_usage_gate": "on"}
		code, out, _ := apiCall(t, http.MethodPost, ts.URL+path, "tok-bot", body)
		if code != http.StatusForbidden || !strings.Contains(fmt.Sprint(out), "past_usage_gate on is the owner's") {
			t.Errorf("%s scoped = %d %v, want 403", path, code, out)
		}
		code, out, _ = apiCall(t, http.MethodPost, ts.URL+path, "tok-owner", body)
		if code != http.StatusOK || !strings.Contains(fmt.Sprint(out), "past_gate:on") && !strings.Contains(fmt.Sprint(out), "past_usage_gate:on") {
			t.Errorf("%s owner = %d %v", path, code, out)
		}
	}
}
