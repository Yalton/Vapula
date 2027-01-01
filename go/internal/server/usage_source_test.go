package server

import (
	"errors"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// The broker's report becomes readings; a provider it cannot read keeps its
// last good one with its old read time.
func TestUsageGuardKeepsTheLastGoodBrokerReading(t *testing.T) {
	now := time.Date(2027, 1, 1, 12, 0, 0, 0, time.UTC)
	readAt := now.Add(-time.Minute)
	status := map[string]harnesses.BrokerProviderStatus{
		"claude": {State: "ok", ReadAt: readAt, Window: map[string]any{"seven_day": 40.0,
			"resets_at": map[string]any{"seven_day": float64(now.Add(time.Hour).Unix())}}},
		"codex": {State: "ok", Window: map[string]any{"five_hour": 3.0}},
	}
	var failure error
	g := newUsageGuard(t.TempDir(), "", func() (map[string]harnesses.BrokerProviderStatus, error) { return status, failure })

	got, why := g.readings(now)
	if r := got["claude"]; r.Used != 40 || !r.ReadAt.Equal(readAt) || r.ResetsAt == nil || len(why) != 0 {
		t.Fatalf("first = %v %v", got, why)
	}
	if _, ok := got["codex"]; ok {
		t.Fatalf("a window without a week is a reading: %v", got)
	}

	status = map[string]harnesses.BrokerProviderStatus{"claude": {State: "needs-login", Detail: "no usable login"}}
	got, why = g.readings(now.Add(time.Hour))
	if r := got["claude"]; r.Used != 40 || !r.ReadAt.Equal(readAt) || why["claude"] != "needs-login: no usable login" {
		t.Fatalf("needs login = %v %v", got, why)
	}

	failure = errors.New("socket gone")
	if got, why = g.readings(now); got["claude"].Used != 40 || why[anyProvider] == "" {
		t.Fatalf("broker gone = %v %v", got, why)
	}
}

// Settings saved before the guard existed get the owner's limits, and a
// saved limit is kept.
func TestUsageGuardSettingsDefaults(t *testing.T) {
	var f FleetLimits
	fillUsageGuard(&f)
	p := f.UsageGuard.Providers
	if len(p) != 3 || p[0].LimitPercent == nil || *p[0].LimitPercent != 90 || p[1].LimitPercent != nil || p[2].LimitPercent != nil {
		t.Fatalf("defaults = %+v", p)
	}
	eighty := 80.0
	f = FleetLimits{UsageGuard: &UsageGuardSettings{Providers: []UsageGuardProvider{{Name: "claude", LimitPercent: &eighty}}}}
	fillUsageGuard(&f)
	if g := f.UsageGuard; *g.Providers[0].LimitPercent != 80 || len(g.Providers) != 1 || g.MaxAgeMinutes != 30 || *g.AnswerFile == "" {
		t.Fatalf("kept = %+v", g)
	}
	over := 101.0
	if validateUsageGuard(&UsageGuardSettings{Providers: []UsageGuardProvider{{Name: "claude", LimitPercent: &over}}}) == nil {
		t.Fatal("a limit of 101 percent was accepted")
	}
}
