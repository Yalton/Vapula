package main

import (
	"os"
	"strings"
	"testing"
)

func TestVapuladPackageBuilds(t *testing.T) {
	// Smoke test ensuring cmd/vapulad compiles and links against internal/config.
}

// TestServiceStopSignalsOnlyVapulad guards the unit's KillMode: jobs outlive
// vapulad, so stopping the service must not SIGTERM the docker exec and git
// clients it runs (a docker exec client exits 0 on SIGTERM, which vapulad
// would read as a passing test run).
func TestServiceStopSignalsOnlyVapulad(t *testing.T) {
	unit, err := os.ReadFile("../../../controller/systemd/vapula.service")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(unit), "\nKillMode=mixed\n") {
		t.Fatalf("vapula.service must set KillMode=mixed")
	}
}
