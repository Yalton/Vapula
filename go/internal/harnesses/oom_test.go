package harnesses

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

// eofOnCancelCLI behaves like the ACP backend when its container is killed:
// it blocks until the context ends, then reports the stream's bare EOF.
type eofOnCancelCLI struct{}

func (eofOnCancelCLI) RunCLI(ctx context.Context, _ RunSpec, _ func(Event)) (string, error) {
	<-ctx.Done()
	return "", fmt.Errorf("%w (container: status=running exit=0 oom=false err=)", io.EOF)
}

func TestMaxRuntimeStopIsReportedAsTheLimitNotEOF(t *testing.T) {
	res := (ClaudeDriver{Backend: eofOnCancelCLI{}}).Run(context.Background(), RunSpec{MaxRuntime: 30 * time.Millisecond}, nil)
	if res.Outcome != OutcomeMaxRuntime {
		t.Fatalf("outcome = %q, want max_runtime", res.Outcome)
	}
	if !strings.HasPrefix(res.ErrorDetail, "worker was stopped at the 30ms max runtime limit") {
		t.Fatalf("detail must lead with the limit, got %q", res.ErrorDetail)
	}
}

func TestIdleStopIsReportedAsTheLimitNotEOF(t *testing.T) {
	res := (ClaudeDriver{Backend: eofOnCancelCLI{}}).Run(context.Background(), RunSpec{IdleTimeout: 30 * time.Millisecond}, nil)
	if res.Outcome != OutcomeIdleTimeout || !strings.HasPrefix(res.ErrorDetail, "worker was stopped after 30ms with no activity") {
		t.Fatalf("got outcome=%q detail=%q", res.Outcome, res.ErrorDetail)
	}
}

func TestOOMErrorBecomesOOMOutcome(t *testing.T) {
	err := fmt.Errorf("%w: killed", ErrWorkerOOM)
	res := (ClaudeDriver{Backend: fakeCLI{err: err}}).Run(context.Background(), RunSpec{}, nil)
	if res.Outcome != OutcomeOOM {
		t.Fatalf("outcome = %q, want oom", res.Outcome)
	}
}

func TestParseOOMKills(t *testing.T) {
	events := "low 0\nhigh 0\nmax 12\noom 3\noom_kill 2\noom_group_kill 0\n"
	if n := parseOOMKills(events); n != 2 {
		t.Fatalf("parseOOMKills = %d, want 2", n)
	}
	if n := parseOOMKills(""); n != 0 {
		t.Fatalf("parseOOMKills(empty) = %d, want 0", n)
	}
}

// TestDockerOOMKillIsDetected runs real memory-limited containers whose
// process is OOM-killed, the two ways a worker dies: the agent itself as
// PID 1 (container exits) and a child process while the container keeps
// running. Both must come back as ErrWorkerOOM, not a bare EOF.
func TestDockerOOMKillIsDetected(t *testing.T) {
	image := os.Getenv("VAPULA_TEST_DOCKER_IMAGE")
	if image == "" {
		image = "alpine:3.22"
	}
	if _, err := exec.LookPath("docker"); err != nil {
		t.Skip("docker not installed")
	}
	if err := exec.Command("docker", "image", "inspect", image).Run(); err != nil {
		t.Skipf("image %s not present locally", image)
	}
	cases := map[string][]string{
		"pid1":  {"tail", "/dev/zero"},
		"child": {"sh", "-c", "tail /dev/zero; sleep 60"},
	}
	for name, cmdline := range cases {
		t.Run(name, func(t *testing.T) {
			worker := fmt.Sprintf("vapula-worker-oomtest-%s-%d", name, time.Now().UnixNano())
			defer forceRemoveContainer("docker", worker)
			args := append([]string{"run", "-d", "--name", worker, "--memory=64m", "--memory-swap=64m", "--entrypoint", ""}, image)
			if out, err := exec.Command("docker", append(args, cmdline...)...).CombinedOutput(); err != nil {
				t.Fatalf("docker run: %v %s", err, out)
			}
			// Wait for the kernel to OOM-kill the process.
			deadline := time.Now().Add(30 * time.Second)
			for time.Now().Before(deadline) {
				_, oom := collectContainerDiagnostics("docker", worker, "")
				if oom {
					break
				}
				time.Sleep(300 * time.Millisecond)
			}
			err := workerExitError(io.EOF, "docker", worker, "")
			if !errors.Is(err, ErrWorkerOOM) {
				t.Fatalf("error = %v, want ErrWorkerOOM", err)
			}
			if res := failedRunResult(err); res.Outcome != OutcomeOOM {
				t.Fatalf("outcome = %q, want oom", res.Outcome)
			}
		})
	}
}
