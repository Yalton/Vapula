package scheduler

import (
	"context"
	"errors"
	"sync"

	"vapula.dev/vapula/internal/store"
)

// ErrJobStopped is the cause of a job's context when the operator stopped it.
var ErrJobStopped = errors.New("stopped by operator")

// PhaseStopped is the phase of a job the operator stopped.
const PhaseStopped = "stopped"

// JobStops holds a cancel for each running job, keyed by its thread, so the
// operator's stop ends the job at whatever stage it is in.
type JobStops struct {
	mu      sync.Mutex
	cancels map[string]context.CancelCauseFunc
}

// NewJobStops returns an empty JobStops.
func NewJobStops() *JobStops {
	return &JobStops{cancels: map[string]context.CancelCauseFunc{}}
}

// Stop cancels the running job of threadID and reports whether there was one.
func (j *JobStops) Stop(threadID string) bool {
	if j == nil || threadID == "" {
		return false
	}
	j.mu.Lock()
	cancel := j.cancels[threadID]
	j.mu.Unlock()
	if cancel == nil {
		return false
	}
	cancel(ErrJobStopped)
	return true
}

// track gives the job of threadID a context its Stop cancels; release
// forgets it once the job has ended.
func (j *JobStops) track(ctx context.Context, threadID string) (context.Context, func()) {
	if j == nil || threadID == "" {
		return ctx, func() {}
	}
	ctx, cancel := context.WithCancelCause(ctx)
	j.mu.Lock()
	j.cancels[threadID] = cancel
	j.mu.Unlock()
	return ctx, func() {
		j.mu.Lock()
		delete(j.cancels, threadID)
		j.mu.Unlock()
		cancel(nil)
	}
}

// stopped reports whether ctx was cancelled by the operator's stop.
func stopped(ctx context.Context) bool {
	return errors.Is(context.Cause(ctx), ErrJobStopped)
}

// stoppedOutcome is how a stopped job ends: back to the owner, its bead
// released, nothing published.
func stoppedOutcome(out ExecutionOutcome) ExecutionOutcome {
	return ExecutionOutcome{FinalState: store.WorkStateNeedsOwner, Phase: PhaseStopped, ErrorKind: "stopped",
		ErrorDetail: ErrJobStopped.Error(), PRNumber: out.PRNumber, PRURL: out.PRURL}
}
