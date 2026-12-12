package server

import (
	"os"
	"path/filepath"

	"testing"
	"vapula.dev/vapula/internal/store"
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

// The reviewer of a PR comes from fleet.review_agents, by author then "*";
// an unknown or archived reviewer, or none, means the author itself.
func TestReviewAgentComesFromSettings(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"local","engine":{"runtime":"opencode","provider":"local"}},
		{"id":"claude","engine":{"runtime":"claude-code","provider":"claude"}},
		{"id":"codex","engine":{"runtime":"opencode","provider":"codex"}},
		{"id":"old","engine":{"runtime":"opencode","provider":"codex"},"archived":true}],
		"fleet":{"review_agents":{"claude":"codex","codex":"old","*":"claude"}}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	for author, want := range map[string]string{"claude": "codex", "codex": "claude", "local": "claude"} {
		if got := srv.ReviewAgent(author); got != want {
			t.Errorf("ReviewAgent(%s) = %q, want %q", author, got, want)
		}
	}
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(`{"version":1,"agents":[],"fleet":{}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := srv.ReviewAgent("local"); got != "local" {
		t.Errorf("ReviewAgent(local) with no setting = %q, want local", got)
	}
}

// A paused agent gets store.SlotsPaused, whatever its max_concurrent.
func TestAPausedAgentHasNoSlots(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[{"id":"local","engine":{"runtime":"opencode","provider":"local"},"max_concurrent":2,"paused":true},{"id":"claude","engine":{"runtime":"claude-code","provider":"claude"}}]}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	slots := srv.AgentSlots()
	if slots["local"] != store.SlotsPaused || slots["claude"] != 4 {
		t.Fatalf("slots = %v", slots)
	}
}
