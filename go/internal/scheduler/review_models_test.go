package scheduler

import (
	"os"
	"path/filepath"
	"testing"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

func reviewModelsFor(m map[string]string) func() map[string]string {
	return func() map[string]string { return m }
}

// Reviews run on the review models, not on the reviewer's coding models
// (vap-52rg), and the provider whose model wrote the work is left out
// before that: Nova's work on Claude is reviewed on Codex's review model,
// not on Claude's.
func TestAReviewRunsOnTheReviewModelOfAnotherProvider(t *testing.T) {
	nova := harnesses.AgentEngine{AgentID: "nova", Name: "Nova", Runtime: "auto", Provider: "frontier",
		Models: map[string]string{"claude": "opus", "codex": "gpt-6.3-astra"}, FallbackModel: "deep"}
	review := reviewModelsFor(map[string]string{"claude": "claude-sonnet-5-6", "codex": "gpt-6.2-sol"})
	for _, c := range []struct{ authorProv, authorModel, want string }{
		{"claude", "opus", "codex/gpt-6.2-sol"},
		{"codex", "gpt-6.3-astra", "claude/claude-sonnet-5-6"},
	} {
		g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep", ReviewModels: review,
			ResolveAgent: func(string) harnesses.AgentEngine { return nova }}
		run := &jobRun{item: &store.WorkItem{AgentID: "nova"}, vs: &verifySession{}, dir: t.TempDir(),
			js: &jobState{Engine: nova, Provider: c.authorProv, Model: c.authorModel}}
		rs := &reviewState{Reviewer: "nova"}
		spec, _, err := g.reviewerSpec(run, rs)
		if err != nil {
			t.Fatal(err)
		}
		if got := rs.Provider + "/" + rs.Model; got != c.want || spec.Model != rs.Model {
			t.Fatalf("work on %s: reviewer runs on %s (spec %s), want %s", c.authorProv, got, spec.Model, c.want)
		}
	}
}

// A reviewer pinned to one provider reviews on that provider's review model.
func TestAPinnedReviewerRunsOnItsProvidersReviewModel(t *testing.T) {
	clio := harnesses.AgentEngine{AgentID: "claude", Name: "Clio", Runtime: "claude-code", Provider: "claude", Model: "opus"}
	vector := harnesses.AgentEngine{AgentID: "codex", Name: "Vector", Runtime: "opencode", Provider: "codex", Model: "gpt-6.1-terra"}
	g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep",
		ReviewModels: reviewModelsFor(map[string]string{"claude": "claude-sonnet-5-6"}),
		ResolveAgent: func(string) harnesses.AgentEngine { return clio }}
	run := &jobRun{item: &store.WorkItem{AgentID: "codex"}, vs: &verifySession{}, dir: t.TempDir(),
		js: &jobState{Engine: vector, Provider: "codex", Model: "gpt-6.1-terra"}}
	rs := &reviewState{Reviewer: "claude"}
	spec, _, err := g.reviewerSpec(run, rs)
	if err != nil {
		t.Fatal(err)
	}
	if got := rs.Provider + "/" + spec.Model; got != "claude/claude-sonnet-5-6" {
		t.Fatalf("Clio reviews on %s, want claude/claude-sonnet-5-6", got)
	}
}

// An agent pinned to one provider that reviews its own work in a fresh
// session runs that session on the provider's review model, and on its
// substitute when the review model does not work.
func TestAnAuthorReviewingItsOwnWorkUsesTheReviewModel(t *testing.T) {
	vector := harnesses.AgentEngine{AgentID: "codex", Name: "Vector", Runtime: "opencode", Provider: "codex", Model: "gpt-6.1-terra"}
	for _, c := range []struct {
		refused bool
		want    string
	}{{false, "gpt-6.2-sol"}, {true, "gpt-6.1-sol"}} {
		models := &harnesses.ModelSubstitutes{Tiers: harnesses.ModelTiers{Tiers: map[string]map[string][]string{"codex": {"medium": {"gpt-6.2-sol", "gpt-6.1-sol"}}}}}
		if c.refused {
			models.Refused("codex", "gpt-6.2-sol", "")
		}
		g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep", Models: models,
			ReviewModels: reviewModelsFor(map[string]string{"codex": "gpt-6.2-sol"})}
		run := &jobRun{item: &store.WorkItem{AgentID: "codex"}, vs: &verifySession{}, dir: t.TempDir(),
			js: &jobState{Engine: vector, Provider: "codex", Model: "gpt-6.1-terra"}}
		rs := &reviewState{Reviewer: "codex"}
		spec, _, err := g.reviewerSpec(run, rs)
		if err != nil {
			t.Fatal(err)
		}
		if spec.Model != c.want || rs.Model != c.want || rs.Provider != "codex" {
			t.Fatalf("refused=%v: own review runs %s/%s (state %s), want codex/%s", c.refused, rs.Provider, spec.Model, rs.Model, c.want)
		}
	}
}

// A local review keeps the local model server's model.
func TestALocalReviewKeepsTheLocalModel(t *testing.T) {
	forge := harnesses.AgentEngine{AgentID: "local", Name: "Forge", Runtime: "opencode", Provider: "local", Model: "inkling"}
	g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep",
		ReviewModels: reviewModelsFor(map[string]string{"local": "other", "claude": "claude-sonnet-5-6"})}
	run := &jobRun{item: &store.WorkItem{AgentID: "local"}, vs: &verifySession{}, dir: t.TempDir(),
		js: &jobState{Engine: forge, Provider: "local", Model: "inkling"}}
	rs := &reviewState{Reviewer: "local"}
	spec, _, err := g.reviewerSpec(run, rs)
	if err != nil {
		t.Fatal(err)
	}
	if spec.Model != "inkling" || rs.Model != "" {
		t.Fatalf("local own review runs %s (state %q), want the job's model", spec.Model, rs.Model)
	}
}

// A review that lands on Gemini carries the host's Antigravity sign-in, so
// the job's container, started for Claude, is started again with it
// mounted; one on Claude does not (vap-tbsm).
func TestAReviewOnGeminiCarriesTheAntigravitySignIn(t *testing.T) {
	home := t.TempDir()
	if err := os.MkdirAll(filepath.Join(home, ".gemini"), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FLEET_ANTIGRAVITY_HOME", home)
	nova := harnesses.AgentEngine{AgentID: "nova", Name: "Nova", Runtime: "auto", Provider: "frontier",
		Models: map[string]string{"claude": "opus", "antigravity": "gemini-3-pro"}, FallbackModel: "deep"}
	for _, c := range []struct {
		refused []string
		want    string
	}{{nil, ""}, {[]string{"claude"}, filepath.Join(home, ".gemini")}} {
		g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep",
			ResolveAgent: func(string) harnesses.AgentEngine { return nova }}
		run := &jobRun{item: &store.WorkItem{AgentID: "nova"}, vs: &verifySession{}, dir: t.TempDir(),
			js: &jobState{Engine: nova, Provider: "codex", Model: "gpt-6.3-astra"}}
		rs := &reviewState{Reviewer: "nova", Refused: c.refused}
		spec, _, err := g.reviewerSpec(run, rs)
		if err != nil {
			t.Fatal(err)
		}
		if got := spec.Env[harnesses.AgyAuthEnv]; got != c.want {
			t.Errorf("review on %s: sign-in %q, want %q", rs.Provider, got, c.want)
		}
	}
}
