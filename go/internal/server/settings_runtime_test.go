package server

import (
	"os"
	"path/filepath"
	"testing"
)

// A settings file written before the worker time limit was removed still
// loads, and its max_runtime_minutes key no longer reaches the engine.
func TestOldSettingsWithMaxRuntimeStillLoad(t *testing.T) {
	path := filepath.Join(t.TempDir(), "settings.json")
	raw := `{"version":3,"agents":[{"id":"local","name":"Forge","handle":"forge","engine":{"runtime":"opencode","provider":"local"},"modes":["tickets"],"idle_minutes":45,"max_runtime_minutes":0}],"fleet":{"usage_threshold":80}}`
	if err := os.WriteFile(path, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := NewSettingsStore(path).Load()
	if err != nil {
		t.Fatalf("load old settings: %v", err)
	}
	if len(cfg.Agents) != 1 || cfg.Agents[0].IdleMinutes == nil || *cfg.Agents[0].IdleMinutes != 45 {
		t.Fatalf("agents = %+v, want local with idle_minutes 45", cfg.Agents)
	}
}
