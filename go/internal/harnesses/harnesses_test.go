package harnesses

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"
)

type fakeOpenCodeBackend struct {
	probeErr   error
	probeDelay time.Duration
	runDelay   time.Duration
	emitEvery  time.Duration
	cleanedUp  bool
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
	// Active worker emitting every 15ms survives 180ms run despite 120ms idle timeout.
	active := &fakeOpenCodeBackend{runDelay: 180 * time.Millisecond, emitEvery: 15 * time.Millisecond}
	res := (OpenCodeDriver{Backend: active}).Run(context.Background(), RunSpec{
		IdleTimeout: 120 * time.Millisecond,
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

	// There is no wall-clock limit: a worker that keeps working for many idle
	// windows runs to completion.
	res3 := (OpenCodeDriver{Backend: &fakeOpenCodeBackend{runDelay: 250 * time.Millisecond, emitEvery: 10 * time.Millisecond}}).Run(
		context.Background(),
		RunSpec{IdleTimeout: 40 * time.Millisecond},
		nil,
	)
	if res3.Outcome != OutcomeCompleted {
		t.Fatalf("long active worker outcome = %q, want completed (%s)", res3.Outcome, res3.ErrorDetail)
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

func TestWorkerContainerArgsHardening(t *testing.T) {
	args := WorkerContainerArgs(RunSpec{
		WorkerName:   "fleet-worker-test",
		Runtime:      "antigravity",
		WorkspaceDir: "/tmp/ws",
		Prompt:       "fix lint",
		BrokerToken:  "secret-token",
	})
	joined := strings.Join(args, " ")
	for _, want := range []string{"--detach", "--init", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=512", "core=0", "sleep infinity"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("worker container args missing %q: %s", want, joined)
		}
	}
	// The prompt goes to the agent exec, and secrets never sit on the
	// container's command line or environment.
	if strings.Contains(joined, "fix lint") || strings.Contains(joined, "secret-token") || strings.Contains(joined, "--rm") {
		t.Fatalf("unexpected worker container args: %s", joined)
	}
}

func TestAgentExecArgsKeepSecretsOffTheCommandLine(t *testing.T) {
	args := workerExecArgs("fleet-worker-test", true, []string{"OPENCODE_CONFIG_CONTENT"}, agentPIDFile,
		BuildRuntimeCommand("antigravity", "", "fix lint")...)
	joined := strings.Join(args, " ")
	if !strings.Contains(joined, "-e OPENCODE_CONFIG_CONTENT fleet") && !strings.Contains(joined, "-e OPENCODE_CONFIG_CONTENT -w") {
		t.Fatalf("env must be passed by name only: %s", joined)
	}
	if !strings.Contains(joined, "sh -c echo $$") || !strings.Contains(joined, "--print-timeout 0s") {
		t.Fatalf("unexpected agent exec args: %s", joined)
	}
}

func TestParseStreamJSONLineToolUseAndText(t *testing.T) {
	seq := 0
	evs := parseStreamJSONLine(`{"type":"assistant","message":{"content":[{"type":"text","text":"Checking tests"},{"type":"tool_use","id":"tu_1","name":"run_command","input":{"cmd":"pytest"}}]}}`, &seq)
	if len(evs) != 2 || evs[0].Kind != "log" || evs[0].Text != "Checking tests" || evs[1].Kind != "acp_tool_call" || evs[1].ID != "tu_1" {
		t.Fatalf("unexpected assistant events: %+v", evs)
	}
	resEvs := parseStreamJSONLine(`{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tu_1","content":"254 passed"}]}}`, &seq)
	if len(resEvs) != 1 || resEvs[0].Kind != "acp_tool_call" || !strings.Contains(resEvs[0].Text, "254 passed") {
		t.Fatalf("unexpected tool_result events: %+v", resEvs)
	}
	plain := parseStreamJSONLine("plain stderr line", &seq)
	if len(plain) != 1 || plain[0].Kind != "log" || plain[0].Text != "plain stderr line" {
		t.Fatalf("unexpected plain event: %+v", plain)
	}
	agyEvs := parseStreamJSONLine(`{"event":"step_update","step_update":{"step_index":20,"state":"ACTIVE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"pytest -q"}}}}`, &seq)
	if len(agyEvs) != 1 || agyEvs[0].Kind != "acp_tool_call" || !strings.Contains(agyEvs[0].Text, `"tool":"run_command"`) || !strings.Contains(agyEvs[0].Text, `"status":"running"`) {
		t.Fatalf("unexpected agy step_update event: %+v", agyEvs)
	}
}
