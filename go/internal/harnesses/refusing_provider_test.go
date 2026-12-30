package harnesses

import (
	"maps"
	"testing"
	"time"
)

// runOnStandIn runs one turn of model on a stand-in Codex provider that, like
// the real one on 2026-12-28, refuses gpt-5.6-terra for a ChatGPT account
// and answers any other model, and classifies the result as a backend does.
func runOnStandIn(t *testing.T, model string) RunResult {
	t.Helper()
	reply := map[string]any(nil)
	if model == "gpt-5.6-terra" {
		reply = codexRetiredModel
	}
	_, _, err := runFakeSession(t, []map[string]any{reply}, time.Hour)
	if err != nil {
		return failedRunResult(err)
	}
	return RunResult{Outcome: OutcomeCompleted}
}

// A reviewer set to a model its provider refuses: the refusal is known at
// once from the provider's answer, the next run uses the provider's
// medium-tier model and finishes, and the owner's setting is never changed
// to the refused model or its substitute (vap-m8ue).
func TestARefusedModelOnAStandInProviderRunsOnItsSubstitute(t *testing.T) {
	setting := AgentEngine{AgentID: "nova", Runtime: "auto", Provider: "frontier", Order: []string{"codex", "claude"},
		Models: map[string]string{"codex": "gpt-5.6-terra", "claude": "claude-opus-5-6"}}
	saved := maps.Clone(setting.Models)
	subs := &ModelSubstitutes{Tiers: testTiers()}

	_, prov, model := ResolveRuntime(subs.Apply(setting, "", ""), "deep", true)
	if prov+"/"+model != "codex/gpt-5.6-terra" {
		t.Fatalf("first run on %s/%s, want the setting's codex/gpt-5.6-terra", prov, model)
	}
	start := time.Now()
	res := runOnStandIn(t, model)
	if res.Outcome != OutcomeModelRefused || time.Since(start) > 10*time.Second {
		t.Fatalf("refused run = %+v after %s; want model_refused at once", res, time.Since(start))
	}
	subs.Refused(prov, model, res.ErrorDetail)

	_, prov, model = ResolveRuntime(subs.Apply(setting, "", ""), "deep", true)
	if prov+"/"+model != "codex/gpt-6.2-sol" {
		t.Fatalf("next run on %s/%s, want codex's medium model gpt-6.2-sol", prov, model)
	}
	if res := runOnStandIn(t, model); res.Outcome != OutcomeCompleted {
		t.Fatalf("substitute run = %+v", res)
	}
	if !maps.Equal(setting.Models, saved) {
		t.Fatalf("owner setting changed to %v, want %v", setting.Models, saved)
	}
	if e := subs.Entries(); len(e) != 1 || e[0].Named != "gpt-5.6-terra" || e[0].Use != "gpt-6.2-sol" {
		t.Fatalf("substitutes = %+v, want gpt-5.6-terra shown as running gpt-6.2-sol", e)
	}
}
