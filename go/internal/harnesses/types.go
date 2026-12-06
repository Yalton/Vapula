package harnesses

import (
	"context"
	"errors"
	"time"
)

// RunOutcome classifies how a worker harness session terminated.
type RunOutcome string

const (
	OutcomeCompleted       RunOutcome = "completed"
	OutcomeIdleTimeout     RunOutcome = "idle_timeout"
	OutcomeMaxRuntime      RunOutcome = "max_runtime"
	OutcomeStartupEnvError RunOutcome = "startup_env_error"
	OutcomeCancelled       RunOutcome = "cancelled"
	OutcomeFailed          RunOutcome = "failed"
)

// ErrStartupEnv marks a container/plugin/auth boot failure (never charged to the model).
var ErrStartupEnv = errors.New("harness startup environment error")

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
	WorkerName      string
	Runtime         string // "opencode" | "claude" | "antigravity" | "cli"
	Provider        string
	Model           string
	Image           string
	WorkspaceDir    string
	Prompt          string
	BrokerURL       string
	BrokerToken     string
	StartupTimeout  time.Duration
	IdleTimeout     time.Duration
	MaxRuntime      time.Duration
	Env             map[string]string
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
	Runtime() string
	Run(ctx context.Context, spec RunSpec, sink EventSink) RunResult
}

// RunWithLimits executes fn under explicit idle-activity and max-runtime context bounds
// (replacing fixed 1-hour wall clocks and SIGALRM completely).
func RunWithLimits(
	parent context.Context,
	idleTimeout time.Duration,
	maxRuntime time.Duration,
	fn func(ctx context.Context, touch func()) RunResult,
) RunResult {
	start := time.Now()
	runCtx, cancel := context.WithCancel(parent)
	defer cancel()

	var maxTimer *time.Timer
	var maxFired bool
	if maxRuntime > 0 {
		maxTimer = time.AfterFunc(maxRuntime, func() {
			maxFired = true
			cancel()
		})
		defer maxTimer.Stop()
	}

	activityCh := make(chan struct{}, 1)
	touch := func() {
		select {
		case activityCh <- struct{}{}:
		default:
		}
	}

	var idleFired bool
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
					idleFired = true
					cancel()
					return
				}
			}
		}()
	}

	res := fn(runCtx, touch)
	close(doneCh)
	res.Duration = time.Since(start)

	if res.Outcome == "" || res.Outcome == OutcomeCancelled || res.Outcome == OutcomeFailed {
		if idleFired {
			res.Outcome = OutcomeIdleTimeout
			if res.ErrorDetail == "" {
				res.ErrorDetail = "worker quiet past idle timeout"
			}
		} else if maxFired {
			res.Outcome = OutcomeMaxRuntime
			if res.ErrorDetail == "" {
				res.ErrorDetail = "worker reached max runtime limit"
			}
		} else if parent.Err() != nil {
			res.Outcome = OutcomeCancelled
		}
	}
	return res
}
