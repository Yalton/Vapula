package broker

import (
	"strings"
	"testing"
	"time"
)

// The models op lists only the models the proxy allows, with their display
// names, retrying once after a rejected login (vap-4tf6.3).
func TestModelsAreListedAndTrimmedToWhatTheProxyAllows(t *testing.T) {
	dir := t.TempDir()
	now := time.Now()
	writeLogin(t, dir, "claude", map[string]any{"claudeAiOauth": map[string]any{"accessToken": "stale", "refreshToken": "rt-1", "expiresAt": now.Add(time.Hour).UnixMilli()}})
	writeLogin(t, dir, "codex", map[string]any{"tokens": map[string]any{"access_token": "codex-a", "refresh_token": "rt-2", "account_id": "acct"}, "last_refresh": now.UTC().Format(time.RFC3339)})
	refresher := &fakeVendor{}
	var urls []string
	s := NewCredentialStore(dir, time.Minute)
	s.SetHTTP(func(method, url string, headers map[string]string, body []byte) (int, []byte, error) {
		if strings.Contains(url, "oauth/token") {
			return refresher.do(method, url, headers, body)
		}
		urls = append(urls, url)
		if strings.Contains(url, "/v1/models") {
			if headers["Authorization"] == "Bearer stale" {
				return 401, nil, nil
			}
			return 200, []byte(`{"data":[{"id":"claude-opus-5-5","display_name":"Claude Opus 5.5"},{"id":"claude-2.1"},{"id":"claude-haiku-5-5"}]}`), nil
		}
		return 200, []byte(`{"models":[{"slug":"gpt-5.5","display_name":"GPT-5.5","visibility":"list"},{"slug":"gpt-hidden","visibility":"hide"},{"slug":"o9","visibility":"list"}]}`), nil
	})

	got := Admin{Creds: s, Upstream: "http://upstream:8787/"}.HandleAdmin(nil, AdminRequest{Op: "models", Provider: "claude"})
	models, _ := got["models"].([]Model)
	if got["ok"] != true || len(models) != 2 || models[0] != (Model{"claude-opus-5-5", "Claude Opus 5.5"}) || models[1] != (Model{"claude-haiku-5-5", "claude-haiku-5-5"}) {
		t.Fatalf("claude models %+v", got)
	}
	if urls[0] != "http://upstream:8787/v1/models?limit=100" || refresher.calls.Load() != 1 {
		t.Fatalf("claude list went to %v after %d refreshes", urls, refresher.calls.Load())
	}
	got = Admin{Creds: s}.HandleAdmin(nil, AdminRequest{Op: "models", Provider: "codex"})
	models, _ = got["models"].([]Model)
	if got["ok"] != true || len(models) != 1 || models[0] != (Model{"gpt-5.5", "GPT-5.5"}) {
		t.Fatalf("codex models %+v", got)
	}
	if got := (Admin{Creds: s}).HandleAdmin(nil, AdminRequest{Op: "models", Provider: "waygate"}); got["ok"] != false {
		t.Fatalf("waygate models %+v", got)
	}
}
