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
	// OutcomeUnknown means the agent ended by itself, its container still
	// running, for a reason no text rule knows: a paid provider's failure.
	OutcomeUnknown RunOutcome = "unknown"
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
	case OutcomeModelRefused, OutcomeUnknown:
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
		OutcomeUnknown:          "ended for an unknown reason",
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
