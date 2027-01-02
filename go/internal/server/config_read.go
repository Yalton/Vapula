package server

// What vapulad does about a config.json it cannot read fully (vap-b9dfp).
// Reading it is hostconfig's.

import (
	"context"
	"log"
	"net/http"

	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/scheduler"
)

// withoutAccess is what is kept of a file that cannot be trusted: nothing
// that lets anyone in, and the rest so the fault can still be filed.
func withoutAccess(cfg hostconfig.VapulaConfig) hostconfig.VapulaConfig {
	cfg.PasswordScrypt, cfg.APIClients = "", nil
	cfg.Coordination, cfg.Compute = hostconfig.CoordPrincipalsCfg{}, hostconfig.VapulaComputeConfig{}
	return cfg
}

// refuseUnreadableConfig answers a request that needs a login while there
// have been no good settings since start.
func (s *Server) refuseUnreadableConfig(w http.ResponseWriter, r *http.Request) bool {
	if s.configProblems.File == nil {
		return false
	}
	writeError(w, r, http.StatusServiceUnavailable,
		"config.json on the vapulad host has a mistake; see the vapulad log", "", nil)
	return true
}

// rereadConfig is config.json as it is on disk now, or the settings in use
// when it cannot be read fully.
func (s *Server) rereadConfig(ctx context.Context) hostconfig.VapulaConfig {
	cfg, problems := hostconfig.ReadVapulaConfig("")
	s.reportConfigProblems(ctx, problems)
	if problems.Missing || problems.File != nil || problems.Policy != nil {
		return s.vapulaCfg
	}
	return cfg
}

// ReportConfigFault files what was wrong with config.json at start.
func (s *Server) ReportConfigFault(ctx context.Context) {
	s.reportConfigProblems(ctx, s.configProblems)
}

// reportConfigProblems logs and files each mistake once per start.
func (s *Server) reportConfigProblems(ctx context.Context, problems hostconfig.ConfigProblems) {
	s.configFaultMu.Lock()
	defer s.configFaultMu.Unlock()
	for _, problem := range problems.List() {
		msg := problem.Error()
		if s.configFaultSaid[msg] {
			continue
		}
		if s.configFaultSaid == nil {
			s.configFaultSaid = map[string]bool{}
		}
		s.configFaultSaid[msg] = true
		log.Printf("vapula: %s", msg)
		if err := s.FileAgentFault(ctx, scheduler.AgentFault{
			Phase: "config_mistake", Title: "Vapula's config.json has a mistake", Detail: msg,
		}); err != nil {
			log.Printf("vapula: could not file the config.json fault: %v", err)
		}
	}
}
