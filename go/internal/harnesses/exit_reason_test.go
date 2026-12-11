package harnesses

import (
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
	err := workerExitError(io.EOF, agentExit{code: 3, known: true}, "false", "fleet-worker-gone", "", 0)
	msg := err.Error()
	if !strings.Contains(msg, "container state unavailable") || !strings.Contains(msg, "status 3") {
		t.Fatalf("diagnostics = %q, want the inspect failure and the agent's exit", msg)
	}
}

// A stream that ends with no exit code recorded says so.
func TestStreamEndWithoutExitCodeIsExplained(t *testing.T) {
	msg := workerExitError(io.EOF, agentExit{}, "false", "fleet-worker-gone", "", 0).Error()
	if !strings.Contains(msg, "no exit code") {
		t.Fatalf("diagnostics = %q", msg)
	}
}
