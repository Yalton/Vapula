package main

import (
	"io"
	"os"
	"path/filepath"
	"testing"
)

// vapulad exits at start on a mistake in limits, so the deploy check must
// refuse it too.
func TestConfigCheckRefusesWhatVapuladWouldNotStartOn(t *testing.T) {
	for body, want := range map[string]int{
		`{}`:                             0,
		`{"limits": {"no_such_key": 1}}`: 1,
	} {
		path := filepath.Join(t.TempDir(), "config.json")
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		if got := configCommand([]string{"check", path}, io.Discard, io.Discard); got != want {
			t.Fatalf("%s: exit %d, want %d", body, got, want)
		}
	}
}
