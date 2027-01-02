package server

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"slices"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
)

// The fleet's named models that do not work and their medium-tier
// substitutes (harnesses.ModelSubstitutes, vap-m8ue): the scheduler records
// refusals, a periodic check finds models gone from the provider's list,
// Settings shows what is used instead, and one bead per model asks an agent
// to bring the tier table up to date. The owner's settings never change.

// modelCheckInterval is how often the named models are checked against the
// providers' model lists.
const modelCheckInterval = 6 * time.Hour

// modelSubstitutedLabel marks the beads filed for a model with a substitute.
const modelSubstitutedLabel = "model-substituted"

// newModelSubstitutes builds the fleet's record from the tier table in force.
func (s *Server) newModelSubstitutes() *harnesses.ModelSubstitutes {
	m := &harnesses.ModelSubstitutes{List: s.listModels, OnNew: s.fileModelSubstituted}
	data, err := s.cfg.ModelTiersYAML()
	if err == nil {
		m.Tiers, err = harnesses.ParseModelTiers(data)
	}
	if err != nil {
		log.Printf("vapulad: %v; no model is substituted", err)
	}
	return m
}

// Models is the fleet's record of named models that do not work, which the
// scheduler shares.
func (s *Server) Models() *harnesses.ModelSubstitutes {
	return s.models
}

// namedModels is the models the agents and reviews name, per provider.
func (s *Server) namedModels(providers ...string) map[string][]string {
	out := map[string][]string{}
	cfg, err := s.settings.Load()
	if err != nil {
		return out
	}
	add := func(p, m string) {
		p, m = strings.TrimSpace(p), strings.TrimSpace(m)
		if slices.Contains(providers, p) && m != "" {
			out[p] = append(out[p], m)
		}
	}
	for _, a := range cfg.Agents {
		if a.Archived {
			continue
		}
		for p, m := range a.Engine.Models {
			add(p, m)
		}
		add(a.Engine.Provider, a.Engine.Model)
	}
	for p, m := range s.ReviewModels() {
		add(p, m)
	}
	return out
}

// CheckModels checks the named models against the providers' lists now and
// then every modelCheckInterval, until ctx ends.
func (s *Server) CheckModels(ctx context.Context) {
	for {
		named := s.namedModels(reviewProviders...)
		// agy's list is read for its Gemini models only (harnesses.ParseAgyModels),
		// so it says nothing about another name.
		named["antigravity"] = slices.DeleteFunc(named["antigravity"], func(m string) bool {
			return !strings.HasPrefix(m, "gemini-")
		})
		s.models.Check(ctx, named)
		select {
		case <-ctx.Done():
			return
		case <-time.After(modelCheckInterval):
		}
	}
}

// handleModelSubstitutes lists the named models Vapula does not use now and
// what it uses instead, for Settings.
func (s *Server) handleModelSubstitutes(w http.ResponseWriter, _ *http.Request) {
	list := s.models.Entries()
	if list == nil {
		list = []harnesses.ModelSubstitute{}
	}
	writeJSON(w, http.StatusOK, map[string]any{"substitutes": list})
}

// fileModelSubstituted files one bead in Vapula's own beads for an agent to
// update the tier table or the agents' models, unless one is open for the
// model. The owner is alerted only when no provider can run a job.
func (s *Server) fileModelSubstituted(e harnesses.ModelSubstitute) {
	db := s.CanaryConfig().FaultDatabase
	if db == "" {
		return
	}
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		beads := adapters.CLIBeadsClient{}
		open, err := beads.WithLabel(ctx, db, modelSubstitutedLabel, false)
		if err != nil {
			return
		}
		title := fmt.Sprintf("The %s model %s does not work; Vapula uses a substitute", e.Provider, e.Named)
		for _, b := range open {
			if b.Title == title {
				return
			}
		}
		why := "the provider refused it on a job"
		if e.Reason == harnesses.ModelMissing {
			why = "the provider's model list no longer has it"
		}
		use := "no medium-tier model, so its agents use their next provider"
		if e.Use != "" {
			use = "the medium-tier model " + e.Use
		}
		_, _ = beads.Create(ctx, db, adapters.NewBead{
			Title: title,
			Description: fmt.Sprintf("An agent names the %s model %s, and %s (%s). Vapula runs %s in its place "+
				"(harnesses.ModelSubstitutes, vap-m8ue); the owner's settings are unchanged and Settings shows the substitute.\n\n"+
				"Check the vendor's model page, update go/internal/config/model_tiers.yaml if the lineup changed, and "+
				"tell the owner which model to name instead. Do not change the owner's settings.", e.Provider, e.Named, why, e.Detail, use),
			Labels: []string{"bug", modelSubstitutedLabel},
		})
	}()
}
