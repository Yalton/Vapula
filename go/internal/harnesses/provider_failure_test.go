package harnesses

import (
	"errors"
	"strings"
	"testing"
	"time"
)

// codexRetiredModel is the ACP error OpenCode returned for Nova's retired
// Codex model on 2026-12-28 (d-f4658bbc0b04), as the job recorded it.
var codexRetiredModel = map[string]any{"code": -32603.0,
	"data":    map[string]any{"errorName": "provider.invalid-request", "service": "session", "status": 400.0},
	"message": "Internal error: The 'gpt-5.6-terra' model is not supported when using Codex with a ChatGPT account."}

// A provider refusing the model ends the run at once, not after a 20-minute
// retry window, and says the model was refused.
func TestRefusedModelFailsAtOnceAsModelRefused(t *testing.T) {
	f, _, err := runFakeSession(t, []map[string]any{codexRetiredModel, nil}, time.Hour)
	if !errors.Is(err, ErrModelRefused) || len(f.prompts) != 1 {
		t.Fatalf("err=%v prompts=%d, want ErrModelRefused after one prompt", err, len(f.prompts))
	}
	if res := failedRunResult(err); res.Outcome != OutcomeModelRefused || !strings.Contains(res.ErrorDetail, "gpt-5.6-terra") {
		t.Fatalf("result = %+v", res)
	}
}

// A 400 that does not name the model (the local server's broken history)
// is still retried in the same session.
func TestPlainBadRequestIsStillRetried(t *testing.T) {
	history := map[string]any{"code": -32603.0, "data": map[string]any{"status": 400.0, "errorName": "provider.invalid-request"},
		"message": "Internal error: messages: roles must alternate between user and assistant"}
	if _, _, err := runFakeSession(t, []map[string]any{history, nil}, time.Minute); err != nil {
		t.Fatalf("run failed: %v", err)
	}
}

func TestRefusedSignInFailsAtOnce(t *testing.T) {
	expired := map[string]any{"code": -32603.0, "data": map[string]any{"status": 401.0}, "message": "Internal error: token expired"}
	f, _, err := runFakeSession(t, []map[string]any{expired, nil}, time.Hour)
	if !errors.Is(err, ErrSignInFailed) || len(f.prompts) != 1 {
		t.Fatalf("err=%v prompts=%d, want ErrSignInFailed after one prompt", err, len(f.prompts))
	}
	if failedRunResult(err).Outcome != OutcomeSignInFailed {
		t.Fatalf("outcome = %s", failedRunResult(err).Outcome)
	}
}

// Claude Code and agy print their provider's refusal; each kind maps to its
// outcome, and the broker's own refusals stay the broker's.
func TestCLIProviderFailuresAreClassified(t *testing.T) {
	wrap := func(log string) error {
		return errors.New("agent CLI failed (the agent exited with status 1; log: " + log + ")")
	}
	for name, c := range map[string]struct {
		log  string
		want RunOutcome
	}{
		"claude retired model": {`{"is_error":true,"api_error_status":404,"result":"API Error: 404 {\"type\":\"error\",\"error\":{\"type\":\"not_found_error\",\"message\":\"model: claude-opus-9\"}}"}`, OutcomeModelRefused},
		"claude expired login": {`{"is_error":true,"api_error_status":401,"result":"API Error: 401 OAuth token has expired"}`, OutcomeSignInFailed},
		"agy expired login":    {`Error: Authentication expired. Please sign in again.`, OutcomeSignInFailed},
		"agy with no sign-in":  {"Waiting for authentication (timeout 60s)...\nError: authentication timed out.\nerror: authentication failed or timed out", OutcomeSignInFailed},
		"broker has no login":  {`{"is_error":true,"api_error_status":503,"api_error_type":"fleet_broker","result":"API Error: 503 claude needs login"}`, OutcomeSignInFailed},
		"broker unknown grant": {`{"is_error":true,"api_error_status":401,"api_error_type":"fleet_broker","result":"API Error: 401 unknown token"}`, OutcomeBrokerRefused},
		"a test failing":       {`{"is_error":true,"result":"the tests failed: model.go:12 not found"}`, OutcomeFailed},
	} {
		if got := failedRunResult(wrap(c.log)).Outcome; got != c.want {
			t.Errorf("%s: %s, want %s", name, got, c.want)
		}
	}
}

func TestWithoutFailedDropsOnlyWhatStillFails(t *testing.T) {
	now := time.Date(2026, 12, 28, 22, 0, 0, 0, time.UTC)
	nova := AgentEngine{Runtime: "auto", Provider: "frontier", Models: map[string]string{"claude": "opus", "codex": "gpt-6.3-astra", "antigravity": "gemini-3.8-flash-medium"}}
	fails := []ProviderFailure{
		{Provider: "codex", Model: "gpt-5.6-terra", Outcome: OutcomeModelRefused, At: now}, // the owner has named another model since
		{Provider: "claude", Model: "opus", Outcome: OutcomeModelRefused, At: now},
		{Provider: "antigravity", Outcome: OutcomeModelUnavailable, At: now.Add(-time.Hour)}, // an old outage
	}
	got := nova.WithoutFailed(fails, now).Models
	if _, ok := got["claude"]; ok || got["codex"] == "" || got["antigravity"] == "" {
		t.Fatalf("models = %v, want claude dropped, codex and antigravity kept", got)
	}
	if nova.Models["claude"] == "" {
		t.Fatal("WithoutFailed changed the agent's own models")
	}
	outage := []ProviderFailure{{Provider: "codex", Outcome: OutcomeModelUnavailable, At: now.Add(-time.Minute)}}
	if _, ok := nova.WithoutFailed(outage, now).Models["codex"]; ok {
		t.Fatal("a provider that just kept failing stays in")
	}
	signIn := []ProviderFailure{{Provider: "codex", Outcome: OutcomeSignInFailed, At: now}}
	if nova.WithoutFailed(signIn, now).Models["codex"] == "" {
		t.Fatal("a refused sign-in is the fleet's to track, not the job's")
	}
	pinned := AgentEngine{Runtime: "claude-code", Provider: "claude", Model: "opus"}
	if got := pinned.WithoutFailed(fails, now); got.Provider != "claude" {
		t.Fatalf("pinned engine changed: %+v", got)
	}
}

func TestFailuresSummarySaysWhatEachProviderSaid(t *testing.T) {
	got := FailuresSummary([]ProviderFailure{
		{Provider: "claude", Outcome: OutcomeSignInFailed, Detail: "needs login"},
		{Provider: "codex", Model: "gpt-5.6-terra", Outcome: OutcomeModelRefused, Detail: "not supported"},
	})
	for _, want := range []string{"claude: its sign-in was refused (needs login)", "codex (gpt-5.6-terra): refused the model (not supported)"} {
		if !strings.Contains(got, want) {
			t.Errorf("summary %q lacks %q", got, want)
		}
	}
}

// codexOutOfUsage is the ACP error OpenCode returned when Nova's Codex
// account ran out of usage on 2026-12-28 (d-55583a55bd25).
var codexOutOfUsage = map[string]any{"code": -32603.0,
	"data":    map[string]any{"errorName": "provider.quota", "service": "session", "status": 429.0},
	"message": "Internal error: The usage limit has been reached"}

// A provider out of usage ends the run at once as a usage limit, so the
// job moves to another provider or waits for usage, instead of retrying for
// the whole window and ending as a failed provider.
func TestOutOfUsageFailsAtOnceAsUsageLimit(t *testing.T) {
	f, _, err := runFakeSession(t, []map[string]any{codexOutOfUsage, nil}, time.Hour)
	if !errors.Is(err, ErrUsageLimit) || len(f.prompts) != 1 {
		t.Fatalf("err=%v prompts=%d, want ErrUsageLimit after one prompt", err, len(f.prompts))
	}
	if res := failedRunResult(err); res.Outcome != OutcomeUsageLimit {
		t.Fatalf("result = %+v", res)
	}
}

// The detail d-55583a55bd25 recorded, read back as text (as the scheduler
// does for an earlier attempt), is a usage limit too.
func TestRecordedCodexQuotaDetailIsAUsageLimit(t *testing.T) {
	detail := "model server unavailable: model server kept failing for 3m0s: acp error: map[code:-32603 data:map[errorName:provider.quota service:session status:429] message:Internal error: The usage limit has been reached]"
	if got := failedRunResult(errors.New(detail)).Outcome; got != OutcomeUsageLimit {
		t.Fatalf("%s, not a usage limit: %s", got, detail)
	}
}

// A bare 429 without a quota name is still retried in the same session.
func TestPlainTooManyRequestsIsStillRetried(t *testing.T) {
	busy := map[string]any{"code": -32603.0, "data": map[string]any{"status": 429.0}, "message": "Internal error: Too Many Requests"}
	if _, _, err := runFakeSession(t, []map[string]any{busy, nil}, time.Minute); err != nil {
		t.Fatalf("run failed: %v", err)
	}
}
