package scheduler

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strings"
	"time"

	"vapula.dev/vapula/internal/store"
)

// A panic in a job's goroutine would end the whole process, and with it every
// other job's supervision (vap-l88us). The job is ended for an agent to look
// at instead; it is not queued again, so it cannot panic in a loop.

// PhaseJobPanicked is how a job ends when Vapula panicked while running it.
const PhaseJobPanicked = "job_panicked"

// Recovered runs fn and returns "" or, when it panicked, what it panicked
// with and where. The whole stack goes to the log only: a fault's text is
// cut to its end, which would lose both.
func Recovered(name string, fn func()) (problem string) {
	defer func() {
		if p := recover(); p != nil {
			fmt.Fprintf(os.Stderr, "vapulad: %s panicked: %v\n%s", name, p, debug.Stack())
			problem = fmt.Sprintf("panic: %v, in %s. The stack is in vapulad's log.", p, panicSite())
		}
	}()
	fn()
	return ""
}

// panicSite is the function and line that panicked, called from the deferred
// function that recovers: the first frame under the runtime's panic frames.
func panicSite() string {
	pcs := make([]uintptr, 32)
	frames := runtime.CallersFrames(pcs[:runtime.Callers(1, pcs)])
	panicking := false
	for {
		f, more := frames.Next()
		inRuntime := strings.HasPrefix(f.Function, "runtime.")
		panicking = panicking || f.Function == "runtime.gopanic"
		if panicking && !inRuntime {
			return fmt.Sprintf("%s (%s:%d)", f.Function, filepath.Base(f.File), f.Line)
		}
		if !more {
			return "an unknown place"
		}
	}
}

// logPanic is deferred in a job's helper goroutine: a panic there ends the
// helper and is logged, and the job goes on.
func logPanic(name string) {
	if p := recover(); p != nil {
		fmt.Fprintf(os.Stderr, "vapulad: %s panicked: %v\n%s", name, p, debug.Stack())
	}
}

// panickedOutcome is how a job that panicked ends. Its work is saved first, as
// for one a restart cannot resume: none of the attempt's cleanup ran, and the
// next start would remove its container and directory.
func (s *Scheduler) panickedOutcome(ctx context.Context, item *store.WorkItem, problem string) ExecutionOutcome {
	outcome := ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseJobPanicked, ErrorDetail: problem}
	if res, ok := s.Executor.(Resumer); ok {
		Recovered("job "+item.ID+" save", func() {
			if note := res.SaveInterrupted(ctx, item); note != "" {
				outcome.ErrorDetail += " " + note
			}
		})
	}
	return outcome
}

// execute runs item's attempt, or holds it before it starts. executorState is
// the state the executor wrote on the thread, "" when it wrote none.
func (s *Scheduler) execute(ctx context.Context, item *store.WorkItem) (outcome ExecutionOutcome, executorState string) {
	jobCtx, untrack := s.Stops.track(withForgeAwayReport(ctx, s.FileAgentFault), itemThreadID(item))
	defer untrack()
	var held bool
	if problem := Recovered("job "+item.ID, func() {
		if outcome, held = s.holdBeforeStart(ctx, item); !held {
			outcome = s.Executor.ExecuteWorkItem(jobCtx, item)
		}
	}); problem != "" {
		return s.panickedOutcome(ctx, item, problem), ""
	}
	if held {
		return outcome, ""
	}
	return outcome, outcome.FinalState
}

// runRecovered is runAsync for a goroutine of its own. A panic after the
// attempt, while its end is dealt with, keeps the end the job had: a merged
// job stays merged. Only one that would be queued again waits for the owner,
// so the same panic does not repeat.
func (s *Scheduler) runRecovered(ctx context.Context, item *store.WorkItem, leaseTTL time.Duration, nowFn func() time.Time) {
	var end ExecutionOutcome
	var written string // the state the executor wrote on the thread, if any
	problem := Recovered("job "+item.ID, func() { s.runAsync(ctx, item, leaseTTL, nowFn, &end, &written) })
	if problem == "" {
		return
	}
	switch end.FinalState {
	case "": // the attempt never returned
		end = s.panickedOutcome(ctx, item, problem)
	case store.WorkStateQueued:
		// The detail may say where unfinished work was saved: it stays.
		written = ""
		end.FinalState, end.Phase, end.ErrorKind = store.WorkStateNeedsOwner, PhaseJobPanicked, ""
		end.ErrorDetail = strings.TrimSpace(end.ErrorDetail + " " + problem)
	}
	stored := end // what will be stored: a waiting follow-up queues the job
	Recovered("job "+item.ID+" follow-up", func() { stored = s.asStored(ctx, item, end) })
	Recovered("job "+item.ID+" bead", func() {
		s.recordBeadOutcome(ctx, item, stored, nowFn)
		if stored.FinalState == store.WorkStateDone && stored.Phase == "merged" {
			s.settleNamedBead(ctx, item, true, stored.PRNumber, stored.PRURL)
		} else if namedBeadEnded(stored) {
			s.releaseNamedBead(ctx, item, stored)
		}
	})
	// Last, as in runAsync: a queued job may be claimed again at once.
	Recovered("job "+item.ID+" end", func() { s.settle(ctx, item, end, written, nowFn()) })
	// Filed here, not through signalEnd, which may be what panicked.
	Recovered("job "+item.ID+" fault report", func() {
		if s.FileAgentFault == nil {
			return
		}
		if err := s.FileAgentFault(ctx, AgentFault{Title: "Vapula crashed while ending a job in " + item.Repo,
			Repo: item.Repo, Phase: PhaseJobPanicked, Detail: problem}); err != nil {
			fmt.Printf("vapulad agent fault not filed item=%s err=%v\n", item.ID, err)
		}
	})
}
