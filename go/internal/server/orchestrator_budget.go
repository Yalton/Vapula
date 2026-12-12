package server

import (
	"fmt"
	"math"
	"net/http"
	"strings"
	"time"
	_ "time/tzdata" // a named orchestrator.timezone loads on a host without zoneinfo

	"vapula.dev/vapula/internal/harnesses"
)

// GET /api/v1/orchestrator/budget (vap-ygek.12; docs/job-api.md): the daily
// brake on unattended orchestrator work, ported from the retired Python
// controller's orchestrator_budget.py. Ancilla's orchestrator sends no work
// unless it answers 200, and picks the frontier provider with the most of
// its daily slice left; the operation map shows it as provider headroom.

const (
	defaultOrchestratorDailyCap = 20
	defaultOrchestratorSlicePct = 7.5
)

// orchestratorProviders are the frontier providers reported, and the
// usage window each is measured on.
var orchestratorProviders = []struct{ name, window string }{
	{"claude", "seven_day"}, {"codex", "seven_day"}, {"antigravity", "quota"},
}

func (s *Server) registerOrchestratorBudgetRoute() {
	s.mux.Handle("GET /api/v1/orchestrator/budget", s.requireAuth(http.HandlerFunc(s.handleOrchestratorBudget)))
}

func (s *Server) handleOrchestratorBudget(w http.ResponseWriter, r *http.Request) {
	cfg := s.vapulaCfg.Orchestrator
	dailyCap := defaultOrchestratorDailyCap
	if cfg.DailyCap != nil && *cfg.DailyCap >= 0 {
		dailyCap = *cfg.DailyCap
	}
	limit := cfg.MaxDailyWeeklyPct
	if limit <= 0 || limit > 100 {
		limit = defaultOrchestratorSlicePct
	}
	// The day is the host's unless config names a zone.
	tz, tzName := time.Local, time.Local.String()
	if cfg.Timezone != "" {
		loaded, err := time.LoadLocation(cfg.Timezone)
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, "orchestrator.timezone: "+err.Error(), "", nil)
			return
		}
		tz, tzName = loaded, cfg.Timezone
	}
	now := time.Now()
	if s.now != nil {
		now = s.now()
	}
	local := now.In(tz)
	day := local.Format("2006-01-02")
	dayStart := time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, tz)

	frontier, err := s.frontierAgentIDs()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	used, err := s.store.HandoffJobsSince(r.Context(), dayStart, frontier)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}

	statusOf := s.usageStatus
	if statusOf == nil {
		statusOf = s.broker.Status
	}
	statuses, statusErr := statusOf()
	providers := map[string]any{}
	for _, p := range orchestratorProviders {
		slice := map[string]any{
			"provider": p.name, "day": day, "measured": false, "available": false,
			"baseline_pct": nil, "current_pct": nil, "headroom_pct": nil, "burned_pct": nil, "remaining_pct": nil,
			"limit_pct": limit, "reason": "",
		}
		providers[p.name] = slice
		current, resetAt, why := providerPercent(statuses, statusErr, p.name, p.window)
		if why != "" {
			slice["reason"] = why
			continue
		}
		baseline, err := s.store.OrchestratorBaseline(r.Context(), day, p.name, current, resetAt, now)
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		burned := round4(math.Max(0, current-baseline))
		slice["measured"] = true
		slice["available"] = burned < limit
		slice["baseline_pct"] = round4(baseline)
		slice["current_pct"] = round4(current)
		slice["headroom_pct"] = round4(math.Max(0, 100-current))
		slice["burned_pct"] = burned
		slice["remaining_pct"] = round4(math.Max(0, limit-burned))
		if burned >= limit {
			slice["reason"] = fmt.Sprintf("%s daily orchestrator slice reached (%.1f%%/%.1f%% of its window for %s); work waits until the next day",
				p.name, burned, limit, day)
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"day": day, "timezone": tzName, "daily_cap": dailyCap, "used_today": used,
		"remaining_runs": max(0, dailyCap-used), "max_daily_weekly_pct": limit, "providers": providers,
	})
}

// providerPercent is provider's usage percent on window (falling back to
// seven_day, then quota) and its reset time, or why it cannot be read.
func providerPercent(statuses map[string]harnesses.BrokerProviderStatus, statusErr error, provider, window string) (float64, *float64, string) {
	if statusErr != nil {
		return 0, nil, "usage unknown: " + statusErr.Error()
	}
	st, ok := statuses[provider]
	if !ok || st.State != "ok" || st.Window == nil {
		why := provider + " usage window unavailable"
		if ok && st.Detail != "" {
			why += ": " + st.Detail
		} else if ok && st.State != "" && st.State != "ok" {
			why += ": " + st.State
		}
		return 0, nil, why
	}
	for _, key := range []string{window, "seven_day", "quota"} {
		pct, ok := st.Window[key].(float64)
		if !ok || math.IsNaN(pct) || pct < 0 || pct > 100 {
			continue
		}
		var reset *float64
		if resets, _ := st.Window["resets_at"].(map[string]any); resets != nil {
			if at, ok := resets[key].(float64); ok {
				reset = &at
			}
		}
		return pct, reset, ""
	}
	return 0, nil, provider + " usage percentage missing"
}

// frontierAgentIDs are the agents whose handoff jobs count toward the daily
// cap: every agent not on the local model.
func (s *Server) frontierAgentIDs() ([]string, error) {
	cfg, err := s.settings.Load()
	if err != nil {
		return nil, err
	}
	var out []string
	for _, a := range cfg.Agents {
		if !strings.EqualFold(a.Engine.Provider, "local") {
			out = append(out, a.ID)
		}
	}
	return out, nil
}

func round4(f float64) float64 { return math.Round(f*1e4) / 1e4 }
