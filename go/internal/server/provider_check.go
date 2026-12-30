package server

import (
	"context"
	"errors"
	"path/filepath"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/scheduler"
)

// AgentModels is, per frontier provider, the models jobs and reviews run on,
// for the check before a deploy (cmd/vapula-providercheck). It only reads.
func AgentModels(cfg config.Config) map[string][]string {
	s := &Server{cfg: cfg, settings: NewSettingsStore(filepath.Join(cfg.StateDir, "settings.json"))}
	s.models = s.newModelSubstitutes() // its tier table holds the default review models
	return s.namedModels(reviewProviders...)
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
