package hostconfig

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// What today's installs carry from the Python controller is no mistake.
func TestRetiredKeysAreNotMistakes(t *testing.T) {
	_, unknown, err := parseVapulaConfig([]byte(`{"password_scrypt":"a:b","contacts":[{"id":"x"}],
		"team":{"budget":1},"max_direct_workers":2,"limits":{"max_batch":1},
		"orchestrator":{"timezone":"UTC","daily_cap":3,"max_daily_weekly_pct":5,"digest_interval_seconds":60},
		"api_clients":[{"name":"a","token_sha256":"h","callback_secret":"s","may_merge_review":true,
			"may_report_outcomes":true,"max_compute_runs":2}],
		"compute":{"enabled":true,"images":["run-go:local"],"exclusive_labels":["gpu"]},
		"coordination":{"enabled":true,"principals":[{"id":"p","token_sha256":"h","scopes":[],"repos":[]}]}}`))
	if err != nil || unknown != nil {
		t.Fatalf("err %v, unknown %v", err, unknown)
	}
}

func TestAMistakeIsNamedWithoutItsValue(t *testing.T) {
	_, _, err := parseVapulaConfig([]byte(`{"password_set_at":1234567.5}`))
	if err == nil || !strings.Contains(err.Error(), "password_set_at") || strings.Contains(err.Error(), "1234567") {
		t.Fatalf("got %v", err)
	}
	_, unknown, err := parseVapulaConfig([]byte(`{"passwrd_scrypt":"hunter2"}`))
	if err != nil || unknown == nil || !strings.Contains(unknown.Error(), "passwrd_scrypt") ||
		strings.Contains(unknown.Error(), "hunter2") {
		t.Fatalf("got %v / %v", err, unknown)
	}
}

// A mistake already in the file must not keep a leaked token alive.
func TestARevokeWorksOnAFileWithAMistake(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	body := `{"api_clients": [{"name": "leaked", "token_sha256": "aa"}, {"name": "other", "token_sha256": "bb", "may_submit_job": true}]}`
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := EditAPIClient(path, APIClientEdit{Name: "leaked", Revoke: true}); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(path)
	if err != nil || strings.Contains(string(raw), "leaked") {
		t.Fatalf("not revoked (%v): %s", err, raw)
	}
}
