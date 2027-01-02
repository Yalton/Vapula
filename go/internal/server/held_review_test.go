package server

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/scheduler"
)

// The agent that reviews held local PRs is the first frontier agent of the
// fallback order whose provider has usage; none while every frontier
// provider is out or the broker cannot be read (vap-vvgh).
func TestTheHeldPRReviewerIsAFrontierAgentWithUsage(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"qwen","engine":{"runtime":"opencode","provider":"local","model":"deep"}},
		{"id":"codex","engine":{"runtime":"opencode","provider":"codex","model":"gpt-x"}},
		{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}},
		{"id":"old","archived":true,"engine":{"runtime":"claude-code","provider":"claude","model":"opus"}}],
		"fleet":{"usage_threshold":80}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, tc := range map[string]struct {
		claude, codex float64
		err           error
		want          string
	}{
		"claude has usage":         {10, 10, nil, "claude"},
		"claude is out":            {95, 10, nil, "codex"},
		"every frontier is out":    {95, 99, nil, ""},
		"the broker is unreadable": {0, 0, errors.New("down"), ""},
	} {
		srv.usage = usageCache{}
		srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
		srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
			if tc.err != nil {
				return nil, tc.err
			}
			return map[string]harnesses.BrokerProviderStatus{
				"claude": {State: "ok", Window: map[string]any{"five_hour": tc.claude, "seven_day": 0.0}},
				"codex":  {State: "ok", Window: map[string]any{"five_hour": tc.codex, "seven_day": 0.0}},
			}, nil
		}
		if got := srv.HeldReviewAgent(); got != tc.want {
			t.Errorf("%s: reviewer = %q, want %q", name, got, tc.want)
		}
	}
	if got := srv.HeldReviewLabel(); got != scheduler.DefaultHeldReviewLabel {
		t.Errorf("label = %q", got)
	}
}

// fleet.held_review_agent names the reviewer, and the order comes from
// fleet.fallback_order.
func TestTheHeldPRReviewerFollowsSettings(t *testing.T) {
	srv, _, _ := newTestServer(t)
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{
			"claude": {State: "ok", Window: map[string]any{"five_hour": 1.0, "seven_day": 0.0}},
			"codex":  {State: "ok", Window: map[string]any{"five_hour": 1.0, "seven_day": 0.0}},
		}, nil
	}
	write := func(fleet string) {
		settings := `{"version":1,"agents":[
			{"id":"codex","engine":{"runtime":"opencode","provider":"codex","model":"gpt-x"}},
			{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}}],
			"fleet":` + fleet + `}`
		if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write(`{"usage_threshold":80,"fallback_order":["codex","claude"],"held_review_label":"-"}`)
	if got := srv.HeldReviewAgent(); got != "codex" {
		t.Errorf("reviewer = %q, want codex first by fallback_order", got)
	}
	if got := srv.HeldReviewLabel(); got != "" {
		t.Errorf("label = %q, want none", got)
	}
	write(`{"usage_threshold":80,"held_review_agent":"codex"}`)
	if got := srv.HeldReviewAgent(); got != "codex" {
		t.Errorf("reviewer = %q, want the named codex", got)
	}
}

// A frontier agent whose every provider is out of usage holds only the jobs
// not safe for the local model (vap-vvgh); with a provider left it holds
// none.
func TestAFrontierAgentWithEveryProviderOutHoldsUnsafeJobs(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"nova","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"claude":"opus","codex":"gpt-x"}}}],
		"fleet":{"usage_threshold":80}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, tc := range map[string]struct {
		codex float64
		held  bool
	}{"codex has usage": {10, false}, "every provider is out": {95, true}} {
		srv.usage = usageCache{}
		srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
		srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
			return map[string]harnesses.BrokerProviderStatus{
				"claude": {State: "ok", Window: map[string]any{"five_hour": 99.0, "seven_day": 0.0}},
				"codex":  {State: "ok", Window: map[string]any{"five_hour": tc.codex, "seven_day": 0.0}},
			}, nil
		}
		hold, ok := srv.UsageHolds()["nova"]
		if ok != tc.held || (ok && !hold.UnsafeOnly) {
			t.Errorf("%s: hold = %+v (%v), want held=%v and unsafe-only", name, hold, ok, tc.held)
		}
	}
}

// The broker does not meter Antigravity, so a provider that refused a job
// for its usage limit counts as out for a while: Nova leaves it out of its
// models, the frontier-out hold sees it, and no held PR goes to it; the
// refusal holds while the broker is unreadable too (vap-vvgh).
func TestAProviderThatRefusedAJobIsOutForAWhile(t *testing.T) {
	srv, _, _ := newTestServer(t)
	// About refusals, not this host's Antigravity sign-in, which would
	// otherwise put Antigravity out as signed out (vap-saty2).
	srv.agyCredits = nil
	settings := `{"version":1,"agents":[
		{"id":"nova","engine":{"runtime":"auto","models":{"claude":"opus","antigravity":"gem"}}}],
		"fleet":{"usage_threshold":80}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	claude := 95.0
	var brokerErr error
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		if brokerErr != nil {
			return nil, brokerErr
		}
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok", Window: map[string]any{"five_hour": claude, "seven_day": 0.0}}}, nil
	}
	now := time.Now()
	srv.now = func() time.Time { return now }
	if got := srv.HeldReviewAgent(); got != "nova" {
		t.Fatalf("before the refusal: reviewer = %q, want nova on Antigravity", got)
	}
	if holds := srv.UsageHolds(); len(holds) != 0 {
		t.Fatalf("before the refusal: holds = %+v, want none", holds)
	}
	srv.ProviderRefused("antigravity")
	srv.usage = usageCache{}
	srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
	if _, ok := srv.ResolveAgent("nova").Models["antigravity"]; ok {
		t.Error("Nova still has Antigravity after it refused a job")
	}
	if got := srv.HeldReviewAgent(); got != "" {
		t.Errorf("after the refusal: reviewer = %q, want none", got)
	}
	if hold, ok := srv.UsageHolds()["nova"]; !ok || !hold.UnsafeOnly {
		t.Errorf("after the refusal: Nova's hold = %+v, %v; want the unsafe-only frontier-out hold", hold, ok)
	}
	brokerErr = errors.New("down")
	srv.usage = usageCache{}
	srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
	if _, ok := srv.ResolveAgent("nova").Models["antigravity"]; ok {
		t.Error("with the broker down, Nova got Antigravity back")
	}
	brokerErr, claude = nil, 10
	now = now.Add(providerRefusalCooldown)
	srv.usage = usageCache{}
	srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
	if _, ok := srv.ResolveAgent("nova").Models["antigravity"]; !ok {
		t.Error("after the cooldown, Nova still leaves Antigravity out")
	}
}

// A provider that refused a job's sign-in is out like a refused usage
// limit, and an agent whose every provider is signed out waits for the
// owner's sign-in (WaitsForSignIn); one with a provider left does not
// (vap-m8ue).
func TestAJobWaitsWhenEveryProviderIsSignedOut(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"nova","engine":{"runtime":"auto","models":{"claude":"opus","codex":"gpt-6.3-astra"}}},
		{"id":"clio","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}}]}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "needs-login"}, "codex": {State: "ok"}}, nil
	}
	if srv.WaitsForSignIn("nova") {
		t.Fatal("Nova waits for a sign-in with Codex still signed in")
	}
	if !srv.WaitsForSignIn("clio") {
		t.Fatal("Clio, signed out of its only provider, does not wait for the sign-in")
	}
	srv.ProviderSignedOut("codex")
	srv.usage = usageCache{}
	srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
	if _, ok := srv.ResolveAgent("nova").Models["codex"]; ok {
		t.Error("Nova still has Codex after it refused a job's sign-in")
	}
	if !srv.WaitsForSignIn("nova") {
		t.Error("with both providers signed out, Nova's jobs do not wait for the sign-in")
	}
}

// vap-i6ch: an agent whose providers are all out, one signed out and one
// out of usage, waits too (WaitsForProviders), though not for the sign-in
// alone; a provider in an unknown state does not count as waiting.
func TestAJobWaitsWhenEveryProviderIsOutOfUsageOrSignedOut(t *testing.T) {
	srv, _, _ := newTestServer(t)
	settings := `{"version":1,"agents":[
		{"id":"nova","engine":{"runtime":"auto","models":{"claude":"opus","codex":"gpt-6.3-astra"}}},
		{"id":"forge","engine":{"runtime":"opencode","provider":"local","model":"deep"}}]}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	codex := "ok"
	srv.usageStatus = func() (map[string]harnesses.BrokerProviderStatus, error) {
		return map[string]harnesses.BrokerProviderStatus{"claude": {State: "needs-login"}, "codex": {State: codex}}, nil
	}
	if srv.WaitsForProviders("nova") {
		t.Fatal("Nova waits with Codex signed in and with usage")
	}
	srv.ProviderRefused("codex")
	srv.usage = usageCache{}
	srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
	if !srv.WaitsForProviders("nova") || srv.WaitsForSignIn("nova") {
		t.Fatal("with Claude signed out and Codex out of usage, Nova should wait, though not for the sign-in alone")
	}
	if srv.WaitsForProviders("forge") {
		t.Fatal("a local agent waits for providers")
	}
	srv.refusals.clear("codex")
	codex = "error"
	srv.usage = usageCache{}
	srv.usageGuard = newUsageGuard("", "", srv.brokerStatus)
	if srv.WaitsForProviders("nova") {
		t.Fatal("a provider in an unknown state counts as waiting")
	}
}
