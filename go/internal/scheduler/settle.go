package scheduler

import (
	"context"
	"time"

	"vapula.dev/vapula/internal/store"
)

// skippedBySettling lists the jobs whose end is being stored and cleaned up
// after. A message can queue such a job again while its cleanup still works in
// the job directory, so no attempt may claim it until that is done.
func (s *Scheduler) skippedBySettling() (ids []string) {
	s.settling.Range(func(id, _ any) bool {
		ids = append(ids, id.(string))
		return true
	})
	return ids
}

// asStored is outcome with the state TransitionWorkItem will store for it: a
// message that waited for this end queues the job. A message that arrives
// after this is asked still queues it, with the end already reported.
func (s *Scheduler) asStored(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome) ExecutionOutcome {
	if again, err := s.Store.FollowUpWillOverride(ctx, item.ID, outcome.FinalState, outcome.Phase, outcome.ErrorKind); err == nil && again {
		outcome.FinalState, outcome.Phase, outcome.ErrorKind, outcome.ErrorDetail = store.WorkStateQueued, "follow_up", "", ""
	}
	return outcome
}

// settle stores how item's attempt ended and cleans up after it.
//
// A job asked to be queued is cleaned up before it is queued: once queued,
// the next attempt can start in the same job directory, and a cleanup running
// after it deleted that attempt's clone half way (vap-iexu). If vapulad stops
// in between, the restart finds no job and starts it afresh, as the requeue
// would have. Any other end is stored first, so a restart never runs a
// finished job again, and the cleanup is told what was stored: a message that
// waited for this end queues the job instead (vap-96by2).
func (s *Scheduler) settle(ctx context.Context, item *store.WorkItem, outcome ExecutionOutcome, executorState string, now time.Time) {
	s.settling.Store(item.ID, true)
	defer s.settling.Delete(item.ID)
	cleanup := outcome.Cleanup
	if outcome.FinalState == store.WorkStateQueued && cleanup != nil {
		// A panicking cleanup must not undo or stop the stored end (vap-l88us).
		Recovered("job "+item.ID+" cleanup", func() { cleanup(store.WorkStateQueued) })
		cleanup = nil
	}
	stored, err := s.Store.TransitionWorkItem(ctx, item.ID, outcome.FinalState, outcome.Phase, outcome.ErrorKind,
		outcome.ErrorDetail, now, threadEnd(item, outcome, executorState))
	if err == nil && cleanup != nil {
		Recovered("job "+item.ID+" cleanup", func() { cleanup(stored) })
	}
}

// threadEnd is what the job's thread says after this end. The executor wrote
// it for the state it ended in; only a state the scheduler changed is written
// again, so the job page does not keep the old one (vap-rsir).
func threadEnd(item *store.WorkItem, outcome ExecutionOutcome, executorState string) store.ThreadEnd {
	end := store.ThreadEnd{ID: itemThreadID(item)}
	if outcome.FinalState == executorState {
		return end
	}
	end.State, end.Reason = outcome.FinalState, outcome.ErrorDetail
	end.PRNumber, end.PRURL = outcome.PRNumber, outcome.PRURL
	if end.PRNumber == 0 {
		end.PRNumber, end.PRURL = item.PRNumber, item.PRURL
	} else if end.State != store.WorkStateNeedsOwner {
		end.State = "pr"
	}
	return end
}
