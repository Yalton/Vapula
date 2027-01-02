package server

import (
	"context"
	"errors"
	"path/filepath"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/scheduler"
)

// AgentModels is, per frontier provider, the model the check before a deploy
// runs (cmd/vapula-providercheck): the first an agent names, else the review
// model. It only reads.
func AgentModels(cfg config.Config) map[string]string {
	s := &Server{cfg: cfg, settings: NewSettingsStore(filepath.Join(cfg.StateDir, "settings.json"))}
	s.models = s.newModelSubstitutes() // its tier table holds the default review models
	models := map[string]string{}
	for p, named := range s.namedModels(reviewProviders...) {
		models[p] = named[0]
	}
	return models
}

// FileFaultBead files an agent fault from outside vapulad, as vapulad files
// its own: a bead in the fault database config.json names at path.
func FileFaultBead(ctx context.Context, path string, beads faultBeads, f scheduler.AgentFault) error {
	// A file with a mistake still names the fault database.
	cfg, problems := hostconfig.ReadVapulaConfig(path)
	if problems.File != nil && cfg.Canary.FaultDatabase == "" {
		return errors.New("config.json could not be read")
	}
	s := &Server{vapulaCfg: cfg, faultBeads: beads}
	return s.FileAgentFault(ctx, f)
}
