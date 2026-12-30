package server

import (
	"testing"

	"vapula.dev/vapula/internal/config"
)

// With no agent naming one, the model checked is the review default.
func TestAgentModelsFallBackToTheReviewModel(t *testing.T) {
	models := AgentModels(config.Config{StateDir: t.TempDir()})
	s := &Server{}
	s.models = s.newModelSubstitutes()
	want := s.models.Tiers.Medium("claude")
	if len(want) == 0 || models["claude"] != want[0] {
		t.Fatalf("models = %v, want claude %v", models, want)
	}
}
