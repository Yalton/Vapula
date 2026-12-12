package adapters

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

// Get reads one bead whatever its status; bd show --json prints a list.
func TestCLIBeadsGetReadsAClosedBead(t *testing.T) {
	dir := t.TempDir()
	bd := filepath.Join(dir, "bd")
	script := "#!/bin/sh\n[ \"$1 $2 $3\" = \"show mac-0s2 --json\" ] || exit 2\n" +
		"echo '[{\"id\":\"mac-0s2\",\"title\":\"Bootstrap\",\"status\":\"closed\",\"assignee\":\"DaltonBailey\"}]'\n"
	if err := os.WriteFile(bd, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	b, err := CLIBeadsClient{Bin: bd}.Get(context.Background(), dir, "mac-0s2")
	if err != nil || b.ID != "mac-0s2" || b.Status != "closed" {
		t.Fatalf("Get = %+v, %v", b, err)
	}
	if _, err := (CLIBeadsClient{Bin: bd}).Get(context.Background(), dir, "other"); err == nil {
		t.Fatal("Get of a bead bd cannot show returned no error")
	}
}
