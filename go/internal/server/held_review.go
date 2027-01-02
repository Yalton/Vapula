package server

import (
	"strings"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/scheduler"
)

// Held local PRs (vap-vvgh, scheduler/local_hold.go): the scheduler asks
// which agent can review them now (HeldReviewAgent) and which label they get
// (HeldReviewLabel).

// defaultFallbackOrder is the provider order of the owner's decision of
// 2026-12-13: Claude, then Gemini (Antigravity), then Codex, then the local
// model.
var defaultFallbackOrder = harnesses.DefaultProviderOrder

// fallbackOrder is settings fleet.fallback_order, lower-cased, else
// defaultFallbackOrder.
func fallbackOrder(cfg FleetSettings) []string {
	var order []string
	for _, p := range cfg.Fleet.FallbackOrder {
		if p = strings.ToLower(strings.TrimSpace(p)); p != "" {
			order = append(order, p)
		}
	}
	if len(order) == 0 {
		return defaultFallbackOrder
	}
	return order
}

// HeldReviewLabel is the label of a held PR: settings
// fleet.held_review_label, else scheduler.DefaultHeldReviewLabel; "-" is
// none.
func (s *Server) HeldReviewLabel() string {
	cfg, err := s.settings.Load()
	if err != nil {
		return scheduler.DefaultHeldReviewLabel
	}
	switch l := strings.TrimSpace(cfg.Fleet.HeldReviewLabel); l {
	case "":
		return scheduler.DefaultHeldReviewLabel
	case "-":
		return ""
	default:
		return l
	}
}

// HeldReviewAgent names an agent that can run on a frontier provider now, to
// review the PRs the local model wrote: settings fleet.held_review_agent when
// its provider has usage, else the first active, unpaused agent on the
// frontier providers of the fallback order, in that order, whose provider
// has usage. "" when none can, or when the broker's usage cannot be read: a
// frontier outage is not over until the broker says so.
func (s *Server) HeldReviewAgent() string {
	cfg, err := s.settings.Load()
	if err != nil {
		return ""
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		return ""
	}
	lines := s.usageLines()
	// has reports whether provider can take work. The broker meters Claude
	// and Codex; a provider it does not report (Antigravity) counts as
	// having usage, and a job that hits its limit moves on (fallBack).
	has := func(provider string) bool {
		switch provider {
		case "", "local", "auto", "frontier":
			return false
		}
		if _, metered := statuses[provider]; !metered && provider != "antigravity" {
			return false
		}
		return !providerOut(statuses, lines, provider)
	}
	// runsOn reports whether agent a would run on provider p now.
	runsOn := func(a AgentSettings, p string) bool {
		if a.Archived || a.Paused {
			return false
		}
		e := a.Engine
		if rt, prov := strings.TrimSpace(e.Runtime), strings.TrimSpace(e.Provider); rt == "" || rt == "auto" || prov == "frontier" {
			return strings.TrimSpace(e.Models[p]) != "" && has(p)
		}
		return strings.EqualFold(strings.TrimSpace(e.Provider), p) && has(p)
	}
	order := fallbackOrder(cfg)
	if want := strings.TrimSpace(cfg.Fleet.HeldReviewAgent); want != "" {
		for _, a := range cfg.Agents {
			if a.ID != want && a.Handle != want {
				continue
			}
			for _, p := range order {
				if runsOn(a, p) {
					return a.ID
				}
			}
			return ""
		}
		return ""
	}
	for _, p := range order {
		for _, a := range cfg.Agents {
			if runsOn(a, p) {
				return a.ID
			}
		}
	}
	return ""
}
