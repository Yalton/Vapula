package harnesses

import (
	"reflect"
	"slices"
	"testing"
	"time"
)

func TestResolveRuntimeAllFiveAgents(t *testing.T) {
	// Forge (local)
	rt, prov, mdl := ResolveRuntime(AgentEngine{Runtime: "opencode", Provider: "local", Model: "inkling-2-mini"}, "deep", false)
	if rt != "opencode" || prov != "local" || mdl != "inkling-2-mini" {
		t.Fatalf("Forge mismatch: %q %q %q", rt, prov, mdl)
	}
	// Clio (claude-code)
	rt, prov, mdl = ResolveRuntime(AgentEngine{Runtime: "claude-code", Provider: "claude", Model: "opus"}, "deep", true)
	if rt != "claude-code" || prov != "claude" || mdl != "opus" {
		t.Fatalf("Clio mismatch: %q %q %q", rt, prov, mdl)
	}
	// Vector (codex)
	rt, prov, mdl = ResolveRuntime(AgentEngine{Runtime: "opencode", Provider: "codex", Model: "codex-default"}, "deep", true)
	if rt != "opencode" || prov != "codex" || mdl != "codex-default" {
		t.Fatalf("Vector mismatch: %q %q %q", rt, prov, mdl)
	}
	// Gem (antigravity)
	rt, prov, mdl = ResolveRuntime(AgentEngine{Runtime: "antigravity", Provider: "antigravity", Model: "gem-model"}, "deep", true)
	if rt != "antigravity" || prov != "antigravity" || mdl != "gem-model" {
		t.Fatalf("Gem mismatch: %q %q %q", rt, prov, mdl)
	}
	// Nova (auto/frontier with broker vs fallback)
	rt, prov, mdl = ResolveRuntime(AgentEngine{Runtime: "auto", Provider: "frontier", Models: map[string]string{"claude": "opus"}, FallbackModel: "local-fb"}, "deep", true)
	if rt != "claude-code" || prov != "claude" || mdl != "opus" {
		t.Fatalf("Nova broker mismatch: %q %q %q", rt, prov, mdl)
	}
	rt, prov, mdl = ResolveRuntime(AgentEngine{Runtime: "auto", Provider: "frontier", FallbackModel: "local-fb"}, "deep", false)
	if rt != "opencode" || prov != "local" || mdl != "local-fb" {
		t.Fatalf("Nova fallback mismatch: %q %q %q", rt, prov, mdl)
	}

	if got := BuildRuntimeCommand("claude-code", "opus", "fix"); !reflect.DeepEqual(got, []string{"claude", "--permission-mode", "bypassPermissions", "--output-format", "stream-json", "--verbose", "-p", "fix", "--model", "opus"}) {
		t.Fatalf("claude cmd mismatch: %#v", got)
	}
	if got := BuildRuntimeCommand("antigravity", "", "fix"); !reflect.DeepEqual(got, []string{"agy", "--dangerously-skip-permissions", "--print-timeout", "0s", "--output-format", "stream-json", "--settings", AgyNoCreditsSettings, "-p", "fix"}) {
		t.Fatalf("agy cmd mismatch: %#v", got)
	}
	// An id from `agy models` is passed on, as a review model or an agent's model is (vap-52rg).
	for _, m := range []string{"gemini-4-neon-medium", "gemini-3.8-flash-medium"} {
		if got := BuildRuntimeCommand("antigravity", m, "fix"); got[len(got)-2] != "--model" || got[len(got)-1] != m {
			t.Fatalf("agy cmd for %s: %#v", m, got)
		}
	}
	if got := BuildRuntimeCommand("antigravity", "not-gemini", "fix"); slices.Contains(got, "--model") {
		t.Fatalf("agy cmd passed an unknown model: %#v", got)
	}
	if got := BuildRuntimeCommand("opencode", "", "fix"); !reflect.DeepEqual(got, []string{"opencode", "acp"}) {
		t.Fatalf("opencode cmd mismatch: %#v", got)
	}
}

func TestResolveIdleTimeout(t *testing.T) {
	if idle := ResolveIdleTimeout(AgentEngine{}, 30*time.Minute); idle.Minutes() != 30 {
		t.Fatalf("default idle timeout = %v, want 30m", idle)
	}
	if idle := ResolveIdleTimeout(AgentEngine{}, 0); idle != 0 {
		t.Fatalf("default 0 = %v, want 0 (no idle stop)", idle)
	}
	zero, custom := 0, 45
	if idle := ResolveIdleTimeout(AgentEngine{IdleMinutes: &zero}, 30*time.Minute); idle != 0 {
		t.Fatalf("idle_minutes 0 = %v, want 0 (no idle stop)", idle)
	}
	if idle := ResolveIdleTimeout(AgentEngine{IdleMinutes: &custom}, 30*time.Minute); idle.Minutes() != 45 {
		t.Fatalf("idle_minutes 45 = %v, want 45m", idle)
	}
}

// An auto engine tries its models in the provider order: Claude, then
// Antigravity, then Codex by default, else the order it carries; then local
// (vap-vvgh).
func TestResolveRuntimeFollowsTheProviderOrder(t *testing.T) {
	all := map[string]string{"claude": "opus", "antigravity": "Gemini 3", "codex": "gpt-x"}
	for name, tc := range map[string]struct {
		models        map[string]string
		order         []string
		broker        bool
		runtime, prov string
	}{
		"claude first":              {all, nil, true, "claude-code", "claude"},
		"then antigravity":          {map[string]string{"antigravity": "Gemini 3", "codex": "gpt-x"}, nil, true, "antigravity", "antigravity"},
		"then codex":                {map[string]string{"codex": "gpt-x"}, nil, true, "opencode", "codex"},
		"no broker: antigravity":    {all, nil, false, "antigravity", "antigravity"},
		"order from settings":       {all, []string{"codex", "claude"}, true, "opencode", "codex"},
		"local ends the order":      {all, []string{"local", "claude"}, true, "opencode", "local"},
		"none left: local fallback": {map[string]string{}, nil, true, "opencode", "local"},
	} {
		rt, prov, _ := ResolveRuntime(AgentEngine{Runtime: "auto", Provider: "frontier", Models: tc.models, Order: tc.order}, "deep", tc.broker)
		if rt != tc.runtime || prov != tc.prov {
			t.Errorf("%s: %s/%s, want %s/%s", name, rt, prov, tc.runtime, tc.prov)
		}
	}
}

// A picking agent left with Antigravity runs its Gemini model as named:
// the resolved model reaches agy's --model unchanged (vap-52rg).
func TestAPickingAgentsGeminiModelReachesAgy(t *testing.T) {
	nova := AgentEngine{AgentID: "nova", Runtime: "auto", Provider: "frontier",
		Models: map[string]string{"antigravity": "gemini-4-neon-medium"}, FallbackModel: "deep"}
	rt, prov, model := ResolveRuntime(nova, "deep", false)
	if rt != "antigravity" || prov != "antigravity" || model != "gemini-4-neon-medium" {
		t.Fatalf("resolved %s/%s/%s", rt, prov, model)
	}
	got := BuildRuntimeCommand(rt, model, "fix")
	if got[len(got)-2] != "--model" || got[len(got)-1] != "gemini-4-neon-medium" {
		t.Fatalf("agy cmd: %#v", got)
	}
}
