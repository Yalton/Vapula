package server

import (
	"context"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/notify"
)

// Fault beads no agent picks up (vap-i6ch). A job's trouble goes to an
// agent as a bead instead of to the owner's phone, so a bead that waits
// with no one on it would hide the trouble. vapulad pages the owner once
// for each fault bead (agent-fault or canary-fault) still open and
// unclaimed faultWaitAfter after it was filed, at most one page each
// faultPageEvery, with every bead then due in that one page. A bead
// claimed but not updated for faultStaleClaim counts as unclaimed. A closed
// or freshly claimed bead does not page. A restart forgets what was paged,
// so only the pager's dedup window holds a repeat back then.

const (
	faultWaitAfter  = 3 * time.Hour
	faultStaleClaim = 12 * time.Hour
	faultPageEvery  = time.Hour
	faultCheckEvery = 10 * time.Minute
)

// faultLabels are the labels of the beads the watch reads.
var faultLabels = []string{agentFaultLabel, "canary-fault"}

type faultWatch struct {
	mu       sync.Mutex
	paged    map[string]bool // bead ids paged
	lastPage time.Time
	// waitAfter replaces faultWaitAfter when set (a test).
	waitAfter time.Duration
}

// WatchFaults pages the owner about fault beads no agent picks up, until
// ctx ends. alert nil sends nothing.
func (s *Server) WatchFaults(ctx context.Context, alert OwnerAlerter) {
	if alert == nil {
		return
	}
	t := time.NewTicker(faultCheckEvery)
	defer t.Stop()
	for {
		s.checkFaults(ctx, alert, s.refusalClock())
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// checkFaults sends one page for the fault beads waiting with no one on
// them, when the last page was at least faultPageEvery ago.
func (s *Server) checkFaults(ctx context.Context, alert OwnerAlerter, now time.Time) {
	waiting, err := s.WaitingFaults(ctx, now)
	if err != nil {
		return // the beads cannot be read: filing pages for itself when it fails
	}
	w := &s.faultWatch
	w.mu.Lock()
	if w.paged == nil {
		w.paged = map[string]bool{}
	}
	open := map[string]bool{}
	var due []adapters.SourceBead
	for _, b := range waiting {
		open[b.ID] = true
		if !w.paged[b.ID] {
			due = append(due, b)
		}
	}
	for id := range w.paged {
		if !open[id] {
			delete(w.paged, id) // closed or claimed: a later wait pages again
		}
	}
	if len(due) == 0 || now.Sub(w.lastPage) < faultPageEvery {
		w.mu.Unlock()
		return
	}
	ids := make([]string, 0, len(due))
	for _, b := range due {
		w.paged[b.ID] = true
		ids = append(ids, b.ID)
	}
	w.lastPage = now
	w.mu.Unlock()
	text := waitingFaultText(due, s.waitAfter(), s.SignalsConfig().Helper())
	alert(ctx, "faults-waiting:"+strings.Join(ids, ","), "Vapula: a problem is waiting", text, "")
	_ = s.store.RecordAlert(ctx, strings.ReplaceAll(text, "\n", " "), now)
}

// WaitingFaults are the open fault beads no agent has picked up: filed at
// least the wait ago and unclaimed, or claimed and not updated for
// faultStaleClaim. Sorted by id.
func (s *Server) WaitingFaults(ctx context.Context, now time.Time) ([]adapters.SourceBead, error) {
	db := s.CanaryConfig().FaultDatabase
	beads := s.faultBeads
	if beads == nil {
		beads = adapters.CLIBeadsClient{}
	}
	seen := map[string]bool{}
	var out []adapters.SourceBead
	for _, label := range faultLabels {
		list, err := beads.WithLabel(ctx, db, label, false)
		if err != nil {
			return nil, err
		}
		for _, b := range list {
			if seen[b.ID] || !faultWaits(b, now, s.waitAfter()) {
				continue
			}
			seen[b.ID] = true
			out = append(out, b)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out, nil
}

func (s *Server) waitAfter() time.Duration {
	if s.faultWatch.waitAfter > 0 {
		return s.faultWatch.waitAfter
	}
	return faultWaitAfter
}

// faultWaits reports whether b waits with no one on it at now.
func faultWaits(b adapters.SourceBead, now time.Time, wait time.Duration) bool {
	switch b.Status {
	case "closed", "deferred":
		return false
	}
	if b.CreatedAt.IsZero() || now.Sub(b.CreatedAt) < wait {
		return false
	}
	claimed := strings.TrimSpace(b.Assignee) != "" || b.Status == "in_progress"
	return !claimed || (!b.UpdatedAt.IsZero() && now.Sub(b.UpdatedAt) >= faultStaleClaim)
}

// waitingFaultText is the page: one plain line per bead, then that no
// agent has picked it up, then what to do.
func waitingFaultText(due []adapters.SourceBead, wait time.Duration, helper string) string {
	var lines []string
	for _, b := range due {
		lines = append(lines, notify.FaultLine(b.Title, b.Labels))
	}
	hours := waitHours(wait)
	if len(due) == 1 {
		lines = append(lines, "No agent has picked it up for "+hours+".", "Ask "+helper+" to look at it.")
	} else {
		lines = append(lines, "No agent has picked them up for "+hours+".", "Ask "+helper+" to look at them.")
	}
	return strings.Join(lines, "\n")
}

// waitHours says the wait as "3 hours", or in minutes below an hour.
func waitHours(d time.Duration) string {
	switch {
	case d < time.Hour:
		return strconv.Itoa(int(d/time.Minute)) + " minutes"
	case d < 2*time.Hour:
		return "1 hour"
	}
	return strconv.Itoa(int(d/time.Hour)) + " hours"
}
