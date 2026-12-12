package server

import (
	"context"
	"fmt"
	"math"
	"net/http"
	"sort"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// The large-job budget (vap-hms8; the owner, 2026-12-12): jobs submitted
// with large: true run unattended on the frontier agent (Nova), at most
// round(daily_cap * (1 - used/100)) a day, where used is the current usage
// of the frontier providers Nova can run on. POST /api/v1/jobs refuses a
// large job past it; GET /api/v1/large-jobs/budget reports it, so a
// dispatcher can ask first.

const defaultLargeJobsDailyCap = 10

// largeBudget is the day's large-job budget, as the API reports it.
type largeBudget struct {
	Day       string                        `json:"day"`
	Timezone  string                        `json:"timezone"`
	DailyCap  int                           `json:"daily_cap"`
	Window    string                        `json:"usage_window"`
	Combine   string                        `json:"combine"`
	UsedPct   float64                       `json:"used_pct"`
	Providers map[string]largeProviderUsage `json:"providers"`
	Budget    int                           `json:"budget"`
	UsedToday int                           `json:"used_today"`
	Remaining int                           `json:"remaining"`
	NextDayAt string                        `json:"next_day_at"`
	dayStart  time.Time
}

type largeProviderUsage struct {
	UsedPct float64 `json:"used_pct"`
	State   string  `json:"state"`
}

func (s *Server) registerLargeBudgetRoute() {
	s.mux.Handle("GET /api/v1/large-jobs/budget", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, err := s.largeJobBudget(r.Context())
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, b)
	})))
}

// largeJobBudget is today's large-job budget and what is left of it.
func (s *Server) largeJobBudget(ctx context.Context) (largeBudget, error) {
	cfg := s.vapulaCfg.LargeJobs
	b := largeBudget{DailyCap: defaultLargeJobsDailyCap, Window: "seven_day", Combine: "mean", Providers: map[string]largeProviderUsage{}}
	if cfg.DailyCap != nil && *cfg.DailyCap >= 0 {
		b.DailyCap = *cfg.DailyCap
	}
	if cfg.UsageWindow != "" {
		b.Window = cfg.UsageWindow
	}
	if cfg.Combine == "min" {
		b.Combine = "min"
	}
	tz, tzName := time.Local, time.Local.String()
	if name := cmpOrStr(cfg.Timezone, s.vapulaCfg.Orchestrator.Timezone); name != "" {
		loaded, err := time.LoadLocation(name)
		if err != nil {
			return b, fmt.Errorf("large_jobs.timezone: %w", err)
		}
		tz, tzName = loaded, name
	}
	local := s.clock().In(tz)
	b.dayStart = time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, tz)
	b.Day, b.Timezone = local.Format("2006-01-02"), tzName
	b.NextDayAt = b.dayStart.AddDate(0, 0, 1).Format(time.RFC3339)

	providers, err := s.frontierProviders()
	if err != nil {
		return b, err
	}
	statuses, statusErr := s.providerStatuses()
	var used []float64
	for _, p := range providers {
		u := largeProviderUsage{UsedPct: 100, State: "unknown"}
		if statusErr == nil {
			if st, ok := statuses[p]; ok {
				u.State = st.State
				if pct, ok := st.Window[b.Window].(float64); st.State == "ok" && ok && !math.IsNaN(pct) {
					u.UsedPct = math.Min(100, math.Max(0, pct))
				}
			}
		}
		b.Providers[p] = u
		used = append(used, u.UsedPct)
	}
	b.UsedPct = combineUsage(used, b.Combine)
	b.Budget = max(0, int(math.Round(float64(b.DailyCap)*(1-b.UsedPct/100))))
	if b.UsedToday, err = s.store.LargeJobsSince(ctx, b.dayStart); err != nil {
		return b, err
	}
	b.Remaining = max(0, b.Budget-b.UsedToday)
	return b, nil
}

// combineUsage is the mean of used, or its smallest value for "min"; 100
// (no budget) when there are no providers.
func combineUsage(used []float64, how string) float64 {
	if len(used) == 0 {
		return 100
	}
	if how == "min" {
		lo := used[0]
		for _, u := range used[1:] {
			lo = math.Min(lo, u)
		}
		return lo
	}
	sum := 0.0
	for _, u := range used {
		sum += u
	}
	return math.Round(sum/float64(len(used))*10) / 10
}

// frontierProviders are the providers the frontier agents can run on (the
// keys of their models), sorted.
func (s *Server) frontierProviders() ([]string, error) {
	cfg, err := s.settings.Load()
	if err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	for _, a := range cfg.Agents {
		if a.Archived || !isFrontierEngine(a.Engine) {
			continue
		}
		for p, m := range a.Engine.Models {
			if strings.TrimSpace(m) != "" {
				seen[p] = true
			}
		}
	}
	out := make([]string, 0, len(seen))
	for p := range seen {
		out = append(out, p)
	}
	sort.Strings(out)
	return out, nil
}

func isFrontierEngine(e EngineSettings) bool {
	rt := strings.TrimSpace(e.Runtime)
	return rt == "auto" || strings.TrimSpace(e.Provider) == "frontier"
}

// isFrontierAgent reports whether agent id names a frontier agent.
func (s *Server) isFrontierAgent(id string) bool {
	cfg, err := s.settings.Load()
	if err != nil {
		return false
	}
	for _, a := range cfg.Agents {
		if a.ID == id {
			return isFrontierEngine(a.Engine)
		}
	}
	return false
}

// writeLargeBudgetRefusal is the 429 for a large job past the day's budget.
func writeLargeBudgetRefusal(w http.ResponseWriter, r *http.Request, b largeBudget) {
	writeJSON(w, http.StatusTooManyRequests, map[string]any{
		"error": fmt.Sprintf("Not submitted: the large-job budget for %s is used: %d of %d (daily cap %d, frontier usage %.1f%%). "+
			"Submit it again after %s.", b.Day, b.UsedToday, b.Budget, b.DailyCap, b.UsedPct, b.NextDayAt),
		"code":         "large_budget_exhausted",
		"large_budget": b,
		"next_day_at":  b.NextDayAt,
		"request_id":   adapters.RequestIDFromContext(r.Context()),
	})
}

func cmpOrStr(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

// clock is s.now, or time.Now when a test has not set it.
func (s *Server) clock() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}

// admitLarge is today's large-job budget, or why contact may not take a
// large job at all.
func (s *Server) admitLarge(ctx context.Context, contact string) (largeBudget, string, error) {
	if !s.isFrontierAgent(contact) {
		return largeBudget{}, "large: true needs a frontier agent (such as Nova) as contact, not " + contact, nil
	}
	b, err := s.largeJobBudget(ctx)
	return b, "", err
}

// countLarge counts the submitted job threadID against b.
func (s *Server) countLarge(ctx context.Context, threadID string, b *largeBudget) error {
	if err := s.store.RecordLargeJob(ctx, threadID, s.clock()); err != nil {
		return fmt.Errorf("job %s was submitted but not counted as large: %w", threadID, err)
	}
	b.UsedToday++
	b.Remaining = max(0, b.Budget-b.UsedToday)
	return nil
}
