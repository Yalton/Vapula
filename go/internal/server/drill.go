package server

import (
	"maps"
	"strings"

	"vapula.dev/vapula/internal/harnesses"
)

// The frontier-out drill (vap-htif): settings fleet.drill_frontier_out names
// frontier providers Vapula treats as out of usage, so the path a real
// frontier outage takes can be shown on purpose. "*" names every frontier
// provider. Each drilled provider is reported out by providerStatuses, so
// frontier agents leave it out of their models (withUsageLeft), the
// frontier-out hold and HeldReviewAgent see it, and an agent pinned to it
// holds its queued jobs and reviews on its local fallback. A review that runs
// on the local model leaves the local model's PR held (vap-vvgh); once the
// setting is cleared, ReviewHeldPRs gives the held PRs a frontier review.
// The setting is empty by default, and nothing changes while it is.

// drillState is the broker state a drilled provider is given, which
// providerOut counts as out.
const drillState = "drill"

// drillDetail says why a drilled provider is out.
const drillDetail = "out for a drill: settings fleet.drill_frontier_out"

// drilledProviders is the set of providers settings fleet.drill_frontier_out
// names, lower-cased, with "*" expanded to every frontier provider: those
// of the fallback order, the default order, the frontier agents' models, the
// pinned agents and the broker's report. Nil when the drill is off.
func drilledProviders(cfg FleetSettings, statuses map[string]harnesses.BrokerProviderStatus) map[string]bool {
	var out map[string]bool
	add := func(p string) {
		p = strings.ToLower(strings.TrimSpace(p))
		switch p {
		case "", "local", "auto", "frontier":
			return
		}
		if out == nil {
			out = map[string]bool{}
		}
		out[p] = true
	}
	for _, p := range cfg.Fleet.DrillFrontierOut {
		if strings.TrimSpace(p) != "*" {
			add(p)
			continue
		}
		for _, q := range harnesses.DefaultProviderOrder {
			add(q)
		}
		for _, q := range fallbackOrder(cfg) {
			add(q)
		}
		for q := range statuses {
			add(q)
		}
		for _, a := range cfg.Agents {
			for q := range a.Engine.Models {
				add(q)
			}
			add(drillPinnedProvider(a.Engine))
		}
	}
	return out
}

// drillPinnedProvider is the provider an agent that does not pick its
// provider runs on, or "" for a local agent or one that picks.
func drillPinnedProvider(e EngineSettings) string {
	rt, prov := strings.TrimSpace(e.Runtime), strings.ToLower(strings.TrimSpace(e.Provider))
	if rt == "" || rt == "auto" || prov == "frontier" || prov == "local" {
		return ""
	}
	return prov
}

// applyDrill marks each drilled provider out in statuses. With the drill on,
// a broker that could not be read (err) gives the drilled providers alone
// and no error, so the drill holds even then.
func (s *Server) applyDrill(statuses map[string]harnesses.BrokerProviderStatus, err error) (map[string]harnesses.BrokerProviderStatus, error) {
	cfg, lerr := s.settings.Load()
	if lerr != nil {
		return statuses, err
	}
	drilled := drilledProviders(cfg, statuses)
	if len(drilled) == 0 {
		return statuses, err
	}
	out := map[string]harnesses.BrokerProviderStatus{}
	if err == nil && statuses != nil {
		out = maps.Clone(statuses)
	}
	for p := range drilled {
		out[p] = harnesses.BrokerProviderStatus{State: drillState, Detail: drillDetail}
	}
	return out, nil
}
