package harnesses

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"
)

// tickingCLI runs for runDelay, emitting an event every emitEvery (never
// when zero).
type tickingCLI struct{ runDelay, emitEvery time.Duration }

func (f tickingCLI) RunCLI(ctx context.Context, _ RunSpec, onEvent func(Event)) (string, error) {
	var tick <-chan time.Time
	if f.emitEvery > 0 {
		t := time.NewTicker(f.emitEvery)
		defer t.Stop()
		tick = t.C
	}
	deadline := time.After(f.runDelay)
	for {
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-deadline:
			return "done", nil
		case <-tick:
			onEvent(Event{ID: "e", Kind: "tool", Tool: "bash", Timestamp: time.Now()})
		}
	}
}

func TestIdleTimeoutResetByActivityAndEnforcedWhenQuiet(t *testing.T) {
	// The windows are sized far above any pause a loaded host (CI runs other
	// jobs beside these tests) puts on the stream: a busy host delaying an
	// active worker's events is scheduling, not idleness, and the run must
	// survive it. An active worker emitting every 20ms survives a 900ms run
	// despite a 400ms idle timeout.
	res := (CLIDriver{Backend: tickingCLI{runDelay: 900 * time.Millisecond, emitEvery: 20 * time.Millisecond}}).Run(
		context.Background(), RunSpec{IdleTimeout: 400 * time.Millisecond}, nil)
	if res.Outcome != OutcomeCompleted {
		t.Fatalf("active worker outcome = %q, want completed (%s)", res.Outcome, res.ErrorDetail)
	}

	// Quiet worker stops at idle timeout. The run outlasts the timeout many
	// times over, so even a watchdog woken very late still sees the silence
	// and the stop lands before the run's own deadline does.
	res2 := (CLIDriver{Backend: tickingCLI{runDelay: 900 * time.Millisecond}}).Run(
		context.Background(), RunSpec{IdleTimeout: 150 * time.Millisecond}, nil)
	if res2.Outcome != OutcomeIdleTimeout {
		t.Fatalf("quiet worker outcome = %q, want idle_timeout", res2.Outcome)
	}

	// There is no wall-clock limit: a worker that keeps working for many idle
	// windows runs to completion.
	res3 := (CLIDriver{Backend: tickingCLI{runDelay: 2400 * time.Millisecond, emitEvery: 20 * time.Millisecond}}).Run(
		context.Background(), RunSpec{IdleTimeout: 400 * time.Millisecond}, nil)
	if res3.Outcome != OutcomeCompleted {
		t.Fatalf("long active worker outcome = %q, want completed (%s)", res3.Outcome, res3.ErrorDetail)
	}
}

type fakeCLI struct{ err error }

func (f fakeCLI) RunCLI(_ context.Context, _ RunSpec, _ func(Event)) (string, error) {
	return "", f.err
}

func TestCLIDriverPropagatesStartupEnvError(t *testing.T) {
	res := (CLIDriver{Backend: fakeCLI{err: errors.Join(ErrStartupEnv, errors.New("missing binary"))}}).Run(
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
