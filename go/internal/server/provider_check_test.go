package server

import (
	"slices"
	"testing"

	"vapula.dev/vapula/internal/config"
)

// The check before a deploy runs the review models too: a retired reviewer
// model was the fault of vap-m8ue.
func TestAgentModelsIncludeTheReviewModels(t *testing.T) {
	models := AgentModels(config.Config{StateDir: t.TempDir()})
	s := &Server{}
	s.models = s.newModelSubstitutes()
	for _, p := range reviewProviders {
		if medium := s.models.Tiers.Medium(p); len(medium) > 0 && !slices.Contains(models[p], medium[0]) {
			t.Fatalf("%s: review model %s is not checked: %v", p, medium[0], models)
		}
	}
	if len(models["claude"]) == 0 {
		t.Fatalf("no review model is checked: %v", models)
	}
}
