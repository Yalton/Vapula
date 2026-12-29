package server

import (
	"context"
	"strings"
	"sync"
	"time"
)

// Sign-in alerts (vap-i6ch). When a provider's sign-in runs out, the owner
// gets one page that says which provider, which agents wait or switch, and
// what to do, with a link to its Sign in again button. It is not repeated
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

// checkSignIns sends one alert for each provider newly signed out and
// forgets the ones signed in again.
func (s *Server) checkSignIns(ctx context.Context, alert OwnerAlerter) {
	if _, err := s.providerStatuses(); err != nil {
		return // the broker could not be read: say nothing rather than guess
	}
	rows := s.providerSignIns()
	s.signInAlerts.mu.Lock()
	if s.signInAlerts.sent == nil {
		s.signInAlerts.sent = map[string]bool{}
	}
	var due []ProviderSignIn
	for _, row := range rows {
		switch {
		case row.SignedOut && !s.signInAlerts.sent[row.Provider]:
			s.signInAlerts.sent[row.Provider] = true
			due = append(due, row)
		case !row.SignedOut && row.State != "unknown":
			delete(s.signInAlerts.sent, row.Provider)
		}
	}
	s.signInAlerts.mu.Unlock()
	for _, row := range due {
		title, text := signInAlertText(row)
		link := ""
		if s.cfg.PublicURL != "" {
			link = strings.TrimRight(s.cfg.PublicURL, "/") + "/settings?tab=providers"
		}
		alert(ctx, "signin:"+row.Provider, title, text, link)
		_ = s.store.RecordAlert(ctx, strings.ReplaceAll(text, "\n", " "), s.refusalClock())
	}
}

// signInAlertText is the page for a signed-out provider: what happened,
// what it means for the agents, and what to do.
func signInAlertText(row ProviderSignIn) (title, text string) {
	name := shortProviderName(row)
	happened := name + "'s sign-in for the fleet has run out."
	var means []string
	if len(row.Waiting) > 0 {
		means = append(means, agentNames(row.Waiting)+"'s jobs wait until you sign in again.")
	}
	if len(row.Switching) > 0 {
		verb := " uses"
		if len(row.Switching) > 1 {
			verb = " use"
		}
		means = append(means, agentNames(row.Switching)+verb+" another provider meanwhile.")
	}
	if len(means) == 0 {
		means = append(means, "No agent uses "+name+" now, so no job waits for it.")
	}
	do := "Open the link and press Sign in again next to " + name + "."
	if !row.CanSignIn {
		do = "There is no sign-in button for " + name + " yet: ask your agent session to sign it in again on the computer that runs the fleet."
	}
	return "Vapula: sign in to " + name + " again", happened + "\n" + strings.Join(means, " ") + "\n" + do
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

// agentNames joins agent names as "A", "A and B" or "A, B and C".
func agentNames(list []string) string {
	switch len(list) {
	case 0:
		return ""
	case 1:
		return list[0]
	}
	return strings.Join(list[:len(list)-1], ", ") + " and " + list[len(list)-1]
}
