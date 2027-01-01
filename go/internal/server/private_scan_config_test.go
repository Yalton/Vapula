package server

import (
	"os"
	"path/filepath"
	"testing"
)

// A mistake in private_scan touches no other setting, the login above all.
func TestAMistypedPrivateScanKeepsTheRestOfTheConfig(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(path, []byte(`{"password_scrypt":"h","repos":["o/r"],"private_scan":{"patterns":["x"]}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, ok := LoadVapulaConfig(path)
	if !ok || cfg.PasswordScrypt != "h" || len(cfg.Repos) != 1 {
		t.Fatalf("ok %v, config %+v; want the password and repos kept", ok, cfg)
	}
	if p := (&Server{vapulaCfg: cfg}).PrivateScanConfig(); p.Patterns != nil {
		t.Fatalf("patterns %v; want the built-ins", p.Patterns)
	}
}
