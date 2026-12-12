package config

import (
	"path/filepath"
	"strings"
	"testing"
)

func TestLoadDefaults(t *testing.T) {
	cfg, err := Load(func(string) (string, bool) { return "", false })
	if err != nil {
		t.Fatalf("Load defaults failed: %v", err)
	}
	if cfg.ListenAddr != "127.0.0.1:8800" {
		t.Fatalf("ListenAddr = %q, want 127.0.0.1:8800", cfg.ListenAddr)
	}
	if cfg.BrokerListen != "127.0.0.1:8790" {
		t.Fatalf("BrokerListen = %q, want 127.0.0.1:8790", cfg.BrokerListen)
	}
	if cfg.RunnerListen != "127.0.0.1:8795" {
		t.Fatalf("RunnerListen = %q, want 127.0.0.1:8795", cfg.RunnerListen)
	}
	if cfg.DBPath != filepath.Join(cfg.StateDir, "vapula.db") {
		t.Fatalf("DBPath = %q, want under StateDir %q", cfg.DBPath, cfg.StateDir)
	}
	if cfg.BrokerHome != filepath.Join(cfg.StateDir, "broker") {
		t.Fatalf("BrokerHome = %q, want under StateDir %q", cfg.BrokerHome, cfg.StateDir)
	}
}

func TestLoadOverrides(t *testing.T) {
	env := map[string]string{
		"VAPULA_LISTEN_ADDR":     "0.0.0.0:8801",
		"VAPULA_STATE_DIR":       "/tmp/vapula-test",
		"VAPULA_DB_PATH":         "/tmp/custom.db",
		"VAPULA_BROKER_LISTEN":   "127.0.0.1:9790",
		"VAPULA_BROKER_UPSTREAM": "http://127.0.0.1:9787",
		"VAPULA_RUNNER_LISTEN":   "127.0.0.1:9795",
		"VAPULA_UI_DIR":          "/tmp/ui",
		"VAPULA_PUBLIC_URL":      "https://vapula.example.test",
	}
	cfg, err := Load(func(k string) (string, bool) {
		v, ok := env[k]
		return v, ok
	})
	if err != nil {
		t.Fatalf("Load overrides failed: %v", err)
	}
	if cfg.ListenAddr != "0.0.0.0:8801" || cfg.DBPath != "/tmp/custom.db" || cfg.PublicURL != "https://vapula.example.test" {
		t.Fatalf("unexpected cfg: %+v", cfg)
	}
	if cfg.BrokerHome != filepath.Join("/tmp/vapula-test", "broker") {
		t.Fatalf("BrokerHome = %q, want /tmp/vapula-test/broker", cfg.BrokerHome)
	}
}

func TestLoadRejectsInvalidListenAddr(t *testing.T) {
	_, err := Load(func(k string) (string, bool) {
		if k == "VAPULA_LISTEN_ADDR" {
			return "not-a-host-port", true
		}
		return "", false
	})
	if err == nil || !strings.Contains(err.Error(), "VAPULA_LISTEN_ADDR") {
		t.Fatalf("expected invalid VAPULA_LISTEN_ADDR error, got: %v", err)
	}
}

// vapula-broker reads its address and upstream from the install
// configuration's FLEET_ names when the VAPULA_ ones are not set
// (vap-4tf6.4); a VAPULA_ name still wins.
func TestBrokerAddressFallsBackToTheInstallConfigNames(t *testing.T) {
	env := map[string]string{"FLEET_BROKER_LISTEN": "localhost:9790", "FLEET_BROKER_UPSTREAM": "http://localhost:9787"}
	look := func(k string) (string, bool) { v, ok := env[k]; return v, ok }
	cfg, err := Load(look)
	if err != nil || cfg.BrokerListen != "localhost:9790" || cfg.BrokerUpstream != "http://localhost:9787" {
		t.Fatalf("cfg %+v, %v", cfg, err)
	}
	env["VAPULA_BROKER_LISTEN"] = "localhost:9791"
	if cfg, _ := Load(look); cfg.BrokerListen != "localhost:9791" {
		t.Fatalf("VAPULA_BROKER_LISTEN did not win: %q", cfg.BrokerListen)
	}
}
