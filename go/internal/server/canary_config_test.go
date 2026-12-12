package server

import (
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/maintenance"
)

// bd is run in a beads workspace, not given a database name: the canary's
// "ail" alone made every bd call fail with "no beads database found"
// (vap-yk2y.10). CanaryConfig turns each name into the stub naming it.
func TestCanaryDatabasesAreTheirBeadsWorkspaces(t *testing.T) {
	root := t.TempDir()
	stub := func(name, db string) string {
		dir := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Join(dir, ".beads"), 0o700); err != nil {
			t.Fatal(err)
		}
		meta := `{"backend":"dolt","dolt_mode":"server","dolt_database":"` + db + `"}`
		if err := os.WriteFile(filepath.Join(dir, ".beads", "metadata.json"), []byte(meta), 0o600); err != nil {
			t.Fatal(err)
		}
		return dir
	}
	lab, vap := stub("server-ail", "ail"), stub("server-vap", "vap")
	s := &Server{coordBeadsRoot: root}
	s.vapulaCfg.Canary = maintenance.CanaryConfig{Repo: "agents/agent-integration-lab", Database: "ail", FaultDatabase: "vap"}
	got := s.CanaryConfig()
	if got.Database != lab || got.FaultDatabase != vap {
		t.Fatalf("CanaryConfig = %q, %q; want %q, %q", got.Database, got.FaultDatabase, lab, vap)
	}
	s.vapulaCfg.Canary.Database = lab // a directory is kept as it is
	if got := s.CanaryConfig(); got.Database != lab {
		t.Fatalf("a workspace path became %q", got.Database)
	}
}
