package scheduler

import (
	"context"
	"fmt"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/store"
)

// PhaseStartCap ends a job that was started as often as a job may be
// (vap-oxa29). It goes to an agent as a fault bead like any other stop.
const PhaseStartCap = "start_cap"

// holdBeforeStart ends a claimed job that must not get a worker.
func (s *Scheduler) holdBeforeStart(ctx context.Context, item *store.WorkItem) (ExecutionOutcome, bool) {
	if outcome, held := s.handsOnHold(item); held {
		return outcome, true
	}
	return s.startCapHold(ctx, item)
}

// startCapHold stops a claimed job that has used up its starts, before a
// worker starts. A job can be queued again by a provider change, the ladder,
// a held pull request's review or a restart, each with its own limit, and
// round them it need never end. work_items.attempts counts every claim since
// a person last asked for the job to run, so it bounds them all.
func (s *Scheduler) startCapHold(ctx context.Context, item *store.WorkItem) (ExecutionOutcome, bool) {
	most := s.MaxStarts
	if most <= 0 {
		most = config.DefaultLimits().MaxStarts
	}
	// A reattached job is the start already counted, not a new one.
	if isResume(ctx) || item.Attempts <= most {
		return ExecutionOutcome{}, false
	}
	detail := fmt.Sprintf("Vapula stopped this job: it was started %d times without finishing, the most one job may be, "+
		"so it was not started again. Its thread shows how each start ended; Retry gives it its starts back.", item.Attempts-1)
	if threadID := itemThreadID(item); threadID != "" {
		_ = s.Store.UpdateThreadResult(ctx, threadID, store.WorkStateNeedsOwner, detail, item.PRNumber, item.PRURL)
	}
	return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseStartCap, ErrorKind: PhaseStartCap, ErrorDetail: detail}, true
}

// providersAway reports whether every provider agentID may use is out of
// usage or signed out, and whether a sign-in is what it waits for.
func (s *Scheduler) providersAway(agentID string) (away, signIn bool) {
	signIn = s.WaitsForSignIn != nil && s.WaitsForSignIn(agentID)
	return signIn || (s.WaitsForProviders != nil && s.WaitsForProviders(agentID)), signIn
}

// uncountStartIfWaiting takes back item's start when the run ended because
// the job now waits for a provider: a wait is not a start.
func (s *Scheduler) uncountStartIfWaiting(ctx context.Context, item *store.WorkItem) {
	if away, _ := s.providersAway(item.AgentID); away {
		_ = s.Store.UncountStart(ctx, item.ID)
	}
}
