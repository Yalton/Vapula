package harnesses

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync/atomic"
	"time"
)

// RunOutcome classifies how a worker harness session terminated.
type RunOutcome string

const (
	OutcomeCompleted       RunOutcome = "completed"
	OutcomeIdleTimeout     RunOutcome = "idle_timeout"
	OutcomeStartupEnvError RunOutcome = "startup_env_error"
	OutcomeCancelled       RunOutcome = "cancelled"
	OutcomeFailed          RunOutcome = "failed"
	// OutcomeOOM means the kernel's memory-cgroup OOM killer killed the agent
	// (or a process it ran) inside the worker container.
	OutcomeOOM RunOutcome = "oom"
	// OutcomeModelUnavailable means the model server kept failing turns past
	// the retry window; the job goes back to the queue, uncharged.
	OutcomeModelUnavailable RunOutcome = "model_unavailable"
	// OutcomeModelDegenerate means the model's output degenerated (it kept
	// repeating itself with no tool call, in a fresh session too); the job
	// fails with the reason and does not run on that model again (vap-39xd).
	OutcomeModelDegenerate RunOutcome = "model_degenerate"
	// OutcomeUsageLimit means the provider refused the agent for its usage
	// or rate limit; the job moves to another provider's agent.
	OutcomeUsageLimit RunOutcome = "usage_limit"
	// OutcomeBrokerRefused means Vapula's own credential broker refused the
	// agent's request (a stale or spent grant, too many requests at once, a
	// vendor outage); the job runs again with a fresh grant.
	OutcomeBrokerRefused RunOutcome = "broker_refused"
	// OutcomeBrokerPolicy means the broker refused a request the fleet's own
	// rules do not allow (a model or route it does not forward). Running
	// again cannot help, so the job goes to the owner with the reason.
	OutcomeBrokerPolicy RunOutcome = "broker_policy"
	// OutcomeUsageHandover means Vapula stopped the agent because its
	// provider passed the usage threshold while the job ran; the job's work
	// is saved and it moves to the next provider (vap-lgmp). The provider
	// did not refuse anything, so it is not a provider failure.
	OutcomeUsageHandover RunOutcome = "usage_handover"
)

// ErrStartupEnv marks a container/plugin/auth boot failure (never charged to the model).
var ErrStartupEnv = errors.New("harness startup environment error")

// ErrWorkerOOM marks a run that ended because the worker container hit its
// memory limit and the kernel OOM-killed a process inside it.
var ErrWorkerOOM = errors.New("worker ran out of memory")

// Event is one streamed activity or message frame from a harness session.
type Event struct {
	ID        string         `json:"id"`
	Kind      string         `json:"kind"`
	Tool      string         `json:"tool,omitempty"`
	Text      string         `json:"text,omitempty"`
	Payload   map[string]any `json:"payload,omitempty"`
	Timestamp time.Time      `json:"timestamp"`
}

// EventSink receives streamed events and resets idle timers on every call.
type EventSink func(Event)

// RunSpec configures one container harness run for a bead, direct task, or team piece.
type RunSpec struct {
	WorkerName   string
	Runtime      string // "opencode" | "claude" | "antigravity" | "cli"
	Provider     string
	Model        string
	Image        string
	WorkspaceDir string
	// ControlDir is the job's control directory on the host, outside the
	// workspace: the agent's request and output logs (see agent_files.go).
	ControlDir  string
	Prompt      string
	BrokerURL   string
	BrokerToken string
	IdleTimeout time.Duration
	Env         map[string]string
	// AfterTurn runs each time the agent ends a turn with nothing queued. It
	// may run checks in the worker container, sending their output through
	// emit (which keeps the idle timer alive), and returns a follow-up prompt
	// for the same session, or "" to end the run.
	AfterTurn func(ctx context.Context, emit func(Event)) string
	// RunName names a later agent run in the same worker, such as a CI
	// repair round: its files in the control directory are kept apart from
	// the first run's, so the run starts with Prompt instead of reattaching
	// to the first run. A Claude run continues the worker's conversation.
	// Empty is the job's first run.
	RunName string
	// FreshSession starts a named run in a new conversation, even on Claude
	// Code: a PR reviewer must not read the author's (vap-fx5p).
	FreshSession bool
}

// RunResult summarizes a completed or terminated harness run.
type RunResult struct {
	Outcome      RunOutcome
	FinalMessage string
	ErrorDetail  string
	Duration     time.Duration
}

// Driver executes one coding-agent session inside an isolated container.
type Driver interface {
	Run(ctx context.Context, spec RunSpec, sink EventSink) RunResult
}

// RunWithLimits executes fn under an idle-activity bound. There is no
// wall-clock limit: a worker that keeps working runs until it finishes.
func RunWithLimits(
	parent context.Context,
	idleTimeout time.Duration,
	fn func(ctx context.Context, touch func()) RunResult,
) RunResult {
	start := time.Now()
	runCtx, cancel := context.WithCancel(parent)
	defer cancel()

	var idleFired atomic.Bool

	activityCh := make(chan struct{}, 1)
	touch := func() {
		select {
		case activityCh <- struct{}{}:
		default:
		}
	}

	doneCh := make(chan struct{})
	if idleTimeout > 0 {
		go func() {
			timer := time.NewTimer(idleTimeout)
			defer timer.Stop()
			for {
				select {
				case <-doneCh:
					return
				case <-activityCh:
					if !timer.Stop() {
						select {
						case <-timer.C:
						default:
						}
					}
					timer.Reset(idleTimeout)
				case <-timer.C:
					idleFired.Store(true)
					cancel()
					return
				}
			}
		}()
	}

	res := fn(runCtx, touch)
	close(doneCh)
	res.Duration = time.Since(start)

	// An idle stop kills the container, so the agent's stream ends with a bare
	// EOF; name the limit first so the stop is not mistaken for a crash.
	if res.Outcome == "" || res.Outcome == OutcomeCancelled || res.Outcome == OutcomeFailed {
		if idleFired.Load() {
			res.Outcome = OutcomeIdleTimeout
			res.ErrorDetail = limitDetail(fmt.Sprintf("worker was stopped after %s with no activity (idle timeout)", idleTimeout), res.ErrorDetail)
		} else if parent.Err() != nil {
			res.Outcome = OutcomeCancelled
		}
	}
	return res
}

func limitDetail(reason, prior string) string {
	if prior == "" {
		return reason
	}
	return reason + " (stream ended: " + prior + ")"
}

// failedRunResult classifies a backend error into a RunResult outcome.
func failedRunResult(err error) RunResult {
	switch {
	case errors.Is(err, ErrStartupEnv):
		return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: err.Error()}
	case errors.Is(err, ErrWorkerOOM):
		return RunResult{Outcome: OutcomeOOM, ErrorDetail: err.Error()}
	case errors.Is(err, ErrModelDegenerate):
		return RunResult{Outcome: OutcomeModelDegenerate, ErrorDetail: err.Error()}
	case errors.Is(err, ErrModelRefused):
		return RunResult{Outcome: OutcomeModelRefused, ErrorDetail: err.Error()}
	case errors.Is(err, ErrSignInFailed):
		return RunResult{Outcome: OutcomeSignInFailed, ErrorDetail: err.Error()}
	case errors.Is(err, ErrUsageLimit):
		return RunResult{Outcome: OutcomeUsageLimit, ErrorDetail: err.Error()}
	case errors.Is(err, ErrModelUnavailable):
		return RunResult{Outcome: OutcomeModelUnavailable, ErrorDetail: err.Error()}
	case IsSignInFailure(err.Error()):
		// Before the broker's refusals: its "needs login" is the
		// provider's sign-in, not a stale grant.
		return RunResult{Outcome: OutcomeSignInFailed, ErrorDetail: err.Error()}
	case brokerRefusal(err.Error()) == OutcomeBrokerPolicy:
		return RunResult{Outcome: OutcomeBrokerPolicy, ErrorDetail: err.Error()}
	case brokerRefusal(err.Error()) == OutcomeBrokerRefused:
		// Before the usage check: the broker's 429 is not the provider's.
		return RunResult{Outcome: OutcomeBrokerRefused, ErrorDetail: err.Error()}
	case IsUsageLimit(err.Error()):
		return RunResult{Outcome: OutcomeUsageLimit, ErrorDetail: err.Error()}
	case IsModelRefusal(err.Error()):
		return RunResult{Outcome: OutcomeModelRefused, ErrorDetail: err.Error()}
	default:
		return RunResult{Outcome: OutcomeFailed, ErrorDetail: err.Error()}
	}
}

// usageLimitMarkers are what each agent CLI prints when its provider refuses
// it for a usage or rate limit: Claude Code's result line carries the HTTP
// status, Codex and Antigravity print the provider's message.
var usageLimitMarkers = []string{
	`"api_error_status":429`,
	"usage limit reached",
	"hit your usage limit",
	"rate_limit_error",
	"resource_exhausted",
	"quota exceeded",
	"individual quota reached",     // Antigravity's plan quota
	"credits balance is too low",   // Antigravity with no credits to fall back on
	"usage limit has been reached", // Codex through OpenCode
	"provider.quota",
}

// IsUsageLimit reports whether an agent's failure is its provider's usage
// or rate limit rather than a fault in the job.
func IsUsageLimit(detail string) bool {
	d := strings.ToLower(detail)
	for _, m := range usageLimitMarkers {
		if strings.Contains(d, m) {
			return true
		}
	}
	return false
}

// brokerRefusalMarker is the error type Vapula's credential broker gives
// every refusal (go/internal/broker proxy.go); Claude Code copies it into
// its result line as "api_error_type":"fleet_broker".
const brokerRefusalMarker = "fleet_broker"

// brokerPolicyReasons are the broker's refusals of requests the fleet does
// not forward at all; any other refusal (a stale or spent grant, too many
// requests at once, a login or vendor outage) may pass on a later run.
var brokerPolicyReasons = []string{
	"model not allowed",
	"path not allowed",
	"invalid request target",
	"chunked request body not allowed",
	"request body too large",
	"request body is not json",
	"max_tokens required",
}

// brokerRefusal says whether an agent's failure was a refusal from Vapula's
// own broker, and which kind; "" when it was not.
func brokerRefusal(detail string) RunOutcome {
	d := strings.ToLower(detail)
	if !strings.Contains(d, brokerRefusalMarker) {
		return ""
	}
	for _, m := range brokerPolicyReasons {
		if strings.Contains(d, m) {
			return OutcomeBrokerPolicy
		}
	}
	return OutcomeBrokerRefused
}
