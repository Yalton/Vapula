package harnesses

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"
)

// The texts of real faults, and what each path says about them. These rows
// hold the behaviour steady: a change here is a change in what a run ends as.

func cliFailed(log string) error {
	return errors.New("agent CLI failed (the agent exited with status 1; log: " + log + ")")
}

func TestRealFaultTextsFromAProgram(t *testing.T) {
	for name, c := range map[string]struct {
		err  error
		want RunOutcome
	}{
		// vap-24jv, vap-w7ng: recorded as a failed model server.
		"codex out of usage, as recorded": {errors.New("model server kept failing for 3m0s: acp error: map[code:-32603 data:map[errorName:provider.quota service:session status:429] message:Internal error: The usage limit has been reached]"), OutcomeUsageLimit},
		// vap-m8ue.
		"retired codex model": {cliFailed(`The 'gpt-5.6-terra' model is not supported when using Codex with a ChatGPT account.`), OutcomeModelRefused},
		// vap-tbsm.
		"agy with no sign-in": {cliFailed("Waiting for authentication (timeout 60s)...\nerror: authentication failed or timed out"), OutcomeSignInFailed},
		// vap-n4x3d, found by the provider check (vap-y8o8n).
		"agy refuses the model": {cliFailed("invalid model selection (--model gemini-3.8-flash-medium)"), OutcomeModelRefused},
		// vap-y8o8n: the log's tail held only agy's model list.
		"agy model list only": {cliFailed("Gemini Neon (High) Gemini Neon (Low) Claude Sonnet 5.5 (High)"), OutcomeFailed},
		"typed sentinel wins": {fmt.Errorf("%w: usage limit reached", ErrModelUnavailable), OutcomeModelUnavailable},
		"new wording":         {errors.New("Your session has ended, sign in again"), OutcomeFailed},
		"broker policy":       {cliFailed(`"api_error_type":"fleet_broker" 403 model not allowed`), OutcomeBrokerPolicy},
		"broker refusal":      {cliFailed(`"api_error_type":"fleet_broker" 401 unknown token`), OutcomeBrokerRefused},
		// Where the two ways in differ.
		"broker, then sign-in words": {cliFailed("fleet_broker: authentication_error, invalid api key"), OutcomeBrokerRefused},
		"broker with no login":       {cliFailed("fleet_broker: codex needs login"), OutcomeSignInFailed},
		"unauthorized in words":      {cliFailed("unauthorized"), OutcomeFailed},
		"forbidden in words":         {cliFailed("forbidden"), OutcomeFailed},
		"bare authentication":        {cliFailed("authentication"), OutcomeFailed},
		"sign-in before usage":       {cliFailed("please run /login, usage limit reached"), OutcomeSignInFailed},
		"usage before refusal":       {cliFailed("usage limit reached for unknown model"), OutcomeUsageLimit},
		"404 naming the model":       {cliFailed(`"api_error_status":404 model: claude-x`), OutcomeModelRefused},
	} {
		if got := failedRunResult(c.err).Outcome; got != c.want {
			t.Errorf("%s: %s, want %s", name, got, c.want)
		}
	}
}

// An error that ends a turn over ACP: the sentinel the run ends with, nil for
// one retried in the same session, errAsIs for one that ends it unmarked.
func TestRealFaultTextsFromATurn(t *testing.T) {
	errAsIs := errors.New("as is")
	rpc := func(code, status float64, name, msg string) *acpRPCError {
		return &acpRPCError{Code: int(code), Message: msg,
			raw: map[string]any{"data": map[string]any{"status": status, "errorName": name}}}
	}
	for name, c := range map[string]struct {
		err  *acpRPCError
		want error
	}{
		"codex out of usage":        {rpc(-32603, 429, "provider.quota", "Internal error: The usage limit has been reached"), ErrUsageLimit},
		"a bare 429":                {rpc(-32603, 429, "", "Internal error: too many requests"), nil},
		"retired model":             {rpc(-32603, 400, "provider.invalid-request", "Internal error: The 'gpt-5.6-terra' model is not supported when using Codex with a ChatGPT account."), ErrModelRefused},
		"400 naming the model":      {rpc(-32603, 400, "provider.invalid-request", "model gpt-x cannot be used"), ErrModelRefused},
		"expired token":             {rpc(-32603, 401, "", "Internal error: token expired"), ErrSignInFailed},
		"forbidden in words":        {rpc(-32603, 0, "", "Forbidden"), ErrSignInFailed},
		"no such method":            {rpc(-32601, 0, "", "method not found"), errAsIs},
		"broken history is retried": {rpc(-32603, 400, "provider.invalid-request", "roles must alternate"), nil},
		"401 before usage":          {rpc(-32603, 401, "provider.quota", "usage limit reached"), ErrSignInFailed},
		"quota name before refusal": {rpc(-32603, 0, "provider.quota", "unknown model"), ErrUsageLimit},
		"usage words, no name":      {rpc(-32603, 0, "", "hit your usage limit"), ErrUsageLimit},
		"400 of another name":       {rpc(-32603, 400, "provider.other", "model gpt-x cannot be used"), nil},
		"bad params":                {rpc(-32602, 0, "", "bad params"), errAsIs},
		"refusal and no method":     {rpc(-32601, 0, "", "unknown model"), ErrModelRefused},
		"fleet_broker over ACP":     {rpc(-32603, 0, "", "fleet_broker: model not allowed"), nil},
	} {
		got := turnEnd(c.err)
		switch {
		case c.want == errAsIs && got != error(c.err), c.want != errAsIs && !errors.Is(got, c.want):
			t.Errorf("%s: %v, want %v", name, got, c.want)
		}
	}
}

// An agent that ended by itself, its container still running, is the
// provider's failure when nothing else says what happened. A removed or
// stopped container, a signal and an OOM stay as they were.
func TestOnlyAnAgentThatEndedByItselfIsUnknown(t *testing.T) {
	running := `echo "status=running exit=0 oom=false"`
	for name, c := range map[string]struct {
		inspect string
		exit    agentExit
		log     string
		want    RunOutcome
	}{
		// vap-y8o8n: agy's model list is all the log held.
		"agy model list":         {running, agentExit{1, true}, "Gemini Neon (High) Claude Sonnet 5.5 (High)", OutcomeUnknown},
		"a sign-in in new words": {running, agentExit{1, true}, "Your session has ended, sign in again", OutcomeUnknown},
		"a known text wins":      {running, agentExit{1, true}, "authentication failed or timed out", OutcomeSignInFailed},
		"SIGTERM":                {running, agentExit{143, true}, "bye", OutcomeFailed},
		"command not started":    {running, agentExit{127, true}, "bye", OutcomeFailed},
		"no exit code":           {running, agentExit{}, "bye", OutcomeFailed},
		"stopped container":      {`echo "status=exited exit=1 oom=false"`, agentExit{1, true}, "bye", OutcomeFailed},
		"removed container":      {`echo "No such object"; exit 1`, agentExit{1, true}, "bye", OutcomeFailed},
		"out of memory":          {`echo "status=exited exit=137 oom=true"`, agentExit{1, true}, "bye", OutcomeOOM},
	} {
		docker := filepath.Join(t.TempDir(), "docker")
		script := "#!/bin/sh\nif [ \"$1\" = inspect ]; then " + c.inspect + "; else echo 'oom_kill 0'; fi\n"
		if err := os.WriteFile(docker, []byte(script), 0o755); err != nil {
			t.Fatal(err)
		}
		err := workerExitError(io.EOF, c.exit, docker, "w", c.log, 0)
		if got := failedRunResult(err).Outcome; got != c.want {
			t.Errorf("%s: %s, want %s", name, got, c.want)
		}
	}
}
