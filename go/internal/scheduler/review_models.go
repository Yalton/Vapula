package scheduler

import (
	"maps"
	"strings"

	"vapula.dev/vapula/internal/harnesses"
)

// A review runs on its provider's review model (Server.ReviewModels,
// vap-52rg), not on the model the reviewer codes with. Local reviews keep
// the local model server's model.

// reviewModel is the model a review on provider runs on, or "" to keep the
// reviewer's own model.
func (g GitPipelineExecutor) reviewModel(provider string) string {
	provider = strings.TrimSpace(provider)
	if g.ReviewModels == nil || provider == "" || provider == "local" {
		return ""
	}
	return strings.TrimSpace(g.ReviewModels()[provider])
}

// withReviewModels is eng with each frontier provider's model replaced by
// that provider's review model. It runs after the providers whose coding
// model wrote the work are left out, so a picking reviewer still reviews on
// another provider.
func (g GitPipelineExecutor) withReviewModels(eng harnesses.AgentEngine) harnesses.AgentEngine {
	if g.ReviewModels == nil {
		return eng
	}
	if len(eng.Models) > 0 {
		models := maps.Clone(eng.Models)
		for p := range models {
			if m := g.reviewModel(p); m != "" {
				models[p] = m
			}
		}
		eng.Models = models
	}
	if !eng.Picks() {
		if m := g.reviewModel(eng.Provider); m != "" {
			eng.Model = m
		}
	}
	return eng
}

// ownReviewModel is the model an author that reviews its own work in a
// fresh session runs on: its provider's review model, or its substitute
// when that model does not work; "" keeps the job's model.
func (g GitPipelineExecutor) ownReviewModel(provider string) string {
	m := g.reviewModel(provider)
	if m == "" {
		return ""
	}
	if use, ok := g.Models.Use(provider, m, ""); ok {
		return use
	}
	return ""
}
