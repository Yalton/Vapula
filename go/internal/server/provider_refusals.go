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

// signedOutState is the broker state of a provider whose sign-in is
// missing or refused; a provider that refused a job's sign-in is given it.
const signedOutState = "needs-login"

type providerRefusals struct {
	mu    sync.Mutex
	until map[string]time.Time
	// signIn marks the providers whose refusal was their sign-in.
	signIn map[string]bool
}

// note records that provider refused a job for its usage limit at now.
func (r *providerRefusals) note(provider string, now time.Time) {
	r.noteFor(provider, now, false)
}

// noteFor records a refusal at now, for its sign-in when signIn.
func (r *providerRefusals) noteFor(provider string, now time.Time, signIn bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.until == nil {
		r.until, r.signIn = map[string]time.Time{}, map[string]bool{}
	}
	r.until[provider] = now.Add(providerRefusalCooldown)
	r.signIn[provider] = signIn
}

// clear forgets provider's refusal: it was signed in again.
func (r *providerRefusals) clear(provider string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	delete(r.until, provider)
	delete(r.signIn, provider)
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
			delete(r.signIn, p)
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
		if r.signIn[p] {
			out[p] = harnesses.BrokerProviderStatus{State: signedOutState,
				Detail: "refused a job's sign-in; out until it is signed in again or " + until.UTC().Format(time.RFC3339)}
			continue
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

// ProviderSignedOut records that provider refused a job's sign-in (the
// scheduler calls it): it counts as out, like a usage limit, and as signed
// out for WaitsForSignIn.
func (s *Server) ProviderSignedOut(provider string) {
	p := strings.ToLower(strings.TrimSpace(provider))
	if p == "" || p == "local" {
		return
	}
	s.refusals.noteFor(p, s.refusalClock(), true)
}

// WaitsForSignIn reports whether every frontier provider agentID may use is
// out because its sign-in is missing or refused, so its jobs can only wait
// for the owner to sign in again (vap-m8ue).
func (s *Server) WaitsForSignIn(agentID string) bool {
	provs := s.agentProviders(agentID)
	if len(provs) == 0 {
		return false
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		return false
	}
	for _, p := range provs {
		if statuses[p].State != signedOutState {
			return false
		}
	}
	return true
}

// WaitsForProviders reports whether every frontier provider agentID may
// use is out for a reason that passes by itself or by the owner's sign-in:
// out of usage (measured, or a job refused for it), signed out, or out for
// a drill. Its jobs then wait queued and start by themselves, rather than
// going to the owner or an agent (vap-i6ch). A provider in any other state,
// or a broker that cannot be read, does not count as waiting.
func (s *Server) WaitsForProviders(agentID string) bool {
	provs := s.agentProviders(agentID)
	if len(provs) == 0 {
		return false
	}
	statuses, err := s.providerStatuses()
	if err != nil {
		return false
	}
	threshold := 0.0
	if cfg, err := s.settings.Load(); err == nil {
		threshold = cfg.Fleet.UsageThreshold
	}
	for _, p := range provs {
		switch st := statuses[p]; st.State {
		case refusedState, signedOutState, drillState:
		case "ok":
			if !overUsage(statuses, p, threshold) {
				return false
			}
		default:
			return false
		}
	}
	return true
}

// agentProviders is the frontier providers agentID's engine names, as set
// (before any provider out of usage is dropped).
func (s *Server) agentProviders(agentID string) []string {
	cfg, err := s.settings.Load()
	if err != nil {
		return nil
	}
	for _, a := range cfg.Agents {
		if a.ID != agentID && a.Handle != agentID {
			continue
		}
		var out []string
		for p, m := range a.Engine.Models {
			if strings.TrimSpace(m) != "" && p != "local" {
				out = append(out, p)
			}
		}
		if p := strings.TrimSpace(a.Engine.Provider); len(out) == 0 && p != "" && p != "local" && p != "frontier" {
			out = append(out, p)
		}
		return out
	}
	return nil
}
