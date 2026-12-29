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
	// Order is the provider order an "auto"/"frontier" engine tries its
	// Models in (settings fleet.fallback_order); nil means
	// DefaultProviderOrder. "local" in it, or the end of it, is the local
	// fallback model.
	Order []string `json:",omitempty"`
}

// DefaultProviderOrder is the owner's order of 2026-12-13 (vap-vvgh):
// Claude, then Gemini (Antigravity), then Codex, then the local model.
var DefaultProviderOrder = []string{"claude", "antigravity", "codex", "local"}

// frontierRuntimes is the container runtime each frontier provider runs in,
// and whether it needs the credential broker.
var frontierRuntimes = map[string]struct {
	runtime string
	broker  bool
}{
	"claude":      {"claude-code", true},
	"codex":       {"opencode", true},
	"antigravity": {"antigravity", false},
}

// ResolveIdleTimeout returns how long a worker may go without any activity
// (no message, no tool call) before it is stopped: the agent's idle_minutes
// when set (0: never), otherwise def. There is no wall-clock limit.
func ResolveIdleTimeout(eng AgentEngine, def time.Duration) time.Duration {
	if eng.IdleMinutes == nil {
		return def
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
		order := eng.Order
		if len(order) == 0 {
			order = DefaultProviderOrder
		}
		for _, p := range order {
			p = strings.ToLower(strings.TrimSpace(p))
			if p == "local" {
				break
			}
			fr, known := frontierRuntimes[p]
			m := strings.TrimSpace(eng.Models[p])
			if !known || m == "" || (fr.broker && !hasBroker) {
				continue
			}
			return fr.runtime, p, m
		}
		// The local model when no frontier provider is left.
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
		// Credits stay off for this session whatever the home's settings say (agy_credits.go).
		args := []string{"agy", "--dangerously-skip-permissions", "--print-timeout", "0s", "--output-format", "stream-json",
			"--settings", AgyNoCreditsSettings, "-p", prompt}
		// A model id from `agy models` (gemini-4-neon-medium) or an older
		// display name ("Gemini 3 Pro"); anything else keeps agy's default.
		if strings.HasPrefix(model, "gemini-") || strings.HasPrefix(model, "Gemini ") || strings.HasPrefix(model, "Claude ") {
			args = append(args, "--model", model)
		}
		return args
	default:
		// OpenCode speaks native ACP over stdio.
		return []string{"opencode", "acp"}
	}
}
