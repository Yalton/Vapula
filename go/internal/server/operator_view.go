package server

import (
	"net/http"

	"vapula.dev/vapula/internal/config"
)

// The owner's host configuration is shown read-only on the Settings page
// (owner's answer, 2026-12-13, vap-dqju.6): config.json is edited on the
// host and read when vapulad starts, and the env file comes from the
// deploy. The page shows the env values from GET /api/v1/config/effective
// (config_view.go) and the access part of config.json from here, with every
// token hash, secret and password left out.

// handleOperatorConfig is GET /api/operator-config: the parts of
// config.json this vapulad reads for access, as loaded at start.
func (s *Server) handleOperatorConfig(w http.ResponseWriter, _ *http.Request) {
	clients := make([]map[string]any, 0, len(s.vapulaCfg.APIClients))
	names := make([]string, 0, len(s.vapulaCfg.APIClients))
	for _, c := range s.vapulaCfg.APIClients {
		names = append(names, c.Name)
		mayAdd := c.MaySubmitJobs == nil || *c.MaySubmitJobs
		clients = append(clients, map[string]any{
			"name": c.Name, "owner": c.Owner, "contacts": orEmpty(c.Contacts), "repos": orEmpty(c.Repos),
			"may_submit_jobs": mayAdd, "may_create_repo": c.MayCreateRepo,
			"may_hand_off_projects": c.MayHandOffProjects, "may_run_compute": c.MayRunCompute,
			"may_manage_compute": c.MayManageCompute, "may_write_beads": c.MayWriteBeads,
			"max_open_jobs": c.MaxOpenJobs, "mailboxes": orEmpty(c.Mailboxes),
		})
	}
	principals := make([]map[string]any, 0, len(s.vapulaCfg.Coordination.Principals))
	for _, p := range s.vapulaCfg.Coordination.Principals {
		principals = append(principals, map[string]any{
			"id": p.ID, "scopes": orEmpty(p.Scopes), "repos": orEmpty(p.Repos), "beads_actor": p.BeadsActor,
		})
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"read_only": true,
		"source":    config.DefaultVapulaConfigPath(),
		"config": map[string]any{
			"api_clients":  clients,
			"coordination": map[string]any{"enabled": s.vapulaCfg.Coordination.Enabled, "principals": principals},
		},
		// version is the credential routes' (vap-dqju.7); nothing here saves.
		"version":              "1",
		"api_clients":          names,
		"coordination_enabled": s.vapulaCfg.Coordination.Enabled,
		"password_configured":  s.auth.password != "" || s.auth.currentPassword() != "",
	})
}

func orEmpty(v []string) []string {
	if v == nil {
		return []string{}
	}
	return v
}
