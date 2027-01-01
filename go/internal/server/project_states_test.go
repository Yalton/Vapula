package server

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/intake"
	"vapula.dev/vapula/internal/store"
)

// fakeStolas answers initialize and things the way Stolas does: an event
// stream for the session's first reply, plain JSON after, and only with the
// bearer token and the session id.
func fakeStolas(t *testing.T, states, repos map[string]string, down *atomic.Bool) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if down != nil && down.Load() {
			http.Error(w, "down", http.StatusBadGateway)
			return
		}
		if r.Header.Get("Authorization") != "Bearer tok" {
			http.Error(w, "no", http.StatusUnauthorized)
			return
		}
		raw, _ := io.ReadAll(r.Body)
		var msg struct {
			Method string `json:"method"`
			Params struct {
				Name      string            `json:"name"`
				Arguments map[string]string `json:"arguments"`
			} `json:"params"`
		}
		_ = json.Unmarshal(raw, &msg)
		switch msg.Method {
		case "initialize":
			w.Header().Set("Mcp-Session-Id", "s1")
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}\n\n")
			return
		case "notifications/initialized":
			w.WriteHeader(http.StatusAccepted)
			return
		}
		if r.Header.Get("Mcp-Session-Id") != "s1" || msg.Params.Name != "things" {
			http.Error(w, "bad", http.StatusBadRequest)
			return
		}
		src := states
		if msg.Params.Arguments["key"] == "repo" {
			src = repos
		}
		var rows []map[string]any
		for thing, v := range src {
			rows = append(rows, map[string]any{"thing": thing, "kind": "project", "statement": map[string]any{"value": v}})
		}
		text, _ := json.Marshal(map[string]any{"things": rows})
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": 2,
			"result": map[string]any{"content": []map[string]string{{"type": "text", "text": string(text)}}}})
	}))
	t.Cleanup(srv.Close)
	return srv
}

func names(repos []intake.EnrolledRepo) string {
	var out []string
	for _, r := range repos {
		out = append(out, r.Repo)
	}
	return strings.Join(out, ",")
}

// Intake does not offer a repository whose project Stolas says is abandoned
// or archived; finished and active ones stay, a repository two projects
// disagree on stays, and a Stolas that stops answering keeps the last states
// (vap-yk2y.8).
func TestIntakeSkipsRepositoriesOfStoppedProjects(t *testing.T) {
	var down atomic.Bool
	stolas := fakeStolas(t,
		map[string]string{"Tulpa": "abandoned", "Old": "Archived", "Blender": "finished", "Lab": "active", "A": "abandoned", "B": "active"},
		map[string]string{"Tulpa": "yalt/Tulpa", "Old": "Archive/old, Yalton/old (GitHub)", "Blender": "yalt/BlenderRasterPlugin",
			"Lab": "agents/agent-integration-lab", "A": "yalt/shared", "B": "yalt/shared"}, &down)
	tokenFile := filepath.Join(t.TempDir(), "stolas-token")
	if err := os.WriteFile(tokenFile, []byte("tok\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	state := t.TempDir()
	st, err := store.Open(filepath.Join(state, "v.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	var recs []projectRecord
	for _, repo := range []string{"yalt/Tulpa", "Yalton/old", "yalt/BlenderRasterPlugin", "agents/agent-integration-lab", "yalt/shared"} {
		recs = append(recs, projectRecord{ID: repo, Repo: repo, State: "active", Database: "/x"})
	}
	ps := &projectStore{path: filepath.Join(state, "projects.json")}
	if err := ps.save(recs); err != nil {
		t.Fatal(err)
	}
	s := New(config.Config{StateDir: state}, st)
	s.projectStates = newProjectStatesCache(hostconfig.ProjectStatesCfg{StolasURL: stolas.URL, TokenFile: tokenFile})

	all := "yalt/Tulpa,Yalton/old,yalt/BlenderRasterPlugin,agents/agent-integration-lab,yalt/shared"
	want := "yalt/BlenderRasterPlugin,agents/agent-integration-lab,yalt/shared"
	// The first call does not wait for Stolas: nothing is dropped yet.
	if got := names(s.EnrolledProjectRepos()); got != all {
		t.Fatalf("before a read, offered %s, want all of %s", got, all)
	}
	waitRead(t, s.projectStates)
	if got := names(s.EnrolledProjectRepos()); got != want {
		t.Fatalf("offered %s, want %s", got, want)
	}
	// Stolas down after the TTL: the last states still apply.
	down.Store(true)
	s.projectStates.mu.Lock()
	s.projectStates.at = time.Now().Add(-2 * projectStatesTTL)
	s.projectStates.mu.Unlock()
	_ = s.EnrolledProjectRepos()
	waitRead(t, s.projectStates)
	if got := names(s.EnrolledProjectRepos()); got != want {
		t.Fatalf("with Stolas down, offered %s, want %s", got, want)
	}

	// Never read: nothing is dropped. No URL: the filter is off.
	fresh := newProjectStatesCache(hostconfig.ProjectStatesCfg{StolasURL: stolas.URL, TokenFile: tokenFile})
	if got := len(fresh.filter(make([]intake.EnrolledRepo, 2))); got != 2 {
		t.Fatalf("a filter that never read states dropped repositories: %d left", got)
	}
	if newProjectStatesCache(hostconfig.ProjectStatesCfg{}) != nil {
		t.Fatal("with no stolas_url the filter must be off")
	}
}

// waitRead waits for c's read under way to end.
func waitRead(t *testing.T, c *projectStatesCache) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		c.mu.Lock()
		busy := c.reading
		c.mu.Unlock()
		if !busy {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("the read did not end")
}

// A store that hangs does not hold up the caller: filter returns at once
// and the read goes on behind it (the repositories route calls it).
func TestAHungStateStoreDoesNotHoldUpIntake(t *testing.T) {
	release := make(chan struct{})
	c := &projectStatesCache{source: hangingSource(release), skip: map[string]bool{"abandoned": true}}
	done := make(chan []intake.EnrolledRepo)
	go func() { done <- c.filter([]intake.EnrolledRepo{{Repo: "a/b"}}) }()
	select {
	case got := <-done:
		if len(got) != 1 {
			t.Fatalf("got %v", got)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("filter waited on a hung store")
	}
	close(release)
	waitRead(t, c)
}

type hangingSource chan struct{}

func (h hangingSource) RepoStates(ctx context.Context) (map[string]string, error) {
	<-h
	return map[string]string{}, nil
}
