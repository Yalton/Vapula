package config

import (
	"reflect"
	"strings"
	"testing"
)

func lookIn(env map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := env[k]; return v, ok }
}

// The worker catalog is off unless configured, reads its owners from the
// install configuration's FLEET_CATALOG_OWNERS when VAPULA_CATALOG_OWNERS is
// unset, and reads its token from catalog-token by default (vap-y6sk).
func TestCatalogSettings(t *testing.T) {
	t.Setenv("HOME", "/home/someone")
	cfg, err := Load(lookIn(nil))
	if err != nil || cfg.CatalogListen != "" || len(cfg.CatalogOwners) != 0 {
		t.Fatalf("default catalog settings %q %v, %v", cfg.CatalogListen, cfg.CatalogOwners, err)
	}
	if cfg.CatalogTokenFile != "/home/someone/.config/agent-fleet/catalog-token" {
		t.Fatalf("default token file %q", cfg.CatalogTokenFile)
	}
	env := map[string]string{"VAPULA_CATALOG_LISTEN": "10.0.0.1:8794", "FLEET_CATALOG_OWNERS": "alice, acme bob"}
	if cfg, err = Load(lookIn(env)); err != nil || !reflect.DeepEqual(cfg.CatalogOwners, []string{"alice", "acme", "bob"}) {
		t.Fatalf("owners from FLEET_CATALOG_OWNERS: %v, %v", cfg.CatalogOwners, err)
	}
	env["VAPULA_CATALOG_OWNERS"] = "carol"
	env["VAPULA_CATALOG_TOKEN_FILE"] = "/srv/token"
	if cfg, _ = Load(lookIn(env)); !reflect.DeepEqual(cfg.CatalogOwners, []string{"carol"}) || cfg.CatalogTokenFile != "/srv/token" {
		t.Fatalf("VAPULA_ names did not win: %v %q", cfg.CatalogOwners, cfg.CatalogTokenFile)
	}
}

// The catalog has no login, so it may not listen on every address; "off"
// is the same as unset, and a bad address fails no binary's config load.
func TestCatalogListenMustNameOneAddress(t *testing.T) {
	for _, addr := range []string{"0.0.0.0:8794", "[::]:8794", ":8794", "8794"} {
		if err := CheckCatalogListen(addr); err == nil || !strings.Contains(err.Error(), "VAPULA_CATALOG_LISTEN") {
			t.Errorf("%q: got %v, want refused", addr, err)
		}
		if _, err := Load(lookIn(map[string]string{"VAPULA_CATALOG_LISTEN": addr})); err != nil {
			t.Errorf("%q: config load failed: %v", addr, err)
		}
	}
	for _, addr := range []string{"10.0.0.1:8794", "[fd00::1]:8794", "localhost:8794"} {
		if err := CheckCatalogListen(addr); err != nil {
			t.Errorf("%q refused: %v", addr, err)
		}
	}
	if cfg, err := Load(lookIn(map[string]string{"VAPULA_CATALOG_LISTEN": "off"})); err != nil || cfg.CatalogListen != "" {
		t.Errorf("off: %q, %v", cfg.CatalogListen, err)
	}
}
