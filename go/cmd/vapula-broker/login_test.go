package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/broker"
	"vapula.dev/vapula/internal/config"
)

// fakeVendorLogin plays the vendor CLI: it writes login into the home the
// docker command mounts.
func fakeVendorLogin(t *testing.T, rel string, login map[string]any, seen *[]string) func([]string) error {
	return func(argv []string) error {
		*seen = argv
		for _, a := range argv {
			if src, ok := strings.CutPrefix(a, "type=bind,src="); ok {
				src, _, _ = strings.Cut(src, ",")
				raw, _ := json.Marshal(login)
				return os.WriteFile(filepath.Join(src, rel), raw, 0o644)
			}
		}
		t.Fatalf("no home mount in %q", argv)
		return nil
	}
}

func TestLoginStoresTheVendorLoginInTheBroker(t *testing.T) {
	home := t.TempDir()
	cfg := config.Config{BrokerLoginHome: home, WorkerImage: "fleet-worker:test"}
	var argv []string
	login := map[string]any{"tokens": map[string]any{"access_token": "a", "refresh_token": "r"}, "extra": "kept"}
	if code := runLogin([]string{"codex"}, cfg, fakeVendorLogin(t, ".codex/auth.json", login, &argv)); code != 0 {
		t.Fatalf("exit %d", code)
	}
	if !slices.Contains(argv, "fleet-worker:test") || !slices.Contains(argv, broker.CodexLoginCLI) || !slices.Contains(argv, "--device-auth") {
		t.Fatalf("docker command = %q", argv)
	}
	target := filepath.Join(home, "credentials", "codex", "auth.json")
	info, err := os.Stat(target)
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("stored login: %v, mode %v", err, info)
	}
	raw, _ := os.ReadFile(target)
	if !strings.Contains(string(raw), `"extra": "kept"`) {
		t.Fatalf("stored login = %s; want the vendor's file as written", raw)
	}
	if left, _ := filepath.Glob(filepath.Join(home, "login-*")); len(left) != 0 {
		t.Fatalf("throwaway home left behind: %v", left)
	}
}

// A login the broker could not refresh is not stored.
func TestLoginWithoutARefreshTokenIsRefused(t *testing.T) {
	home := t.TempDir()
	cfg := config.Config{BrokerLoginHome: home, WorkerImage: "img"}
	var argv []string
	login := map[string]any{"claudeAiOauth": map[string]any{"accessToken": "a"}}
	if code := runLogin([]string{"claude"}, cfg, fakeVendorLogin(t, ".claude/.credentials.json", login, &argv)); code != 1 {
		t.Fatalf("exit %d, want 1", code)
	}
	if _, err := os.Stat(filepath.Join(home, "credentials", "claude", ".credentials.json")); !os.IsNotExist(err) {
		t.Fatalf("unusable login was stored: %v", err)
	}
	if left, _ := filepath.Glob(filepath.Join(home, "login-*")); len(left) != 0 {
		t.Fatalf("throwaway home left behind: %v", left)
	}
	if code := runLogin([]string{"gemini"}, cfg, nil); code != 2 {
		t.Fatalf("unknown provider exit %d, want 2", code)
	}
}

// Run from a shell, the login goes where the installed broker reads it, not
// under a dev state dir.
func TestLoginDefaultsToTheInstalledBrokerHome(t *testing.T) {
	t.Setenv("HOME", "/home/someone")
	t.Setenv("VAPULA_BROKER_HOME", "")
	os.Unsetenv("VAPULA_BROKER_HOME")
	t.Setenv("VAPULA_STATE_DIR", "/tmp/dev-state")
	cfg, err := config.LoadFromOS()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.BrokerLoginHome != "/home/someone/agent-fleet/broker" {
		t.Fatalf("BrokerLoginHome = %q", cfg.BrokerLoginHome)
	}
}
