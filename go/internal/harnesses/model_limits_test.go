package harnesses

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestResolveModelLimitsFromEndpoint(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/models" {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[
			{"id":"deep","context_length":262144,"max_output_tokens":32768},
			{"id":"fast"}
		]}`))
	}))
	defer srv.Close()

	// 1. Role with context_length and max_output_tokens in /models.
	ctxLen, outLen := ResolveModelLimits(context.Background(), srv.URL+"/v1", "tok", "deep")
	if ctxLen != 262144 || outLen != 32768 {
		t.Fatalf("deep limits = (%d, %d), want (262144, 32768)", ctxLen, outLen)
	}
	raw := BuildOpenCodeConfig("deep", srv.URL+"/v1", "tok")
	var parsed map[string]any
	if err := json.Unmarshal([]byte(raw), &parsed); err != nil {
		t.Fatalf("unmarshal config: %v", err)
	}
	prov := parsed["provider"].(map[string]any)["fleet"].(map[string]any)
	model := prov["models"].(map[string]any)["deep"].(map[string]any)
	lim := model["limit"].(map[string]any)
	if p := model["options"].(map[string]any)["presence_penalty"]; p != 1.5 {
		t.Fatalf("presence_penalty = %v, want 1.5 against repetition loops (vap-8w9i)", p)
	}
	if int(lim["context"].(float64)) != 262144 || int(lim["output"].(float64)) != 32768 {
		t.Fatalf("rendered opencode config limit = %+v, want 262144/32768", lim)
	}

	// 2. Role present without limit fields -> defaults.
	ctxLen, outLen = ResolveModelLimits(context.Background(), srv.URL+"/v1", "tok", "fast")
	if ctxLen != DefaultModelContext || outLen != DefaultModelMaxOutput {
		t.Fatalf("fast limits = (%d, %d), want defaults (%d, %d)", ctxLen, outLen, DefaultModelContext, DefaultModelMaxOutput)
	}

	// 3. Env overrides take precedence.
	t.Setenv("FLEET_OPENCODE_CONTEXT", "524288")
	t.Setenv("FLEET_OPENCODE_MAX_OUTPUT", "65536")
	ctxLen, outLen = ResolveModelLimits(context.Background(), srv.URL+"/v1", "tok", "deep")
	if ctxLen != 524288 || outLen != 65536 {
		t.Fatalf("override limits = (%d, %d), want (524288, 65536)", ctxLen, outLen)
	}
}

func TestResolveModelLimitsEndpointDownFallsBackToDefaults(t *testing.T) {
	ctxLen, outLen := ResolveModelLimits(context.Background(), "http://127.0.0.1:1/v1", "", "deep")
	if ctxLen != DefaultModelContext || outLen != DefaultModelMaxOutput {
		t.Fatalf("down endpoint limits = (%d, %d), want defaults (%d, %d)", ctxLen, outLen, DefaultModelContext, DefaultModelMaxOutput)
	}
}

// FLEET_OPENCODE_SMALL_MODEL sends OpenCode's title and summary calls to a
// small model; unset, there is no small_model (vap-3dfu).
func TestBuildOpenCodeConfigSmallModel(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"deep","context_length":262144},{"id":"fast","context_length":32768,"max_output_tokens":4096}]}`))
	}))
	defer srv.Close()
	parse := func() map[string]any {
		var parsed map[string]any
		if err := json.Unmarshal([]byte(BuildOpenCodeConfig("deep", srv.URL+"/v1", "")), &parsed); err != nil {
			t.Fatal(err)
		}
		return parsed
	}
	t.Setenv("FLEET_OPENCODE_SMALL_MODEL", "")
	if got := parse(); got["small_model"] != nil {
		t.Fatalf("small_model set while unset: %v", got["small_model"])
	}
	t.Setenv("FLEET_OPENCODE_SMALL_MODEL", "fast")
	got := parse()
	if got["small_model"] != "fleet/fast" {
		t.Fatalf("small_model = %v, want fleet/fast", got["small_model"])
	}
	models := got["provider"].(map[string]any)["fleet"].(map[string]any)["models"].(map[string]any)
	fast, ok := models["fast"].(map[string]any)
	if !ok {
		t.Fatalf("fast missing from the provider's models: %v", models)
	}
	if lim := fast["limit"].(map[string]any); int(lim["context"].(float64)) != 32768 || int(lim["output"].(float64)) != 4096 {
		t.Fatalf("fast limit = %v", lim)
	}
	if got["model"] != "fleet/deep" || models["deep"] == nil {
		t.Fatalf("main model changed: %v", got["model"])
	}
}
