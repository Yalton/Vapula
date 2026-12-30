package server

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

func getSettingsReply(t *testing.T, url string) (FleetSettings, map[string]string) {
	t.Helper()
	resp, err := http.Get(url + "/api/settings")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var got struct {
		Settings FleetSettings     `json:"settings"`
		Defaults map[string]string `json:"review_model_defaults"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&got); err != nil {
		t.Fatal(err)
	}
	return got.Settings, got.Defaults
}

func putFleet(t *testing.T, url string, version int, fleet string) (int, map[string]any) {
	t.Helper()
	body := `{"version":` + itoa(version) + `,"settings":{"version":` + itoa(version) + `,"agents":[],"fleet":` + fleet + `}}`
	req, _ := http.NewRequest(http.MethodPut, url+"/api/settings", strings.NewReader(body))
	r, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(r.Body).Decode(&out)
	return r.StatusCode, out
}

func itoa(n int) string {
	b, _ := json.Marshal(n)
	return string(b)
}

// Each frontier provider reviews on its first medium-tier model until the
// owner picks another; the default is shown, never saved, and a saved
// choice replaces it for that provider only (vap-52rg).
func TestReviewsRunOnTheMediumModelUntilTheOwnerPicksOne(t *testing.T) {
	srv, ts, _ := newTestServer(t)
	cfg, defaults := getSettingsReply(t, ts.URL)
	medium := srv.Models().Tiers.Medium("claude")
	if len(medium) == 0 || defaults["claude"] != medium[0] || defaults["codex"] != srv.Models().Tiers.Medium("codex")[0] {
		t.Fatalf("defaults = %v", defaults)
	}
	if _, ok := defaults["local"]; ok {
		t.Fatalf("local has a review model default: %v", defaults)
	}
	if len(cfg.Fleet.ReviewModels) != 0 {
		t.Fatalf("defaults were saved: %v", cfg.Fleet.ReviewModels)
	}
	if got := srv.ReviewModels(); got["claude"] != medium[0] {
		t.Fatalf("review models = %v", got)
	}

	code, out := putFleet(t, ts.URL, cfg.Version, `{"usage_threshold":70,"local_endpoint":"","review_models":{"claude":"claude-haiku-5-5"}}`)
	if code != http.StatusOK {
		t.Fatalf("save = %d %v", code, out)
	}
	cfg, _ = getSettingsReply(t, ts.URL)
	if cfg.Fleet.ReviewModels["claude"] != "claude-haiku-5-5" {
		t.Fatalf("saved = %v", cfg.Fleet.ReviewModels)
	}
	got := srv.ReviewModels()
	if got["claude"] != "claude-haiku-5-5" || got["codex"] != srv.Models().Tiers.Medium("codex")[0] {
		t.Fatalf("review models = %v", got)
	}
	if !strings.Contains(strings.Join(srv.namedModels("claude")["claude"], ","), "claude-haiku-5-5") {
		t.Fatalf("the periodic model check misses the review model: %v", srv.namedModels("claude"))
	}
}

// Local has no review model, and a model id has no spaces.
func TestABadReviewModelIsRefused(t *testing.T) {
	_, ts, _ := newTestServer(t)
	cfg, _ := getSettingsReply(t, ts.URL)
	for _, models := range []string{`{"local":"deep"}`, `{"codex":"gpt 6"}`} {
		code, out := putFleet(t, ts.URL, cfg.Version, `{"usage_threshold":70,"local_endpoint":"","review_models":`+models+`}`)
		if code != http.StatusBadRequest {
			t.Fatalf("%s: save = %d %v; want refused", models, code, out)
		}
	}
}
