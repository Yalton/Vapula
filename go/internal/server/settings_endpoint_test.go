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
	"vapula.dev/vapula/internal/store"
)

// Local jobs use VAPULA_MODEL_BASE_URL. The settings page shows that endpoint,
// not a stale saved one, and refuses to save a different one: it would be
// shown as in use and never be (vap-ygek.7).
func TestTheLocalEndpointShownIsTheOneJobsUse(t *testing.T) {
	tmp := t.TempDir()
	stale := `{"version":4,"agents":[],"fleet":{"usage_threshold":70,"local_endpoint":"http://old-llama:8080/v1"}}`
	if err := os.WriteFile(filepath.Join(tmp, "settings.json"), []byte(stale), 0o600); err != nil {
		t.Fatal(err)
	}
	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	srv := New(config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "vapula.db"), UIDir: tmp, ModelBaseURL: "http://router:8900/v1"}, st)
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)

	resp, err := http.Get(ts.URL + "/api/settings")
	if err != nil {
		t.Fatal(err)
	}
	var got struct {
		Settings FleetSettings `json:"settings"`
	}
	_ = json.NewDecoder(resp.Body).Decode(&got)
	resp.Body.Close()
	if got.Settings.Fleet.LocalEndpoint != "http://router:8900/v1" {
		t.Fatalf("shown endpoint = %q; want the one jobs use", got.Settings.Fleet.LocalEndpoint)
	}

	put := func(endpoint string) (int, map[string]any) {
		body := `{"version":4,"settings":{"version":4,"agents":[],"fleet":{"usage_threshold":70,"local_endpoint":"` + endpoint + `"}}}`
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
	if code, out := put("http://elsewhere:8080/v1"); code != http.StatusBadRequest || out["field"] != "fleet.local_endpoint" ||
		!strings.Contains(out["error"].(string), "VAPULA_MODEL_BASE_URL") {
		t.Fatalf("PUT of another endpoint = %d %v; want 400 on fleet.local_endpoint naming VAPULA_MODEL_BASE_URL", code, out)
	}
	if code, out := put("http://router:8900/v1"); code != http.StatusOK {
		t.Fatalf("PUT keeping the endpoint = %d %v; want 200", code, out)
	}
}
