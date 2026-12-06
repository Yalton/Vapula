package harnesses

import (
	"context"
	"errors"
	"fmt"
	"time"
)

// OpenCodeBackend abstracts container boot, health probing, and turn execution
// so OpenCodeDriver is cleanly testable without a live Docker daemon.
type OpenCodeBackend interface {
	StartContainer(ctx context.Context, spec RunSpec) (endpoint string, cleanup func(), err error)
	ProbeReady(ctx context.Context, endpoint string) error
	RunPrompt(ctx context.Context, endpoint, prompt string, onEvent func(Event)) (finalMsg string, err error)
}

// OpenCodeDriver runs coding sessions via an OpenCode server container with a
// bounded startup health probe that surfaces plugin/boot hangs as OutcomeStartupEnvError.
type OpenCodeDriver struct {
	Backend OpenCodeBackend
}

func (d OpenCodeDriver) Runtime() string { return "opencode" }

func (d OpenCodeDriver) Run(ctx context.Context, spec RunSpec, sink EventSink) RunResult {
	if d.Backend == nil {
		return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: "opencode backend not configured"}
	}
	startupTimeout := spec.StartupTimeout
	if startupTimeout <= 0 {
		startupTimeout = 30 * time.Second
	}

	return RunWithLimits(ctx, spec.IdleTimeout, spec.MaxRuntime, func(runCtx context.Context, touch func()) RunResult {
		bootCtx, bootCancel := context.WithTimeout(runCtx, startupTimeout)
		endpoint, cleanup, err := d.Backend.StartContainer(bootCtx, spec)
		if err != nil {
			bootCancel()
			return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: fmt.Sprintf("container start failed: %v", err)}
		}
		if cleanup != nil {
			defer cleanup()
		}
		if err := d.Backend.ProbeReady(bootCtx, endpoint); err != nil {
			bootCancel()
			detail := fmt.Sprintf("opencode startup probe failed within %s: %v", startupTimeout, err)
			if errors.Is(bootCtx.Err(), context.DeadlineExceeded) {
				detail = fmt.Sprintf("opencode server hung during startup/plugin load (%s): %v", startupTimeout, err)
			}
			return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: detail}
		}
		bootCancel()
		touch()

		finalMsg, err := d.Backend.RunPrompt(runCtx, endpoint, spec.Prompt, func(ev Event) {
			touch()
			if sink != nil {
				sink(ev)
			}
		})
		if err != nil {
			if errors.Is(err, ErrStartupEnv) {
				return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: err.Error()}
			}
			return RunResult{Outcome: OutcomeFailed, ErrorDetail: err.Error()}
		}
		return RunResult{Outcome: OutcomeCompleted, FinalMessage: finalMsg}
	})
}
