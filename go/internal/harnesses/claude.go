package harnesses

import (
	"context"
	"errors"
	"fmt"
)

// CLIBackend runs a one-shot CLI agent (Claude Code, Antigravity agy, Codex) inside a container.
type CLIBackend interface {
	RunCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (finalMsg string, err error)
}

// ClaudeDriver runs Claude Code worker sessions through the credential broker.
type ClaudeDriver struct {
	Backend CLIBackend
}

func (d ClaudeDriver) Runtime() string { return "claude" }

func (d ClaudeDriver) Run(ctx context.Context, spec RunSpec, sink EventSink) RunResult {
	return runCLIDriver(ctx, "claude", d.Backend, spec, sink)
}

// AntigravityDriver runs Antigravity CLI (agy --print-timeout 0s) worker sessions.
type AntigravityDriver struct {
	Backend CLIBackend
}

func (d AntigravityDriver) Runtime() string { return "antigravity" }

func (d AntigravityDriver) Run(ctx context.Context, spec RunSpec, sink EventSink) RunResult {
	return runCLIDriver(ctx, "antigravity", d.Backend, spec, sink)
}

func runCLIDriver(ctx context.Context, name string, backend CLIBackend, spec RunSpec, sink EventSink) RunResult {
	if backend == nil {
		return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: fmt.Sprintf("%s backend not configured", name)}
	}
	return RunWithLimits(ctx, spec.IdleTimeout, spec.MaxRuntime, func(runCtx context.Context, touch func()) RunResult {
		msg, err := backend.RunCLI(runCtx, spec, func(ev Event) {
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
		return RunResult{Outcome: OutcomeCompleted, FinalMessage: msg}
	})
}
