package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

const usageGateSettings = `{"version":1,"agents":[
	{"id":"frontier","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","codex":"gpt-x"},"fallback_model":"deep"}},
	{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}},
	{"id":"codex","engine":{"runtime":"opencode","provider":"codex","model":"gpt-x"},"past_usage_gate":true},
	{"id":"local","engine":{"runtime":"opencode","provider":"local","model":"deep"}}],
	"fleet":{"usage_threshold":70}}`

func withUsage(srv *Server, statuses map[string]harnesses.BrokerProviderStatus, err error) {
	srv.usage = usageCache{}
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) { return statuses, err }
}

// vap-dqju.1: only an agent pinned to a provider whose measured usage is at
// or over fleet.usage_threshold holds its jobs. Nova moves between providers
// and to local instead (the owner's decision); with every provider out it
// holds only the jobs not safe for local (vap-vvgh). Local agents never
// wait, and an unreadable broker or a provider without a usage window holds
// nothing.
func TestUsageHoldsOnlyAPinnedAgentOverTheGate(t *testing.T) {
	srv, _, _ := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(usageGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	reset := float64(time.Date(2026, 12, 14, 21, 0, 0, 0, time.UTC).Unix())
	over := map[string]harnesses.BrokerProviderStatus{
		"claude": {State: "ok", Window: map[string]any{"five_hour": 10.0, "seven_day": 75.0, "resets_at": map[string]any{"seven_day": reset}}},
		"codex":  {State: "ok", Window: map[string]any{"seven_day": 100.0}},
	}
	withUsage(srv, over, nil)
	holds := srv.UsageHolds()
	if len(holds) != 3 || !holds["frontier"].UnsafeOnly {
		t.Fatalf("holds = %+v; want claude, codex and Nova's unsafe jobs only (not local)", holds)
	}
	c := holds["claude"]
	if !strings.Contains(c.Reason, "claude is at 75% of its seven-day window (gate 70%)") || !strings.Contains(c.Reason, "resets") || c.AtLimit || c.PastGate {
		t.Fatalf("claude hold = %+v", c)
	}
	if x := holds["codex"]; !x.AtLimit || !x.PastGate {
		t.Fatalf("codex hold = %+v; want at its limit, with the agent's past_usage_gate", x)
	}

	for name, st := range map[string]map[string]harnesses.BrokerProviderStatus{
		"under the gate": {"claude": {State: "ok", Window: map[string]any{"five_hour": 69.0, "seven_day": 57.0}}},
		"no window":      {"claude": {State: "ok"}},
	} {
		withUsage(srv, st, nil)
		if h := srv.UsageHolds(); len(h) != 0 {
			t.Errorf("%s: holds = %+v, want none", name, h)
		}
	}
	withUsage(srv, nil, errors.New("broker down"))
	if h := srv.UsageHolds(); len(h) != 0 {
		t.Errorf("broker unreadable: holds = %+v, want none", h)
	}
}

// vap-i6ch: a pinned agent whose provider needs the owner to sign in again,
// or refused a job for its usage, holds its jobs whatever the threshold:
// they wait and start by themselves instead of starting only to be refused.
func TestAPinnedAgentWaitsForItsSignInOrUsageWithNoThreshold(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := strings.Replace(usageGateSettings, `"fleet":{"usage_threshold":70}`, `"fleet":{}`, 1)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	withUsage(srv, map[string]harnesses.BrokerProviderStatus{"claude": {State: "needs-login"}, "codex": {State: "ok"}}, nil)
	h := srv.UsageHolds()
	if c := h["claude"]; len(h) != 1 || !c.AtLimit || !strings.Contains(c.Reason, "sign in again") {
		t.Fatalf("holds = %+v, want claude's only, waiting for the sign-in", h)
	}
	withUsage(srv, map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok"}, "codex": {State: "ok"}}, nil)
	srv.ProviderRefused("codex")
	h = srv.UsageHolds()
	if x := h["codex"]; len(h) != 1 || !x.AtLimit || !strings.Contains(x.Reason, "usage limit") {
		t.Fatalf("holds = %+v, want codex's only, waiting for usage", h)
	}
}

// A queued job on an agent over the gate says why it waits, through
// GET /api/threads/{id}.
func TestAQueuedJobSaysItWaitsForUsage(t *testing.T) {
	srv, ts, st := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(usageGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if err := st.CreateThread(ctx, store.Thread{ID: "d-a", Kind: "direct", Contact: "claude", Repo: "o/r", State: "queued"}); err != nil {
		t.Fatal(err)
	}
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "direct:d-a", SourceKind: "direct", Repo: "o/r", ExternalID: "d-a", AgentID: "claude",
		Priority: 1, PayloadJSON: `{"thread_id":"d-a"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	queue := func() map[string]any {
		t.Helper()
		resp, err := http.Get(ts.URL + "/api/threads/d-a")
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out map[string]any
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			t.Fatal(err)
		}
		q, _ := out["queue"].(map[string]any)
		return q
	}
	withUsage(srv, map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok", Window: map[string]any{"seven_day": 82.0}}}, nil)
	if q := queue(); q["blocker"] != "usage" || !strings.Contains(q["reason"].(string), "claude is at 82% of its seven-day window (gate 70%)") {
		t.Fatalf("queue = %v; want the usage blocker", q)
	}
	withUsage(srv, map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok", Window: map[string]any{"seven_day": 20.0}}}, nil)
	if q := queue(); q["blocker"] != "" {
		t.Fatalf("queue after reset = %v; want no blocker", q)
	}
}
