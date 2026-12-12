package server

import (
	"os"
	"path/filepath"
	"testing"
)

// Jobs move Claude, then Codex, then Antigravity when a provider is out of
// usage; local and auto agents have no fallback (vap-eg1v).
func TestFallbackAgentFollowsTheProviderOrder(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"local","engine":{"runtime":"opencode","provider":"local"}},
		{"id":"claude","engine":{"runtime":"claude-code","provider":"claude"}},
		{"id":"old-codex","engine":{"runtime":"opencode","provider":"codex"},"archived":true},
		{"id":"codex","engine":{"runtime":"opencode","provider":"codex"}},
		{"id":"gem","engine":{"runtime":"antigravity","provider":"antigravity"}},
		{"id":"frontier","engine":{"runtime":"auto","provider":"frontier"}}],"fleet":{}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	for from, want := range map[string]string{"claude": "codex", "codex": "gem", "gem": "", "local": "", "frontier": ""} {
		if got := srv.FallbackAgent(from); got != want {
			t.Errorf("FallbackAgent(%s) = %q, want %q", from, got, want)
		}
	}
}
