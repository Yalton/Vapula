package server

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

// With fleet.drill_frontier_out set, every path a frontier outage takes is
// taken: Nova and a pinned reviewer resolve to the local model, unsafe
// jobs and the pinned agent's jobs wait, and no held PR has a frontier
// reviewer. Cleared, all of it is back as before (vap-htif).
func TestADrillTreatsFrontierProvidersAsOut(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{
			"claude": {State: "ok", Window: map[string]any{"five_hour": 5.0, "seven_day": 0.0}},
			"codex":  {State: "ok", Window: map[string]any{"five_hour": 5.0, "seven_day": 0.0}},
		}, nil
	}
	write := func(drill string) {
		settings := `{"version":1,"agents":[
			{"id":"nova","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","antigravity":"gem"},"fallback_model":"deep"}},
			{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus","fallback_model":"deep"}},
			{"id":"qwen","engine":{"runtime":"opencode","provider":"local","model":"deep"}}],
			"fleet":{"usage_threshold":80` + drill + `}}`
		if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
			t.Fatal(err)
		}
		srv.usage = usageCache{}
	}
	resolve := func(id string) string {
		_, prov, _ := harnesses.ResolveRuntime(srv.ResolveAgent(id), "deep", true)
		return prov
	}

	for _, drill := range []string{`,"drill_frontier_out":["*"]`, `,"drill_frontier_out":["claude","antigravity"]`} {
		write(drill)
		if got := resolve("nova"); got != "local" {
			t.Errorf("%s: nova runs on %q, want local", drill, got)
		}
		if got := resolve("claude"); got != "local" {
			t.Errorf("%s: the pinned claude agent runs on %q, want its local fallback", drill, got)
		}
		holds := srv.UsageHolds()
		if h, ok := holds["nova"]; !ok || !h.UnsafeOnly {
			t.Errorf("%s: nova hold = %+v (%v), want unsafe-only", drill, h, ok)
		}
		if h, ok := holds["claude"]; !ok || !h.AtLimit || h.UnsafeOnly {
			t.Errorf("%s: claude hold = %+v (%v), want every job held", drill, h, ok)
		}
		if _, ok := holds["qwen"]; ok {
			t.Errorf("%s: the local agent is held", drill)
		}
		if got := srv.HeldReviewAgent(); got != "" {
			t.Errorf("%s: held PR reviewer = %q, want none during the drill", drill, got)
		}
	}

	// A drill of codex alone leaves Nova's providers and the claude agent be.
	write(`,"drill_frontier_out":["codex"]`)
	if got := resolve("nova"); got != "claude" {
		t.Errorf("codex drill: nova runs on %q, want claude", got)
	}

	// Cleared: nothing is out.
	write(``)
	if got := resolve("nova"); got != "claude" {
		t.Errorf("cleared: nova runs on %q, want claude", got)
	}
	if got := resolve("claude"); got != "claude" {
		t.Errorf("cleared: the claude agent runs on %q", got)
	}
	if holds := srv.UsageHolds(); len(holds) != 0 {
		t.Errorf("cleared: holds = %+v, want none", holds)
	}
	if got := srv.HeldReviewAgent(); got != "nova" && got != "claude" {
		t.Errorf("cleared: held PR reviewer = %q, want a frontier agent", got)
	}
}

// The drill holds while the broker cannot be read.
func TestADrillHoldsWhileTheBrokerIsDown(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) { return nil, errors.New("down") }
	settings := `{"version":1,"agents":[
		{"id":"nova","engine":{"runtime":"auto","models":{"claude":"opus"}}}],
		"fleet":{"drill_frontier_out":["*"]}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, ok := srv.UsageHolds()["nova"]; !ok {
		t.Error("nova is not held while the broker is down and the drill is on")
	}
	if _, prov, _ := harnesses.ResolveRuntime(srv.ResolveAgent("nova"), "deep", true); prov != "local" {
		t.Errorf("nova runs on %q, want local", prov)
	}
}
