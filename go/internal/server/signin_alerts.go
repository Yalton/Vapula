package server

import (
	"context"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// Sign-in alerts (vap-i6ch). When a provider an agent uses has its sign-in
// run out, the owner gets one page that says which provider, that the jobs
// needing it wait, whether other jobs carry on, and what to do, with a link
// to its Sign in again button. It is the only page for those jobs: they
// wait queued and start by themselves after the sign-in. It is not repeated
// while the provider stays signed out; once it is signed in again, a new
// sign-out pages again. A restart forgets what was sent, so the pager's
// dedup window (signals.pager.dedup_hours) is what holds a repeat back then.

// signInCheckEvery is how often vapulad reads the providers' sign-in state
// for alerts.
const signInCheckEvery = 2 * time.Minute

// OwnerAlerter sends an owner alert page (notify.Signals.OwnerAlert).
type OwnerAlerter func(ctx context.Context, key, title, text, link string)

type signInAlerts struct {
	mu   sync.Mutex
	sent map[string]bool // providers paged for their current sign-out
}

// WatchSignIns pages the owner when a provider becomes signed out, until
// ctx ends. alert nil sends nothing.
func (s *Server) WatchSignIns(ctx context.Context, alert OwnerAlerter) {
	if alert == nil {
		return
	}
	t := time.NewTicker(signInCheckEvery)
	defer t.Stop()
	for {
		s.checkSignIns(ctx, alert)
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// checkSignIns sends one alert for each provider newly signed out that an
// agent uses, and forgets the ones signed in again. A provider no agent uses
// does not need the owner now, so it does not page.
func (s *Server) checkSignIns(ctx context.Context, alert OwnerAlerter) {
	statuses, err := s.providerStatuses()
	if err != nil {
		return // the broker could not be read: say nothing rather than guess
	}
	rows := s.providerSignIns()
	s.signInAlerts.mu.Lock()
	if s.signInAlerts.sent == nil {
		s.signInAlerts.sent = map[string]bool{}
	}
	var due, back []ProviderSignIn
	for _, row := range rows {
		switch {
		case row.SignedOut && len(row.Agents) > 0 && !s.signInAlerts.sent[row.Provider]:
			s.signInAlerts.sent[row.Provider] = true
			due = append(due, row)
		case !row.SignedOut && row.State != "unknown":
			delete(s.signInAlerts.sent, row.Provider)
			back = append(back, row)
		}
	}
	s.signInAlerts.mu.Unlock()
	// A provider signed in again no longer needs the owner: its alert leaves
	// the alerts panel (it was still listed after the sign-in, 2026-12-29).
	for _, row := range back {
		_ = s.store.DismissAlertsStartingWith(ctx, signInAlertHappened(row))
	}
	for _, row := range due {
		title, text := signInAlertText(row, s.otherJobsRun(row.Provider, statuses), s.SignalsConfig().Helper())
		link := ""
		if s.cfg.PublicURL != "" {
			link = strings.TrimRight(s.cfg.PublicURL, "/") + "/settings?tab=providers"
		}
		alert(ctx, "signin:"+row.Provider, title, text, link)
		_ = s.store.RecordAlert(ctx, strings.ReplaceAll(text, "\n", " "), s.refusalClock())
	}
}

// otherJobsRun reports whether some agent can still run jobs while
// provider is signed out: a local agent, or one with another provider
// signed in and not out of usage.
func (s *Server) otherJobsRun(provider string, statuses map[string]harnesses.BrokerProviderStatus) bool {
	cfg, err := s.settings.Load()
	if err != nil {
		return false
	}
	lines := s.usageLines()
	for _, a := range cfg.Agents {
		if a.Archived {
			continue
		}
		provs := s.agentProviders(a.ID)
		if len(provs) == 0 {
			return true // a local agent
		}
		for _, p := range provs {
			if p != provider && !providerOut(statuses, lines, p) {
				return true
			}
		}
	}
	return false
}

// signInAlertText is the page for a signed-out provider: what happened,
// what it means for the jobs, and what only the owner can do. helper names
// who helps with a provider that has no button yet.
func signInAlertText(row ProviderSignIn, othersRun bool, helper string) (title, text string) {
	name := shortProviderName(row)
	happened := signInAlertHappened(row)
	means := "Jobs that need " + name + " wait until you sign in."
	if othersRun {
		means += " Other jobs carry on."
	}
	do := "Open the link and press \"Sign in again\" next to " + name + "."
	if !row.CanSignIn {
		do = "There is no button for " + name + " yet. Ask " + helper + " to help you sign in."
	}
	return "Vapula: sign in to " + name + " again", happened + "\n" + means + "\n" + do
}

// signInAlertHappened is the first sentence of a provider's sign-in alert,
// which also finds the alert to clear once the provider is signed in again.
func signInAlertHappened(row ProviderSignIn) string {
	return shortProviderName(row) + "'s sign-in for Vapula has run out."
}

// shortProviderName is the provider's label without its maker in brackets:
// "Codex (OpenAI)" reads "Codex".
func shortProviderName(row ProviderSignIn) string {
	name := row.Label
	if i := strings.Index(name, " ("); i > 0 {
		name = name[:i]
	}
	if name == "" {
		name = row.Provider
	}
	return name
}
