package harnesses

import (
	"errors"
	"testing"
)

// Seen 2026-12-11 on job d-faf5a45f465d: Claude Code's result line.
func TestUsageLimitFailuresAreRecognised(t *testing.T) {
	for _, msg := range []string{
		`agent CLI failed (the agent exited with status 1; log: {"is_error":true,"api_error_status":429,"result":"API Error: Request rejected (429)"})`,
		"Claude AI usage limit reached|1765500000",
		"You've hit your usage limit. Upgrade or try again later.",
		"googleapi: Error 429: RESOURCE_EXHAUSTED",
	} {
		if got := failedRunResult(errors.New(msg)).Outcome; got != OutcomeUsageLimit {
			t.Errorf("%q = %s, want usage_limit", msg, got)
		}
	}
	if got := failedRunResult(errors.New("agent CLI failed: exit status 2")).Outcome; got != OutcomeFailed {
		t.Errorf("an ordinary failure = %s", got)
	}
}
