package harnesses

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"time"
)

// DockerCLIBackend runs a containerized coding-agent CLI (OpenCode, Claude, Antigravity)
// with non-root UID mapping, dropped Linux capabilities, and broker-only credentials.
type DockerCLIBackend struct {
	DockerBin string
}

// BuildHarnessDockerArgs builds hardened docker run arguments for spec.
func BuildHarnessDockerArgs(spec RunSpec) []string {
	image := spec.Image
	if image == "" {
		image = "fleet-worker:latest"
	}
	args := []string{
		"run", "--rm",
		"--name", spec.WorkerName,
		"--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--workdir", "/workspace",
		"--mount", fmt.Sprintf("type=bind,src=%s,dst=/workspace", spec.WorkspaceDir),
	}
	if spec.BrokerURL != "" {
		args = append(args, "--env", "VAPULA_BROKER_URL="+spec.BrokerURL)
	}
	if spec.BrokerToken != "" {
		args = append(args, "--env", "VAPULA_BROKER_TOKEN="+spec.BrokerToken)
	}
	for k, v := range spec.Env {
		if k != "" && !strings.Contains(k, "=") {
			args = append(args, "--env", k+"="+v)
		}
	}
	args = append(args, image)
	switch spec.Runtime {
	case "antigravity":
		args = append(args, "agy", "--print-timeout", "0s", "-p", spec.Prompt)
	case "claude":
		args = append(args, "claude", "-p", spec.Prompt)
	default:
		args = append(args, "opencode", "run", spec.Prompt)
	}
	return args
}

// RunCLI executes the containerized agent CLI, streaming output lines to onEvent
// so every emitted log line resets the idle-activity timer.
func (b DockerCLIBackend) RunCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (string, error) {
	bin := b.DockerBin
	if bin == "" {
		bin = "docker"
	}
	cmd := exec.CommandContext(ctx, bin, BuildHarnessDockerArgs(spec)...)
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return "", fmt.Errorf("%w: stdout pipe: %v", ErrStartupEnv, err)
	}
	cmd.Stderr = cmd.Stdout
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("%w: docker start: %v", ErrStartupEnv, err)
	}

	var lastLine string
	sc := bufio.NewScanner(stdout)
	sc.Buffer(make([]byte, 0, 64*1024), 512*1024)
	seq := 0
	for sc.Scan() {
		line := sc.Text()
		lastLine = line
		seq++
		if onEvent != nil {
			onEvent(Event{
				ID:        fmt.Sprintf("log-%d", seq),
				Kind:      "log",
				Text:      line,
				Timestamp: time.Now(),
			})
		}
	}
	if err := cmd.Wait(); err != nil {
		return lastLine, err
	}
	return lastLine, nil
}
