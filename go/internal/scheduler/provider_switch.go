package scheduler

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// PhaseProviderFailed marks a job whose provider failed it in a way that is
// the provider's, not the job's: it refused the model or the sign-in, or it
// kept failing past the short frontier retry. Like a usage limit, the job
// moves at once to the next provider (vap-m8ue).
const PhaseProviderFailed = "provider_failed"

// recordProviderFailure saves what the provider said on the job, so its
// agent leaves that provider out of the job's next start
// (AgentEngine.WithoutFailed) and a job every provider failed can say what
// each one said. A refused sign-in also counts the provider out for the
// whole fleet, as a usage limit does.
func (s *Scheduler) recordProviderFailure(ctx context.Context, item *store.WorkItem, outcome *ExecutionOutcome, now time.Time) {
	if outcome.Provider == "" || outcome.Provider == "local" {
		return
	}
	f := harnesses.ProviderFailure{Provider: outcome.Provider, Model: outcome.Model,
		Outcome: harnesses.RunOutcome(outcome.ErrorKind), Detail: tailText(outcome.ErrorDetail, 500), At: now.UTC()}
	if payload, err := s.Store.AddProviderFailure(ctx, item.ID, f); err == nil {
		item.PayloadJSON = payload
	}
	if f.Outcome == harnesses.OutcomeSignInFailed && s.ProviderSignedOut != nil {
		s.ProviderSignedOut(f.Provider)
	}
	if f.Outcome == harnesses.OutcomeModelRefused && s.ModelRefused != nil {
		s.ModelRefused(f.Provider, f.Model, outcome.ErrorDetail)
	}
	drill := item.SourceKind == SourceKindBench || store.IsDrill(item.PayloadJSON)
	if f.Outcome == harnesses.OutcomeUnknown && s.FileAgentFault != nil && !drill {
		// The raw text, so that a rule can be written for it.
		e := s.jobEnd(item, *outcome)
		fault := AgentFault{Title: "A " + f.Provider + " agent ended for an unknown reason", Repo: item.Repo,
			JobTitle: e.Title, JobURL: e.JobURL, Phase: PhaseProviderFailed, Detail: f.Detail}
		if err := s.FileAgentFault(ctx, fault); err != nil {
			fmt.Printf("vapulad unknown agent end not filed item=%s err=%v\n", item.ID, err)
		}
	}
}

// providerFailures is the provider failures saved on a job's payload.
func providerFailures(payloadJSON string) []harnesses.ProviderFailure {
	var p struct {
		Fails []harnesses.ProviderFailure `json:"provider_failures"`
	}
	_ = json.Unmarshal([]byte(payloadJSON), &p)
	return p.Fails
}

// unknownEnds counts the providers that ended for an unknown reason on a job.
func unknownEnds(payloadJSON string) (n int) {
	for _, f := range providerFailures(payloadJSON) {
		if f.Outcome == harnesses.OutcomeUnknown {
			n++
		}
	}
	return n
}

// failureReason is what a provider failure outcome says in a thread notice.
func failureReason(outcome ExecutionOutcome) string {
	switch harnesses.RunOutcome(outcome.ErrorKind) {
	case harnesses.OutcomeModelRefused:
		return fmt.Sprintf("refused the model %s", cmpOr(outcome.Model, "it was asked for"))
	case harnesses.OutcomeSignInFailed:
		return "refused the sign-in"
	case harnesses.OutcomeModelUnavailable:
		return "kept failing"
	case harnesses.OutcomeUnknown:
		return "ended for an unknown reason"
	case harnesses.OutcomeUsageHandover:
		return "passed the usage gate while the job ran (" + outcome.ErrorDetail + ")"
	}
	return "is out of usage"
}

// allProvidersFailedDetail is the reason a job every provider failed goes
// to the owner with.
func allProvidersFailedDetail(agent, payloadJSON, last string) string {
	if fails := providerFailures(payloadJSON); len(fails) > 0 {
		return fmt.Sprintf("every provider %s may use failed the job: %s", agent, harnesses.FailuresSummary(fails))
	}
	return fmt.Sprintf("every provider %s may use failed the job: %s", agent, last)
}
