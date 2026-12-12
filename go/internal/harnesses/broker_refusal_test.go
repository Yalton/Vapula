package harnesses

import (
	"errors"
	"os"
	"strings"
	"testing"
)

// testdata/claude-broker-401-result.json is Claude Code's real result line
// after the Go broker refused it with 401 "unknown token" (captured
// 2026-12-11 with claude --output-format stream-json against vapula-broker).
func TestBrokerRefusalIsNotTheJobsFailure(t *testing.T) {
	line, err := os.ReadFile("testdata/claude-broker-401-result.json")
	if err != nil {
		t.Fatal(err)
	}
	wrap := func(log string) error {
		return errors.New("agent CLI failed (the agent exited with status 1; log: " + strings.TrimSpace(log) + ")")
	}
	for name, c := range map[string]struct {
		log  string
		want RunOutcome
	}{
		"unknown token, captured": {string(line), OutcomeBrokerRefused},
		// The 2026-12-11 d-faf5a45f465d failure: the broker's 429, not the
		// provider's, so it must not move the job to another provider.
		"budget exhausted":   {`{"is_error":true,"api_error_status":429,"api_error_type":"fleet_broker","result":"API Error: Request rejected (429) · budget exhausted"}`, OutcomeBrokerRefused},
		"too many at once":   {`{"is_error":true,"api_error_status":403,"api_error_type":"fleet_broker","result":"API Error: 403 too many concurrent requests"}`, OutcomeBrokerRefused},
		"model not allowed":  {`{"is_error":true,"api_error_status":403,"api_error_type":"fleet_broker","result":"API Error: 403 model not allowed"}`, OutcomeBrokerPolicy},
		"provider's own 429": {`{"is_error":true,"api_error_status":429,"api_error_type":"rate_limit_error","result":"API Error: Request rejected (429)"}`, OutcomeUsageLimit},
		"ordinary failure":   {`{"is_error":true,"result":"the tests failed: unknown token in parser"}`, OutcomeFailed},
	} {
		if got := failedRunResult(wrap(c.log)).Outcome; got != c.want {
			t.Errorf("%s: %s, want %s", name, got, c.want)
		}
	}
}
