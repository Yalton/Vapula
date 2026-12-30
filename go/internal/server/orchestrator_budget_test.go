package server

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

// The orchestrator budget Ancilla reads before it sends frontier work: the
// day's frontier handoff starts against the cap, and each provider's burn
// since its first reading of the day against its slice.
func TestOrchestratorBudgetMeasuresTheDaysBurn(t *testing.T) {
	srv, url, st := jobAPIFixture(t)
	two := 2
	srv.vapulaCfg.Orchestrator = hostconfig.OrchestratorBudgetCfg{DailyCap: &two, MaxDailyWeeklyPct: 5, Timezone: "America/Chicago"}
	now := time.Date(2026, 12, 12, 16, 0, 0, 0, time.UTC) // 10:00 AM CST
	srv.now = func() time.Time { return now }
	claude := 40.0
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{
			"claude": {State: "ok", Window: map[string]any{"five_hour": 3.0, "seven_day": claude}},
			"codex":  {State: "needs-login", Detail: "no usable login"},
		}, nil
	}

	// One frontier handoff job today, one yesterday, one local: one counts.
	for i, c := range []struct {
		contact, created string
		handoff          bool
	}{{"claude", "2026-12-12T15:00:00Z", true}, {"claude", "2026-12-11T15:00:00Z", true}, {"local", "2026-12-12T15:00:00Z", true}, {"claude", "2026-12-12T15:30:00Z", false}} {
		th := store.Thread{ID: "t" + string(rune('a'+i)), Contact: c.contact, Kind: "direct", State: "queued", Handoff: c.handoff,
			CreatedAt: c.created, UpdatedAt: c.created}
		if err := st.CreateThread(context.Background(), th); err != nil {
			t.Fatal(err)
		}
	}

	code, b, _ := apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-orch", nil)
	if code != http.StatusOK || b["day"] != "2026-12-12" || b["timezone"] != "America/Chicago" || b["used_today"] != 1.0 || b["remaining_runs"] != 1.0 || b["daily_cap"] != 2.0 {
		t.Fatalf("budget = %d %v", code, b)
	}
	prov := b["providers"].(map[string]any)
	c := prov["claude"].(map[string]any)
	if c["measured"] != true || c["available"] != true || c["baseline_pct"] != 40.0 || c["burned_pct"] != 0.0 || c["headroom_pct"] != 60.0 {
		t.Fatalf("claude = %v", c)
	}
	// A provider the broker cannot read is not available.
	if x := prov["codex"].(map[string]any); x["measured"] != false || x["available"] != false || x["reason"] == "" {
		t.Fatalf("codex = %v", x)
	}

	claude = 46.5
	_, b, _ = apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-orch", nil)
	c = b["providers"].(map[string]any)["claude"].(map[string]any)
	if c["available"] != false || c["burned_pct"] != 6.5 || c["remaining_pct"] != 0.0 || c["reason"] == "" {
		t.Fatalf("claude after burn = %v", c)
	}

	// The window reset mid-day: burn counts from zero.
	claude = 2
	_, b, _ = apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-orch", nil)
	c = b["providers"].(map[string]any)["claude"].(map[string]any)
	if c["available"] != true || c["baseline_pct"] != 0.0 || c["burned_pct"] != 2.0 {
		t.Fatalf("claude after reset = %v", c)
	}

	// The next day takes a new baseline.
	now = now.Add(24 * time.Hour)
	claude = 30
	_, b, _ = apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-orch", nil)
	c = b["providers"].(map[string]any)["claude"].(map[string]any)
	if b["used_today"] != 0.0 || c["baseline_pct"] != 30.0 || c["burned_pct"] != 0.0 {
		t.Fatalf("next day = %v", b)
	}

	// The window's reset time moved a week with usage flat: the window
	// reset, so the day's burn counts from 0.
	reset := 1.8e9
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok",
			Window: map[string]any{"seven_day": claude, "resets_at": map[string]any{"seven_day": reset}}}}, nil
	}
	apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-orch", nil)
	reset += 7 * 86400
	_, b, _ = apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-orch", nil)
	c = b["providers"].(map[string]any)["claude"].(map[string]any)
	if c["baseline_pct"] != 0.0 || c["burned_pct"] != 30.0 {
		t.Fatalf("moved reset = %v; want the baseline at 0", c)
	}

	// No broker: still 200, every provider unavailable with the reason.
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return nil, errors.New("broker socket gone")
	}
	code, b, _ = apiCall(t, "GET", url+"/api/v1/orchestrator/budget", "tok-map", nil)
	c = b["providers"].(map[string]any)["claude"].(map[string]any)
	if code != http.StatusOK || c["available"] != false || c["reason"] != "usage unknown: broker socket gone" {
		t.Fatalf("no broker = %d %v", code, b)
	}
}
