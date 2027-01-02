package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// `vapula pool disable|enable|prune` reach vapulad and do what they say
// (vap-no9n): a disabled host gets no runs, even after it registers again;
// a prune reaches the host's runner in a heartbeat answer until the runner
// reports it done; only may_manage_compute (or the owner) may do either.
func TestThePoolControlsDisableEnableAndPruneHosts(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	sum := func(tok string) string { s := sha256.Sum256([]byte(tok)); return hex.EncodeToString(s[:]) }
	start := func() *Server {
		return New(config.Config{StateDir: t.TempDir()}, st, WithPassword("s3cr3t"), func(s *Server) {
			s.vapulaCfg = hostconfig.VapulaConfig{
				APIClients: []hostconfig.VapulaAPIClient{
					{Name: "runs", TokenSHA256: sum("runs-tok"), MayRunCompute: true},
					{Name: "ops", TokenSHA256: sum("ops-tok"), MayRunCompute: true, MayManageCompute: true},
				},
				Compute: hostconfig.VapulaComputeConfig{Enabled: true, Runners: []hostconfig.VapulaComputeRunner{{Name: "h",
					TokenSHA256: sum("h-tok"), TicketSecret: "0123456789abcdef0123456789abcdef"}}},
			}
			s.auth.AddBearerHash(sum("runs-tok"), "runs")
			s.auth.AddBearerHash(sum("ops-tok"), "ops")
		})
	}
	srv := start()
	do := func(path, token, body string) (int, map[string]any) {
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+token)
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		var out map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &out)
		return w.Code, out
	}
	register := func() {
		if code, out := do("/api/v1/compute/hosts/register", "h-tok", `{"data_url":"http://h:8788","cores":4}`); code != http.StatusOK {
			t.Fatalf("register: %d %v", code, out)
		}
	}
	run := func() int { code, _ := do("/api/v1/compute/runs", "runs-tok", `{"command":["true"]}`); return code }
	register()

	if code, _ := do("/api/v1/compute/hosts/h/disable", "runs-tok", `{}`); code != http.StatusForbidden {
		t.Fatalf("a run-only client disabled a host: %d", code)
	}
	if code, out := do("/api/v1/compute/hosts/h/disable", "ops-tok", `{"reason":"disk swap"}`); code != http.StatusOK ||
		out["host"] != "h" || out["enabled"] != false || out["disabled_reason"] != "disk swap" {
		t.Fatalf("disable: %d %v", code, out)
	}
	if code := run(); code != http.StatusServiceUnavailable {
		t.Fatalf("a run was placed on a disabled host: %d", code)
	}
	register() // a runner that registers again stays disabled
	if code := run(); code != http.StatusServiceUnavailable {
		t.Fatalf("re-registering enabled the host: %d", code)
	}
	srv = start() // vapulad restarts: the host is still disabled
	register()
	if code := run(); code != http.StatusServiceUnavailable {
		t.Fatalf("a restart enabled the host: %d", code)
	}
	if code, _ := do("/api/v1/compute/hosts/nope/disable", "ops-tok", `{}`); code != http.StatusNotFound {
		t.Fatalf("disable unknown host: %d", code)
	}
	if code, out := do("/api/v1/compute/hosts/h/enable", "ops-tok", ""); code != http.StatusOK || out["enabled"] != true {
		t.Fatalf("enable: %d %v", code, out)
	}
	if code := run(); code != http.StatusCreated {
		t.Fatalf("run after enable: %d", code)
	}

	if code, _ := do("/api/v1/compute/pool/prune", "runs-tok", `{}`); code != http.StatusForbidden {
		t.Fatalf("a run-only client queued a prune: %d", code)
	}
	if code, _ := do("/api/v1/compute/pool/prune", "ops-tok", `{"host":"nope"}`); code != http.StatusNotFound {
		t.Fatalf("prune unknown host: %d", code)
	}
	code, out := do("/api/v1/compute/pool/prune", "ops-tok", `{"all":true}`)
	queued, _ := out["queued"].([]any)
	if code != http.StatusOK || len(queued) != 1 {
		t.Fatalf("prune: %d %v", code, out)
	}
	item := queued[0].(map[string]any)
	id, _ := item["id"].(string)
	if item["host"] != "h" || item["all"] != true || id == "" {
		t.Fatalf("queued = %v", item)
	}
	beat := func(body string) map[string]any {
		code, out := do("/api/v1/compute/hosts/heartbeat", "h-tok", body)
		if code != http.StatusOK {
			t.Fatalf("heartbeat: %d %v", code, out)
		}
		p, _ := out["prune"].(map[string]any)
		return p
	}
	for range 2 { // offered until the runner says it is done
		if p := beat(`{}`); p == nil || p["id"] != id || p["all"] != true {
			t.Fatalf("heartbeat prune = %v; want %s", p, id)
		}
	}
	if p := beat(`{"prune_result":{"id":"p-other","slots_removed":0}}`); p == nil {
		t.Fatal("another prune's result cleared this one")
	}
	if p := beat(`{"prune_result":{"id":"` + id + `","slots_removed":2}}`); p != nil {
		t.Fatalf("prune still offered after its result: %v", p)
	}
	if p := beat(`{}`); p != nil {
		t.Fatalf("prune offered again: %v", p)
	}
}
