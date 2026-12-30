package harnesses

import (
	"errors"
	"fmt"
	"strings"
)

// One function says how a failed run ended, for an agent CLI's error text
// and for a turn that failed over ACP alike. An error already marked with a
// sentinel keeps it; the rest is read from what the failure says.

// sentinels are the errors that name their outcome themselves.
var sentinels = []struct {
	err     error
	outcome RunOutcome
}{
	{ErrStartupEnv, OutcomeStartupEnvError},
	{ErrWorkerOOM, OutcomeOOM},
	{ErrModelDegenerate, OutcomeModelDegenerate},
	{ErrModelRefused, OutcomeModelRefused},
	{ErrSignInFailed, OutcomeSignInFailed},
	{ErrUsageLimit, OutcomeUsageLimit},
	{ErrModelUnavailable, OutcomeModelUnavailable},
}

// usageLimitMarkers are what each agent CLI prints when its provider refuses
// it for a usage or rate limit: Claude Code's result line carries the HTTP
// status, Codex and Antigravity print the provider's message.
var usageLimitMarkers = []string{
	`"api_error_status":429`,
	"usage limit reached",
	"hit your usage limit",
	"rate_limit_error",
	"resource_exhausted",
	"quota exceeded",
	"individual quota reached",     // Antigravity's plan quota
	"credits balance is too low",   // Antigravity with no credits to fall back on
	"usage limit has been reached", // Codex through OpenCode
	"provider.quota",
}

// signInMarkers are what the agent CLIs and the broker print when a
// provider refuses the sign-in.
var signInMarkers = []string{
	`"api_error_status":401`,
	"authentication_error",
	"oauth token has expired",
	"invalid api key",
	"invalid x-api-key",
	"please run /login",
	"authentication expired",
	"needs login", // the broker has no usable login for the provider
	// agy with no usable Google sign-in waits for a browser login, then
	// ends with this (vap-tbsm).
	"authentication failed or timed out",
}

// turnSignInMarkers are broader: a turn's error is the provider's own
// message, not a whole log.
var turnSignInMarkers = []string{"invalid api key", "unauthorized", "forbidden", "needs login", "authentication"}

// modelRefusalMarkers are what providers answer for a model they do not
// offer: Codex's "model is not supported when using Codex with a ChatGPT
// account", Anthropic's not_found_error "model: …".
var modelRefusalMarkers = []string{
	"unknown model",
	"model not found",
	"model_not_found",
	"no such model",
	"invalid model",
	"model is not supported",
	"is not supported when using",
	"does not have access to model",
}

// brokerRefusalMarker is the error type Vapula's credential broker gives
// every refusal (go/internal/broker proxy.go); Claude Code copies it into
// its result line as "api_error_type":"fleet_broker".
const brokerRefusalMarker = "fleet_broker"

// brokerPolicyReasons are the broker's refusals of requests the fleet does
// not forward at all; any other refusal (a stale or spent grant, too many
// requests at once, a login or vendor outage) may pass on a later run.
var brokerPolicyReasons = []string{
	"model not allowed",
	"path not allowed",
	"invalid request target",
	"chunked request body not allowed",
	"request body too large",
	"request body is not json",
	"max_tokens required",
}

func containsAny(s string, markers []string) bool {
	for _, m := range markers {
		if strings.Contains(s, m) {
			return true
		}
	}
	return false
}

// classify says how a run that failed with err ended. turn is the ACP error
// when err failed one turn of a live session; "" then means the same session
// can retry it.
func classify(err error, turn *acpRPCError) RunOutcome {
	text, status, name := "", 0, ""
	if turn != nil {
		text = turn.Message
		status, name = turn.dataStatus()
	} else {
		for _, s := range sentinels {
			if errors.Is(err, s.err) {
				return s.outcome
			}
		}
		text = err.Error()
	}
	d := strings.ToLower(text)
	broker := turn == nil && strings.Contains(d, brokerRefusalMarker)
	var signedOut bool
	switch {
	case turn != nil:
		signedOut = status == 401 || status == 403 || containsAny(d, turnSignInMarkers)
	case broker:
		// The broker's own 401 is about the worker's grant; only its
		// "needs login" is the provider's sign-in.
		signedOut = strings.Contains(d, "needs login")
	default:
		signedOut = containsAny(d, signInMarkers)
	}
	switch {
	case signedOut:
		return OutcomeSignInFailed
	case broker && containsAny(d, brokerPolicyReasons):
		return OutcomeBrokerPolicy
	case broker:
		// Before the usage check: the broker's 429 is not the provider's.
		return OutcomeBrokerRefused
	case strings.Contains(name, "quota") || containsAny(d, usageLimitMarkers):
		// OpenCode's Codex returns {"status":429,"errorName":"provider.quota"}
		// with "The usage limit has been reached" (d-55583a55bd25,
		// 2026-12-28); retrying it for the whole window only ends the job.
		// A bare 429 stays transient: it may be a short rate limit.
		return OutcomeUsageLimit
	case containsAny(d, modelRefusalMarkers):
		return OutcomeModelRefused
	// Claude Code's 404 naming the model.
	case turn == nil && strings.Contains(d, `"api_error_status":404`) && strings.Contains(d, "model"):
		return OutcomeModelRefused
	// A 400 counts only when it is the provider's invalid request naming the
	// model: the local model server's 400 for a broken history is repaired
	// by the retry prompt.
	case (status == 400 || status == 404) && strings.Contains(name, "invalid-request") && strings.Contains(d, "model"):
		return OutcomeModelRefused
	case turn != nil && !strings.Contains(d, "method not found") && turn.Code != -32601 && turn.Code != -32602:
		return ""
	}
	// Last, so that anything the failure says for itself wins.
	if turn == nil && errors.As(err, new(selfExit)) {
		return OutcomeUnknown
	}
	return OutcomeFailed
}

// dataStatus is the HTTP status and error name OpenCode puts in an ACP
// error's data, e.g. {"status":400,"errorName":"provider.invalid-request"}.
func (e *acpRPCError) dataStatus() (int, string) {
	m, _ := e.raw.(map[string]any)
	data, _ := m["data"].(map[string]any)
	status, _ := data["status"].(float64)
	name, _ := data["errorName"].(string)
	return int(status), strings.ToLower(name)
}

// turnEnd is the error a turn's failure ends the run with, nil when the same
// session can retry it. An error that is not an ACP one ends the run as is.
func turnEnd(err error) error {
	var rpcErr *acpRPCError
	if !errors.As(err, &rpcErr) {
		return err
	}
	outcome := classify(err, rpcErr)
	if outcome == "" {
		return nil
	}
	for _, s := range sentinels {
		if s.outcome == outcome {
			return fmt.Errorf("%w: %v", s.err, rpcErr)
		}
	}
	return err
}
