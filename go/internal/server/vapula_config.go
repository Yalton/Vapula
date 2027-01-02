package server

import (
	"log"
	"os"
	"strings"

	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/maintenance"
	"vapula.dev/vapula/internal/notify"
)

// SignalsConfig is config.json "signals", read when vapulad started.
func (s *Server) SignalsConfig() notify.Config {
	return s.vapulaCfg.Signals
}

// PrivateScanConfig is "private_scan" of api-clients.json, else of config.json,
// read when vapulad started.
// A mistake in it is logged and leaves the scan on, with its built-in patterns,
// for every repository.
func (s *Server) PrivateScanConfig() hostconfig.PrivateScan {
	p, err := hostconfig.ParsePrivateScan(s.vapulaCfg.PrivateScan)
	if err != nil {
		log.Printf("vapula: private_scan is not used, the built-in patterns apply to every repository: %v", err)
		p.ScanAll = true
	}
	return p
}

// CanaryConfig is config.json "canary", read when vapulad started, with
// its database names turned into the stub workspaces bd is run in: bd
// takes a beads directory, not a database name, so "ail" alone found
// nothing. A name with no stub is left as it is, and the canary's bd calls
// then fail with that in the log.
func (s *Server) CanaryConfig() maintenance.CanaryConfig {
	c := s.vapulaCfg.Canary
	resolve := func(repo, db string) string {
		if db == "" {
			return db
		}
		if st, err := os.Stat(db); err == nil && st.IsDir() {
			return db
		}
		dir, err := s.coordBeadsStub(repo, db)
		if err != nil {
			log.Printf("canary: no beads workspace for database %s: %v", db, err)
			return db
		}
		return dir
	}
	c.Database = resolve(c.Repo, c.Database)
	c.FaultDatabase = resolve("agents/Vapula", c.FaultDatabase)
	if len(c.Agents) == 0 {
		c.Agents = s.onePinnedAgentPerProvider()
	}
	return c
}

// onePinnedAgentPerProvider names the canary's agents when config.json names
// none: the first agent pinned to each provider, in settings order.
func (s *Server) onePinnedAgentPerProvider() []string {
	if s.settings == nil {
		return nil
	}
	cfg, err := s.settings.Load()
	if err != nil {
		return nil
	}
	var agents []string
	seen := map[string]bool{}
	for _, a := range cfg.Agents {
		rt, p := a.Engine.Runtime, strings.ToLower(strings.TrimSpace(a.Engine.Provider))
		if a.Archived || rt == "" || rt == "auto" || p == "" || p == "frontier" || seen[p] {
			continue
		}
		seen[p] = true
		agents = append(agents, a.ID)
	}
	return agents
}
