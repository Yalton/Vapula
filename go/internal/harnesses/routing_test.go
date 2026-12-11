package harnesses

import (
	"reflect"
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
	if got := BuildRuntimeCommand("antigravity", "", "fix"); !reflect.DeepEqual(got, []string{"agy", "--dangerously-skip-permissions", "--print-timeout", "0s", "--output-format", "stream-json", "-p", "fix"}) {
		t.Fatalf("agy cmd mismatch: %#v", got)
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
