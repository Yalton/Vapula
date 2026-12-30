package intake

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// bd ready stops at 100 rows unless told otherwise; a marked bead sorted past
// them is still the fleet's (vap-t60hc).
func TestAMarkedBeadPastBDsFirstHundredIsTaken(t *testing.T) {
	rows := make([]string, 101)
	for i := range rows {
		rows[i] = fmt.Sprintf(`{"id":"r-%d","title":"t","status":"open"}`, i+1)
	}
	rows[100] = `{"id":"r-101","title":"Marked","status":"open","labels":["fleet"]}`
	dir := t.TempDir()
	write := func(name, text string, mode os.FileMode) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(text), mode); err != nil {
			t.Fatal(err)
		}
	}
	write("first.json", "["+strings.Join(rows[:100], ",")+"]", 0o644)
	write("all.json", "["+strings.Join(rows, ",")+"]", 0o644)
	write("bd", `#!/bin/sh
case "$*" in
  "ready --json") cat first.json ;;
  "ready --json --limit 0") cat all.json ;;
  *) exit 1 ;;
esac
`, 0o755)
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()

	w := Watcher{Beads: adapters.CLIBeadsClient{Bin: filepath.Join(dir, "bd")}, Store: st, Now: time.Now}
	rep := w.PollOnce(context.Background(), []EnrolledRepo{{Repo: "o/r", Database: dir, MarkedOnly: true, DefaultAgent: "local"}})
	if rep.Enqueued != 1 || len(rep.RepoErrors) != 0 {
		t.Fatalf("enqueued %d (errors %v), want the one marked bead", rep.Enqueued, rep.RepoErrors)
	}
}
