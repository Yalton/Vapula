package harnesses

import (
	"strings"
	"time"
)

// AgentEngine describes the resolved runtime/provider/model and timeout limits for a configured agent.
type AgentEngine struct {
	AgentID       string
	Name          string
	Runtime       string // "opencode" | "claude-code" | "antigravity" | "auto"
	Provider      string // "local" | "claude" | "codex" | "antigravity" | "frontier"
	Model         string
	Models        map[string]string
	FallbackModel string
	IdleMinutes   *int
}

// DefaultIdleMinutes is how long a worker may go without any activity (no
// message, no tool call) before it is stopped. There is no wall-clock limit.
const DefaultIdleMinutes = 30

// ResolveIdleTimeout returns the idle timeout from AgentEngine settings,
// defaulting to DefaultIdleMinutes when unset and honoring 0 as unlimited.
func ResolveIdleTimeout(eng AgentEngine) time.Duration {
	if eng.IdleMinutes == nil {
		return DefaultIdleMinutes * time.Minute
	}
	if *eng.IdleMinutes <= 0 {
		return 0
	}
	return time.Duration(*eng.IdleMinutes) * time.Minute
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
