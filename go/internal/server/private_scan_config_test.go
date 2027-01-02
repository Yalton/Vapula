package server

import (
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/hostconfig"
)

// A mistake in private_scan touches no other setting, the login above all.
func TestAMistypedPrivateScanKeepsTheRestOfTheConfig(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(path, []byte(`{"password_scrypt":"h","repos":["o/r"],"private_scan":{"patterns":["x"]}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, ok := hostconfig.LoadVapulaConfig(path)
	if !ok || cfg.PasswordScrypt != "h" || len(cfg.Repos) != 1 {
		t.Fatalf("ok %v, config %+v; want the password and repos kept", ok, cfg)
	}
	if p := (&Server{vapulaCfg: cfg}).PrivateScanConfig(); p.Patterns != nil {
		t.Fatalf("patterns %v; want the built-ins", p.Patterns)
	}
}

// api-clients.json can carry private_scan in place of config.json's. A mistake
// in it widens the scan and fails the deploy's check, and costs no client.
func TestThePolicyFileCanSetPrivateScan(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")
	if err := os.WriteFile(path, []byte(`{"api_clients":[{"name":"a","token_sha256":"aa"}],"private_scan":{"public_list":"o/old:l.json"}}`), 0o600); err != nil {
		t.Fatal(err)
	}
	for scan, want := range map[string]struct {
		list    string
		scanAll bool
	}{
		``: {list: "o/old:l.json"},
		`,"private_scan":{"public_list":"o/new:l.json"}`: {list: "o/new:l.json"},
		`,"private_scan":{"public_lst":"o/new:l.json"}`:  {scanAll: true},
	} {
		policy := []byte(`{"clients":[{"name":"a","repos":["o/r"]}]` + scan + `}`)
		if err := os.WriteFile(filepath.Join(dir, hostconfig.APIClientPolicyFile), policy, 0o600); err != nil {
			t.Fatal(err)
		}
		cfg, ok := hostconfig.LoadVapulaConfig(path)
		if !ok || len(cfg.APIClients) != 1 {
			t.Fatalf("%s: the client was lost: %+v", scan, cfg.APIClients)
		}
		got := (&Server{vapulaCfg: cfg}).PrivateScanConfig()
		if got.PublicList != want.list || got.ScanAll != want.scanAll {
			t.Fatalf("%s: scan = %+v", scan, got)
		}
		if _, err := hostconfig.ParseAPIClientPolicy(policy); (err != nil) != want.scanAll {
			t.Fatalf("%s: check says %v", scan, err)
		}
	}
}
