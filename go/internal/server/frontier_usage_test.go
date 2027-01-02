package server

import (
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

// Nova (a frontier agent) runs on the first provider with usage under the
// threshold, and on its local fallback model only when every provider is over.
func TestAFrontierAgentRunsOnAProviderWithUsageLeft(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"frontier","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","codex":"gpt-x"},"fallback_model":"deep"}},
		{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}}],
		"fleet":{"usage_threshold":70}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, tc := range map[string]struct {
		claude, codex map[string]any
		want          string
	}{
		"both have usage left":   {map[string]any{"five_hour": 10.0, "seven_day": 56.0}, map[string]any{"seven_day": 0.0}, "claude"},
		"claude's week is over":  {map[string]any{"five_hour": 0.0, "seven_day": 90.0}, map[string]any{"seven_day": 0.0}, "codex"},
		"claude's 5 h is over":   {map[string]any{"five_hour": 95.0, "seven_day": 10.0}, map[string]any{"seven_day": 0.0}, "codex"},
		"every provider is over": {map[string]any{"seven_day": 90.0}, map[string]any{"five_hour": 80.0, "seven_day": 0.0}, "local"},
		"usage unknown":          {nil, nil, "codex"},
		"claude needs login":     {map[string]any{"state": "needs-login"}, map[string]any{"seven_day": 0.0}, "codex"},
	} {
		srv.usage = usageCache{}
		srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
		srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
			out := map[string]harnesses.BrokerProviderStatus{}
			if tc.claude != nil {
				if st, _ := tc.claude["state"].(string); st != "" {
					out["claude"] = harnesses.BrokerProviderStatus{State: st}
				} else {
					out["claude"] = harnesses.BrokerProviderStatus{State: "ok", Window: tc.claude}
				}
				out["codex"] = harnesses.BrokerProviderStatus{State: "ok", Window: tc.codex}
			}
			return out, nil
		}
		_, prov, model := harnesses.ResolveRuntime(srv.ResolveAgent("frontier"), "deep", true)
		if prov != tc.want {
			t.Errorf("%s: Nova runs on %s (%s), want %s", name, prov, model, tc.want)
		}
		// A fixed-provider agent is never moved.
		if _, p, _ := harnesses.ResolveRuntime(srv.ResolveAgent("claude"), "deep", true); p != "claude" {
			t.Errorf("%s: the claude agent moved to %s", name, p)
		}
	}
}
