package config

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeConfig(t *testing.T, body string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestLoadLimitsWithoutSectionGivesDefaults(t *testing.T) {
	for name, path := range map[string]string{
		"no path":    "",
		"no file":    filepath.Join(t.TempDir(), "missing.json"),
		"no section": writeConfig(t, `{"repos":["a/b"]}`),
	} {
		got, err := LoadLimits(path)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if got.Limits != DefaultLimits() || len(got.FromFile) != 0 {
			t.Fatalf("%s: got %+v, want defaults", name, got)
		}
	}
}

func TestLoadLimitsReadsSetKeysAndKeepsTheRest(t *testing.T) {
	got, err := LoadLimits(writeConfig(t, `{"limits":{"ci_wait_timeout":"40m","max_repairs":5,"idle_timeout":"0s"}}`))
	if err != nil {
		t.Fatal(err)
	}
	want := DefaultLimits()
	want.CIWaitTimeout = 40 * time.Minute
	want.MaxRepairs = 5
	want.IdleTimeout = 0
	if got.Limits != want {
		t.Fatalf("limits = %+v, want %+v", got.Limits, want)
	}
	if !got.FromFile["ci_wait_timeout"] || !got.FromFile["max_repairs"] || !got.FromFile["idle_timeout"] || len(got.FromFile) != 3 {
		t.Fatalf("FromFile = %v", got.FromFile)
	}
}

func TestLoadLimitsRejectsTyposAndBadValues(t *testing.T) {
	for body, want := range map[string]string{
		`{"limits":{"ci_wait_timout":"40m"}}`:  "unknown key limits.ci_wait_timout",
		`{"limits":{"ci_wait_timeout":40}}`:    "limits.ci_wait_timeout",
		`{"limits":{"ci_wait_timeout":"-1m"}}`: "not a positive duration",
		`{"limits":{"max_repairs":"two"}}`:     "limits.max_repairs",
		`{"limits":{"max_repairs":0}}`:         "at least 1",
		`{"limits":{"lease_ttl":"0s"}}`:        "not a positive duration",
	} {
		if _, err := LoadLimits(writeConfig(t, body)); err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("%s: err = %v, want %q", body, err, want)
		}
	}
}

func TestEveryLimitFieldIsListed(t *testing.T) {
	// A field added to Limits without a LimitFields entry could not be set
	// or shown; setting every listed key must move every field.
	l := DefaultLimits()
	seen := map[string]bool{}
	for _, f := range LimitFields() {
		if seen[f.Key] {
			t.Fatalf("duplicate key %s", f.Key)
		}
		seen[f.Key] = true
		raw := []byte(`77`)
		if f.Duration {
			raw = []byte(`"77h"`)
		}
		if err := f.set(&l, raw); err != nil {
			t.Fatal(err)
		}
	}
	for _, f := range LimitFields() {
		switch v := f.Value(l).(type) {
		case int:
			if v != 77 {
				t.Fatalf("%s = %v", f.Key, v)
			}
		case time.Duration:
			if v != 77*time.Hour {
				t.Fatalf("%s = %v", f.Key, v)
			}
		}
	}
	if l.LeaseTTL != 77*time.Hour || l.MaxBatch != 77 || l.MaxLaunchFailures != 77 || l.MaxInfraRequeues != 77 ||
		l.ModelRetryWindow != 77*time.Hour || l.MaxRepairs != 77 || l.IdleTimeout != 77*time.Hour ||
		l.CIPollInterval != 77*time.Hour || l.CIWaitTimeout != 77*time.Hour || l.CIQueueTimeout != 77*time.Hour || l.MaxRebases != 77 ||
		l.ForgeRetryWindow != 77*time.Hour || l.PublishRetryWindow != 77*time.Hour {
		t.Fatalf("a Limits field has no LimitFields entry: %+v", l)
	}
}

// docs/runbook.md lists every key with its default, so the table cannot drift.
func TestRunbookListsEveryLimit(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "docs", "runbook.md"))
	if err != nil {
		t.Fatal(err)
	}
	doc := string(raw)
	def := DefaultLimits()
	for _, f := range LimitFields() {
		v := fmt.Sprint(f.Value(def))
		if d, ok := f.Value(def).(time.Duration); ok {
			v = FormatDuration(d)
		}
		row := fmt.Sprintf("| `%s` | `%s` |", f.Key, v)
		if !strings.Contains(doc, row) {
			t.Errorf("docs/runbook.md lacks the row %q", row)
		}
	}
}
