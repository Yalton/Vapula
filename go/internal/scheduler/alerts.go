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
	if outcome.FinalState != store.WorkStateNeedsOwner || !strings.HasSuffix(outcome.Phase, "_exhausted") {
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
// a page when the owner is needed, a feed post for an outcome worth
// reporting. A requeued job has not ended and sends nothing.
func (s *Scheduler) signalEnd(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome) {
	// A benchmark task's result is a measurement, not an outcome to report.
	if s.Signals == nil || outcome.FinalState == store.WorkStateQueued || item.SourceKind == SourceKindBench {
		return
	}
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
	s.Signals.JobEnded(ctx, notify.JobEnd{
		ItemID: item.ID, SourceKind: item.SourceKind, Repo: item.Repo, ExternalID: item.ExternalID,
		Title: p.Title, Labels: p.Labels, Priority: item.Priority, Attempts: item.Attempts,
		FinalState: outcome.FinalState, Phase: outcome.Phase, ErrorKind: outcome.ErrorKind,
		ErrorDetail: outcome.ErrorDetail, PRNumber: prNum, PRURL: prURL, JobURL: jobURL,
	})
}

// AgentFault is a job that stopped for Vapula's own trouble, for an agent
// to look into.
type AgentFault struct {
	Repo, JobTitle, Phase, Detail string
	PRNumber                      int
	PRURL, JobURL                 string
}

// FaultFiler files one bead for an agent about f; a repeat of an open one
// adds a note to it instead.
type FaultFiler func(ctx context.Context, f AgentFault) error

// fileAgentFault hands a job that stopped in one of notify.AgentPhases to
// an agent, in place of the owner's page.
func (s *Scheduler) fileAgentFault(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome) {
	if s.FileAgentFault == nil || outcome.FinalState != store.WorkStateNeedsOwner || !notify.AgentPhases[outcome.Phase] {
		return
	}
	var p struct {
		Title string `json:"title"`
	}
	_ = json.Unmarshal([]byte(item.PayloadJSON), &p)
	f := AgentFault{Repo: item.Repo, JobTitle: p.Title, Phase: outcome.Phase, Detail: outcome.ErrorDetail,
		PRNumber: outcome.PRNumber, PRURL: outcome.PRURL}
	if f.PRNumber == 0 {
		f.PRNumber, f.PRURL = item.PRNumber, item.PRURL
	}
	if s.JobLink != nil {
		f.JobURL = s.JobLink(itemThreadID(item))
	}
	if err := s.FileAgentFault(ctx, f); err != nil {
		fmt.Printf("vapulad agent fault not filed item=%s err=%v\n", item.ID, err)
	}
}
