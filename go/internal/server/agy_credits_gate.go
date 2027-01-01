package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
)

// Antigravity takes work only while the Google account's AI credit balance
// reads 0 (the owner, 2026-12-28; vap-j235): overage can spend only a
// balance, and agy's own useG1Credits=false (harnesses.AgyNoCreditsSettings)
// is not the account's setting. The balance is read in the background at most
// every agyCreditsRefresh. When it cannot be read, a reading of 0 from the
// last agyCreditsGrace still counts; after that Antigravity is out, with the
// reason, and one bead is filed for an agent to fix the reading.
//
// Out means providerStatuses gives Antigravity creditsState: frontier agents
// leave it out of their models, an agent pinned to it is held
// (UsageHolds), and no held PR is given to it for review.

// creditsState is the provider state of Antigravity while it is out for credits.
const creditsState = "credits"

const (
	agyCreditsRefresh = 10 * time.Minute
	agyCreditsGrace   = 24 * time.Hour
	// agyCreditsLabel marks the bead filed when the balance cannot be read.
	agyCreditsLabel = "agy-credits-unreadable"
)

type agyCreditsGate struct {
	mu sync.Mutex
	// read returns the balance; file keeps the last zero reading across restarts.
	read func(ctx context.Context) (float64, error)
	file string
	// present reports whether the host has an Antigravity sign-in; without
	// one no worker can run agy, so there is nothing to gate or read.
	present func() bool
	// fault files the bead for an unreadable balance; nil files nothing.
	fault func(ctx context.Context, why string)

	readAt  time.Time // the last attempt that finished
	zeroAt  time.Time // the last reading of 0
	balance float64   // the last balance read
	readErr error     // the last attempt's error, nil when it read a balance
	tried   bool
	reading bool
	filed   bool
}

type agyCreditsRecord struct {
	ZeroAt time.Time `json:"zero_at"`
}

func newAgyCreditsGate(stateDir, image string) *agyCreditsGate {
	g := &agyCreditsGate{
		read: func(ctx context.Context) (float64, error) {
			return harnesses.ReadAgyCredits(ctx, "", image, harnesses.AgyAuthDir())
		},
		present: func() bool { return harnesses.AgyAuthDir() != "" },
	}
	if stateDir != "" {
		g.file = filepath.Join(stateDir, "agy-credits.json")
		if b, err := os.ReadFile(g.file); err == nil {
			var rec agyCreditsRecord
			if json.Unmarshal(b, &rec) == nil {
				g.zeroAt = rec.ZeroAt
			}
		}
	}
	return g
}

// out reports whether Antigravity may not take work at now, and why. It
// starts a background read when the last one is older than agyCreditsRefresh.
func (g *agyCreditsGate) out(now time.Time) (bool, string) {
	if g.present != nil && !g.present() {
		return false, ""
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if !g.reading && (!g.tried || now.Sub(g.readAt) >= agyCreditsRefresh) {
		g.reading = true
		go g.refresh()
	}
	switch {
	case g.tried && g.readErr == nil && g.balance > 0:
		return true, fmt.Sprintf("the Google account holds %g AI credits; Gemini (Google Antigravity) takes no job while it could spend them", g.balance)
	case g.tried && g.readErr == nil:
		return false, ""
	case !g.zeroAt.IsZero() && now.Sub(g.zeroAt) < agyCreditsGrace:
		return false, "" // unreadable now, but it read 0 lately
	case !g.tried:
		return true, "the Google account's AI credit balance has not been read yet"
	default:
		return true, fmt.Sprintf("the Google account's AI credit balance cannot be read (%v) and no reading of 0 is from the last 24 hours", g.readErr)
	}
}

// readSoon has the next check read the balance again, as after a new
// sign-in: the last reading was of the old one.
func (g *agyCreditsGate) readSoon() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.readAt = time.Time{}
}

// refresh reads the balance once and records it.
func (g *agyCreditsGate) refresh() {
	balance, err := g.read(context.Background())
	now := time.Now()
	g.mu.Lock()
	g.reading, g.tried, g.readAt, g.balance, g.readErr = false, true, now, balance, err
	if err == nil {
		// A balance above 0 ends the grace of an older 0: until it reads 0
		// again, an unreadable balance keeps Antigravity out.
		g.zeroAt = time.Time{}
		if balance == 0 {
			g.zeroAt, g.filed = now, false
		}
		if g.file != "" {
			if b, jerr := json.Marshal(agyCreditsRecord{ZeroAt: g.zeroAt}); jerr == nil {
				_ = os.WriteFile(g.file, b, 0o600)
			}
		}
	}
	file := err != nil && !g.filed && (g.zeroAt.IsZero() || now.Sub(g.zeroAt) >= agyCreditsGrace)
	if file {
		g.filed = true
	}
	fault := g.fault
	g.mu.Unlock()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad: Antigravity credit balance: %v\n", err)
	}
	if file && fault != nil {
		fault(context.Background(), err.Error())
	}
}

// signIn is what the gate knows of the Antigravity sign-in: signedOutState
// when there is none or agy said to sign in, "ok" when the last balance
// read worked (which takes a working sign-in), and "" when it cannot tell.
func (g *agyCreditsGate) signIn() string {
	if g.present != nil && !g.present() {
		return signedOutState
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	switch {
	case !g.tried:
		return ""
	case g.readErr == nil:
		return "ok"
	case errors.Is(g.readErr, harnesses.ErrAgyNotSignedIn):
		return signedOutState
	}
	return ""
}

// applyAgyCredits is statuses with Antigravity's state: out while its
// credits gate is shut, signed out without a sign-in, and otherwise what
// the gate's last balance read says of the sign-in, since the broker
// reports no state for Antigravity (vap-saty2). A state the broker or a
// refusal already gave it is kept.
func (s *Server) applyAgyCredits(statuses map[string]harnesses.BrokerProviderStatus, err error) (map[string]harnesses.BrokerProviderStatus, error) {
	if s.agyCredits == nil {
		return statuses, err
	}
	shut, why := s.agyCredits.out(time.Now())
	state := s.agyCredits.signIn()
	if state == signedOutState {
		shut, why = false, ""
	}
	if !shut && (err != nil || state == "" || statuses["antigravity"].State != "") {
		return statuses, err
	}
	out := map[string]harnesses.BrokerProviderStatus{}
	if err == nil && statuses != nil {
		out = maps.Clone(statuses)
	}
	switch {
	case shut:
		out["antigravity"] = harnesses.BrokerProviderStatus{State: creditsState, Detail: why}
	case state == signedOutState:
		out["antigravity"] = harnesses.BrokerProviderStatus{State: state, Detail: harnesses.ErrAgyNotSignedIn.Error()}
	default:
		out["antigravity"] = harnesses.BrokerProviderStatus{State: state}
	}
	return out, nil
}

// fileAgyCreditsFault files one bead in Vapula's own beads (the canary's
// fault database) for an agent to fix the balance reading, unless one is open.
func (s *Server) fileAgyCreditsFault(ctx context.Context, why string) {
	db := s.CanaryConfig().FaultDatabase
	if db == "" {
		return
	}
	beads := adapters.CLIBeadsClient{}
	if open, err := beads.WithLabel(ctx, db, agyCreditsLabel, false); err != nil || len(open) > 0 {
		return
	}
	_, _ = beads.Create(ctx, db, adapters.NewBead{
		Title: "Antigravity is held: its AI credit balance cannot be read",
		Description: "vapulad reads the Google account's AI credit balance with `agy -p /credits` " +
			"(harnesses.ReadAgyCredits) and gives Antigravity no job unless it reads 0 (vap-j235). " +
			"It has not read a balance for 24 hours, so Antigravity jobs are held and frontier agents skip it.\n\n" +
			"Last error: " + why + "\n\n" +
			"Fix the reading (sign-in, agy version, reply shape in ParseAgyCredits). Do not let Antigravity run without a reading of 0.",
		Labels: []string{"bug", agyCreditsLabel},
	})
}
