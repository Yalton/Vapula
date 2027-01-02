package server

import (
	"fmt"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// The usage gate (vap-dqju.1, vap-3m4zc): an agent pinned to a frontier
// provider does not start new jobs while that provider is over a usage line
// (usage_lines.go): its weekly line, judged as GET /api/v1/usage-guard judges
// it, so a missing or old reading waits too, or its five-hour line. Its queued
// jobs wait, still queued. A job marked as basic or as asked by the owner
// (store.UsageExempt), and one whose past_usage_gate is "on" (or "inherit"
// from an agent with past_usage_gate), waits only when the provider cannot
// take work at all.
//
// A frontier agent such as Nova is never held for one provider: it moves to a
// provider with room, else to its local fallback (withUsageLeft; the owner's
// decision of 2026-12-12). Local agents are never held. A pinned agent whose
// provider refused a job for its usage, or needs the owner to sign in again,
// is held whatever the lines: its jobs wait and start by themselves
// (vap-i6ch); the sign-in alert tells the owner.

// UsageHolds are the agents whose jobs wait for their provider's usage now.
// The scheduler passes them to each claim.
func (s *Server) UsageHolds() store.UsageHolds {
	cfg, err := s.settings.Load()
	if err != nil {
		return nil
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		statuses = nil // unreadable: the lines still hold on the last readings
	}
	lines := s.usageLines()
	holds := store.UsageHolds{}
	for _, a := range cfg.Agents {
		if a.Archived {
			continue
		}
		if hold, ok := s.usageHoldFor(a, statuses, lines, len(cfg.Fleet.DrillFrontierOut) > 0); ok {
			holds[a.ID] = hold
		}
	}
	return holds
}

// usageHoldFor is the hold of agent a, if it has one.
func (s *Server) usageHoldFor(a AgentSettings, statuses map[string]harnesses.BrokerProviderStatus, lines usageLines, drilling bool) (store.UsageHold, bool) {
	if picksProvider(a.Engine) {
		return frontierOutHold(a, statuses, lines)
	}
	prov := pinnedFrontierProvider(a.Engine)
	if drilling {
		prov = drillPinnedProvider(a.Engine)
	}
	if pinnedToAntigravity(a.Engine) {
		// An agent pinned to Antigravity is held while its credits gate is
		// shut, whatever the lines (agy_credits_gate.go), and like any pinned
		// agent while it is signed out or refused a job.
		if s.agyCredits != nil {
			prov = "antigravity"
			if st := statuses[prov]; st.State == creditsState {
				return store.UsageHold{AtLimit: true, Reason: "Gemini (Google Antigravity) is out: " + st.Detail +
					". The job waits, or moves to the next agent on the fallback order"}, true
			}
		} else if prov == "" {
			return lineHold(lines, "antigravity", a.PastUsageGate)
		}
	}
	if prov == "" {
		return store.UsageHold{}, false
	}
	if statuses[prov].State == drillState {
		return store.UsageHold{AtLimit: true, Reason: fmt.Sprintf(
			"%s is out of usage for a drill (settings fleet.drill_frontier_out); the job waits until the drill is cleared", prov)}, true
	}
	if hold, ok := providerOutHold(statuses[prov], prov); ok {
		return hold, true
	}
	return lineHold(lines, prov, a.PastUsageGate)
}

// markedPassesWeekOnly ends the reason of a marked job the five-hour line
// holds.
const markedPassesWeekOnly = ". A job the owner asked for passes only the weekly line"

// lineHold is the hold of an agent pinned to provider while it is over a line.
func lineHold(lines usageLines, provider string, pastGate bool) (store.UsageHold, bool) {
	over, ok := lines[provider]
	if !ok {
		return store.UsageHold{}, false
	}
	hold := store.UsageHold{Reason: "waiting for " + provider + " usage: " + over.reason(),
		AtLimit: over.atLimit, PastGate: pastGate}
	if over.fiveHour != "" {
		hold.MarkedReason = "waiting for " + provider + " usage: " + over.fiveHour + markedPassesWeekOnly
	}
	return hold, true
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
// one of its providers is out: it runs a job safe for the local model on its
// local fallback, and holds the others (UnsafeOnly) until a provider has room
// again (vap-vvgh). A marked or basic job passes while a provider is out only
// by a line that does not hold it.
func frontierOutHold(a AgentSettings, statuses map[string]harnesses.BrokerProviderStatus, lines usageLines) (store.UsageHold, bool) {
	var models []string
	for p, m := range a.Engine.Models {
		if strings.TrimSpace(m) != "" {
			models = append(models, p)
		}
	}
	open := func(held usageLines) bool {
		return slices.ContainsFunc(models, func(p string) bool { return !providerOut(statuses, held, p) })
	}
	if open(lines) {
		return store.UsageHold{}, false
	}
	name := a.Name
	if name == "" {
		name = a.ID
	}
	hold := store.UsageHold{
		Reason: fmt.Sprintf("every frontier provider of %s is out of usage, and this job is not safe for the local model "+
			"(a size:l bead, a large job, or one a lower agent failed); it waits for a frontier provider", name),
		UnsafeOnly: true, AtLimit: !open(lines.heldFor(store.BasicKey)),
	}
	if !open(lines.heldFor(store.OwnerAskedKey)) {
		hold.MarkedReason = hold.Reason + markedPassesWeekOnly
	}
	return hold, true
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

// windowReset is when the broker says window resets, or zero when unknown.
func windowReset(window map[string]any, name string) time.Time {
	resets, _ := window["resets_at"].(map[string]any)
	if v, ok := resets[name].(float64); ok && v > 0 {
		return time.Unix(int64(v), 0)
	}
	return time.Time{}
}
