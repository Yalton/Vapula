package server

import (
	"context"
	"errors"
	"path/filepath"
	"slices"
	"strings"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/scheduler"
)

// AgentModels is, per frontier provider, the models the fleet's agents run
// jobs on, for the check before a deploy (cmd/vapula-providercheck): each
// pinned agent's model and each model an agent that picks its provider names,
// or the provider's default when no agent names one. It only reads.
func AgentModels(cfg config.Config) map[string][]string {
	models := map[string][]string{}
	add := func(p, m string) {
		p, m = strings.ToLower(strings.TrimSpace(p)), strings.TrimSpace(m)
		if m != "" && p != "" && p != "local" && p != "frontier" && !slices.Contains(models[p], m) {
			models[p] = append(models[p], m)
		}
	}
	settings, err := NewSettingsStore(filepath.Join(cfg.StateDir, "settings.json")).Load()
	if err == nil {
		for _, a := range settings.Agents {
			if a.Archived {
				continue
			}
			add(a.Engine.Provider, a.Engine.Model)
			for p, m := range a.Engine.Models {
				add(p, m)
			}
		}
	}
	for p, m := range cfg.DefaultModels {
		if len(models[p]) == 0 {
			add(p, m)
		}
	}
	return models
}

// FileFaultBead files an agent fault from outside vapulad, as vapulad files
// its own: a bead in the fault database config.json names at path.
func FileFaultBead(ctx context.Context, path string, beads faultBeads, f scheduler.AgentFault) error {
	cfg, ok := LoadVapulaConfig(path)
	if !ok {
		return errors.New("config.json could not be read")
	}
	s := &Server{vapulaCfg: cfg, faultBeads: beads}
	return s.FileAgentFault(ctx, f)
}
