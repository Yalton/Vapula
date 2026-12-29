package server

import (
	"context"
	"fmt"
	"log"
	"strings"
	"time"

	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/ownertext"
	"vapula.dev/vapula/internal/store"
)

// feedSummaryWait bounds how long a job's end waits for its feed summary;
// past it the post carries the fixed sentence.
const feedSummaryWait = 10 * time.Second

// The plain summary the owner reads first about a stopped job (vap-xw46):
// in the Inbox and on the job page banner, with the full report behind
// Details. The fleet's own model drafts it (ownertext.LocalModel); until a
// draft is ready, or when the model is down or breaks a rule, a fixed
// sentence for the kind of stop stands in.

// summaryStates are the thread states the owner gets a summary for.
var summaryStates = map[string]bool{
	"needs_owner": true, "needs-you": true, "stalled": true, "usage-wait": true, "blocked": true, "failed": true,
}

// WithSummaryWriter drafts summaries with w instead of the local model
// (tests); nil always uses the fixed sentences.
func WithSummaryWriter(w ownertext.Writer) Option {
	return func(s *Server) { s.summaries = ownertext.NewSummaries(w, log.Printf) }
}

// newSummaries drafts on the fleet's model server, when one is set up.
func (s *Server) newSummaries() *ownertext.Summaries {
	if strings.TrimSpace(s.cfg.ModelBaseURL) == "" {
		return ownertext.NewSummaries(nil, nil)
	}
	return ownertext.NewSummaries(ownertext.LocalModel{BaseURL: s.cfg.ModelBaseURL, APIKey: s.cfg.ModelAPIKey, Model: s.cfg.ModelID}, log.Printf)
}

// threadFacts are what a thread's summary is written from: the thread, and
// its work item's phase when it has one.
func (s *Server) threadFacts(ctx context.Context, th store.Thread) ownertext.Facts {
	f := ownertext.Facts{Repo: th.Repo, Title: th.Title, Instruction: th.Instruction, State: th.State, Detail: th.Reason}
	if s.store != nil && th.ID != "" {
		if item, ok, err := s.store.WorkItemByID(ctx, "direct:"+th.ID); err == nil && ok {
			f.Phase, f.ErrorKind = item.Phase, item.ErrorKind
		}
	}
	return f
}

// ownerSummary is th's summary and the cue that leads it; ownertext.CueFYI
// marks a stop that needs nothing from the owner. Both are "" for a thread
// that has not stopped.
func (s *Server) ownerSummary(ctx context.Context, th store.Thread) (string, string) {
	if !summaryStates[th.State] {
		return "", ""
	}
	f := s.threadFacts(ctx, th)
	return s.summaries.Summary(ownertext.Key(th.ID, f), f), ownertext.Cue(f)
}

// JobSummary is the summary of a job's end for the outcome feed, drafted
// within feedSummaryWait (notify.Signals.Summary), led by its cue.
func (s *Server) JobSummary(ctx context.Context, e notify.JobEnd) string {
	f := ownertext.Facts{Repo: e.Repo, Title: e.Title, State: e.FinalState, Phase: e.Phase, ErrorKind: e.ErrorKind, Detail: e.ErrorDetail}
	return ownertext.Cue(f) + ": " + s.summaries.Now(ctx, ownertext.Key(fmt.Sprintf("%s:%d", e.ItemID, e.Attempts), f), f, feedSummaryWait)
}
