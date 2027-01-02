package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/store"
)

// alertGaveUp lists an alert for the owner when a job was given up for a
// fault outside the work itself: its worker never launched, or the forge,
// the model server or the credential broker kept failing (the "_exhausted"
// phases). The alert names the job's repo and thread, so the alerts panel
// opens the job (vap-wmv6); the Python controller alerted on launch
// failures the same way.
func (s *Scheduler) alertGaveUp(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome, now time.Time) {
	if outcome.FinalState != store.WorkStateNeedsOwner || !strings.HasSuffix(outcome.Phase, "_exhausted") || store.IsDrill(item.PayloadJSON) {
		return
	}
	what := item.ExternalID
	if what == "" {
		what = item.ID
	}
	msg := fmt.Sprintf("%s %s: %s", item.Repo, what, outcome.ErrorDetail)
	if err := s.Store.RecordJobAlert(ctx, msg, item.Repo, itemThreadID(item), now); err != nil {
		fmt.Printf("vapulad alert failed item=%s err=%v\n", item.ID, err)
	}
}

// signalEnd hands a job's final outcome to the outward signals (vap-yk2y.3):
// a page when only the owner can go on, a feed post for an outcome worth
// reporting, and a bead for an agent for trouble an agent can look into
// (vap-i6ch). A requeued job has not ended and sends nothing.
func (s *Scheduler) signalEnd(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome) {
	// A benchmark task's result is a measurement, not an outcome to report.
	if outcome.FinalState == store.WorkStateQueued || item.SourceKind == SourceKindBench {
		return
	}
	// What the thread will say once the end is stored, after this.
	threadState := store.ThreadStateFor(outcome.FinalState, outcome.Phase, item.PRNumber)
	if store.IsDrill(item.PayloadJSON) {
		// A drill reaches no Inbox, page, feed or bead: the session that
		// submitted it reads its end through the job API.
		s.markEndRoute(ctx, item, notify.RouteDrill, threadState)
		return
	}
	e := s.jobEnd(item, outcome)
	s.routeStop(ctx, item, &e)
	if s.FileAgentFault != nil && s.Signals.ForAgent(e) {
		f := AgentFault{Title: notify.FaultTitle(e), Repo: e.Repo, JobTitle: e.Title, Phase: e.Phase,
			Detail: e.ErrorDetail, PRURL: e.PRURL, JobURL: e.JobURL, Cause: outcome.Cause, Provider: outcome.Provider}
		if err := s.FileAgentFault(ctx, f); err != nil {
			fmt.Printf("vapulad agent fault not filed item=%s err=%v\n", item.ID, err)
		} else {
			s.markEndRoute(ctx, item, notify.RouteFault, threadState)
		}
	}
	s.Signals.JobEnded(ctx, e) // a nil Signals sends nothing
}

// markEndRoute records that item's end went to route, not the owner, so the
// owner's Inbox skips the job while it stays in the state it ended in. A
// route routeStop already recorded for this end is kept.
func (s *Scheduler) markEndRoute(ctx context.Context, item *store.WorkItem, route, state string) {
	threadID := itemThreadID(item)
	if threadID == "" || s.Store == nil {
		return
	}
	if th, err := s.Store.GetThread(ctx, threadID); err != nil || th == nil {
		return
	}
	if r, err := s.Store.ThreadStopRouteOf(ctx, threadID); err != nil || (route != notify.RouteDrill && r != nil && r.State == state) {
		return
	}
	if err := s.Store.SetThreadStopRoute(ctx, threadID, store.ThreadStopRoute{Route: route, State: state}, time.Now()); err != nil {
		fmt.Printf("vapulad end route not recorded item=%s err=%v\n", item.ID, err)
	}
}

// jobEnd is the job's end as the signals see it.
func (s *Scheduler) jobEnd(item *store.WorkItem, outcome ExecutionOutcome) notify.JobEnd {
	var p struct {
		Title       string   `json:"title"`
		Labels      []string `json:"labels"`
		Instruction string   `json:"instruction"`
	}
	_ = json.Unmarshal([]byte(item.PayloadJSON), &p)
	if p.Title == "" && p.Instruction != "" {
		// A direct job has no title: its instruction's first line stands in.
		first, _, _ := strings.Cut(strings.TrimSpace(p.Instruction), "\n")
		if r := []rune(store.CleanAlertText(first)); len(r) > 80 {
			first = string(r[:80]) + "…"
		} else {
			first = string(r)
		}
		p.Title = first
	}
	// A job that failed after opening a pull request links it; a job that
	// ended done links only the pull request it reports.
	prNum, prURL := outcome.PRNumber, outcome.PRURL
	if prNum == 0 && outcome.FinalState != store.WorkStateDone {
		prNum, prURL = item.PRNumber, item.PRURL
	}
	jobURL := ""
	if s.JobLink != nil {
		jobURL = s.JobLink(itemThreadID(item))
	}
	return notify.JobEnd{
		ItemID: item.ID, EndedAt: item.UpdatedAt, SourceKind: item.SourceKind, Repo: item.Repo, ExternalID: item.ExternalID,
		Title: p.Title, Labels: p.Labels, Priority: item.Priority, Attempts: item.Attempts,
		FinalState: outcome.FinalState, Phase: outcome.Phase, ErrorKind: outcome.ErrorKind,
		ErrorDetail: outcome.ErrorDetail, PRNumber: prNum, PRURL: prURL, JobURL: jobURL,
	}
}

// AgentFault is a job that stopped for trouble an agent can look into.
// Title is the bead's (notify.FaultTitle): jobs stopped by one cause outside
// them share it. Cause and Provider say what kind of failure it was when
// the phase alone does not — a review that could not finish: a refusal,
// Vapula's own machinery or no verdict, and the provider a refusal ended on
// — so the bead and the owner's paging key one cause across repositories as
// one trouble, and never take two causes for one (vap-i6ch).
type AgentFault struct {
	Title, Repo, JobTitle, Phase, Detail string
	PRURL, JobURL                        string
	Cause, Provider                      string
	// Lacking is what a blocked job is missing ("a token or login"), for
	// a job sent to an agent for missing access (vap-wulp).
	Lacking string
	// InboxOnFail: when the bead cannot be filed, the owner's Inbox already
	// shows the trouble, so the owner is not paged (vap-wulp).
	InboxOnFail bool
	// Failures are plain lines listing what failed, as they go on the bead
	// (a red default branch files one per failing check, with its run link,
	// vap-5d5n). They are kept as written; Detail is cleaned for a page.
	Failures []string
}

// FaultFiler files one bead for an agent about f; a repeat of an open one
// adds a note to it instead.
type FaultFiler func(ctx context.Context, f AgentFault) error
