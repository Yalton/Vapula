package harnesses

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"
)

type fakeOpenCodeBackend struct {
	probeErr     error
	probeDelay   time.Duration
	runDelay     time.Duration
	emitEvery    time.Duration
	cleanedUp    bool
}

func (f *fakeOpenCodeBackend) StartContainer(_ context.Context, _ RunSpec) (string, func(), error) {
	return "http://127.0.0.1:4096", func() { f.cleanedUp = true }, nil
}

func (f *fakeOpenCodeBackend) ProbeReady(ctx context.Context, _ string) error {
	if f.probeDelay > 0 {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(f.probeDelay):
		}
	}
	return f.probeErr
}

func (f *fakeOpenCodeBackend) RunPrompt(ctx context.Context, _, _ string, onEvent func(Event)) (string, error) {
	if f.emitEvery > 0 {
		ticker := time.NewTicker(f.emitEvery)
		defer ticker.Stop()
		deadline := time.After(f.runDelay)
		for {
			select {
			case <-ctx.Done():
				return "", ctx.Err()
			case <-deadline:
				return "all done", nil
			case <-ticker.C:
				onEvent(Event{ID: "e", Kind: "tool", Tool: "bash", Timestamp: time.Now()})
			}
		}
	}
	select {
	case <-ctx.Done():
		return "", ctx.Err()
	case <-time.After(f.runDelay):
		return "done", nil
	}
}

func TestStartupHangClassifiedEnvError(t *testing.T) {
	fb := &fakeOpenCodeBackend{probeDelay: 200 * time.Millisecond}
	drv := OpenCodeDriver{Backend: fb}
	res := drv.Run(context.Background(), RunSpec{
		WorkerName:     "vapula-worker-1",
		StartupTimeout: 25 * time.Millisecond,
	}, nil)
	if res.Outcome != OutcomeStartupEnvError {
		t.Fatalf("outcome = %q, want %q (detail=%q)", res.Outcome, OutcomeStartupEnvError, res.ErrorDetail)
	}
	if !strings.Contains(res.ErrorDetail, "startup/plugin load") || !fb.cleanedUp {
		t.Fatalf("expected startup hang detail and cleanup, got detail=%q cleaned=%v", res.ErrorDetail, fb.cleanedUp)
	}
}

func TestIdleTimeoutResetByActivityAndEnforcedWhenQuiet(t *testing.T) {
	// Active worker emitting every 15ms survives 80ms run despite 45ms idle timeout.
	active := &fakeOpenCodeBackend{runDelay: 80 * time.Millisecond, emitEvery: 15 * time.Millisecond}
	res := (OpenCodeDriver{Backend: active}).Run(context.Background(), RunSpec{
		IdleTimeout: 45 * time.Millisecond,
		MaxRuntime:  500 * time.Millisecond,
	}, nil)
	if res.Outcome != OutcomeCompleted {
		t.Fatalf("active worker outcome = %q, want completed (%s)", res.Outcome, res.ErrorDetail)
	}

	// Quiet worker stops at idle timeout.
	quiet := &fakeOpenCodeBackend{runDelay: 250 * time.Millisecond}
	res2 := (OpenCodeDriver{Backend: quiet}).Run(context.Background(), RunSpec{
		IdleTimeout: 30 * time.Millisecond,
	}, nil)
	if res2.Outcome != OutcomeIdleTimeout {
		t.Fatalf("quiet worker outcome = %q, want idle_timeout", res2.Outcome)
	}

	// MaxRuntime stops long worker even with activity.
	res3 := (OpenCodeDriver{Backend: &fakeOpenCodeBackend{runDelay: 250 * time.Millisecond, emitEvery: 10 * time.Millisecond}}).Run(
		context.Background(),
		RunSpec{IdleTimeout: 100 * time.Millisecond, MaxRuntime: 40 * time.Millisecond},
		nil,
	)
	if res3.Outcome != OutcomeMaxRuntime {
		t.Fatalf("max-runtime worker outcome = %q, want max_runtime", res3.Outcome)
	}
}

type fakeCLI struct{ err error }

func (f fakeCLI) RunCLI(_ context.Context, _ RunSpec, _ func(Event)) (string, error) {
	return "", f.err
}

func TestClaudeDriverPropagatesStartupEnvError(t *testing.T) {
	res := (ClaudeDriver{Backend: fakeCLI{err: errors.Join(ErrStartupEnv, errors.New("missing binary"))}}).Run(
		context.Background(), RunSpec{}, nil,
	)
	if res.Outcome != OutcomeStartupEnvError {
		t.Fatalf("outcome = %q, want startup_env_error", res.Outcome)
	}
}

func TestBuildHarnessDockerArgsHardeningAndPrintTimeoutZero(t *testing.T) {
	args := BuildHarnessDockerArgs(RunSpec{
		WorkerName:   "vapula-worker-test",
		Runtime:      "antigravity",
		WorkspaceDir: "/tmp/ws",
		Prompt:       "fix lint",
		BrokerURL:    "http://127.0.0.1:8790",
	})
	joined := strings.Join(args, " ")
	if !strings.Contains(joined, "--cap-drop=ALL") || !strings.Contains(joined, "--print-timeout 0s") {
		t.Fatalf("unexpected docker harness args: %s", joined)
	}
}
