package runner

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
)

// BindMount describes an additional host-to-container bind mount.
type BindMount struct {
	Source   string
	Target   string
	ReadOnly bool
}

// ExecSpec describes one hardened container invocation.
type ExecSpec struct {
	RunID        string
	WorkspaceDir string
	Repo         string
	Config       RunConfig
	Command      []string
	ReadOnlyWork bool
	ExtraMounts  []BindMount
}

// ExecResult reports the outcome of one container run.
type ExecResult struct {
	ExitCode  int    `json:"exit_code"`
	Outcome   string `json:"outcome"` // "exited" | "cancelled" | "timeout" | "infra_error"
	ErrorText string `json:"error,omitempty"`
}

// Executor runs commands in hardened containers without host sudo chown.
type Executor interface {
	Execute(ctx context.Context, spec ExecSpec, stdout, stderr io.Writer) ExecResult
}

// DockerExecutor implements Executor using the local docker CLI with non-root UID mapping.
type DockerExecutor struct {
	DockerBin string
}

// BuildDockerArgs constructs hardened docker run arguments for spec.
func BuildDockerArgs(spec ExecSpec) ([]string, error) {
	if len(spec.Command) == 0 {
		return nil, errors.New("command must not be empty")
	}
	uid := os.Getuid()
	gid := os.Getgid()
	mountOpt := fmt.Sprintf("type=bind,src=%s,dst=/workspace", spec.WorkspaceDir)
	if spec.ReadOnlyWork {
		mountOpt += ",readonly"
	}
	args := []string{
		"run", "--rm",
		"--name", "vapula-run-" + spec.RunID,
		"--user", fmt.Sprintf("%d:%d", uid, gid),
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--network", spec.Config.Network,
		"--workdir", "/workspace",
		"--mount", mountOpt,
	}
	for name, dst := range spec.Config.Caches {
		vol, err := CacheVolumeName(spec.Repo, name)
		if err != nil {
			return nil, err
		}
		args = append(args, "--mount", fmt.Sprintf("type=volume,src=%s,dst=%s", vol, dst))
	}
	for _, m := range spec.ExtraMounts {
		if m.Source == "" || m.Target == "" {
			continue
		}
		opt := fmt.Sprintf("type=bind,src=%s,dst=%s", m.Source, m.Target)
		if m.ReadOnly {
			opt += ",readonly"
		}
		args = append(args, "--mount", opt)
	}
	defaults := map[string]string{
		"HOME":                    "/tmp",
		"XDG_CACHE_HOME":          "/tmp/.cache",
		"XDG_CONFIG_HOME":         "/tmp/.config",
		"TMPDIR":                  "/tmp",
		"PYTHONDONTWRITEBYTECODE": "1",
	}
	for k, v := range defaults {
		if _, set := spec.Config.Env[k]; !set {
			args = append(args, "--env", k+"="+v)
		}
	}
	for k, v := range spec.Config.Env {
		if strings.Contains(k, "=") || k == "" {
			continue
		}
		args = append(args, "--env", k+"="+v)
	}
	args = append(args, spec.Config.Image)
	args = append(args, spec.Command...)
	return args, nil
}

// Execute runs the hardened container and translates context cancellation/timeout cleanly.
func (d DockerExecutor) Execute(ctx context.Context, spec ExecSpec, stdout, stderr io.Writer) ExecResult {
	bin := d.DockerBin
	if bin == "" {
		bin = "docker"
	}
	if len(spec.Config.Fixtures) > 0 {
		netName, cleanup, err := startFixtures(ctx, bin, spec)
		if err != nil {
			return ExecResult{ExitCode: 69, Outcome: "infra_error", ErrorText: err.Error()}
		}
		defer cleanup()
		spec.Config.Network = netName
	}
	args, err := BuildDockerArgs(spec)
	if err != nil {
		return ExecResult{ExitCode: 69, Outcome: "infra_error", ErrorText: err.Error()}
	}
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Stdout = stdout
	cmd.Stderr = stderr
	err = cmd.Run()
	if ctx.Err() != nil {
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			return ExecResult{ExitCode: 124, Outcome: "timeout", ErrorText: "run timed out"}
		}
		return ExecResult{ExitCode: 143, Outcome: "cancelled", ErrorText: "run cancelled"}
	}
	if err == nil {
		return ExecResult{ExitCode: 0, Outcome: "exited"}
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		return ExecResult{ExitCode: exitErr.ExitCode(), Outcome: "exited"}
	}
	return ExecResult{ExitCode: 69, Outcome: "infra_error", ErrorText: err.Error()}
}
