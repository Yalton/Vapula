package server

import (
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The effective-configuration view reports the limits the running vapulad
// loaded, each tagged with where it came from, the repo's policy as the
// pipeline reads it, and never a secret's value.
func TestEffectiveConfigView(t *testing.T) {
	const forgeSecret, modelSecret, ghSecret = "SENTINEL-forge-tok", "SENTINEL-model-key", "SENTINEL-gh-tok"
	fleet := base64.StdEncoding.EncodeToString([]byte(`{"verify_command":"make check","git_authority":{"merge":"agent","default_branch":"main"},"beads":{"database":"shared_db"}}`))
	forgeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/v1/repos/org/app":
			_ = json.NewEncoder(w).Encode(map[string]any{"full_name": "org/app", "default_branch": "main"})
		case "/api/v1/repos/org/app/contents":
			_ = json.NewEncoder(w).Encode([]map[string]string{{"name": ".fleet.json"}, {"name": "go.mod"}})
		case "/api/v1/repos/org/app/contents/.fleet.json":
			_ = json.NewEncoder(w).Encode(map[string]string{"content": fleet, "encoding": "base64"})
		case "/api/v1/repos/org/plain":
			_ = json.NewEncoder(w).Encode(map[string]any{"full_name": "org/plain", "default_branch": "master"})
		case "/api/v1/repos/org/plain/contents":
			_ = json.NewEncoder(w).Encode([]map[string]string{{"name": "tests"}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer forgeSrv.Close()

	cfgPath := filepath.Join(t.TempDir(), "config.json")
	_ = os.WriteFile(cfgPath, []byte(`{"limits":{"ci_wait_timeout":"40m","idle_timeout":"0s"}}`), 0o600)
	limits, err := config.LoadLimits(cfgPath)
	if err != nil {
		t.Fatal(err)
	}
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	cfg, err := config.Load(func(k string) (string, bool) {
		v, ok := map[string]string{"VAPULA_STATE_DIR": tmp, "VAPULA_FORGE_URL": forgeSrv.URL, "VAPULA_MODEL_API_KEY": modelSecret}[k]
		return v, ok
	})
	if err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(tmp, "settings.json"), []byte(`{"version":1,"agents":[
		{"id":"local","name":"Forge","engine":{"runtime":"opencode","provider":"local"}},
		{"id":"slow","name":"Slow","engine":{"runtime":"opencode","provider":"local"},"max_concurrent":2,"idle_minutes":90}]}`), 0o600)
	srv := New(cfg, st, WithLimits(limits), WithForge(adapters.NewForgejoClient(forgeSrv.URL, forgeSecret, 5*time.Second)),
		WithForgeToken(forgeSecret), WithGitHubToken(ghSecret))
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	get := func(q string) (EffectiveConfig, string) {
		t.Helper()
		resp, err := http.Get(ts.URL + "/api/v1/config/effective" + q)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, _ := io.ReadAll(resp.Body)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("status %d: %s", resp.StatusCode, raw)
		}
		var out EffectiveConfig
		if err := json.Unmarshal(raw, &out); err != nil {
			t.Fatal(err)
		}
		return out, string(raw)
	}
	find := func(vals []ConfigValue, key string) ConfigValue {
		t.Helper()
		for _, v := range vals {
			if v.Key == key {
				return v
			}
		}
		t.Fatalf("no %s in %+v", key, vals)
		return ConfigValue{}
	}

	out, body := get("?repo=org/app")
	for _, secret := range []string{forgeSecret, modelSecret, ghSecret} {
		if strings.Contains(body, secret) {
			t.Fatalf("response carries a secret value: %s", body)
		}
	}
	if v := find(out.Service, "model_api_key"); v.Value != "set" || v.Source != "env VAPULA_MODEL_API_KEY" {
		t.Fatalf("model_api_key = %+v", v)
	}
	if v := find(out.Service, "forge_url"); v.Value != forgeSrv.URL || v.Source != "env VAPULA_FORGE_URL" {
		t.Fatalf("forge_url = %+v", v)
	}
	if v := find(out.Service, "worker_image"); v.Source != "default" {
		t.Fatalf("worker_image = %+v", v)
	}
	if v := find(out.Service, "settings_file"); v.Value != filepath.Join(tmp, "settings.json") || v.Source != "env VAPULA_STATE_DIR" {
		t.Fatalf("settings_file = %+v", v)
	}
	if v := find(out.Service, "drill_frontier_out"); v.Value != "off" {
		t.Fatalf("drill off = %+v", v)
	}
	if v := find(out.Limits, "limits.ci_wait_timeout"); v.Value != "40m" || v.Source != "config.json" {
		t.Fatalf("ci_wait_timeout = %+v", v)
	}
	if v := find(out.Limits, "limits.max_repairs"); v.Value != "2" || v.Source != "default" {
		t.Fatalf("max_repairs = %+v", v)
	}
	if v := find(out.Agents, "agents.local.idle_timeout"); v.Value != "never" || v.Source != "config.json" {
		t.Fatalf("local idle = %+v", v)
	}
	if v := find(out.Agents, "agents.slow.idle_timeout"); v.Value != "1h30m" || v.Source != "agent settings" {
		t.Fatalf("slow idle = %+v", v)
	}
	if v := find(out.Agents, "agents.slow.max_concurrent"); v.Value != "2" || v.Source != "agent settings" {
		t.Fatalf("slow slots = %+v", v)
	}
	if v := find(out.Agents, "agents.local.max_concurrent"); v.Value != "1" || v.Source != "default" {
		t.Fatalf("local slots = %+v", v)
	}
	if out.Repo == nil || !out.Repo.Read {
		t.Fatalf("repo = %+v", out.Repo)
	}
	if v := find(out.Repo.Values, "verify_command"); v.Value != "make check" || v.Source != ".fleet.json" {
		t.Fatalf("verify = %+v", v)
	}
	if v := find(out.Repo.Values, "auto_merge"); !strings.HasPrefix(v.Value, "yes") {
		t.Fatalf("auto_merge = %+v", v)
	}
	if v := find(out.Repo.Values, "beads.database"); v.Value != "shared_db" {
		t.Fatalf("beads.database = %+v", v)
	}

	// A drill set in the settings file shows as on, with the providers out
	// (vap-mglj: a drill set in another file showed nowhere).
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) { return nil, nil }
	_ = os.WriteFile(filepath.Join(tmp, "settings.json"), []byte(`{"version":2,"fleet":{"drill_frontier_out":["*"]},"agents":[
		{"id":"local","name":"Forge","engine":{"runtime":"opencode","provider":"local"}},
		{"id":"nova","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","codex":"x"}}}]}`), 0o600)
	out, _ = get("")
	if v := find(out.Service, "drill_frontier_out"); !strings.HasPrefix(v.Value, "on: ") || !strings.Contains(v.Value, "claude") || !strings.Contains(v.Value, "codex") {
		t.Fatalf("drill on = %+v", v)
	}
	if v := find(out.Agents, "agents.nova.runtime"); !strings.Contains(v.Value, "/ local /") {
		t.Fatalf("drilled nova = %+v", v)
	}

	// No .fleet.json: the verify command is the one the pipeline detects.
	out, _ = get("?repo=org/plain")
	if v := find(out.Repo.Values, "verify_command"); v.Value != "python3 -m pytest -q" || v.Source != "detected" {
		t.Fatalf("plain verify = %+v", v)
	}
	if v := find(out.Repo.Values, "auto_merge"); !strings.HasPrefix(v.Value, "no") || v.Source != "default" {
		t.Fatalf("plain auto_merge = %+v", v)
	}

	// A GitHub repo is not read, and the view says so instead of guessing.
	out, _ = get("?repo=github.com/someone/thing")
	if out.Repo == nil || out.Repo.Read || out.Repo.Reason == "" || len(out.Repo.Values) != 0 {
		t.Fatalf("github repo = %+v", out.Repo)
	}
}

// With a password set, the view needs the same login as the rest of /api.
func TestEffectiveConfigViewNeedsAuth(t *testing.T) {
	_, ts, _ := newTestServer(t, WithPassword("s3cr3t"))
	resp, err := http.Get(ts.URL + "/api/v1/config/effective")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", resp.StatusCode)
	}
}
