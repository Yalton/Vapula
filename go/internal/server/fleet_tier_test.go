package server

import (
	"os"
	"path/filepath"
	"testing"
)

// .fleet.json tier names the agent a repository's unlabelled beads go to,
// and only an agent that is configured and not archived (vap-ygek.6).
func TestAFleetTierNamesAConfiguredAgent(t *testing.T) {
	for raw, want := range map[string]string{
		`{"tier": "frontier"}`:    "frontier",
		`{"tier": "local-coder"}`: "local",
		`{"tier": "Local"}`:       "local",
		`{"tier": "gold"}`:        "",
		`{}`:                      "",
		`not json`:                "",
	} {
		if got := fleetTierAgent([]byte(raw)); got != want {
			t.Errorf("fleetTierAgent(%s) = %q; want %q", raw, got, want)
		}
	}
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[{"id":"frontier","name":"Nova","handle":"nova","engine":{"runtime":"auto","provider":"frontier"}},{"id":"old","name":"Old","handle":"old","engine":{"runtime":"opencode","provider":"local"},"archived":true}],"fleet":{}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	for id, want := range map[string]string{"frontier": "frontier", "old": "", "missing": "", "": ""} {
		if got := srv.configuredAgent(id); got != want {
			t.Errorf("configuredAgent(%q) = %q; want %q", id, got, want)
		}
	}
}
