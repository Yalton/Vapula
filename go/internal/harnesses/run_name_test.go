package harnesses

import (
	"os"
	"path/filepath"
	"testing"
)

// A later run (RunName, e.g. a CI repair round) keeps its files apart from the
// first run's: with the first run's turns started, the named run has started
// none, so it launches with its own prompt; once its own turn has started, a
// second Run with the same name finds it and follows it (vap-ygek.3).
func TestANamedRunHasItsOwnTurnsInTheControlDirectory(t *testing.T) {
	dir := t.TempDir()
	for _, name := range []string{"turn-0", "turn-1", "agent"} {
		_ = os.WriteFile(filepath.Join(dir, name+".pid"), []byte("1\n"), 0o644)
	}
	if !agentRunExists(dir, "", 0) || !agentRunExists(dir, "", 1) {
		t.Fatal("the first run's turns are not found")
	}
	if agentRunExists(dir, "ci1", 0) {
		t.Fatal("round ci1 counts the first run's turn-0 as its own")
	}
	if got := turnName("ci1", 0); got != "ci1-turn-0" {
		t.Fatalf("turnName = %q", got)
	}
	_ = os.WriteFile(filepath.Join(dir, "ci1-turn-0.pid"), []byte("2\n"), 0o644)
	if !agentRunExists(dir, "ci1", 0) || agentRunExists(dir, "ci2", 0) {
		t.Fatal("a named run's turn is not found under its own name only")
	}
}
