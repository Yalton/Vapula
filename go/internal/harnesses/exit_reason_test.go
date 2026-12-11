package harnesses

import (
	"errors"
	"io"
	"strings"
	"testing"
)

func TestExecExitReason(t *testing.T) {
	cases := map[int]string{137: "SIGKILL", 143: "SIGTERM", 139: "segmentation", 0: "exited normally", 127: "could not be started", 3: "status 3"}
	for code, want := range cases {
		if got := execExitReason(code); !strings.Contains(got, want) {
			t.Errorf("execExitReason(%d) = %q, want it to mention %q", code, got, want)
		}
	}
}

// A worker whose container cannot be inspected still gets a recorded reason.
func TestUninspectableContainerIsStillExplained(t *testing.T) {
	err := workerExitError(io.EOF, errors.New("exit status 125"), "false", "fleet-worker-gone", "", 0)
	msg := err.Error()
	if !strings.Contains(msg, "container state unavailable") || !strings.Contains(msg, "docker exec: exit status 125") {
		t.Fatalf("diagnostics = %q, want the inspect failure and the docker exec exit", msg)
	}
}

// A stream that ends while the exec client is still running says so.
func TestStreamEndWithLiveClientIsExplained(t *testing.T) {
	msg := workerExitError(io.EOF, nil, "false", "fleet-worker-gone", "", 0).Error()
	if !strings.Contains(msg, "still running") {
		t.Fatalf("diagnostics = %q", msg)
	}
}
