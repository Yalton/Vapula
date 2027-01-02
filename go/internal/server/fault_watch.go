package server

import (
	"context"
	"net/url"
	"slices"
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
// with no one on it would hide the trouble. vapulad pages the owner for
// the fault beads (agent-fault or canary-fault) still open and unclaimed
// faultWaitAfter after they were filed: every cause newly due in one check
// shares one page, at most one page each faultPageEvery, and a cause the
// owner was already told about within the notice window is not told again
// however its beads come due — one reviewer refusal that stalls two pull
// requests is one trouble on the phone. A bead claimed but not updated for
// faultStaleClaim counts as unclaimed. A closed or freshly claimed bead
// does not page, and a cause whose beads all stopped waiting pages again
// once new ones of it do. A restart forgets what was paged, so only the
// pager's dedup window holds a repeat back then.

const (
	faultWaitAfter  = 3 * time.Hour
	faultStaleClaim = 12 * time.Hour
	faultPageEvery  = time.Hour
	faultCheckEvery = 10 * time.Minute
	// faultNoticeWindow is how long a cause the owner was told about holds
	// a repeat of it back when config.json sets no dedup window: notify's
	// own default (signals.pager.dedup_hours).
	faultNoticeWindow = 12 * time.Hour
)

// faultLabels are the labels of the beads the watch reads.
var faultLabels = []string{agentFaultLabel, "canary-fault"}

type faultWatch struct {
	mu       sync.Mutex
	notified map[string]time.Time // causes the owner was told about, and when
	lastPage time.Time
	// waitAfter replaces faultWaitAfter when set (a test).
	waitAfter time.Duration
	// noticeWindow replaces the pager's dedup window when set (a test).
	noticeWindow time.Duration
}

// WatchFaults pages the owner about fault beads no agent picks up, and files
// one for a watched mailbox nobody reads (mailbox_watch.go), until ctx ends.
// alert nil does neither.
func (s *Server) WatchFaults(ctx context.Context, alert OwnerAlerter) {
	if alert == nil {
		return
	}
	t := time.NewTicker(faultCheckEvery)
	defer t.Stop()
	for {
		s.checkMailboxes(ctx, s.refusalClock())
		s.checkFaults(ctx, alert, s.refusalClock())
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// checkFaults sends one page for the causes of the fault beads waiting
// with no one on them that the owner was not told about within the notice
// window, when the last page was at least faultPageEvery ago. Every cause
// newly due shares that one page; a cause already told is held back, and
// its beads join no later page however the hour gate opens.
func (s *Server) checkFaults(ctx context.Context, alert OwnerAlerter, now time.Time) {
	waiting, err := s.WaitingFaults(ctx, now)
	if err != nil {
		return // the beads cannot be read: filing pages for itself when it fails
	}
	due, causes := s.dueFaults(waiting, now)
	if len(due) == 0 {
		return
	}
	text := waitingFaultText(due, s.waitAfter(), s.SignalsConfig().Helper())
	alert(ctx, "faults-waiting:"+strings.Join(causes, ","), "Vapula: a problem is waiting", text, s.waitingFaultLink(due))
	_ = s.store.RecordAlert(ctx, strings.ReplaceAll(text, "\n", " "), now)
}

// dueFaults are the waiting beads the next page is about and their causes,
// marked as told; none when no page is due. It unlocks by defer: Watch
// recovers a panic, and a lock left behind would stop the restarted watch.
func (s *Server) dueFaults(waiting []adapters.SourceBead, now time.Time) ([]adapters.SourceBead, []string) {
	w := &s.faultWatch
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.notified == nil {
		w.notified = map[string]time.Time{}
	}
	waitingCauses := make(map[string]bool, len(waiting))
	for _, b := range waiting {
		waitingCauses[faultWaitKey(b)] = true
	}
	for c := range w.notified {
		if !waitingCauses[c] {
			delete(w.notified, c) // its beads stopped waiting: a later wait pages again
		}
	}
	window := s.noticeWindow()
	var due []adapters.SourceBead
	var causes []string
	for _, b := range waiting {
		c := faultWaitKey(b)
		if at, ok := w.notified[c]; ok && now.Sub(at) < window {
			continue // the owner was already told about this cause
		}
		due = append(due, b)
		if !slices.Contains(causes, c) {
			causes = append(causes, c)
		}
	}
	if len(due) == 0 || now.Sub(w.lastPage) < faultPageEvery {
		return nil, nil
	}
	for _, c := range causes {
		w.notified[c] = now
	}
	sort.Strings(causes)
	w.lastPage = now
	return due, causes
}

// faultWaitKey is the cause a waiting bead's notification is held back by:
// the cause its fault data section carries (agent_faults.go writes it), or
// its own id when it carries none — a bead filed before the section
// existed, or one whose trouble has no shared cause of its own. Beads of
// one cause page once together however they were filed (vap-i6ch).
func faultWaitKey(b adapters.SourceBead) string {
	if c := adapters.ParseFaultData(b.Description).Cause; c != "" {
		return c
	}
	return b.ID
}

// noticeWindow is how long a cause the owner was told about holds a repeat
// of it back: the pager's dedup window (signals.pager.dedup_hours), so the
// watch and the ledger agree on what "already told" means.
func (s *Server) noticeWindow() time.Duration {
	if s.faultWatch.noticeWindow > 0 {
		return s.faultWatch.noticeWindow
	}
	if h := s.SignalsConfig().Pager.DedupHours; h > 0 {
		return time.Duration(h * float64(time.Hour))
	}
	return faultNoticeWindow
}

// WaitingFaults are the open fault beads no agent has picked up: filed at
// least the wait ago and unclaimed, or claimed and not updated for
// faultStaleClaim. Sorted by id.
func (s *Server) WaitingFaults(ctx context.Context, now time.Time) ([]adapters.SourceBead, error) {
	db, beads := s.faultStore()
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

// waitingFaultText is the page: one plain line per bead — and for a review
// that could not finish, what that means for the work after it — then that
// no agent has picked them up, then what to do, in that order, as whole
// sentences. A batch too long for the pager lists as many faults as fit and
// sums the rest in one sentence, so the last two always arrive (vap-i6ch).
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
	seen := map[string]bool{}
	for _, b := range due {
		entry := faultBeadLine(b)
		if impact := notify.FaultImpact(faultBeadPhase(b.Labels)); impact != "" {
			entry += "\n" + impact // what the failure means for the work, before the action
		}
		// One cause stalling several pull requests in a project reads the
		// same; the owner is told it once, not once per bead (vap-lpuj).
		if seen[entry] {
			continue
		}
		seen[entry] = true
		n := len(entry)
		if len(lines) > 0 {
			n++ // the newline before it
		}
		if used+n > limit {
			omitted++
			continue
		}
		used += n
		lines = append(lines, entry)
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
// names (the beads' fault data sections carry both), "" when none does. A
// page carries one link, and the pull request is where the work shows.
// Only the fault data section is read, never the description around it — a
// canary's error output can carry any line, and a line in it that looks
// like an address is not Vapula's — and only a destination on Vapula's own
// forge or web site is trusted as the owner's click target (vap-i6ch).
func (s *Server) waitingFaultLink(due []adapters.SourceBead) string {
	hosts := faultLinkHosts(s.cfg.ForgeURL, s.cfg.PublicURL)
	for _, address := range []func(adapters.FaultData) string{
		func(d adapters.FaultData) string { return d.PRURL },
		func(d adapters.FaultData) string { return d.JobPage },
	} {
		for _, b := range due {
			if u := address(adapters.ParseFaultData(b.Description)); u != "" && trustedFaultLink(u, hosts) {
				return u
			}
		}
	}
	return ""
}

// faultLinkHosts are the host names of the base URLs Vapula itself runs —
// its forge and its web site — the only ones a fault bead's link may point
// at. A URL that does not parse contributes none.
func faultLinkHosts(baseURLs ...string) []string {
	var hosts []string
	for _, u := range baseURLs {
		if p, err := url.Parse(strings.TrimSpace(u)); err == nil && p.Hostname() != "" {
			hosts = append(hosts, strings.ToLower(p.Hostname()))
		}
	}
	return hosts
}

// trustedFaultLink reports whether u is an address the owner's phone may
// open for a fault: http or https, and on a host Vapula itself runs. Error
// output can name any address; only these are the owner's to tap.
func trustedFaultLink(u string, hosts []string) bool {
	p, err := url.Parse(u)
	if err != nil || (p.Scheme != "http" && p.Scheme != "https") {
		return false
	}
	return slices.Contains(hosts, strings.ToLower(p.Hostname()))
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
