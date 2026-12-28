package server

import (
	"net/http"
	"os"
	"path/filepath"
	"testing"
)

// vap-dqju.2: Revise sends a plan awaiting approval back to the planning
// chat with the owner's message; approve, create and the labels retry follow
// the Python controller's state rules.
func TestReviseSendsAPlanBackToPlanning(t *testing.T) {
	srv, url, _ := scopeFixture(t)
	projects := `[{"id":"p1","repo":"agents/lab","state":"awaiting-approval","plan_beads":{"e1":"lab-1"},
"breakdown":{"summary":"s","questions":[],"epics":[{"key":"e1","title":"E","description":"","children":[]}]},
"planning":{"thread_id":"plan-p1","state":"planned","messages":[]}},
{"id":"p2","repo":"agents/lab","state":"active","epics":["lab-9"]}]`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "projects.json"), []byte(projects), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		path string
		want int
	}{
		{"/api/projects/p1/labels", http.StatusConflict},
		{"/api/projects/p1/create-beads", http.StatusConflict},
		{"/api/projects/p2/revise", http.StatusConflict},
		{"/api/projects/p2/approve", http.StatusConflict},
		{"/api/projects/nope/revise", http.StatusNotFound},
		{"/api/projects/nope/labels", http.StatusNotFound},
	} {
		if code, out := call(t, "POST", url+c.path, "tok-owner", "{}"); code != c.want {
			t.Fatalf("%s = %d %v, want %d", c.path, code, out, c.want)
		}
	}
	if code, out := call(t, "POST", url+"/api/projects/p2/labels", "tok-owner", "{}"); code != http.StatusOK || out["project"] == nil {
		t.Fatalf("labels on an active project = %d %v", code, out)
	}

	code, out := call(t, "POST", url+"/api/projects/p1/revise", "tok-owner", `{"text":"  split the epic  "}`)
	p, _ := out["project"].(map[string]any)
	if code != http.StatusOK || p["state"] != "planning" {
		t.Fatalf("revise = %d %v", code, out)
	}
	chat := p["planning"].(map[string]any)
	msgs := chat["messages"].([]any)
	if chat["state"] != "planning" || len(msgs) != 1 || msgs[0].(map[string]any)["text"] != "split the epic" {
		t.Fatalf("planning chat after revise = %v", chat)
	}
	if p["plan_beads"].(map[string]any)["e1"] != "lab-1" {
		t.Fatalf("revise forgot the plan's beads: %v", p["plan_beads"])
	}
	if code, _ := call(t, "POST", url+"/api/projects/p1/approve", "tok-owner", "{}"); code != http.StatusConflict {
		t.Fatalf("approve while planning = %d, want 409", code)
	}
	if code, _ := call(t, "POST", url+"/api/projects/p1/revise", "tok-owner", "{}"); code != http.StatusConflict {
		t.Fatalf("second revise = %d, want 409", code)
	}
	if code, _ := call(t, "POST", url+"/api/projects/p1/revise", "tok-owner", `{"text":5}`); code != http.StatusBadRequest && code != http.StatusConflict {
		t.Fatalf("revise with a number = %d", code)
	}
}
