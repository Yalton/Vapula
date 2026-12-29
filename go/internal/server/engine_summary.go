package server

import (
	"slices"
	"sort"
	"strings"
)

// runtimeLabels are the display names engineSummary gives each runtime.
var runtimeLabels = map[string]string{"opencode": "OpenCode", "claude-code": "Claude Code",
	"antigravity": "Gemini (Google Antigravity)", "auto": "Auto", "cli": "CLI"}

// autoProviders is the order an auto engine's per-provider models are listed in.
var autoProviders = []string{"claude", "codex", "antigravity"}

// engineSummary is the short label the agent rail shows for an engine, such as
// "OpenCode · local · example-model"; an auto engine lists its per-provider
// models, then its local fallback.
func engineSummary(e EngineSettings) string {
	runtime := runtimeLabels[e.Runtime]
	if runtime == "" {
		runtime = e.Runtime
	}
	model := e.Model
	if e.Runtime == "auto" {
		var shown []string
		for _, p := range autoProviders {
			if m := e.Models[p]; m != "" {
				shown = append(shown, m)
			}
		}
		var others []string
		for p, m := range e.Models {
			if m != "" && !slices.Contains(autoProviders, p) {
				others = append(others, m)
			}
		}
		sort.Strings(others)
		shown = append(shown, others...)
		if e.FallbackModel != "" {
			shown = append(shown, "local "+e.FallbackModel)
		}
		model = strings.Join(shown, " / ")
	}
	parts := []string{runtime}
	for _, part := range []string{e.Provider, model} {
		// "Gemini (Google Antigravity) · antigravity" would name it twice.
		if part != "" && !(part == e.Provider && part == e.Runtime && part == "antigravity") {
			parts = append(parts, part)
		}
	}
	return strings.Join(parts, " · ")
}
