package server

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// vap-lgmp: a running job hands over when the claim would no longer start
// it on its provider and another provider would take it; it honours the
// thread's and the agent's past_usage_gate as the claim does.
func TestARunningJobHandsOverWhenTheClaimWouldNotStartIt(t *testing.T) {
	srv, _, st := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(usageGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	job := func(id, agent string) *store.WorkItem {
		t.Helper()
		if err := st.CreateThread(ctx, store.Thread{ID: id, Kind: "direct", Contact: agent, Repo: "o/r", State: "running"}); err != nil {
			t.Fatal(err)
		}
		return &store.WorkItem{ID: "direct:" + id, SourceKind: "direct", Repo: "o/r", ExternalID: id, AgentID: agent,
			PayloadJSON: `{"thread_id":"` + id + `"}`}
	}
	usage := func(claude, codex float64) {
		withUsage(srv, map[string]harnesses.BrokerProviderStatus{
			"claude": {State: "ok", Window: map[string]any{"five_hour": claude, "seven_day": 0.0}},
			"codex":  {State: "ok", Window: map[string]any{"five_hour": codex, "seven_day": 0.0}},
		}, nil)
	}
	pinned, gated, nova := job("d-p", "claude"), job("d-g", "codex"), job("d-n", "frontier")

	usage(69, 10)
	if r := srv.UsageHandover(ctx, pinned, "claude"); r != "" {
		t.Fatalf("under the gate: %q", r)
	}
	usage(72, 10)
	if next := srv.FallbackAgent("claude", true); next == "" || next == "claude" {
		t.Fatalf("the test settings give claude no fallback (%q)", next)
	}
	if r := srv.UsageHandover(ctx, pinned, "claude"); !strings.Contains(r, "claude is at 72% of its five-hour window (gate 70%)") {
		t.Fatalf("pinned over the gate: %q", r)
	}
	if _, err := st.SetThreadPastGate(ctx, "d-p", "on", time.Now()); err != nil {
		t.Fatal(err)
	}
	if r := srv.UsageHandover(ctx, pinned, "claude"); r != "" {
		t.Fatalf("thread allowed past the gate: %q", r)
	}

	usage(10, 85)
	if r := srv.UsageHandover(ctx, gated, "codex"); r != "" {
		t.Fatalf("agent allowed past the gate: %q", r)
	}
	usage(10, 100)
	if r := srv.UsageHandover(ctx, gated, "codex"); r == "" {
		t.Fatal("agent allowed past the gate at 100%: want a handover")
	}

	usage(10, 75)
	if r := srv.UsageHandover(ctx, nova, "codex"); !strings.Contains(r, "codex is at 75%") {
		t.Fatalf("Nova on codex with claude left: %q", r)
	}
	if r := srv.UsageHandover(ctx, nova, "claude"); r != "" {
		t.Fatalf("Nova on claude under the gate: %q", r)
	}
	usage(90, 75)
	if r := srv.UsageHandover(ctx, nova, "codex"); r == "" {
		t.Fatal("Nova with both over and a job safe for local: want a handover to its local fallback")
	}
	if err := st.RecordLargeJob(ctx, "d-n", time.Now()); err != nil {
		t.Fatal(err)
	}
	if r := srv.UsageHandover(ctx, nova, "codex"); r != "" {
		t.Fatalf("Nova with both over and a large job: %q; want it to run on", r)
	}

	if r := srv.UsageHandover(ctx, pinned, "local"); r != "" {
		t.Fatalf("local run: %q", r)
	}
	withUsage(srv, nil, os.ErrNotExist)
	if r := srv.UsageHandover(ctx, nova, "codex"); r != "" {
		t.Fatalf("broker unreadable: %q", r)
	}
}
