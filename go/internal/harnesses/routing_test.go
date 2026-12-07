package harnesses

import (
	"reflect"
	"testing"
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

func TestResolveWorkerTimeouts(t *testing.T) {
	idle, max := ResolveWorkerTimeouts(AgentEngine{})
	if idle.Minutes() != 15 || max.Minutes() != 60 {
		t.Fatalf("default timeouts = (%v, %v), want (15m, 60m)", idle, max)
	}
	zero, custom := 0, 120
	idle, max = ResolveWorkerTimeouts(AgentEngine{IdleMinutes: &zero, MaxRuntimeMinutes: &custom})
	if idle != 0 || max.Minutes() != 120 {
		t.Fatalf("custom timeouts = (%v, %v), want (0, 120m)", idle, max)
	}
}
