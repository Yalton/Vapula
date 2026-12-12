package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// An agent added in Settings gets an id from its handle, so its threads can be
// listed and it can be given a task; a stored agent keeps its id and picture,
// and a model the broker would refuse saves with a warning (vap-wfac).
func TestAnAgentAddedInSettingsGetsAnIdAndAModelWarning(t *testing.T) {
	tmp := t.TempDir()
	stored := `{"version":1,"agents":[{"id":"anvil","name":"Anvil","handle":"anvil_old","avatar":"anvil-1.webp",` +
		`"engine":{"runtime":"opencode","provider":"local","model":"m"},"modes":["direct"],"archived":false}],` +
		`"fleet":{"usage_threshold":70}}`
	if err := os.WriteFile(filepath.Join(tmp, "settings.json"), []byte(stored), 0o600); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	srv := New(config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "vapula.db"), UIDir: tmp}, st)
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)

	put := func(version int, agents string) (int, map[string]any) {
		body := `{"version":` + string(rune('0'+version)) + `,"settings":{"agents":[` + agents + `],"fleet":{"usage_threshold":70}}}`
		req, _ := http.NewRequest(http.MethodPut, ts.URL+"/api/settings", strings.NewReader(body))
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(r.Body).Decode(&out)
		return r.StatusCode, out
	}
	anvil := `{"id":"anvil","name":"Anvil","handle":"anvil_old","avatar":"borrowed.webp","engine":{"runtime":"opencode","provider":"local","model":"m"},"modes":["direct"]}`
	added := `{"id":"","name":" Anvil Two ","handle":"anvil","avatar":"x.webp","engine":{"runtime":"claude-code","provider":"claude","model":"gpt-6"},"modes":["direct"]}`

	code, out := put(1, anvil+","+added)
	if code != http.StatusOK {
		t.Fatalf("save = %d %v", code, out)
	}
	agents := out["settings"].(map[string]any)["agents"].([]any)
	first, second := agents[0].(map[string]any), agents[1].(map[string]any)
	if first["avatar"] != "anvil-1.webp" {
		t.Fatalf("stored avatar = %v; a PUT must not change a picture", first["avatar"])
	}
	if second["id"] != "anvil-2" || second["name"] != "Anvil Two" || second["avatar"] != "" {
		t.Fatalf("new agent = %v; want id anvil-2, a trimmed name and no picture", second)
	}
	warnings := out["warnings"].([]any)
	if len(warnings) != 1 || !strings.Contains(warnings[0].(map[string]any)["message"].(string), "claude-opus-*") ||
		warnings[0].(map[string]any)["field"] != "agents.1.engine.model" {
		t.Fatalf("warnings = %v; want one for gpt-6 on a claude engine", warnings)
	}

	resp, err := http.Get(ts.URL + "/api/contacts/anvil-2/threads")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("threads of the new agent = %d", resp.StatusCode)
	}

	if code, out := put(2, `{"id":"ghost","name":"G","handle":"g","engine":{"runtime":"opencode","provider":"local"},"modes":["direct"]}`); code != http.StatusBadRequest || out["field"] != "agents.0.id" {
		t.Fatalf("unknown id = %d %v; want 400 on agents.0.id", code, out)
	}
	twin := strings.Replace(added, `"id":""`, `"id":"anvil-2"`, 1)
	clash := strings.Replace(twin, `"handle":"anvil"`, `"handle":"anvil_old"`, 1)
	if code, out := put(2, anvil+","+clash); code != http.StatusBadRequest || out["error"] != "@anvil_old is taken by Anvil" ||
		out["field"] != "agents.1.handle" {
		t.Fatalf("taken handle = %d %v; want 400 naming agents.1.handle", code, out)
	}
	if code, out := put(2, anvil); code != http.StatusBadRequest || out["field"] != "agents" {
		t.Fatalf("dropped agent = %d %v; want 400 naming agents", code, out)
	}
}

func TestNewAgentIDsComeFromTheHandle(t *testing.T) {
	for _, c := range []struct {
		handle string
		taken  []string
		want   string
	}{
		{"anvil", []string{"local"}, "anvil"},
		{"anvil", []string{"anvil"}, "anvil-2"},
		{"anvil", []string{"anvil", "anvil-2"}, "anvil-3"},
		{"big_forge", nil, "big-forge"},
		{"7up", nil, "a-7up"},
	} {
		taken := map[string]bool{}
		for _, id := range c.taken {
			taken[id] = true
		}
		if got := newAgentID(c.handle, taken); got != c.want {
			t.Errorf("newAgentID(%q) = %q; want %q", c.handle, got, c.want)
		}
	}
	long := strings.Repeat("x", 24)
	if got := newAgentID(long, map[string]bool{long: true}); got != long+"-2" || len(got) > 32 {
		t.Errorf("long handle id = %q", got)
	}
}

func TestClaudeModelsListTheAliasesWhoseFamilyExists(t *testing.T) {
	got := withClaudeAliases([]harnesses.ModelInfo{
		{ID: "claude-opus-5-5", Name: "Claude Opus 5.5"}, {ID: "claude-sonnet-5-5", Name: "Claude Sonnet 5.5"}})
	if len(got) != 4 || got[0] != (harnesses.ModelInfo{ID: "opus", Name: "Latest Opus (now Claude Opus 5.5)"}) ||
		got[1].ID != "sonnet" || got[2].ID != "claude-opus-5-5" {
		t.Fatalf("listing = %v; want opus and sonnet aliases (no haiku), then the models", got)
	}
	if withClaudeAliases(nil) != nil {
		t.Fatal("no models must stay no models")
	}
}

// An agent with threads is archived, never deleted, so its threads stay
// reachable (vap-wfac).
func TestAnAgentWithThreadsIsNotDeleted(t *testing.T) {
	tmp := t.TempDir()
	stored := `{"version":1,"agents":[` +
		`{"id":"busy","name":"Busy","handle":"busy","engine":{"runtime":"opencode","provider":"local"},"modes":["direct"]},` +
		`{"id":"idle","name":"Idle","handle":"idle","engine":{"runtime":"opencode","provider":"local"},"modes":["direct"]}],` +
		`"fleet":{"usage_threshold":70}}`
	if err := os.WriteFile(filepath.Join(tmp, "settings.json"), []byte(stored), 0o600); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	if err := st.CreateThread(t.Context(), store.Thread{ID: "d-1", Kind: "direct", Contact: "busy", Repo: "o/r", State: "done"}); err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(New(config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "vapula.db"), UIDir: tmp}, st).Handler())
	t.Cleanup(ts.Close)
	del := func(id string) (int, map[string]any) {
		req, _ := http.NewRequest(http.MethodDelete, ts.URL+"/api/agents/"+id, nil)
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Body.Close()
		var out map[string]any
		_ = json.NewDecoder(r.Body).Decode(&out)
		return r.StatusCode, out
	}
	if code, out := del("busy"); code != http.StatusConflict || out["error"] != "Busy has threads; archive it instead" {
		t.Fatalf("delete busy = %d %v; want 409", code, out)
	}
	if code, out := del("idle"); code != http.StatusNoContent {
		t.Fatalf("delete idle = %d %v; want 204", code, out)
	}
}
