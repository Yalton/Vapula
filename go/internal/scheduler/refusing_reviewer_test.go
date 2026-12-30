package scheduler

import (
	"context"
	"strings"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
)

// standInRefusal is what Codex answered for a model a ChatGPT account may
// not use (2026-12-28, d-f4658bbc0b04).
const standInRefusal = "Internal error: The '%s' model is not supported when using Codex with a ChatGPT account."

// refusingProvider stands in for a provider that refuses some models: a
// review run on one of them ends with the provider's own refusal text,
// classified by the harness's rule; any other model reviews as usual.
type refusingProvider struct {
	*reviewDriver
	refuse map[string]bool
}

func (p *refusingProvider) Run(ctx context.Context, spec harnesses.RunSpec, sink harnesses.EventSink) harnesses.RunResult {
	if !strings.HasPrefix(spec.RunName, "review") || !p.refuse[spec.Model] {
		return p.reviewDriver.Run(ctx, spec, sink)
	}
	p.runs = append(p.runs, spec)
	detail := strings.Replace(standInRefusal, "%s", spec.Model, 1)
	outcome := harnesses.OutcomeModelUnavailable
	if harnesses.IsModelRefusal(detail) {
		outcome = harnesses.OutcomeModelRefused
	}
	return harnesses.RunResult{Outcome: outcome, ErrorDetail: detail}
}

// A reviewer whose provider refuses its model, told by the provider's own
// answer: the review runs again on that provider's medium-tier model and
// approves, and the refused model is recorded as running on the substitute
// without any setting changed (vap-m8ue).
func TestAStandInProviderRefusingTheReviewModelReviewsOnTheSubstitute(t *testing.T) {
	f, d, _ := novaFixture(t)
	p := &refusingProvider{reviewDriver: d, refuse: map[string]bool{"opus": true}}
	f.g.Driver = p
	f.g.Models = &harnesses.ModelSubstitutes{Tiers: harnesses.ModelTiers{Tiers: map[string]map[string][]string{"claude": {"medium": {"sonnet"}}}}}
	nova := f.g.ResolveAgent("nova")
	f.restart(t)
	if got := f.state(t); got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want merged after the substitute approved", got.State, got.Phase, got.ErrorDetail)
	}
	if got := d.reviewModels(); got != "opus,sonnet" {
		t.Fatalf("review runs on %s; want the refused opus, then claude's medium model", got)
	}
	if e := f.g.Models.Entries(); len(e) != 1 || e[0].Named != "opus" || e[0].Use != "sonnet" {
		t.Fatalf("substitutes = %+v", e)
	}
	if got := f.g.ResolveAgent("nova").Models["claude"]; got != nova.Models["claude"] {
		t.Fatalf("the reviewer's setting became %q", got)
	}
}
