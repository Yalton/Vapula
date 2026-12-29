package server

import (
	"maps"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
)

// The broker meters Claude and Codex, not Antigravity, so the fleet learns
// that Antigravity is out of usage only when it refuses a job. A provider
// that refused a job for its usage limit counts as out for
// providerRefusalCooldown: frontier agents leave it out of their models
// (withUsageLeft), the frontier-out hold sees it (UsageHolds) and no held
// PR is given to it (HeldReviewAgent). Its usage may have reset by then;
// if not, the next job it refuses marks it out again (vap-vvgh).

// providerRefusalCooldown is how long a provider that refused a job for its
// usage limit counts as out.
const providerRefusalCooldown = time.Hour

// refusedState is the broker state a refused provider is given, which
// overUsage counts as out.
const refusedState = "usage_limit"

type providerRefusals struct {
	mu    sync.Mutex
	until map[string]time.Time
}

// note records that provider refused a job for its usage limit at now.
func (r *providerRefusals) note(provider string, now time.Time) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.until == nil {
		r.until = map[string]time.Time{}
	}
	r.until[provider] = now.Add(providerRefusalCooldown)
}

// apply is statuses with each provider still in its cooldown at now marked
// out. When the broker could not be read (err), the refusals alone are
// returned with no error if there are any, so a refused provider stays out
// while the broker is down.
func (r *providerRefusals) apply(statuses map[string]harnesses.BrokerProviderStatus, err error, now time.Time) (map[string]harnesses.BrokerProviderStatus, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	var out map[string]harnesses.BrokerProviderStatus
	for p, until := range r.until {
		if !now.Before(until) {
			delete(r.until, p)
			continue
		}
		if out == nil {
			if err == nil {
				out = maps.Clone(statuses)
			}
			if out == nil {
				out = map[string]harnesses.BrokerProviderStatus{}
			}
		}
		out[p] = harnesses.BrokerProviderStatus{State: refusedState,
			Detail: "refused a job for its usage limit; out until " + until.UTC().Format(time.RFC3339)}
	}
	if out == nil {
		return statuses, err
	}
	return out, nil
}

// ProviderRefused records that provider refused a job for its usage or
// rate limit (the scheduler calls it); the local model is never out.
func (s *Server) ProviderRefused(provider string) {
	p := strings.ToLower(strings.TrimSpace(provider))
	if p == "" || p == "local" {
		return
	}
	s.refusals.note(p, s.refusalClock())
}

// refusalClock is the time refusals are noted and expired at.
func (s *Server) refusalClock() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}
