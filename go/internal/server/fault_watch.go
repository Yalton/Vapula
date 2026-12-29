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
	alert(ctx, "faults-waiting:"+strings.Join(ids, ","), "Vapula: a problem is waiting", text, waitingFaultLink(due))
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

// waitingFaultText is the page: one plain line per bead, then that no agent
// has picked them up, then what to do — in that order, as whole sentences.
// A batch too long for the pager lists as many faults as fit and sums the
// rest in one sentence, so the last two always arrive (vap-i6ch).
func waitingFaultText(due []adapters.SourceBead, wait time.Duration, helper string) string {
	hours := waitHours(wait)
	them := "them"
	if len(due) == 1 {
		them = "it"
	}
	tail := []string{
		"No agent has picked " + them + " up for " + hours + ".",
		"Ask " + helper + " to look at " + them + ".",
	}
	// The tail always arrives: the fault lines share what is left of the
	// pager's limit, reserving room for a summary of the faults that did
	// not fit, at its longest and with the newline before it.
	limit := adapters.NtfyMessageMax - len(tail[0]) - len(tail[1]) - 3 - len(moreWaitingText(len(due)))
	var lines []string
	used, omitted := 0, 0
	for _, b := range due {
		line := faultBeadLine(b)
		n := len(line)
		if len(lines) > 0 {
			n++ // the newline before it
		}
		if used+n > limit {
			omitted++
			continue
		}
		used += n
		lines = append(lines, line)
	}
	if omitted > 0 {
		// Reserved above, so this and the tail fit whatever spilled.
		lines = append(lines, moreWaitingText(omitted))
	}
	return strings.Join(append(lines, tail[0], tail[1]), "\n")
}

// moreWaitingText sums the faults that did not fit on the page in one
// complete sentence (vap-i6ch).
func moreWaitingText(n int) string {
	if n == 1 {
		return "One more problem is waiting too."
	}
	return strconv.Itoa(n) + " more problems are waiting too."
}

// waitingFaultLink is the link for a page about waiting beads: the pull
// request one of them names when any does, and otherwise a job page one
// names (agentFaultBody records both on the bead), "" when none does. A
// page carries one link, and the pull request is where the work shows.
func waitingFaultLink(due []adapters.SourceBead) string {
	for _, label := range []string{faultPRLine, faultJobPageLine} {
		for _, b := range due {
			if u := beadField(b.Description, label); u != "" {
				return u
			}
		}
	}
	return ""
}

// faultBeadLine is the page's plain line for one waiting bead: what failed,
// and in which project when the bead names one. It is written from the
// bead's kind, phase and project, never from its title: a title carries a
// pull request number or the job's own words for the agent's sake, and
// those stay off the phone (vap-i6ch).
func faultBeadLine(b adapters.SourceBead) string {
	for _, l := range b.Labels {
		if kind, ok := strings.CutPrefix(l, "canary-fault:"); ok {
			return "Vapula's daily test job failed: " + strings.ReplaceAll(kind, "_", " ") + "."
		}
	}
	return notify.FaultPhone(faultBeadRepo(b.Description), faultBeadPhase(b.Labels))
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
