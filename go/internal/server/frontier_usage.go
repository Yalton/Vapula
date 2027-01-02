package server

import (
	"maps"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// A frontier agent ("auto" runtime or "frontier" provider, such as Nova)
// names one model per frontier provider (Engine.Models). Each time it is
// resolved, the providers over a usage line (usage_lines.go) are left out, so it runs on a provider
// with usage left; when every one of them is over, it has no provider left
// and runs on its local fallback model (harnesses.ResolveRuntime). The
// owner decided this on 2026-12-12. A provider the broker reports as not
// usable (needs login, error) is left out too. When the broker cannot be
// read at all, every provider is kept, as before this rule.

// usageCacheTTL is how long a read of the broker's usage is reused.
const usageCacheTTL = 30 * time.Second

type usageCache struct {
	mu   sync.Mutex
	at   time.Time
	data map[string]harnesses.BrokerProviderStatus
	err  error
}

// brokerStatus is the broker's status op, read at most once per
// usageCacheTTL, without the marks providerStatuses adds: the usage guard
// reports what was really read.
func (s *Server) brokerStatus() (map[string]harnesses.BrokerProviderStatus, error) {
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
	return c.data, c.err
}

// providerStatuses is the broker's usage per provider, with each provider
// that refused a job lately marked out (providerRefusals.apply) and each
// provider of a drill marked out (applyDrill), and Antigravity marked out
// while its credit balance is not known to be 0 (applyAgyCredits).
func (s *Server) providerStatuses() (map[string]harnesses.BrokerProviderStatus, error) {
	data, err := s.brokerStatus()
	return s.applyAgyCredits(s.applyDrill(s.refusals.apply(data, err, s.refusalClock())))
}

// withUsageLeft is eng with the frontier providers that are out removed
// from its models; other engines are returned as they are.
// An agent pinned to a provider a drill has out runs on its local fallback,
// as a pinned agent whose provider refused does (vap-htif); drilling is
// whether settings name a drill at all.
func (s *Server) withUsageLeft(eng harnesses.AgentEngine, lines usageLines, drilling bool) harnesses.AgentEngine {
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
		statuses = nil // the last good readings still hold their lines
	}
	models := maps.Clone(eng.Models)
	for p := range models {
		if providerOut(statuses, lines, p) {
			delete(models, p)
		}
	}
	eng.Models = models
	return eng
}
