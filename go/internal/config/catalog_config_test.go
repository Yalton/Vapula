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
	env := map[string]string{"VAPULA_CATALOG_LISTEN": "172.17.0.1:8794", "FLEET_CATALOG_OWNERS": "alice, acme bob"}
	if cfg, err = Load(lookIn(env)); err != nil || !reflect.DeepEqual(cfg.CatalogOwners, []string{"alice", "acme", "bob"}) {
		t.Fatalf("owners from FLEET_CATALOG_OWNERS: %v, %v", cfg.CatalogOwners, err)
	}
	env["VAPULA_CATALOG_OWNERS"] = "carol"
	env["VAPULA_CATALOG_TOKEN_FILE"] = "/srv/token"
	if cfg, _ = Load(lookIn(env)); !reflect.DeepEqual(cfg.CatalogOwners, []string{"carol"}) || cfg.CatalogTokenFile != "/srv/token" {
		t.Fatalf("VAPULA_ names did not win: %v %q", cfg.CatalogOwners, cfg.CatalogTokenFile)
	}
}

// The catalog has no login, so its address must be a literal loopback or
// private IP (vapulad then also requires the bridge's own address); "off" is
// the same as unset, and a bad address fails no binary's config load.
func TestCatalogListenMustNameOneAddress(t *testing.T) {
	for _, addr := range []string{"0.0.0.0:8794", "[::]:8794", ":8794", "8794", "0:8794", "localhost:8794",
		"docker0:8794", "192.0.2.10:8794", "198.51.100.1:8794", "[2001:db8::1]:8794", "[fe80::1%eth0]:8794",
		"172.17.0.1:0", "172.17.0.1:99999", "[::ffff:192.0.2.1]:8794"} {
		if _, err := CheckCatalogListen(addr); err == nil || !strings.Contains(err.Error(), "VAPULA_CATALOG_LISTEN") {
			t.Errorf("%q: got %v, want refused", addr, err)
		}
		if _, err := Load(lookIn(map[string]string{"VAPULA_CATALOG_LISTEN": addr})); err != nil {
			t.Errorf("%q: config load failed: %v", addr, err)
		}
	}
	for _, addr := range []string{"172.17.0.1:8794", "127.0.0.1:8794", "[::1]:8794", "[::ffff:172.17.0.1]:8794"} {
		if _, err := CheckCatalogListen(addr); err != nil {
			t.Errorf("%q refused: %v", addr, err)
		}
	}
	if cfg, err := Load(lookIn(map[string]string{"VAPULA_CATALOG_LISTEN": "off"})); err != nil || cfg.CatalogListen != "" || cfg.CatalogBridge != "docker0" {
		t.Errorf("off: %q %q, %v", cfg.CatalogListen, cfg.CatalogBridge, err)
	}
}
