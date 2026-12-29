package server

import "testing"

// vap-hkuw: the agent rail names an agent's engine the way the Python
// controller did: runtime, provider, then model.
func TestAnEngineIsSummarisedAsRuntimeProviderAndModel(t *testing.T) {
	for _, c := range []struct {
		engine EngineSettings
		want   string
	}{
		{EngineSettings{Runtime: "opencode", Provider: "local", Model: "test-local-model"}, "OpenCode · local · test-local-model"},
		{EngineSettings{Runtime: "claude-code", Provider: "claude", Model: "opus"}, "Claude Code · claude · opus"},
		{EngineSettings{Runtime: "opencode", Provider: "codex"}, "OpenCode · codex"},
		{EngineSettings{Runtime: "antigravity", Provider: "antigravity", Model: "gemini-3.8-flash-medium"},
			"Gemini (Google Antigravity) · gemini-3.8-flash-medium"},
		{EngineSettings{Runtime: "auto", Provider: "frontier", Models: map[string]string{"codex": "gpt", "claude": "opus"},
			FallbackModel: "deep"}, "Auto · frontier · opus / gpt / local deep"},
	} {
		if got := engineSummary(c.engine); got != c.want {
			t.Errorf("engineSummary(%+v) = %q, want %q", c.engine, got, c.want)
		}
	}
}
