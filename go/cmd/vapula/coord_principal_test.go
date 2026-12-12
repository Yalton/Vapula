package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/server"
	"vapula.dev/vapula/internal/store"
)

func runCoordPrincipal(t *testing.T, args ...string) (int, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	code := coordPrincipalCommand(args, &out, &errb)
	return code, strings.TrimSpace(out.String()), errb.String()
}

// register opens a coordination session with token on a vapulad started
// from the config in $HOME, as vapulad reads it at start.
func register(t *testing.T, token, repo string) int {
	t.Helper()
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "v.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	ts := httptest.NewServer(server.New(config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "v.db"), UIDir: tmp}, st).Handler())
	defer ts.Close()
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/v1/coordination/sessions",
		strings.NewReader(`{"agentId":"probe","runtime":"test","repository":"`+repo+`"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	return resp.StatusCode
}

// The command adds a principal whose token vapulad accepts after a restart,
// keeps the rest of config.json, rotates and revokes it, and refuses bad
// edits without writing (vap-d4uo).
func TestCoordPrincipalCommandMakesATokenVapuladAccepts(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	cfgPath := filepath.Join(home, ".config", "vapula", "config.json")
	if err := os.MkdirAll(filepath.Dir(cfgPath), 0o700); err != nil {
		t.Fatal(err)
	}
	orig := `{"api_clients":[{"name":"keep","token_sha256":"ab"}],"other":{"n":10},"coordination":{"enabled":true,"principals":[{"id":"alice","token_sha256":"x","scopes":["register"],"repos":["a/b"],"beads_actor":"alice"}]}}`
	if err := os.WriteFile(cfgPath, []byte(orig), 0o600); err != nil {
		t.Fatal(err)
	}

	code, token, stderr := runCoordPrincipal(t, "probe", "--repo", "agents/lab", "--scope", "register", "--scope", "beads:claim", "--beads-actor", "probe")
	if code != 0 || !strings.HasPrefix(token, "vc-") || !strings.Contains(stderr, "restart vapula.service") {
		t.Fatalf("add: code=%d token=%q stderr=%q", code, token, stderr)
	}
	if got := register(t, token, "agents/lab"); got != http.StatusOK && got != http.StatusCreated {
		t.Fatalf("register with the new token = %d", got)
	}
	if got := register(t, token, "agents/other"); got != http.StatusForbidden {
		t.Fatalf("register outside its repos = %d; want 403", got)
	}
	raw, _ := os.ReadFile(cfgPath)
	if strings.Contains(string(raw), token) {
		t.Fatal("config.json holds the token itself, not only its hash")
	}
	var cfg map[string]any
	_ = json.Unmarshal(raw, &cfg)
	if cfg["other"].(map[string]any)["n"] != float64(10) || len(cfg["api_clients"].([]any)) != 1 {
		t.Fatalf("other keys changed: %s", raw)
	}
	if fi, _ := os.Stat(cfgPath); fi.Mode().Perm() != 0o600 {
		t.Fatalf("config.json mode = %v; want 0600", fi.Mode().Perm())
	}

	// Rotating gives a new token; the old one stops working.
	_, rotated, _ := runCoordPrincipal(t, "probe")
	if rotated == "" || rotated == token || register(t, token, "agents/lab") != http.StatusUnauthorized {
		t.Fatalf("rotate: new=%q; the old token must stop working", rotated)
	}

	before, _ := os.ReadFile(cfgPath)
	for _, bad := range [][]string{
		{"Probe!", "--repo", "a/b"},
		{"newone"}, // a new principal needs a repo
		{"probe", "--scope", "spawn:request"},
		{"probe", "--repo", "noslash"},
		{"probe", "--beads-actor", "alice"}, // alice's actor
		{"ghost", "--revoke"},
	} {
		if code, tok, _ := runCoordPrincipal(t, bad...); code == 0 || tok != "" {
			t.Fatalf("%v: code=%d token=%q; want refused", bad, code, tok)
		}
	}
	if after, _ := os.ReadFile(cfgPath); !bytes.Equal(before, after) {
		t.Fatal("a refused edit changed config.json")
	}

	if code, tok, _ := runCoordPrincipal(t, "probe", "--revoke"); code != 0 || tok != "" {
		t.Fatalf("revoke: code=%d token=%q", code, tok)
	}
	if register(t, rotated, "agents/lab") != http.StatusUnauthorized {
		t.Fatal("a revoked principal's token still works")
	}
}
