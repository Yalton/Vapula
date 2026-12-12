package adapters

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

// ListAll lists open beads without a limit, then the closed ones, so a
// project view can count an epic's finished children (vap-ca3i).
func TestCLIBeadsListAllAddsClosedBeads(t *testing.T) {
	dir := t.TempDir()
	bd := filepath.Join(dir, "bd")
	script := "#!/bin/sh\ncase \"$*\" in\n" +
		"'list --json --limit 0') echo '[{\"id\":\"e-1\",\"status\":\"open\"}]';;\n" +
		"'list --json --status closed --limit 0') echo '[{\"id\":\"e-1.1\",\"status\":\"closed\"}]';;\n" +
		"*) exit 2;;\nesac\n"
	if err := os.WriteFile(bd, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	beads, err := CLIBeadsClient{Bin: bd}.ListAll(context.Background(), dir)
	if err != nil || len(beads) != 2 || beads[0].ID != "e-1" || beads[1].Status != "closed" {
		t.Fatalf("ListAll = %+v, %v", beads, err)
	}
}
