package server

import (
	"maps"
	"math"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// A frontier agent ("auto" runtime or "frontier" provider, such as Nova)
// names one model per frontier provider (Engine.Models). Each time it is
// resolved, the providers whose usage is at or over fleet.usage_threshold on
// their five-hour or seven-day window are left out, so it runs on a provider
// with usage left; when every one of them is over, it has no provider left
// and runs on its local fallback model (harnesses.ResolveRuntime). The
// owner decided this on 2026-12-12. A provider the broker reports as not
// usable (needs login, error) is left out too. When the broker cannot be
// read at all, every provider is kept, as before this rule.

// usageWindows are the windows a provider's usage is checked on.
var usageWindows = []string{"five_hour", "seven_day"}

// usageCacheTTL is how long a read of the broker's usage is reused.
const usageCacheTTL = 30 * time.Second

type usageCache struct {
	mu   sync.Mutex
	at   time.Time
	data map[string]harnesses.BrokerProviderStatus
	err  error
}

// providerStatuses is the broker's usage per provider, read at most once per
// usageCacheTTL, with each provider that refused a job lately marked out
// (providerRefusals.apply) and each provider of a drill marked out
// (applyDrill), and Antigravity marked out while its credit balance is not
// known to be 0 (applyAgyCredits).
func (s *Server) providerStatuses() (map[string]harnesses.BrokerProviderStatus, error) {
	read := s.usageStatus
	if read == nil {
		read = s.broker.Status
	}
	c := &s.usage
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.at.IsZero() || time.Since(c.at) >= usageCacheTTL {
		c.data, c.err = read()
		c.at = time.Now()
	}
	return s.applyAgyCredits(s.applyDrill(s.refusals.apply(c.data, c.err, s.refusalClock())))
}

// overUsage reports whether provider cannot take work: the broker reports
// it in a state other than ok, or its usage is at or over threshold percent
// on any of usageWindows. A provider the broker does not list, or lists
// without a usage window, is not over.
func overUsage(statuses map[string]harnesses.BrokerProviderStatus, provider string, threshold float64) bool {
	st, ok := statuses[provider]
	if !ok {
		return false
	}
	if st.State != "ok" {
		return true
	}
	if st.Window == nil || threshold <= 0 {
		return false
	}
	for _, w := range usageWindows {
		if pct, ok := st.Window[w].(float64); ok && !math.IsNaN(pct) && pct >= threshold {
			return true
		}
	}
	return false
}

// withUsageLeft is eng with the frontier providers over threshold removed
// from its models; other engines are returned as they are.
// An agent pinned to a provider a drill has out runs on its local fallback,
// as a pinned agent whose provider refused does (vap-htif); drilling is
// whether settings name a drill at all.
func (s *Server) withUsageLeft(eng harnesses.AgentEngine, threshold float64, drilling bool) harnesses.AgentEngine {
	rt, prov := strings.TrimSpace(eng.Runtime), strings.TrimSpace(eng.Provider)
	if p := drillPinnedProvider(EngineSettings{Runtime: rt, Provider: prov}); p != "" && drilling {
		if statuses, err := s.providerStatuses(); err == nil && statuses[p].State == drillState {
			return harnesses.AgentEngine{AgentID: eng.AgentID, Name: eng.Name, Runtime: "auto",
				FallbackModel: eng.FallbackModel, Order: eng.Order, IdleMinutes: eng.IdleMinutes}
		}
		return eng
	}
	if !(rt == "" || rt == "auto" || prov == "frontier") || len(eng.Models) == 0 {
		return eng
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		return eng
	}
	models := maps.Clone(eng.Models)
	for p := range models {
		if overUsage(statuses, p, threshold) {
			delete(models, p)
		}
	}
	eng.Models = models
	return eng
}
