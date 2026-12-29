package server

import (
	"fmt"
	"math"
	"strings"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The usage gate (vap-dqju.1): an agent pinned to a frontier provider does
// not start new jobs while that provider's measured usage is at or over
// fleet.usage_threshold on its five-hour or seven-day window, so the rest of
// the subscription stays the owner's. Its queued jobs wait, still queued,
// and start once the window resets. A job whose past_usage_gate is "on" (or
// "inherit" from an agent with past_usage_gate) waits only at 100%.
//
// A frontier agent such as Nova is never held: it moves to a provider with
// usage left, else to its local fallback (withUsageLeft; the owner's
// decision of 2026-12-12). Local agents are never held. A pinned agent
// whose provider refused a job for its usage, or needs the owner to sign
// in again, is held whatever the threshold: its jobs wait and start by
// themselves (vap-i6ch); the sign-in alert tells the owner. Nothing is held
// when the broker cannot be read.

// windowNames are how a usage window is named to the owner.
var windowNames = map[string]string{"five_hour": "five-hour", "seven_day": "seven-day"}

// UsageHolds are the agents whose jobs wait for their provider's usage now,
// read from the broker (cached for usageCacheTTL) and settings.json. The
// scheduler passes them to each claim.
func (s *Server) UsageHolds() store.UsageHolds {
	cfg, err := s.settings.Load()
	if err != nil {
		return nil
	}
	// The usage gate needs a threshold; the frontier-out hold does not (a
	// provider that refused a job is out whatever the threshold).
	gated := cfg.Fleet.UsageThreshold > 0
	var statuses map[string]harnesses.BrokerProviderStatus
	read := false
	holds := store.UsageHolds{}
	drilling := len(cfg.Fleet.DrillFrontierOut) > 0
	for _, a := range cfg.Agents {
		prov := pinnedFrontierProvider(a.Engine)
		if drilling {
			prov = drillPinnedProvider(a.Engine)
		}
		picks := picksProvider(a.Engine)
		// An agent pinned to Antigravity is held while its credits gate is shut,
		// whatever the threshold (agy_credits_gate.go).
		credits := !picks && s.agyCredits != nil && pinnedToAntigravity(a.Engine)
		if credits {
			prov = "antigravity"
		}
		if a.Archived || (prov == "" && !picks) {
			continue
		}
		if !read {
			read = true
			if statuses, err = s.providerStatuses(); err != nil {
				return nil
			}
		}
		if picks {
			if hold, ok := frontierOutHold(a, statuses, cfg.Fleet.UsageThreshold); ok {
				holds[a.ID] = hold
			}
			continue
		}
		if st := statuses[prov]; st.State == creditsState {
			holds[a.ID] = store.UsageHold{AtLimit: true, Reason: "Gemini (Google Antigravity) is out: " + st.Detail +
				". The job waits, or moves to the next agent on the fallback order"}
			continue
		}
		if statuses[prov].State == drillState {
			holds[a.ID] = store.UsageHold{AtLimit: true, Reason: fmt.Sprintf(
				"%s is out of usage for a drill (settings fleet.drill_frontier_out); the job waits until the drill is cleared", prov)}
			continue
		}
		if hold, ok := providerOutHold(statuses[prov], prov); ok {
			holds[a.ID] = hold
			continue
		}
		if !gated {
			continue
		}
		if hold, ok := usageHold(statuses[prov], prov, cfg.Fleet.UsageThreshold); ok {
			hold.PastGate = a.PastUsageGate
			holds[a.ID] = hold
		}
	}
	return holds
}

// providerOutHold is the hold of an agent pinned to a provider that is out
// until its usage comes back or the owner signs it in again: its jobs wait
// queued and start by themselves, rather than starting only to be refused
// (vap-i6ch).
func providerOutHold(st harnesses.BrokerProviderStatus, provider string) (store.UsageHold, bool) {
	switch st.State {
	case refusedState:
		return store.UsageHold{AtLimit: true, Reason: provider + " refused a job for its usage limit; the job waits and starts by itself when it has usage again"}, true
	case signedOutState:
		return store.UsageHold{AtLimit: true, Reason: provider + " needs the owner to sign in again; the job waits and starts by itself afterwards"}, true
	}
	return store.UsageHold{}, false
}

// picksProvider reports whether an agent picks its frontier provider by
// usage (auto runtime or frontier provider, such as Nova) from its models.
func picksProvider(e EngineSettings) bool {
	rt, prov := strings.TrimSpace(e.Runtime), strings.TrimSpace(e.Provider)
	return (rt == "" || rt == "auto" || prov == "frontier") && len(e.Models) > 0
}

// frontierOutHold is the hold of an agent that picks its provider when every
// one of its providers is out of usage: it runs a job safe for the local
// model on its local fallback, and holds the others (UnsafeOnly) until a
// provider has usage again (vap-vvgh).
func frontierOutHold(a AgentSettings, statuses map[string]harnesses.BrokerProviderStatus, threshold float64) (store.UsageHold, bool) {
	for p, m := range a.Engine.Models {
		if strings.TrimSpace(m) != "" && !overUsage(statuses, p, threshold) {
			return store.UsageHold{}, false
		}
	}
	name := a.Name
	if name == "" {
		name = a.ID
	}
	return store.UsageHold{
		Reason: fmt.Sprintf("every frontier provider of %s is out of usage, and this job is not safe for the local model "+
			"(a size:l bead, a large job, or one a lower agent failed); it waits for a frontier provider", name),
		UnsafeOnly: true,
	}, true
}

// pinnedFrontierProvider is the frontier provider an agent always runs on,
// or "" for a local agent or a frontier agent that picks its provider.
func pinnedFrontierProvider(e EngineSettings) string {
	rt, prov := strings.TrimSpace(e.Runtime), strings.TrimSpace(e.Provider)
	if rt == "" || rt == "auto" || prov == "frontier" {
		return ""
	}
	switch prov {
	case "claude", "codex":
		return prov
	}
	return ""
}

// pinnedToAntigravity reports whether an agent always runs on Antigravity.
func pinnedToAntigravity(e EngineSettings) bool {
	rt, prov := strings.TrimSpace(e.Runtime), strings.TrimSpace(e.Provider)
	return rt == "antigravity" || (prov == "antigravity" && rt != "" && rt != "auto")
}

// usageHold is the hold for a provider whose most-used window is at or over
// threshold percent. A provider not ok, or with no measured window, holds
// nothing.
func usageHold(st harnesses.BrokerProviderStatus, provider string, threshold float64) (store.UsageHold, bool) {
	if st.State != "ok" || st.Window == nil {
		return store.UsageHold{}, false
	}
	worst, pct := "", -1.0
	for _, w := range usageWindows {
		if v, ok := st.Window[w].(float64); ok && !math.IsNaN(v) && v >= threshold && v > pct {
			worst, pct = w, v
		}
	}
	if worst == "" {
		return store.UsageHold{}, false
	}
	reason := fmt.Sprintf("waiting for %s usage: %s is at %.0f%% of its %s window (gate %g%%)",
		provider, provider, pct, windowNames[worst], threshold)
	if at := windowReset(st.Window, worst); !at.IsZero() {
		reason += "; it resets " + at.Local().Format("Mon Jan 2 3:04 PM MST")
	}
	return store.UsageHold{Reason: reason, AtLimit: pct >= 100}, true
}

// windowReset is when the broker says window resets, or zero when unknown.
func windowReset(window map[string]any, name string) time.Time {
	resets, _ := window["resets_at"].(map[string]any)
	if v, ok := resets[name].(float64); ok && v > 0 {
		return time.Unix(int64(v), 0)
	}
	return time.Time{}
}
