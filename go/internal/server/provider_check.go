package server

import (
	"context"
	"errors"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/scheduler"
)

// PinnedModels is the model the fleet's pinned agents name per frontier
// provider, for the check run before a deploy (cmd/vapula-providercheck).
// Agents that pick their provider are left out, and the first agent on a
// provider wins. It only reads.
func PinnedModels(cfg config.Config) map[string]string {
	models := map[string]string{}
	settings, err := NewSettingsStore(filepath.Join(cfg.StateDir, "settings.json")).Load()
	if err == nil {
		for _, a := range settings.Agents {
			rt, p := a.Engine.Runtime, strings.ToLower(strings.TrimSpace(a.Engine.Provider))
			if rt == "" || rt == "auto" || p == "frontier" || p == "local" || a.Engine.Model == "" || models[p] != "" {
				continue
			}
			models[p] = a.Engine.Model
		}
	}
	for p, m := range cfg.DefaultModels {
		if models[p] == "" {
			models[p] = m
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
