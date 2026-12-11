package harnesses

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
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

func dockerTestImage(t *testing.T) string {
	t.Helper()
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
	return image
}

// startTestWorker starts a real worker container with a small memory cap.
func startTestWorker(t *testing.T, image string) string {
	t.Helper()
	name := fmt.Sprintf("fleet-worker-test-%d", time.Now().UnixNano())
	args := WorkerContainerArgs(RunSpec{WorkerName: name, Image: image, WorkspaceDir: t.TempDir(), Runtime: "cli"})
	for i, a := range args {
		if a == "--memory="+WorkerMemoryLimit {
			args[i] = "--memory=64m"
		}
	}
	args = append(args[:2], append([]string{"--memory-swap=64m"}, args[2:]...)...)
	if out, err := exec.Command("docker", args...).CombinedOutput(); err != nil {
		t.Fatalf("docker run: %v %s", err, out)
	}
	t.Cleanup(func() { RemoveWorkerContainer("docker", name) })
	return name
}

// TestDockerOOMKillIsDetected OOM-kills a process run with docker exec in a
// real memory-limited worker container, which keeps running: the kill must
// be reported as out of memory, not a bare EOF or exit 137.
func TestDockerOOMKillIsDetected(t *testing.T) {
	name := startTestWorker(t, dockerTestImage(t))
	before := oomKillCount("docker", name)
	res, err := RunInWorker(context.Background(), "docker", name, []string{"sh", "-c", "tail /dev/zero"}, nil)
	if err != nil || !res.OOM || res.ExitCode != 137 {
		t.Fatalf("RunInWorker = %+v, %v; want OOM with exit 137", res, err)
	}
	werr := workerExitError(io.EOF, agentExit{code: 137, known: true}, "docker", name, "", before)
	if !errors.Is(werr, ErrWorkerOOM) || failedRunResult(werr).Outcome != OutcomeOOM {
		t.Fatalf("error = %v, want ErrWorkerOOM", werr)
	}
	// A later failure in the same container is not blamed on that OOM.
	if err := workerExitError(io.EOF, agentExit{code: 1, known: true}, "docker", name, "", oomKillCount("docker", name)); errors.Is(err, ErrWorkerOOM) {
		t.Fatalf("later failure reported as OOM: %v", err)
	}
}

// TestStoppedExecLeavesNothingRunning stops a command (and the child it
// started) on cancel: killing the docker exec client alone would leave both
// running inside the container.
func TestStoppedExecLeavesNothingRunning(t *testing.T) {
	name := startTestWorker(t, dockerTestImage(t))
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var events int
	_, err := RunInWorker(ctx, "docker", name, []string{"sh", "-c", "echo started; sleep 300 & sleep 301"}, func(Event) { events++ })
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("err = %v, want deadline exceeded", err)
	}
	out, _ := exec.Command("docker", "exec", name, "ps", "-o", "args").Output()
	if !strings.Contains(string(out), "sleep infinity") {
		t.Fatalf("ps did not list the container's processes, so the check proves nothing:\n%s", out)
	}
	if strings.Contains(string(out), "sleep 30") {
		t.Fatalf("processes left running after cancel:\n%s", out)
	}
	if events == 0 {
		t.Fatalf("no verify_output events were emitted")
	}
}

// TestReapLeavesOnlyInitAndIdle kills processes an agent left in their own
// session, which a process-group kill cannot reach.
func TestReapLeavesOnlyInitAndIdle(t *testing.T) {
	name := startTestWorker(t, dockerTestImage(t))
	if out, err := exec.Command("docker", "exec", "-d", name, "sh", "-c", "setsid sleep 300 & sleep 301").CombinedOutput(); err != nil {
		t.Fatalf("docker exec: %v %s", err, out)
	}
	time.Sleep(500 * time.Millisecond)
	reapWorkerProcesses("docker", name)
	out, _ := exec.Command("docker", "exec", name, "ps", "-o", "args").Output()
	if !strings.Contains(string(out), "sleep infinity") {
		t.Fatalf("ps did not list the container's processes:\n%s", out)
	}
	if strings.Contains(string(out), "sleep 30") {
		t.Fatalf("processes left after reap:\n%s", out)
	}
}

// TestVerifyExitStatusComesFromTheContainer checks that RunInWorker reports
// the command's own exit status, recorded inside the container.
func TestVerifyExitStatusComesFromTheContainer(t *testing.T) {
	name := startTestWorker(t, dockerTestImage(t))
	for _, want := range []int{0, 3} {
		res, err := RunInWorker(context.Background(), "docker", name, []string{"sh", "-c", fmt.Sprintf("echo hi; exit %d", want)}, nil)
		if err != nil || res.ExitCode != want || !strings.Contains(res.Output, "hi") {
			t.Fatalf("RunInWorker = %+v, %v; want exit %d with output", res, err, want)
		}
	}
}

// TestVerifyClientStoppedBySIGTERMIsNotAPass reproduces a vapulad stop during
// a verify run: systemd's SIGTERM makes the docker exec client exit 0 while
// the command is still running. That must never count as a passing run.
func TestVerifyClientStoppedBySIGTERMIsNotAPass(t *testing.T) {
	dir := t.TempDir()
	fake := filepath.Join(dir, "docker")
	// The exec client "exits 0" at once; the container has no exit file.
	script := "#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = cat ] && exit 1; done\nexit 0\n"
	if err := os.WriteFile(fake, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	res, err := RunInWorker(context.Background(), fake, "fleet-worker-test", []string{"pytest"}, nil)
	if err == nil {
		t.Fatalf("RunInWorker = %+v, nil; a run with no recorded exit status must be an error", res)
	}
}
