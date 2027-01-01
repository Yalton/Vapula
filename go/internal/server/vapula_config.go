package server

import (
	"encoding/json"
	"log"
	"os"
	"path/filepath"
	"strings"

	"vapula.dev/vapula/internal/maintenance"
	"vapula.dev/vapula/internal/notify"
	"vapula.dev/vapula/internal/scheduler"
)

// VapulaConfig mirrors ~/.config/vapula/config.json for seamless drop-in cutover.
type VapulaConfig struct {
	PasswordScrypt string `json:"password_scrypt"`
	// PasswordSetAt is when `vapula password` last set it (Unix seconds); logins made
	// before it are refused after a restart.
	PasswordSetAt int64               `json:"password_set_at,omitempty"`
	APIClients    []VapulaAPIClient   `json:"api_clients"`
	Repos         []string            `json:"repos"`
	Compute       VapulaComputeConfig `json:"compute"`
	Coordination  CoordPrincipalsCfg  `json:"coordination"`
	// Orchestrator is the daily brake GET /api/v1/orchestrator/budget
	// reports to an orchestrator (vap-ygek.12).
	Orchestrator OrchestratorBudgetCfg `json:"orchestrator"`
	// ProjectStates names where stopped projects are read from, so intake
	// does not offer them (vap-yk2y.8; project_states.go).
	ProjectStates ProjectStatesCfg `json:"project_states"`
	// LargeJobs is the usage-aware daily budget for jobs submitted with
	// large: true (vap-hms8; GET /api/v1/large-jobs/budget).
	LargeJobs LargeJobsBudgetCfg `json:"large_jobs"`
	// Canary names the throwaway repository the fleet is handed a small
	// bead in on a schedule, so factory faults become Vapula beads
	// (vap-yk2y.10, docs/beads.md "Canary"). Off unless set.
	Canary maintenance.CanaryConfig `json:"canary"`
	// Signals names the pager and the outcome feed: a page when a job needs
	// the owner, a post per job outcome (vap-yk2y.3, docs/signals.md). Off
	// unless set.
	Signals notify.Config `json:"signals"`
	// PrivateScan is what a job's branch must not publish (private_scan.go).
	// Raw, so that a mistake in it cannot fail the whole file (PrivateScanConfig).
	PrivateScan json.RawMessage `json:"private_scan,omitempty"`
}

// LargeJobsBudgetCfg sizes the daily large-job budget:
// round(DailyCap * (1 - used/100)), where used is the usage of the frontier
// agent's providers on UsageWindow, combined by Combine ("mean", or "min"
// for the provider with the most headroom). Zero values take the defaults
// (10, "seven_day", "mean", orchestrator.timezone, else the host's zone).
type LargeJobsBudgetCfg struct {
	DailyCap    *int   `json:"daily_cap,omitempty"`
	UsageWindow string `json:"usage_window,omitempty"`
	Combine     string `json:"combine,omitempty"`
	Timezone    string `json:"timezone,omitempty"`
}

// OrchestratorBudgetCfg caps unattended orchestrator work per day: at most
// DailyCap handoff jobs on frontier agents, and per frontier provider at
// most MaxDailyWeeklyPct points of its 7-day window, the day counted in
// Timezone. Zero values take the defaults (20, 7.5, the host's zone).
type OrchestratorBudgetCfg struct {
	DailyCap          *int    `json:"daily_cap,omitempty"`
	MaxDailyWeeklyPct float64 `json:"max_daily_weekly_pct,omitempty"`
	Timezone          string  `json:"timezone,omitempty"`
}

// CoordPrincipalsCfg holds coordination-bridge principal registrations from config.json.
type CoordPrincipalsCfg struct {
	Enabled    bool                 `json:"enabled"`
	Principals []CoordPrincipalSpec `json:"principals"`
}

// CoordPrincipalSpec describes one desk-session coordination principal.
type CoordPrincipalSpec struct {
	ID          string   `json:"id"`
	TokenSHA256 string   `json:"token_sha256"`
	Scopes      []string `json:"scopes"`
	Repos       []string `json:"repos"`
	BeadsActor  string   `json:"beads_actor"`
}

// VapulaAPIClient is one bearer-token API client entry in config.json. See
// client_scope.go for what the scope fields allow.
type VapulaAPIClient struct {
	Name        string `json:"name"`
	TokenSHA256 string `json:"token_sha256"`
	// Owner makes the token act as the owner: every job, no limits.
	Owner bool `json:"owner,omitempty"`
	// Contacts are the agent ids a scoped client may submit to.
	Contacts []string `json:"contacts,omitempty"`
	// Repos are owner/name globs a scoped client may work in.
	Repos []string `json:"repos,omitempty"`
	// MaySubmitJobs false forbids submitting; absent allows it.
	MaySubmitJobs      *bool `json:"may_submit_jobs,omitempty"`
	MayCreateRepo      bool  `json:"may_create_repo,omitempty"`
	MayHandOffProjects bool  `json:"may_hand_off_projects,omitempty"`
	// MayRunCompute lets a scoped client use the compute pool
	// (/api/v1/compute/*); docs/compute-offload.md.
	MayRunCompute bool `json:"may_run_compute,omitempty"`
	// MayManageCompute lets a scoped client disable, enable and prune pool
	// hosts (`vapula pool disable|enable|prune`; compute_manage.go).
	MayManageCompute bool `json:"may_manage_compute,omitempty"`
	// MayWriteBeads lets a scoped client create and label beads in its
	// repositories (create_bead, add_label; vap-9hmq). Reading needs no flag.
	MayWriteBeads bool `json:"may_write_beads,omitempty"`
	// Mailboxes are standing vapula-mail mailbox names (for example
	// paperclip-supervisor) this scoped client reads, acks and sends as on
	// POST /mail-mcp; the owner's sessions mail them by name (vap-9z5x,
	// standing_mailbox.go). Without one, /mail-mcp is refused.
	Mailboxes []string `json:"mailboxes,omitempty"`
	// MaxOpenJobs caps the scoped client's queued and running jobs; a
	// submission past it gets 429 (default 10).
	MaxOpenJobs int `json:"max_open_jobs,omitempty"`
	// FromPolicyFile is set at load when api-clients.json names the client,
	// so its settings come from that deployed file and an edit of them in
	// config.json would not last past the next start (vap-g8kk).
	FromPolicyFile bool `json:"-"`
}

// VapulaComputeConfig holds compute-pool runner registrations and policy.
type VapulaComputeConfig struct {
	Enabled         bool                  `json:"enabled"`
	Images          []string              `json:"images"`
	ExclusiveLabels []string              `json:"exclusive_labels"`
	Runners         []VapulaComputeRunner `json:"runners"`
	// RunnerBundleDir is where controller/deploy.sh puts the runner bundle
	// and its hashes; empty means ~/agent-fleet/runner-bundle (vap-mqap).
	RunnerBundleDir string `json:"runner_bundle_dir,omitempty"`
	// Power is the reading of the power supply the hosts share (compute_power.go).
	Power VapulaPowerConfig `json:"power,omitzero"`
}

// VapulaComputeRunner describes one compute pool host runner.
type VapulaComputeRunner struct {
	Name         string `json:"name"`
	TokenSHA256  string `json:"token_sha256"`
	TicketSecret string `json:"ticket_secret"`
}

// LoadVapulaConfig loads ~/.config/vapula/config.json (or path) if it exists.
func LoadVapulaConfig(path string) (VapulaConfig, bool) {
	if path == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return VapulaConfig{}, false
		}
		path = filepath.Join(home, ".config", "vapula", "config.json")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return VapulaConfig{}, false
	}
	var cfg VapulaConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return VapulaConfig{}, false
	}
	loadAPIClientPolicy(filepath.Dir(path), &cfg)
	return cfg, true
}

// SignalsConfig is config.json "signals", read when vapulad started.
func (s *Server) SignalsConfig() notify.Config {
	return s.vapulaCfg.Signals
}

// PrivateScanConfig is config.json "private_scan", read when vapulad started.
// A mistake in it is logged and leaves the scan on, with its built-in patterns,
// for every repository.
func (s *Server) PrivateScanConfig() scheduler.PrivateScan {
	p, err := scheduler.ParsePrivateScan(s.vapulaCfg.PrivateScan)
	if err != nil {
		log.Printf("vapula: config.json private_scan is not used, the built-in patterns apply to every repository: %v", err)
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
