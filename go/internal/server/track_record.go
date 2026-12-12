package server

import (
	"math"
	"net/http"
	"sort"

	"vapula.dev/vapula/internal/store"
)

// GET /api/track-record (vap-dqju.10): how the owner treated the pull
// requests the fleet opened, counted per risk level, tier and model over the
// settled ones (scheduler.SettleFleetPulls settles them).

var (
	trackRisks    = []string{"low", "medium", "high", "unrated"}
	trackOutcomes = []string{"merged_unchanged", "merged_owner_commits", "changes_requested", "closed_unmerged", "withdrawn"}
)

func (s *Server) handleTrackRecord(w http.ResponseWriter, r *http.Request) {
	settled, err := s.store.SettledFleetPulls(r.Context())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	open, err := s.store.OpenFleetPulls(r.Context())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	writeJSON(w, http.StatusOK, trackRecord(settled, len(open)))
}

func trackRecord(settled []store.FleetPull, open int) map[string]any {
	var since any
	for _, p := range settled {
		if s, _ := since.(string); since == nil || p.OpenedAt < s {
			since = p.OpenedAt
		}
	}
	return map[string]any{
		"settled": len(settled), "open": open, "since": since,
		"by_risk":  trackGroups(settled, func(p store.FleetPull) string { return p.Risk }, trackRisks),
		"by_tier":  trackGroups(settled, func(p store.FleetPull) string { return p.Tier }, nil),
		"by_model": trackGroups(settled, func(p store.FleetPull) string { return p.Model }, nil),
	}
}

// trackGroups groups rows by key ("unknown" when empty), in order when it is
// given, else sorted.
func trackGroups(rows []store.FleetPull, key func(store.FleetPull) string, order []string) []map[string]any {
	by := map[string][]store.FleetPull{}
	for _, p := range rows {
		k := key(p)
		if k == "" {
			k = "unknown"
		}
		by[k] = append(by[k], p)
	}
	var keys []string
	if order != nil {
		for _, k := range order {
			if _, ok := by[k]; ok {
				keys = append(keys, k)
			}
		}
	} else {
		for k := range by {
			keys = append(keys, k)
		}
		sort.Strings(keys)
	}
	out := make([]map[string]any, 0, len(keys))
	for _, k := range keys {
		out = append(out, trackGroup(k, by[k]))
	}
	return out
}

func trackGroup(key string, rows []store.FleetPull) map[string]any {
	g := map[string]any{"key": key, "total": len(rows)}
	counts := map[string]int{}
	evidence := 0
	var secs, lines []int64
	for _, p := range rows {
		counts[p.Outcome]++
		if p.Evidence {
			evidence++
		}
		if p.MergeSeconds != nil {
			secs = append(secs, *p.MergeSeconds)
		}
		if p.LinesChanged >= 0 {
			lines = append(lines, int64(p.LinesChanged))
		}
	}
	for _, o := range trackOutcomes {
		g[o] = counts[o]
	}
	judged := len(rows) - counts["withdrawn"]
	g["unchanged_rate"] = nil
	if judged > 0 {
		g["unchanged_rate"] = round3(float64(counts["merged_unchanged"]) / float64(judged))
	}
	g["evidence_rate"] = round3(float64(evidence) / float64(len(rows)))
	g["median_merge_seconds"] = median(secs)
	g["median_lines"] = median(lines)
	return g
}

func round3(v float64) float64 { return math.Round(v*1000) / 1000 }

// median is the median as a whole number, or nil for none (Python's
// statistics.median, then int()).
func median(v []int64) any {
	if len(v) == 0 {
		return nil
	}
	sort.Slice(v, func(i, j int) bool { return v[i] < v[j] })
	n := len(v)
	if n%2 == 1 {
		return v[n/2]
	}
	return int64(float64(v[n/2-1]+v[n/2]) / 2)
}
