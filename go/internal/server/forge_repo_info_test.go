package server

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// A repo whose .fleet.json names another repo's beads database (ancilla/beelze
// in Ancilla_Suite) is discovered on that database, with its top-level
// entries, so intake can route the shared database's beads (vap-w8ky).
func TestDiscoverBeadsReposHonoursFleetJSONDatabase(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	stub := filepath.Join(home, "agent-fleet", "beads", "server-Ancilla_Suite", ".beads")
	if err := os.MkdirAll(stub, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(stub, "metadata.json"), []byte(`{"dolt_mode":"server","dolt_database":"Ancilla_Suite"}`), 0o644)

	fleet := base64.StdEncoding.EncodeToString([]byte(`{"beads":{"database":"Ancilla_Suite","intake":"marked"}}`))
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasPrefix(r.URL.Path, "/api/v1/repos/search"):
			_ = json.NewEncoder(w).Encode(map[string]any{"data": []map[string]any{
				{"full_name": "ancilla/Ancilla-Suite", "name": "Ancilla-Suite", "updated_at": "t1", "default_branch": "main"},
				{"full_name": "ancilla/beelze", "name": "beelze", "updated_at": "t1", "default_branch": "main"},
				{"full_name": "ancilla/other", "name": "other", "updated_at": "t1", "default_branch": "main"},
			}})
		case r.URL.Path == "/api/v1/repos/ancilla/beelze/contents":
			_ = json.NewEncoder(w).Encode([]map[string]string{{"name": "beelze"}, {"name": ".fleet.json"}})
		case r.URL.Path == "/api/v1/repos/ancilla/beelze/contents/.fleet.json":
			_ = json.NewEncoder(w).Encode(map[string]string{"content": fleet, "encoding": "base64"})
		case r.URL.Path == "/api/v1/repos/ancilla/Ancilla-Suite/contents", r.URL.Path == "/api/v1/repos/ancilla/other/contents":
			_ = json.NewEncoder(w).Encode([]map[string]string{{"name": "hermes"}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	got := discoverBeadsRepos(srv.URL, "tok", "")
	if len(got) != 2 {
		t.Fatalf("discovered %+v, want Ancilla-Suite and beelze", got)
	}
	byRepo := map[string]int{}
	for i, r := range got {
		byRepo[r.Repo] = i
	}
	suite, beelze := got[byRepo["ancilla/Ancilla-Suite"]], got[byRepo["ancilla/beelze"]]
	if suite.Database != beelze.Database || !strings.HasSuffix(beelze.Database, "server-Ancilla_Suite") {
		t.Fatalf("databases = %q / %q, want both server-Ancilla_Suite", suite.Database, beelze.Database)
	}
	if !suite.OwnsDatabase || beelze.OwnsDatabase || !beelze.RootEntries["beelze"] {
		t.Fatalf("suite=%+v beelze=%+v", suite, beelze)
	}
}

// Only an explicit "journey_walk": false turns the walk off (vap-ygek.5.5).
func TestFleetNoJourneyWalk(t *testing.T) {
	for raw, want := range map[string]bool{
		``: false, `{}`: false, `{"journey_walk": true}`: false, `{"journey_walk": "no"}`: false,
		`{"journey_walk": false}`: true, `not json`: false,
	} {
		var b []byte
		if raw != "" {
			b = []byte(raw)
		}
		if got := fleetNoJourneyWalk(b); got != want {
			t.Errorf("fleetNoJourneyWalk(%q) = %v, want %v", raw, got, want)
		}
	}
}

// A failed .fleet.json read is unread, so a default-on setting waits; a
// repository the forge does not have is an answer (vap-ygek.5.5).
func TestAFailedFleetReadIsUnread(t *testing.T) {
	for status, want := range map[int]bool{http.StatusInternalServerError: true, http.StatusNotFound: false} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(status) }))
		cache := &forgeRepoInfoCache{repos: map[string]forgeRepoInfo{}}
		if got := cache.get(srv.Client(), srv.URL, "t", "org/r", "", "u1").unread; got != want {
			t.Errorf("status %d: unread = %v, want %v", status, got, want)
		}
		srv.Close()
	}
}

// A repository whose .fleet.json declares a beads database that has no stub
// on this host is still discovered: vapulad writes the stub itself
// (vap-yk2y.1). The declared database wins over a stub that only matches the
// repository's name, so agents/tmpl's beads come from LocalIRS, not tmpl.
func TestDiscoverBeadsReposWritesTheStubADeclaredDatabaseNeeds(t *testing.T) {
	root, _ := serverBeads(t)
	forgeRepoInfos.mu.Lock()
	forgeRepoInfos.repos = map[string]forgeRepoInfo{}
	forgeRepoInfos.mu.Unlock()
	declares := base64.StdEncoding.EncodeToString([]byte(`{"beads":{"database":"LocalIRS","intake":"marked"}}`))
	missing := base64.StdEncoding.EncodeToString([]byte(`{"beads":{"database":"nowhere"}}`))
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/repos/search":
			_ = json.NewEncoder(w).Encode(map[string]any{"data": []map[string]any{
				{"full_name": "agents/scratch", "name": "scratch", "updated_at": "t1", "default_branch": "main"},
				{"full_name": "agents/tmpl", "name": "tmpl", "updated_at": "t1", "default_branch": "main"},
				{"full_name": "agents/ghost", "name": "ghost", "updated_at": "t1", "default_branch": "main"},
			}})
		case "/api/v1/repos/agents/scratch/contents", "/api/v1/repos/agents/tmpl/contents", "/api/v1/repos/agents/ghost/contents":
			_ = json.NewEncoder(w).Encode([]map[string]string{{"name": ".fleet.json"}})
		case "/api/v1/repos/agents/scratch/contents/.fleet.json", "/api/v1/repos/agents/tmpl/contents/.fleet.json":
			_ = json.NewEncoder(w).Encode(map[string]string{"content": declares, "encoding": "base64"})
		case "/api/v1/repos/agents/ghost/contents/.fleet.json":
			_ = json.NewEncoder(w).Encode(map[string]string{"content": missing, "encoding": "base64"})
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	got := map[string]string{}
	for _, r := range discoverBeadsRepos(srv.URL, "tok", "") {
		got[r.Repo] = r.Database
		if !r.MarkedOnly {
			t.Errorf("%s: discovered repos take only marked beads", r.Repo)
		}
	}
	want := filepath.Join(root, "server-LocalIRS")
	if got["agents/scratch"] != want || got["agents/tmpl"] != want {
		t.Fatalf("databases = %v, want scratch and tmpl on %s", got, want)
	}
	if _, ok := got["agents/ghost"]; ok {
		t.Fatalf("ghost declares a database the server lacks and has no stub; got %v", got)
	}
	if meta, err := readStubMetadata(want); err != nil || meta["dolt_database"] != "LocalIRS" {
		t.Fatalf("stub metadata = %v (%v)", meta, err)
	}
}
