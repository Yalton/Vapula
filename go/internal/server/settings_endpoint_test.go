package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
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

// An empty bot_grant_skip saved from the page means "skip none" and must
// survive the save; unset still means the built-in default. A bare slice
// with omitempty dropped [] and fell back to the default.
func TestAnEmptyBotGrantSkipListIsKept(t *testing.T) {
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	srv := New(config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "vapula.db"), UIDir: tmp}, st)
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)

	if skip := srv.BotGrantSettings().Skip; skip != nil {
		t.Fatalf("unset skip = %v; want nil (the default)", skip)
	}
	put := func(fleet string) {
		resp, err := http.Get(ts.URL + "/api/settings")
		if err != nil {
			t.Fatal(err)
		}
		var cur struct {
			Version int `json:"version"`
		}
		_ = json.NewDecoder(resp.Body).Decode(&cur)
		resp.Body.Close()
		v := strconv.Itoa(cur.Version)
		body := `{"version":` + v + `,"settings":{"version":` + v + `,"agents":[],"fleet":` + fleet + `}}`
		req, _ := http.NewRequest(http.MethodPut, ts.URL+"/api/settings", strings.NewReader(body))
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("save %s: %d", fleet, r.StatusCode)
		}
	}
	put(`{"usage_threshold":80,"local_endpoint":"","bot_grant_skip":[]}`)
	if skip := srv.BotGrantSettings().Skip; skip == nil || len(skip) != 0 {
		t.Fatalf("saved empty skip = %#v; want an empty, non-nil list", skip)
	}
	resp, _ := http.Get(ts.URL + "/api/settings")
	raw := new(strings.Builder)
	_, _ = io.Copy(raw, resp.Body)
	resp.Body.Close()
	if !strings.Contains(raw.String(), `"bot_grant_skip":[]`) {
		t.Fatalf("settings read back without the empty list: %s", raw)
	}
	put(`{"usage_threshold":80,"local_endpoint":"","bot_grant_skip":["agents/x"]}`)
	if skip := srv.BotGrantSettings().Skip; len(skip) != 1 || skip[0] != "agents/x" {
		t.Fatalf("saved skip = %v", skip)
	}
	put(`{"usage_threshold":80,"local_endpoint":""}`)
	if skip := srv.BotGrantSettings().Skip; skip != nil {
		t.Fatalf("cleared skip = %v; want nil", skip)
	}
}

// fleet.extra_collaborators is checked on save: an admin permission is
// refused with the field named, and a valid list reaches the bot-access pass.
func TestExtraCollaboratorsAreValidatedOnSave(t *testing.T) {
	tmp := t.TempDir()
	st, err := store.Open(filepath.Join(tmp, "vapula.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	srv := New(config.Config{StateDir: tmp, DBPath: filepath.Join(tmp, "vapula.db"), UIDir: tmp}, st)
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)
	put := func(extra string) (int, map[string]any) {
		resp, err := http.Get(ts.URL + "/api/settings")
		if err != nil {
			t.Fatal(err)
		}
		var cur struct {
			Version int `json:"version"`
		}
		_ = json.NewDecoder(resp.Body).Decode(&cur)
		resp.Body.Close()
		v := strconv.Itoa(cur.Version)
		body := `{"version":` + v + `,"settings":{"version":` + v + `,"agents":[],"fleet":{"usage_threshold":80,"local_endpoint":"","extra_collaborators":` + extra + `}}}`
		req, _ := http.NewRequest(http.MethodPut, ts.URL+"/api/settings", strings.NewReader(body))
		r, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Body.Close()
		out := map[string]any{}
		_ = json.NewDecoder(r.Body).Decode(&out)
		return r.StatusCode, out
	}
	if code, out := put(`[{"login":"agent-a","permission":"admin"}]`); code != http.StatusBadRequest || out["field"] != "fleet.extra_collaborators" {
		t.Fatalf("admin permission saved: %d %v; want 400 on fleet.extra_collaborators", code, out)
	}
	if code, out := put(`[{"login":"agent-a","permission":"write"},{"login":"reader","permission":"read"}]`); code != http.StatusOK {
		t.Fatalf("valid list: %d %v", code, out)
	}
	got := srv.BotGrantSettings().Extra
	if len(got) != 2 || got[0].Login != "agent-a" || got[1].Permission != "read" {
		t.Fatalf("saved extra = %v", got)
	}
}
