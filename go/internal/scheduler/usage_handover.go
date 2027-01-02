package scheduler

import (
	"context"
	"encoding/json"
	"sync"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// PhaseUsageHandover marks a job Vapula stopped because its provider passed
// the five-hour line while it ran. Its work is saved (keepWork) and it
// moves to the next provider, as after a usage limit, but the provider is
// not counted out: it refused nothing (vap-lgmp).
const PhaseUsageHandover = "usage_handover"

// usageCheckEvery is how often a running agent's provider usage is checked.
// The broker's usage is cached for a minute, so checking more often reads
// nothing new.
var usageCheckEvery = time.Minute

// handoverGrace is how long a handover that is due waits for a tool call to
// finish before the agent is stopped anyway: a model that thinks or writes
// for minutes without a tool call is still spending the window.
var handoverGrace = 5 * time.Minute

// usageHandover tracks one agent run: once the job's provider passes the
// usage gate it is due, and the run is stopped at the next turn boundary
// (a tool call that finished, or the end of a turn) or after handoverGrace.
type usageHandover struct {
	mu     sync.Mutex
	reason string
	dueAt  time.Time
	fired  bool
	stop   context.CancelFunc
}

// due records reason the first time the job's provider is past the gate.
func (h *usageHandover) due(reason string, now time.Time) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.reason == "" {
		h.reason, h.dueAt = reason, now
	}
}

// fire stops the run when a handover is due and either at a boundary or
// past its grace; it reports whether the run is stopped.
func (h *usageHandover) fire(boundary bool, now time.Time) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.fired {
		return true
	}
	if h.reason == "" || (!boundary && now.Sub(h.dueAt) < handoverGrace) {
		return false
	}
	h.fired = true
	h.stop()
	return true
}

// result is the reason the run was stopped for, or "" when it was not.
func (h *usageHandover) result() string {
	h.mu.Lock()
	defer h.mu.Unlock()
	if !h.fired {
		return ""
	}
	return h.reason
}

// turnBoundary reports whether ev ends a tool call: the agent asks the model
// again next, so stopping here loses no tool's work.
func turnBoundary(ev harnesses.Event) bool {
	if ev.Kind != "acp_tool_call" {
		return false
	}
	var p struct {
		Status string `json:"status"`
	}
	_ = json.Unmarshal([]byte(ev.Text), &p)
	return p.Status == "completed" || p.Status == "failed"
}

// runAgentUntilHandover runs the job's agent like runAgent, and stops it
// when its provider passes the usage gate (UsageHandover), at the next turn
// boundary. A stopped run ends with OutcomeUsageHandover, so the job goes
// back to the queue with its work saved and moves to the next provider.
func (g GitPipelineExecutor) runAgentUntilHandover(ctx context.Context, item *store.WorkItem, js *jobState, spec harnesses.RunSpec) harnesses.RunResult {
	provider := js.Provider
	if g.UsageHandover == nil || item == nil || provider == "" || provider == "local" {
		return g.runAgent(ctx, js.ThreadID, js.RunTag, spec)
	}
	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	h := &usageHandover{stop: cancel}

	watchDone := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		defer logPanic("job usage watch") // it ends the watch, not vapulad (vap-l88us)
		t := time.NewTicker(usageCheckEvery)
		defer t.Stop()
		for {
			select {
			case <-watchDone:
				return
			case <-runCtx.Done():
				return
			case now := <-t.C:
				if reason := g.UsageHandover(ctx, item, provider); reason != "" {
					h.due(reason, now)
				}
				if h.fire(false, now) {
					return
				}
			}
		}
	}()

	inner := spec.AfterTurn
	spec.AfterTurn = func(turnCtx context.Context, emit func(harnesses.Event)) string {
		if h.fire(true, time.Now()) {
			return ""
		}
		if inner == nil {
			return ""
		}
		return inner(turnCtx, emit)
	}
	res := g.runAgentWatched(runCtx, js.ThreadID, js.RunTag, spec, func(ev harnesses.Event) {
		if turnBoundary(ev) {
			h.fire(true, time.Now())
		}
	})
	close(watchDone)
	wg.Wait()
	if reason := h.result(); reason != "" && ctx.Err() == nil {
		return harnesses.RunResult{Outcome: harnesses.OutcomeUsageHandover, ErrorDetail: reason,
			FinalMessage: res.FinalMessage, Duration: res.Duration}
	}
	return res
}
