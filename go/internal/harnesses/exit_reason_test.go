package harnesses

import (
	"errors"
	"io"
	"strings"
	"testing"
)

func TestExitCodeReason(t *testing.T) {
	cases := map[string]string{
		"status=exited exit=137 oom=false err= finished=x": "SIGKILL",
		"status=exited exit=143 oom=false err= finished=x": "SIGTERM",
		"status=exited exit=0 oom=false err= finished=x":   "exited normally",
		"status=running exit=0 oom=false err= finished=x":  "still running",
	}
	for state, want := range cases {
		if got := exitCodeReason(state); !strings.Contains(got, want) {
			t.Errorf("exitCodeReason(%q) = %q, want it to mention %q", state, got, want)
		}
	}
}

// A container that cannot be inspected still gets a recorded reason.
func TestUninspectableContainerIsStillExplained(t *testing.T) {
	err := workerExitError(withClientExit(io.EOF, errors.New("exit status 125")), "false", "fleet-worker-gone", "")
	msg := err.Error()
	if !strings.Contains(msg, "container state unavailable") || !strings.Contains(msg, "docker client: exit status 125") {
		t.Fatalf("diagnostics = %q, want the inspect failure and the docker client exit", msg)
	}
}
