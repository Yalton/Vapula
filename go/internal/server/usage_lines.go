package server

import (
	"context"
	"fmt"
	"log"
	"maps"
	"math"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The usage lines of Vapula's own jobs (vap-3m4zc). Each provider of
// fleet.usage_guard has a weekly line, judged exactly as GET
// /api/v1/usage-guard judges it (judgeUsage), and a five-hour line. Both are
// judged on the last good reading, which counts for max_age_minutes. One
// alert goes out when a reading that a weekly line needs is missing.

// usageOver says which lines a provider is over.
type usageOver struct {
	// week and fiveHour say why each line holds, or are "".
	week, fiveHour string
	// atLimit is true when a window is used up: then no job passes.
	atLimit, fiveHourFull bool
}

func (o usageOver) reason() string {
	if o.week != "" {
		return o.week
	}
	return o.fiveHour
}

// usageLines are the providers over a line, by the source's provider names
// (claude, codex, antigravity).
type usageLines map[string]usageOver

// heldFor is the lines that hold a job with mark (store.UsageMark): all of
// them for background work; the five-hour line for a job the owner asked
// for; none for basic work. A used-up window holds every job.
func (l usageLines) heldFor(mark string) usageLines {
	if mark == "" {
		return l
	}
	out := maps.Clone(l)
	maps.DeleteFunc(out, func(_ string, o usageOver) bool {
		return !o.atLimit && (mark == store.BasicKey || o.fiveHour == "")
	})
	return out
}

// providerOut reports whether provider cannot take background work: the
// broker reports it in a state other than ok, or it is over a line.
func providerOut(statuses map[string]harnesses.BrokerProviderStatus, lines usageLines, provider string) bool {
	if st, ok := statuses[provider]; ok && st.State != "ok" {
		return true
	}
	_, over := lines[provider]
	return over
}

// usageLines judges the lines now. Unreadable settings hold nothing: no job
// can be started without them either.
func (s *Server) usageLines() usageLines {
	file, g, readings, err := s.judgeUsageProviders()
	if err != nil {
		log.Printf("usage guard: judge the lines: %v", err)
		return usageLines{}
	}
	now := s.clock()
	out := usageLines{}
	for _, p := range g.Providers {
		a := file.Providers[p.Name]
		var o usageOver
		if !a.HasRoom {
			o.week = a.Reason
			o.atLimit = a.UsedPercent != nil && *a.UsedPercent >= 100
		}
		if r, ok := readings[p.source()]; ok && now.Sub(r.ReadAt) <= g.maxAge() {
			o.fiveHour, o.fiveHourFull = fiveHourOver(p, r, now)
			o.atLimit = o.atLimit || o.fiveHourFull
		}
		if o != (usageOver{}) {
			out[p.source()] = o
		}
	}
	return out
}

// fiveHourOver says why p's five-hour line holds on reading r, or "".
func fiveHourOver(p UsageGuardProvider, r usageReading, now time.Time) (string, bool) {
	line := p.FiveHourLimitPercent
	passed := r.FiveHourResetsAt != nil && !r.FiveHourResetsAt.After(now)
	if line == nil || r.FiveHour == nil || passed || math.IsNaN(*r.FiveHour) || *r.FiveHour < *line {
		return "", false
	}
	reason := fmt.Sprintf("%s is at %.0f%% of its five-hour window (gate %g%%)", p.source(), *r.FiveHour, *line)
	if r.FiveHourResetsAt != nil {
		reason += "; it resets " + r.FiveHourResetsAt.Local().Format(usageTimeLayout)
	}
	return reason, *r.FiveHour >= 100
}

// usageReadingAlerts remembers the providers already alerted about.
type usageReadingAlerts struct {
	mu   sync.Mutex
	sent map[string]bool
}

// checkUsageReadings sends one alert for each provider with a weekly line
// that an agent uses and whose reading is newly missing or old, and forgets
// those read again. A provider signed out has the sign-in alert instead.
func (s *Server) checkUsageReadings(ctx context.Context, alert OwnerAlerter) {
	file, g, _, err := s.judgeUsageProviders()
	if err != nil {
		return
	}
	cfg, err := s.settings.Load()
	if err != nil {
		return
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		statuses = nil
	}
	used := map[string]bool{}
	for _, a := range cfg.Agents {
		if !a.Archived {
			for _, p := range s.agentProviders(a.ID) {
				used[p] = true
			}
		}
	}
	for _, p := range g.Providers {
		a := file.Providers[p.Name]
		missing := p.LimitPercent != nil && used[p.source()] && statuses[p.source()].State != signedOutState &&
			(a.AgeSeconds == nil || time.Duration(*a.AgeSeconds)*time.Second > g.maxAge())
		s.noteUsageReading(ctx, p.Name, missing, a.Reason, alert)
	}
}

// noteUsageReading alerts when provider's reading goes missing, once, and
// dismisses the alert when it is back.
func (s *Server) noteUsageReading(ctx context.Context, provider string, missing bool, why string, alert OwnerAlerter) {
	name := displayProvider(provider)
	happened := "Vapula cannot read how much of its week " + name + " has used."
	s.readingAlerts.mu.Lock()
	if s.readingAlerts.sent == nil {
		s.readingAlerts.sent = map[string]bool{}
	}
	sent := s.readingAlerts.sent[provider]
	s.readingAlerts.sent[provider] = missing
	s.readingAlerts.mu.Unlock()
	switch {
	case !missing:
		_ = s.store.DismissAlertsStartingWith(ctx, happened)
	case !sent:
		text := happened + " Background jobs on " + name + " wait until it can. " + strings.TrimSpace(why) + "."
		link := ""
		if s.cfg.PublicURL != "" {
			link = strings.TrimRight(s.cfg.PublicURL, "/") + "/settings?tab=providers"
		}
		if alert != nil {
			alert(ctx, "usage-reading:"+provider, "Vapula: no usage reading for "+name, text, link)
		}
		_ = s.store.RecordAlert(ctx, text, s.refusalClock())
	}
}
