package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// A direct job whose repository Vapula created keeps that fact: the submit
// answer, the thread and the agent's thread list say repo_created, and a job
// on an existing repository does not (vap-wbar.6).
func TestCreatedRepositoryIsRecordedOnTheJob(t *testing.T) {
	forge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/v1/user/repos":
			var body struct{ Name string }
			_ = json.NewDecoder(r.Body).Decode(&body)
			_ = json.NewEncoder(w).Encode(map[string]any{"full_name": "vapula-bot/" + body.Name, "default_branch": "main"})
		case r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/api/v1/repos/acme/"):
			_ = json.NewEncoder(w).Encode(map[string]any{"full_name": "acme/site", "default_branch": "main"})
		default:
			http.NotFound(w, r)
		}
	}))
	defer forge.Close()
	_, ts, _ := newTestServer(t, WithForge(adapters.NewForgejoClient(forge.URL, "tok", 5*time.Second)))

	submit := func(repo string) map[string]any {
		t.Helper()
		resp, err := http.Post(ts.URL+"/api/contacts/local/threads", "application/json",
			strings.NewReader(`{"repo":"`+repo+`","instruction":"Build a kindling dating app"}`))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var th map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&th)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("submit %q: %d %v", repo, resp.StatusCode, th)
		}
		return th
	}
	made := submit("kindling-dating-app")
	if made["repo"] != "vapula-bot/kindling-dating-app" || made["repo_created"] != true {
		t.Fatalf("new repository job: repo=%v repo_created=%v", made["repo"], made["repo_created"])
	}
	existing := submit("acme/site")
	if existing["repo_created"] != false {
		t.Fatalf("existing repository job: repo_created=%v", existing["repo_created"])
	}

	var one map[string]any
	getJSON(t, ts.URL+"/api/threads/"+made["id"].(string), &one)
	if one["repo_created"] != true {
		t.Fatalf("GET thread: repo_created=%v", one["repo_created"])
	}
	var list []map[string]any
	getJSON(t, ts.URL+"/api/contacts/local/threads", &list)
	seen := map[any]any{}
	for _, th := range list {
		seen[th["id"]] = th["repo_created"]
	}
	if seen[made["id"]] != true || seen[existing["id"]] != false {
		t.Fatalf("thread list repo_created: %v", seen)
	}
}

func getJSON(t *testing.T, url string, out any) {
	t.Helper()
	resp, err := http.Get(url)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET %s: %d", url, resp.StatusCode)
	}
	if err := json.NewDecoder(resp.Body).Decode(out); err != nil {
		t.Fatalf("GET %s: %v", url, err)
	}
}
