package server

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// vap-3m4zc: the broker restarting or unreadable for a few minutes holds and
// alerts nothing; past the age limit Claude's jobs wait and one alert goes
// out; a new reading lifts both. A restart of vapulad keeps the reading.
func TestAnOutageHoldsAndAlertsOnlyPastTheAgeLimit(t *testing.T) {
	srv, _, _ := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(usageGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	start := time.Date(2027, 1, 1, 12, 0, 0, 0, time.UTC)
	now, down := start, false
	srv.now = func() time.Time { return now }
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		if down {
			return nil, errors.New("broker restarting")
		}
		window := map[string]any{"five_hour": 10.0, "seven_day": 20.0}
		return map[string]harnesses.BrokerProviderStatus{
			"claude": {State: "ok", Window: window, ReadAt: now},
			"codex":  {State: "ok", Window: window, ReadAt: now},
		}, nil
	}
	alerts := 0
	at := func(after time.Duration, held bool, sent int) {
		t.Helper()
		now = start.Add(after)
		srv.usage = usageCache{}
		srv.checkUsageReadings(context.Background(), func(context.Context, string, string, string, string) { alerts++ })
		holds := srv.UsageHolds()
		if _, ok := holds["claude"]; ok != held || (!held && len(holds) != 0) {
			t.Errorf("after %s: holds = %+v, want claude held %v", after, holds, held)
		}
		if alerts != sent {
			t.Errorf("after %s: %d alerts, want %d", after, alerts, sent)
		}
	}
	listed := func() (n int) {
		t.Helper()
		list, err := srv.store.ListAlerts(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		for _, a := range list {
			if strings.Contains(a.Text, "how much of its week Claude has used") {
				n++
			}
		}
		return n
	}
	at(0, false, 0)
	down = true
	at(5*time.Minute, false, 0)
	srv.usageGuard = newUsageGuard(srv.cfg.StateDir, "", srv.brokerStatus) // vapulad restarts
	at(29*time.Minute, false, 0)
	at(31*time.Minute, true, 1)
	at(36*time.Minute, true, 1)
	if listed() != 1 {
		t.Errorf("%d alerts listed, want 1", listed())
	}
	down = false
	at(40*time.Minute, false, 1)
	if listed() != 0 {
		t.Errorf("the alert is still listed after the reading came back")
	}
}

// A running job is not stopped by the weekly line or a missing reading.
func TestTheWeeklyLineDoesNotStopARunningJob(t *testing.T) {
	srv, _, st := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(usageGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := st.CreateThread(context.Background(), store.Thread{ID: "d-w", Kind: "direct", Contact: "claude", Repo: "o/r", State: "running"}); err != nil {
		t.Fatal(err)
	}
	job := &store.WorkItem{ID: "direct:d-w", SourceKind: "direct", Repo: "o/r", ExternalID: "d-w", AgentID: "claude",
		PayloadJSON: `{"thread_id":"d-w"}`}
	withUsage(srv, map[string]harnesses.BrokerProviderStatus{
		"claude": {State: "ok", Window: map[string]any{"five_hour": 10.0, "seven_day": 95.0}},
	}, nil)
	if _, held := srv.UsageHolds()["claude"]; !held {
		t.Fatal("a new job is not held at 95 percent of the week")
	}
	if why := srv.UsageHandover(context.Background(), job, "claude"); why != "" {
		t.Errorf("the running job hands over: %s", why)
	}
}
