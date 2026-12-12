package harnesses

import (
	"context"
)

// CLIBackend runs a one-shot CLI agent (Claude Code, Antigravity agy, Codex) inside a container.
type CLIBackend interface {
	RunCLI(ctx context.Context, spec RunSpec, onEvent func(Event)) (finalMsg string, err error)
}

// CLIDriver runs one agent session of any runtime (Claude Code, Codex,
// OpenCode, Antigravity) through its backend. The backend picks the CLI from
// spec.Runtime; vapulad builds exactly one CLIDriver (vap-ygek.17).
type CLIDriver struct {
	Backend CLIBackend
}

// Run runs the session under the idle bound in spec.IdleTimeout.
func (d CLIDriver) Run(ctx context.Context, spec RunSpec, sink EventSink) RunResult {
	backend := d.Backend
	if backend == nil {
		return RunResult{Outcome: OutcomeStartupEnvError, ErrorDetail: "agent backend not configured"}
	}
	return RunWithLimits(ctx, spec.IdleTimeout, func(runCtx context.Context, touch func()) RunResult {
		msg, err := backend.RunCLI(runCtx, spec, func(ev Event) {
			touch()
			if sink != nil {
				sink(ev)
			}
		})
		if err != nil {
			return failedRunResult(err)
		}
		return RunResult{Outcome: OutcomeCompleted, FinalMessage: msg}
	})
}
