package harnesses

import (
	"context"
	"errors"
	"testing"
	"time"

	"vapula.dev/vapula/internal/config"
)

func testTiers() ModelTiers {
	return ModelTiers{Tiers: map[string]map[string][]string{
		"codex":  {"high": {"gpt-6.3-astra"}, "medium": {"gpt-6.2-sol", "gpt-6.1-sol"}},
		"claude": {"medium": {"claude-sonnet-5-6"}},
	}}
}

func listOf(ids ...string) []ModelInfo {
	out := make([]ModelInfo, 0, len(ids))
	for _, id := range ids {
		out = append(out, ModelInfo{ID: id})
	}
	return out
}

var nova = AgentEngine{AgentID: "nova", Runtime: "auto", Provider: "frontier",
	Models: map[string]string{"codex": "gpt-5.6-terra", "claude": "claude-opus-5-6"}}

// The tier table Vapula ships parses and names a medium model for Claude,
// Codex and Antigravity; every agy run keeps paid credits off whatever the
// model (agy_credits.go, vap-j235), and reviews run on these (vap-52rg).
func TestTheShippedTierTableHasMediumModels(t *testing.T) {
	data, err := config.Config{}.ModelTiersYAML()
	if err != nil {
		t.Fatal(err)
	}
	tiers, err := ParseModelTiers(data)
	if err != nil {
		t.Fatal(err)
	}
	if len(tiers.Medium("codex")) == 0 || len(tiers.Medium("claude")) == 0 || len(tiers.Medium("antigravity")) == 0 {
		t.Fatalf("medium tiers = %v / %v / %v", tiers.Medium("codex"), tiers.Medium("claude"), tiers.Medium("antigravity"))
	}
}

// A retired model (gone from the provider's list) runs as the provider's
// medium-tier model; the owner's setting is not touched. A list that cannot
// be read never makes a model missing, and a model back on the list works
// again.
func TestARetiredModelRunsAsTheMediumTierModel(t *testing.T) {
	var newOnes []ModelSubstitute
	list := listOf("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-sol")
	var listErr error
	m := &ModelSubstitutes{Tiers: testTiers(), OnNew: func(e ModelSubstitute) { newOnes = append(newOnes, e) },
		List: func(_ context.Context, p string) ([]ModelInfo, error) {
			if p == "claude" {
				return nil, errors.New("needs login")
			}
			return list, listErr
		}}
	named := map[string][]string{"codex": {"gpt-5.6-terra"}, "claude": {"claude-opus-5-6"}}
	m.Check(context.Background(), named)
	m.Check(context.Background(), named)
	eng := m.Apply(nova, "", "")
	if eng.Models["codex"] != "gpt-6.2-sol" || eng.Models["claude"] != "claude-opus-5-6" {
		t.Fatalf("models = %v", eng.Models)
	}
	if nova.Models["codex"] != "gpt-5.6-terra" {
		t.Fatal("the owner's setting changed")
	}
	if len(newOnes) != 1 || newOnes[0].Named != "gpt-5.6-terra" || newOnes[0].Use != "gpt-6.2-sol" || newOnes[0].Reason != ModelMissing {
		t.Fatalf("new substitutes = %+v; want one, for gpt-5.6-terra", newOnes)
	}
	if e := m.Entries(); len(e) != 1 || e[0].Use != "gpt-6.2-sol" {
		t.Fatalf("entries = %+v", e)
	}
	listErr = errors.New("upstream returned 502")
	list = nil
	m.Check(context.Background(), named)
	if got := m.Apply(nova, "", "").Models["codex"]; got != "gpt-6.2-sol" {
		t.Fatalf("after an unreadable list codex runs %s", got)
	}
	listErr, list = nil, listOf("gpt-5.6-terra", "gpt-6.2-sol")
	m.Check(context.Background(), named)
	if got := m.Apply(nova, "", "").Models["codex"]; got != "gpt-5.6-terra" {
		t.Fatalf("a model back on the list runs %s", got)
	}
}

// A refused model runs as the medium-tier model, then the next one; with
// every medium model refused the provider is left out. A refusal is tried
// again after a day.
func TestARefusedModelRunsAsTheMediumTierModel(t *testing.T) {
	now := time.Date(2026, 12, 28, 20, 0, 0, 0, time.UTC)
	m := &ModelSubstitutes{Tiers: testTiers(), Now: func() time.Time { return now }}
	m.Refused("codex", "gpt-5.6-terra", "model is not supported when using Codex with a ChatGPT account")
	if got := m.Apply(nova, "", "").Models["codex"]; got != "gpt-6.2-sol" {
		t.Fatalf("after the refusal codex runs %s", got)
	}
	m.Refused("codex", "gpt-6.2-sol", "")
	if got := m.Apply(nova, "", "").Models["codex"]; got != "gpt-6.1-sol" {
		t.Fatalf("after the medium model's refusal codex runs %s", got)
	}
	m.Refused("codex", "gpt-6.1-sol", "")
	eng := m.Apply(nova, "", "")
	if _, ok := eng.Models["codex"]; ok || eng.Models["claude"] != "claude-opus-5-6" {
		t.Fatalf("with every medium model refused: %v; want codex left out", eng.Models)
	}
	if _, prov, _ := ResolveRuntime(AgentEngine{Runtime: "auto", Order: []string{"codex", "claude"}, Models: eng.Models}, "deep", true); prov != "claude" {
		t.Fatalf("the job runs on %s, want claude", prov)
	}
	now = now.Add(25 * time.Hour)
	if got := m.Apply(nova, "", "").Models["codex"]; got != "gpt-5.6-terra" {
		t.Fatalf("a day later codex runs %s", got)
	}
}

// A model still refused when it is tried again a day later is out for
// another day, counted from the new refusal, even when nothing looked it up
// between the day running out and that refusal.
func TestARefusalAfterTheDayRanOutStartsANewDay(t *testing.T) {
	now := time.Date(2026, 12, 28, 20, 0, 0, 0, time.UTC)
	m := &ModelSubstitutes{Tiers: testTiers(), Now: func() time.Time { return now }}
	m.Refused("codex", "gpt-5.6-terra", "")
	now = now.Add(25 * time.Hour)
	m.Refused("codex", "gpt-5.6-terra", "")
	if got := m.Apply(nova, "", "").Models["codex"]; got != "gpt-6.2-sol" {
		t.Fatalf("after the second refusal codex runs %s, want the medium model", got)
	}
	if e := m.Entries(); len(e) != 1 || !e[0].Since.Equal(now) {
		t.Fatalf("entries = %+v, want one since the second refusal", e)
	}
}

// A provider with no medium tier (or whose medium models are not on its
// list) has no substitute: it is left out and the next provider runs.
func TestAProviderWithNoMediumTierIsLeftOut(t *testing.T) {
	m := &ModelSubstitutes{Tiers: testTiers()}
	eng := AgentEngine{Runtime: "auto", Models: map[string]string{"antigravity": "Gemini 3 Pro", "codex": "gpt-6.2-sol"}}
	m.Refused("antigravity", "Gemini 3 Pro", "")
	if got := m.Apply(eng, "", ""); len(got.Models) != 1 || got.Models["codex"] != "gpt-6.2-sol" {
		t.Fatalf("models = %v", got.Models)
	}
	listed := &ModelSubstitutes{Tiers: testTiers(), List: func(context.Context, string) ([]ModelInfo, error) {
		return listOf("gpt-6.3-astra"), nil
	}}
	listed.Check(context.Background(), map[string][]string{"codex": {"gpt-5.6-terra"}})
	if got := listed.Apply(nova, "", ""); got.Models["codex"] != "" {
		t.Fatalf("with no medium model on the list codex runs %q; an unknown-tier model must not be picked", got.Models["codex"])
	}
}

// A review skips the model that wrote the work: when the only medium model
// is the author's, the reviewer leaves the provider out.
func TestTheOnlyMediumModelBeingTheAuthorsIsSkipped(t *testing.T) {
	tiers := ModelTiers{Tiers: map[string]map[string][]string{"codex": {"medium": {"gpt-6.2-sol"}}}}
	m := &ModelSubstitutes{Tiers: tiers}
	m.Refused("codex", "gpt-5.6-terra", "")
	if got := m.Apply(nova, "codex", "gpt-6.2-sol"); got.Models["codex"] != "" {
		t.Fatalf("the reviewer runs codex %q, the author's model", got.Models["codex"])
	}
	if got := m.Apply(nova, "claude", "claude-opus-5-6"); got.Models["codex"] != "gpt-6.2-sol" {
		t.Fatalf("work written on claude: the reviewer runs codex %q", got.Models["codex"])
	}
}

// An agent pinned to one provider gets the medium model too, and keeps its
// own when there is none.
func TestAPinnedAgentRunsTheMediumTierModel(t *testing.T) {
	m := &ModelSubstitutes{Tiers: testTiers()}
	clio := AgentEngine{Runtime: "claude-code", Provider: "claude", Model: "claude-opus-4-1"}
	m.Refused("claude", "claude-opus-4-1", "")
	if got := m.Apply(clio, "", ""); got.Model != "claude-sonnet-5-6" {
		t.Fatalf("pinned agent runs %s", got.Model)
	}
	m.Refused("claude", "claude-sonnet-5-6", "")
	if got := m.Apply(clio, "", ""); got.Model != "claude-opus-4-1" {
		t.Fatalf("with no substitute the pinned agent runs %s", got.Model)
	}
	var none *ModelSubstitutes
	if got := none.Apply(clio, "", ""); got.Model != clio.Model {
		t.Fatal("a nil record changed the model")
	}
}
