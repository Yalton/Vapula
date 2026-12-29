package server

import (
	"fmt"
	"slices"
	"strings"

	"vapula.dev/vapula/internal/broker"
)

// A review does not need the best model: each frontier provider has a model
// used only for reviews (fleet.review_models, vap-52rg), which by default is
// the provider's first medium-tier model (config/model_tiers.yaml). Local
// reviews keep the local model server's model, and a local-model review
// still does not merge by itself. The agents' coding models are untouched.

// reviewProviders are the providers a review model can be set for, in the
// order the Fleet page shows them.
var reviewProviders = []string{"claude", "antigravity", "codex"}

// reviewModelDefaults is, per provider, the model a review runs on when the
// owner has set none: the provider's first medium-tier model, or no entry
// when the tier table has none (the reviewer then keeps its own model).
// It is computed, never saved, so a new tier table moves the default.
func (s *Server) reviewModelDefaults() map[string]string {
	out := map[string]string{}
	if s.models == nil {
		return out
	}
	for _, p := range reviewProviders {
		if medium := s.models.Tiers.Medium(p); len(medium) > 0 {
			out[p] = medium[0]
		}
	}
	return out
}

// ReviewModels is, per provider, the model a review runs on: the owner's
// choice, else the default. The scheduler reads it for each review.
func (s *Server) ReviewModels() map[string]string {
	out := s.reviewModelDefaults()
	cfg, err := s.settings.Load()
	if err != nil {
		return out
	}
	for p, m := range cfg.Fleet.ReviewModels {
		if m = strings.TrimSpace(m); m != "" && slices.Contains(reviewProviders, p) {
			out[p] = m
		}
	}
	return out
}

// validateReviewModels refuses a review model for a provider that has none
// (local, or an unknown name) and a name with spaces where the provider's
// model ids have none.
func validateReviewModels(fleet FleetLimits) *settingsError {
	for p, m := range fleet.ReviewModels {
		field := "fleet.review_models." + p
		if !slices.Contains(reviewProviders, p) {
			return &settingsError{fmt.Sprintf("reviews have no model setting for %q; local reviews use the local model server's model", p), field}
		}
		if strings.TrimSpace(m) != m || strings.ContainsAny(m, " \t\n") || len(m) > 120 {
			return &settingsError{"a review model is one model id without spaces, or empty for the default", field}
		}
	}
	return nil
}

// reviewModelWarnings lists each review model the credential broker would
// refuse at run time, as modelWarnings does for the agents' models.
func reviewModelWarnings(fleet FleetLimits) []map[string]string {
	found := []map[string]string{}
	for _, p := range []string{"claude", "codex"} {
		m := fleet.ReviewModels[p]
		if m == "" || broker.ModelAllowed(p, m) || (p == "claude" && slices.Contains(claudeAliases, m)) {
			continue
		}
		found = append(found, map[string]string{"field": "fleet.review_models." + p, "message": fmt.Sprintf(
			"the review model for %s: the credential broker would refuse %q", p, m)})
	}
	return found
}
