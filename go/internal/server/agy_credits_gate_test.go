package server

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

const agyGateSettings = `{"version":1,"agents":[
	{"id":"gem","engine":{"runtime":"antigravity","provider":"antigravity","model":"Gemini 3 Flash"}},
	{"id":"claude","engine":{"runtime":"claude-code","provider":"claude","model":"opus"}},
	{"id":"frontier","name":"Nova","engine":{"runtime":"auto","provider":"frontier","models":{"antigravity":"Gemini 3 Flash","claude":"opus"},"fallback_model":"deep"}}]}`

// fakeAgyGate is a gate whose balance reads come from balances, one per read.
func fakeAgyGate(t *testing.T, dir string, reads ...func() (float64, error)) (*agyCreditsGate, *[]string) {
	g := newAgyCreditsGate(dir, "")
	n := 0
	g.read = func(context.Context) (float64, error) {
		r := reads[min(n, len(reads)-1)]
		n++
		return r()
	}
	g.present = func() bool { return true }
	var filed []string
	g.fault = func(_ context.Context, why string) { filed = append(filed, why) }
	t.Cleanup(func() {})
	return g, &filed
}

func balance(v float64) func() (float64, error) { return func() (float64, error) { return v, nil } }
func unreadable() func() (float64, error) {
	return func() (float64, error) { return 0, errors.New("agy /credits failed: exit status 1") }
}

// vap-j235, the owner's rule of 2026-12-28: Antigravity runs only while the
// balance reads 0. A positive balance shuts it; an unreadable one is let
// through only on a reading of 0 from the last 24 hours, and past that it
// shuts with the reason and files one bead for an agent.
func TestAntigravityRunsOnlyWhileTheCreditBalanceReadsZero(t *testing.T) {
	now := time.Now()
	g, filed := fakeAgyGate(t, t.TempDir(), balance(0), balance(40), unreadable(), balance(0), unreadable())

	g.refresh()
	if shut, why := g.out(now); shut {
		t.Fatalf("balance 0: shut (%s); want open", why)
	}
	g.refresh()
	if shut, why := g.out(now); !shut || !strings.Contains(why, "holds 40 AI credits") {
		t.Fatalf("balance 40: shut=%v %q; want shut naming the balance", shut, why)
	}
	g.refresh()
	if shut, why := g.out(now); !shut {
		t.Fatalf("unreadable after a balance of 40: open (%s); want shut until it reads 0 again", why)
	}
	g.refresh()
	g.refresh()
	if shut, why := g.out(now); shut {
		t.Fatalf("unreadable after a 0 a moment ago: shut (%s); want open", why)
	}
	if len(*filed) != 1 {
		t.Fatalf("filed %v; want one bead, for the read with no 0 since the balance of 40", *filed)
	}
	g.mu.Lock()
	g.zeroAt = now.Add(-25 * time.Hour)
	g.mu.Unlock()
	g.refresh()
	g.refresh()
	shut, why := g.out(now)
	if !shut || !strings.Contains(why, "cannot be read") || !strings.Contains(why, "exit status 1") {
		t.Fatalf("unreadable, last 0 25 hours ago: shut=%v %q; want shut with the error", shut, why)
	}
	if len(*filed) != 2 {
		t.Fatalf("filed %d beads; want a second one only after the 0 reset it", len(*filed))
	}
}

// A reading of 0 survives a restart of vapulad, which a deploy does after
// every merge: a gate made afresh with no read yet is open on it, and shut
// without it.
func TestAZeroReadingIsKeptAcrossARestart(t *testing.T) {
	dir := t.TempDir()
	g, _ := fakeAgyGate(t, dir, balance(0))
	g.refresh()
	if _, err := os.Stat(filepath.Join(dir, "agy-credits.json")); err != nil {
		t.Fatalf("no record of the 0 reading: %v", err)
	}
	slow := func() (float64, error) { time.Sleep(time.Hour); return 0, nil }
	again, _ := fakeAgyGate(t, dir, slow)
	if shut, why := again.out(time.Now()); shut {
		t.Fatalf("after a restart with a 0 from just now: shut (%s); want open", why)
	}
	fresh, _ := fakeAgyGate(t, t.TempDir(), slow)
	if shut, why := fresh.out(time.Now()); !shut || !strings.Contains(why, "not been read yet") {
		t.Fatalf("never read: shut=%v %q; want shut", shut, why)
	}
}

// While the gate is shut, the agent pinned to Antigravity holds its jobs with
// the reason, a frontier agent leaves Antigravity out of its models, and the
// other agents are untouched; with the gate open nothing changes.
func TestAShutCreditGateHoldsGemAndRoutesAroundIt(t *testing.T) {
	srv, _, _ := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(agyGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	ok := map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok", Window: map[string]any{"five_hour": 1.0, "seven_day": 1.0}}}

	g, _ := fakeAgyGate(t, t.TempDir(), balance(5))
	g.refresh()
	srv.agyCredits = g
	withUsage(srv, ok, nil)
	holds := srv.UsageHolds()
	gem, held := holds["gem"]
	if !held || !gem.AtLimit || !strings.Contains(gem.Reason, "holds 5 AI credits") {
		t.Fatalf("gem hold = %+v (held %v); want at its limit naming the balance", gem, held)
	}
	if _, held := holds["claude"]; held {
		t.Fatalf("claude held: %+v", holds)
	}
	if m := srv.ResolveAgent("frontier").Models; m["antigravity"] != "" || m["claude"] == "" {
		t.Fatalf("Nova's models = %v; want Antigravity left out, Claude kept", m)
	}

	open, _ := fakeAgyGate(t, t.TempDir(), balance(0))
	open.refresh()
	srv.agyCredits = open
	withUsage(srv, ok, nil)
	if h := srv.UsageHolds(); len(h) != 0 {
		t.Fatalf("balance 0: holds = %+v; want none", h)
	}
	if m := srv.ResolveAgent("frontier").Models; m["antigravity"] == "" {
		t.Fatalf("balance 0: Nova's models = %v; want Antigravity kept", m)
	}
}

// vap-i6ch: with its credit gate open, Gem still waits while Antigravity is
// signed out or has refused a job, whatever the usage lines.
func TestGemWaitsWhileAntigravityCannotWork(t *testing.T) {
	srv, _, _ := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(agyGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	g, _ := fakeAgyGate(t, t.TempDir(), balance(0))
	g.refresh()
	srv.agyCredits = g
	for _, state := range []string{refusedState, signedOutState} {
		withUsage(srv, map[string]harnesses.BrokerProviderStatus{"antigravity": {State: state}}, nil)
		if gem, held := srv.UsageHolds()["gem"]; !held || !gem.AtLimit {
			t.Errorf("%s: gem hold = %+v (held %v); want it waiting", state, gem, held)
		}
	}
}

// vap-saty2: the broker reports no state for Antigravity, so its Settings row
// said "State not known" while Gemini worked. A balance read that works says
// it is signed in; no sign-in says signed out; a shut gate keeps its reason.
func TestTheGeminiRowSaysWhatTheCreditReadShowsOfTheSignIn(t *testing.T) {
	srv, _, _ := newTestServer(t)
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(agyGateSettings), 0o600); err != nil {
		t.Fatal(err)
	}
	ok := map[string]harnesses.BrokerProviderStatus{"claude": {State: "ok"}}
	row := func() ProviderSignIn {
		withUsage(srv, ok, nil)
		for _, r := range srv.providerSignIns() {
			if r.Provider == "antigravity" {
				return r
			}
		}
		t.Fatal("no Antigravity row")
		return ProviderSignIn{}
	}
	notSignedIn := func() (float64, error) {
		return 0, fmt.Errorf("%w: agy /credits failed: exit status 1", harnesses.ErrAgyNotSignedIn)
	}

	for _, c := range []struct {
		name     string
		read     func() (float64, error)
		present  bool
		state    string
		signedIn bool
	}{
		{"balance 0", balance(0), true, "ok", true},
		{"balance 5", balance(5), true, creditsState, true},
		{"agy asks for a sign-in", notSignedIn, true, signedOutState, false},
		{"no sign-in on the host", balance(0), false, signedOutState, false},
	} {
		g, _ := fakeAgyGate(t, t.TempDir(), c.read)
		g.refresh()
		g.present = func() bool { return c.present }
		srv.agyCredits = g
		r := row()
		if r.State != c.state || r.SignedOut == c.signedIn {
			t.Errorf("%s: row = %+v; want state %q, signed out %v", c.name, r, c.state, !c.signedIn)
		}
	}

	// Unreadable without a recent 0 the gate shuts and says why; a refusal's
	// state is not overwritten.
	g, _ := fakeAgyGate(t, t.TempDir(), unreadable())
	g.refresh()
	srv.agyCredits = g
	if r := row(); r.State != creditsState {
		t.Errorf("unreadable: state %q; want %q", r.State, creditsState)
	}
	g, _ = fakeAgyGate(t, t.TempDir(), balance(0))
	g.refresh()
	srv.agyCredits = g
	withUsage(srv, map[string]harnesses.BrokerProviderStatus{"antigravity": {State: refusedState}}, nil)
	if st, _ := srv.providerStatuses(); st["antigravity"].State != refusedState {
		t.Errorf("refused: state %q; want %q kept", st["antigravity"].State, refusedState)
	}
}
