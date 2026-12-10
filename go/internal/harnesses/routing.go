package harnesses

import (
	"fmt"
	"os"
	"strings"
	"time"
)

// AgentEngine describes the resolved runtime/provider/model and timeout limits for a configured agent.
type AgentEngine struct {
	AgentID           string
	Name              string
	Runtime           string // "opencode" | "claude-code" | "antigravity" | "auto"
	Provider          string // "local" | "claude" | "codex" | "antigravity" | "frontier"
	Model             string
	Models            map[string]string
	FallbackModel     string
	IdleMinutes       *int
	MaxRuntimeMinutes *int
}

// ResolveWorkerTimeouts returns idle and max-runtime durations from AgentEngine settings,
// defaulting to 15m idle / 60m max when unset and honoring 0 as unlimited.
func ResolveWorkerTimeouts(eng AgentEngine) (idle, maxRuntime time.Duration) {
	idle = 15 * time.Minute
	if eng.IdleMinutes != nil {
		if *eng.IdleMinutes <= 0 {
			idle = 0
		} else {
			idle = time.Duration(*eng.IdleMinutes) * time.Minute
		}
	}
	maxRuntime = 60 * time.Minute
	if eng.MaxRuntimeMinutes != nil {
		if *eng.MaxRuntimeMinutes <= 0 {
			maxRuntime = 0
		} else {
			maxRuntime = time.Duration(*eng.MaxRuntimeMinutes) * time.Minute
		}
	}
	return idle, maxRuntime
}

// ResolveRuntime maps an AgentEngine (including "auto"/"frontier") to a concrete
// container runtime ("opencode" | "claude-code" | "antigravity"), provider, and model.
func ResolveRuntime(eng AgentEngine, defaultLocalModel string, hasBroker bool) (runtime, provider, model string) {
	rt := strings.TrimSpace(eng.Runtime)
	prov := strings.TrimSpace(eng.Provider)
	mdl := strings.TrimSpace(eng.Model)

	if rt == "" || rt == "auto" || prov == "frontier" {
		if hasBroker {
			if m := strings.TrimSpace(eng.Models["claude"]); m != "" {
				return "claude-code", "claude", m
			}
			if m := strings.TrimSpace(eng.Models["codex"]); m != "" {
				return "opencode", "codex", m
			}
		}
		// Fallback to local model when frontier broker is unavailable.
		fb := strings.TrimSpace(eng.FallbackModel)
		if fb == "" {
			fb = defaultLocalModel
		}
		if fb == "" {
			fb = "deep"
		}
		return "opencode", "local", fb
	}

	if mdl == "" {
		if prov == "local" || prov == "" {
			mdl = defaultLocalModel
		}
	}
	return rt, prov, mdl
}

// BuildRuntimeCommand returns the container command argv for the resolved runtime.
func BuildRuntimeCommand(runtime, model, prompt string) []string {
	switch runtime {
	case "claude-code", "claude":
		args := []string{"claude", "--permission-mode", "bypassPermissions", "--output-format", "stream-json", "--verbose", "-p", prompt}
		if model != "" {
			args = append(args, "--model", model)
		}
		return args
	case "antigravity":
		args := []string{"agy", "--dangerously-skip-permissions", "--print-timeout", "0s", "--output-format", "stream-json", "-p", prompt}
		if strings.HasPrefix(model, "Gemini ") || strings.HasPrefix(model, "Claude ") {
			args = append(args, "--model", model)
		}
		return args
	default:
		// OpenCode speaks native ACP over stdio.
		return []string{"opencode", "acp"}
	}
}

// BuildWorkerDockerArgs builds hardened docker run args for any agent runtime.
// The container is not started with --rm: callers remove it themselves after
// reading its exit state, so an OOM kill of the agent (PID 1) stays visible to
// docker inspect instead of vanishing with the container.
func BuildWorkerDockerArgs(spec RunSpec, interactive bool) []string {
	image := spec.Image
	if image == "" {
		image = "fleet-worker:latest"
	}
	args := []string{"run"}
	if interactive {
		args = append(args, "-i")
	}
	args = append(args,
		"--name", spec.WorkerName,
		"--add-host=host.docker.internal:host-gateway",
		"--user", fmt.Sprintf("%d:%d", os.Getuid(), os.Getgid()),
		"--cap-drop=ALL",
		"--security-opt=no-new-privileges",
		"--memory="+WorkerMemoryLimit,
		"--cpus=2",
		"--pids-limit=512",
		"--workdir", "/workspace",
		"--env", "HOME=/tmp",
		"--mount", fmt.Sprintf("type=bind,src=%s,dst=/workspace", spec.WorkspaceDir),
	)
	if spec.BrokerURL != "" {
		args = append(args, "--env", "VAPULA_BROKER_URL="+spec.BrokerURL)
	}
	if spec.BrokerToken != "" {
		args = append(args, "--env", "VAPULA_BROKER_TOKEN="+spec.BrokerToken)
	}
	if spec.Runtime == "opencode" || spec.Runtime == "" {
		args = append(args,
			"-e", "OPENCODE_CONFIG_CONTENT",
			"--env", "OPENCODE_DISABLE_PROJECT_CONFIG=1",
			"--env", "OPENCODE_DISABLE_DEFAULT_PLUGINS=1",
			"--env", "OPENCODE_DISABLE_AUTOUPDATE=1",
		)
	}
	if spec.Runtime == "claude-code" || spec.Runtime == "claude" {
		args = append(args, "-e", "ANTHROPIC_BASE_URL", "-e", "ANTHROPIC_AUTH_TOKEN")
	}
	if spec.Runtime == "antigravity" {
		if authSrc := spec.Env["VAPULA_AGY_AUTH_DIR"]; authSrc != "" {
			args = append(args, "--mount", fmt.Sprintf("type=bind,src=%s,dst=/tmp/.gemini", authSrc))
		}
	}
	for k, v := range spec.Env {
		if k != "" && k != "VAPULA_AGY_AUTH_DIR" && !strings.Contains(k, "=") {
			args = append(args, "--env", k+"="+v)
		}
	}
	args = append(args, image)
	args = append(args, BuildRuntimeCommand(spec.Runtime, spec.Model, spec.Prompt)...)
	return args
}
