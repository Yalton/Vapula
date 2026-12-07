package runner

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"time"
)

// BuildFixtureDockerArgs constructs hardened detached docker run arguments for a
// sibling fixture container attached to an isolated --internal bridge network.
func BuildFixtureDockerArgs(runID, netName, workspaceDir string, fix FixtureSpec) []string {
	uid := os.Getuid()
	gid := os.Getgid()
	args := []string{
		"run", "--detach", "--rm",
		"--name", fixtureContainerName(runID, fix.Alias),
		"--user", fmt.Sprintf("%d:%d", uid, gid),
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--memory=1g",
		"--cpus=1",
		"--pids-limit=256",
		"--network", netName,
		"--network-alias", fix.Alias,
	}
	if fix.MountWork && workspaceDir != "" {
		args = append(args, "--workdir", "/workspace", "--mount", fmt.Sprintf("type=bind,src=%s,dst=/workspace,readonly", workspaceDir))
	}
	for k, v := range fix.Env {
		if k != "" && !strings.Contains(k, "=") {
			args = append(args, "--env", k+"="+v)
		}
	}
	args = append(args, fix.Image)
	args = append(args, fix.Command...)
	return args
}

func fixtureContainerName(runID, alias string) string {
	return "vapula-fix-" + runID + "-" + alias
}

func fixtureNetworkName(runID string) string {
	return "vapula-net-" + runID
}

// startFixtures creates a private --internal Docker network, launches every declared
// fixture container on it, waits for readiness, and returns a cleanup function.
func startFixtures(ctx context.Context, bin string, spec ExecSpec) (string, func(), error) {
	netName := fixtureNetworkName(spec.RunID)
	createOut, err := exec.CommandContext(ctx, bin, "network", "create", "--driver", "bridge", "--internal", netName).CombinedOutput()
	if err != nil {
		return "", func() {}, fmt.Errorf("create internal fixture network %s: %w: %s", netName, err, strings.TrimSpace(string(createOut)))
	}

	var started []string
	cleanup := func() {
		cleanCtx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		for _, cname := range started {
			_ = exec.CommandContext(cleanCtx, bin, "rm", "-f", cname).Run()
		}
		_ = exec.CommandContext(cleanCtx, bin, "network", "rm", netName).Run()
	}

	for _, fix := range spec.Config.Fixtures {
		args := BuildFixtureDockerArgs(spec.RunID, netName, spec.WorkspaceDir, fix)
		out, err := exec.CommandContext(ctx, bin, args...).CombinedOutput()
		if err != nil {
			cleanup()
			return "", func() {}, fmt.Errorf("start fixture %s: %w: %s", fix.Alias, err, strings.TrimSpace(string(out)))
		}
		cname := fixtureContainerName(spec.RunID, fix.Alias)
		started = append(started, cname)
		if len(fix.ReadyCommand) > 0 {
			if err := waitFixtureReady(ctx, bin, cname, fix.ReadyCommand); err != nil {
				cleanup()
				return "", func() {}, fmt.Errorf("fixture %s not ready: %w", fix.Alias, err)
			}
		}
	}
	return netName, cleanup, nil
}

func waitFixtureReady(ctx context.Context, bin, containerName string, readyCmd []string) error {
	deadline := time.Now().Add(30 * time.Second)
	for {
		args := append([]string{"exec", containerName}, readyCmd...)
		if err := exec.CommandContext(ctx, bin, args...).Run(); err == nil {
			return nil
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("ready_command timed out after 30s")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(500 * time.Millisecond):
		}
	}
}
