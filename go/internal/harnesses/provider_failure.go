package harnesses

import (
	"errors"
	"fmt"
	"maps"
	"strings"
	"time"
)

// A provider failure is a run that ended because of the provider, not the
// job: it refused the model, it refused the sign-in, it was out of usage, or
// it kept failing. An agent that picks its provider moves the job to its next
// provider at once on any of them, as author and as reviewer (vap-m8ue).

const (
	// OutcomeModelRefused means the provider refused the model itself (it
	// is retired, unknown, or not offered on the account): retrying the
	// same model cannot help.
	OutcomeModelRefused RunOutcome = "model_refused"
	// OutcomeSignInFailed means the provider refused the sign-in (an
	// expired or revoked login, or a broker that has none).
	OutcomeSignInFailed RunOutcome = "sign_in_failed"
)

// ErrModelRefused marks a run the provider refused for its model.
var ErrModelRefused = errors.New("the provider refused the model")

// ErrSignInFailed marks a run the provider refused for its sign-in.
var ErrSignInFailed = errors.New("the provider refused the sign-in")

// ErrUsageLimit marks a run the provider refused because its account is out
// of usage: retrying in the same session cannot help until the limit resets.
var ErrUsageLimit = errors.New("the provider's usage limit was reached")

// IsProviderFailure reports whether a run that did not complete failed
// because of its provider, so another provider may finish the job.
func IsProviderFailure(o RunOutcome) bool {
	switch o {
	case OutcomeModelRefused, OutcomeSignInFailed, OutcomeUsageLimit, OutcomeModelUnavailable:
		return true
	}
	return false
}

// ProviderFailure records what one provider said when it failed a job.
type ProviderFailure struct {
	Provider string     `json:"provider"`
	Model    string     `json:"model,omitempty"`
	Outcome  RunOutcome `json:"outcome"`
	Detail   string     `json:"detail,omitempty"`
	At       time.Time  `json:"at"`
}

// outageMemory is how long a provider that kept failing (an outage) stays
// out of one job's choices; a refused model stays out for good, and usage
// limits and sign-ins are tracked fleet-wide, not per job.
const outageMemory = 30 * time.Minute

// excludes reports whether f still keeps its provider (and model) out of the
// job's choices at now.
func (f ProviderFailure) excludes(now time.Time) bool {
	switch f.Outcome {
	case OutcomeModelRefused:
		return true
	case OutcomeModelUnavailable:
		return now.Sub(f.At) < outageMemory
	}
	// A usage limit or sign-in is out for the whole fleet until it is
	// back, which the fleet's own provider state tracks; per job it
	// would outlast the sign-in.
	return false
}

// WithoutFailed is eng with the providers in fails that still exclude at now
// removed from its models: a refused model only when the engine still names
// it. Engines that do not pick their provider are returned unchanged; their
// job moves to another agent instead.
func (eng AgentEngine) WithoutFailed(fails []ProviderFailure, now time.Time) AgentEngine {
	if !eng.Picks() || len(eng.Models) == 0 || len(fails) == 0 {
		return eng
	}
	models := maps.Clone(eng.Models)
	for _, f := range fails {
		m, ok := models[f.Provider]
		if !ok || !f.excludes(now) {
			continue
		}
		if f.Outcome == OutcomeModelRefused && f.Model != "" && strings.TrimSpace(m) != f.Model {
			continue // the owner named another model since
		}
		delete(models, f.Provider)
	}
	eng.Models = models
	return eng
}

// Picks reports whether eng picks its provider from its models ("auto" or
// "frontier") rather than being pinned to one.
func (eng AgentEngine) Picks() bool {
	rt := strings.TrimSpace(eng.Runtime)
	return rt == "" || rt == "auto" || strings.TrimSpace(eng.Provider) == "frontier"
}

// FailuresSummary says in one line what each provider said, for a job that
// every provider failed.
func FailuresSummary(fails []ProviderFailure) string {
	parts := make([]string, 0, len(fails))
	for _, f := range fails {
		who := f.Provider
		if f.Model != "" {
			who += " (" + f.Model + ")"
		}
		parts = append(parts, fmt.Sprintf("%s: %s", who, failureWords(f)))
	}
	return strings.Join(parts, "; ")
}

func failureWords(f ProviderFailure) string {
	words := map[RunOutcome]string{
		OutcomeModelRefused:     "refused the model",
		OutcomeSignInFailed:     "its sign-in was refused",
		OutcomeUsageLimit:       "out of usage",
		OutcomeModelUnavailable: "kept failing",
	}[f.Outcome]
	if words == "" {
		words = string(f.Outcome)
	}
	if d := strings.TrimSpace(f.Detail); d != "" {
		words += " (" + tailRunes(d, 300) + ")"
	}
	return words
}

func tailRunes(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return "…" + string(r[len(r)-n:])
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

func containsAny(s string, markers []string) bool {
	for _, m := range markers {
		if strings.Contains(s, m) {
			return true
		}
	}
	return false
}

// IsSignInFailure reports whether an agent's failure is its provider
// refusing the sign-in.
func IsSignInFailure(detail string) bool {
	d := strings.ToLower(detail)
	if strings.Contains(d, brokerRefusalMarker) {
		// The broker's own 401 is about the worker's grant; only its
		// "needs login" is the provider's sign-in.
		return strings.Contains(d, "needs login")
	}
	return containsAny(d, signInMarkers)
}

// IsModelRefusal reports whether an agent's failure is its provider refusing
// the model: a refusal marker, or Claude Code's 404 naming the model.
func IsModelRefusal(detail string) bool {
	d := strings.ToLower(detail)
	if containsAny(d, modelRefusalMarkers) {
		return true
	}
	return strings.Contains(d, `"api_error_status":404`) && strings.Contains(d, "model")
}

// rpcFailure is what an ACP error means for the run.
type rpcFailure int

const (
	rpcTransient    rpcFailure = iota // retry the turn in the same session
	rpcModelRefused                   // the provider refused the model
	rpcSignIn                         // the provider refused the sign-in
	rpcUsageLimit                     // the provider's account is out of usage
	rpcPermanent                      // any other error a retry cannot fix
)

// classify says what e means. A 400 counts as a refused model only when it
// is the provider's invalid request naming the model: the local model
// server's 400 for a broken history is repaired by the retry prompt.
func (e *acpRPCError) classify() rpcFailure {
	msg := strings.ToLower(e.Message)
	status, name := e.dataStatus()
	switch {
	case status == 401 || status == 403 || containsAny(msg, []string{"invalid api key", "unauthorized", "forbidden", "needs login", "authentication"}):
		return rpcSignIn
	case strings.Contains(name, "quota") || IsUsageLimit(msg):
		// OpenCode's Codex returns {"status":429,"errorName":"provider.quota"}
		// with "The usage limit has been reached" (d-55583a55bd25,
		// 2026-12-28); retrying it for the whole window only ends the job.
		// A bare 429 stays transient: it may be a short rate limit.
		return rpcUsageLimit
	case containsAny(msg, modelRefusalMarkers):
		return rpcModelRefused
	case (status == 400 || status == 404) && strings.Contains(name, "invalid-request") && strings.Contains(msg, "model"):
		return rpcModelRefused
	case containsAny(msg, []string{"method not found"}) || e.Code == -32601 || e.Code == -32602:
		return rpcPermanent
	}
	return rpcTransient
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

// failedTurnError is the error a turn the model server failed for good ends
// the run with.
func (e *acpRPCError) failedTurnError(kind rpcFailure) error {
	switch kind {
	case rpcModelRefused:
		return fmt.Errorf("%w: %v", ErrModelRefused, e)
	case rpcSignIn:
		return fmt.Errorf("%w: %v", ErrSignInFailed, e)
	case rpcUsageLimit:
		return fmt.Errorf("%w: %v", ErrUsageLimit, e)
	}
	return e
}

// turnFailure is the ACP error that failed a turn and what it means; an
// error that is not one is permanent.
func turnFailure(err error) (*acpRPCError, rpcFailure) {
	var rpcErr *acpRPCError
	if !errors.As(err, &rpcErr) {
		return nil, rpcPermanent
	}
	return rpcErr, rpcErr.classify()
}
