// Package hostconfig reads and edits the settings files kept on the host:
// config.json and api-clients.json in ~/.config/vapula. vapulad reads them at
// start and the vapula command edits them, so neither needs the other.
// Settings from the environment are in package config.
package hostconfig

import (
	"encoding/json"
	"os"
	"path/filepath"

	"vapula.dev/vapula/internal/maintenance"
	"vapula.dev/vapula/internal/notify"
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
	// does not offer them (vap-yk2y.8; server/project_states.go).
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

// ProjectStatesCfg is config.json "project_states". With no stolas_url the
// filter is off and every repository is offered, as before.
type ProjectStatesCfg struct {
	StolasURL string   `json:"stolas_url,omitempty"`  // the store's /mcp endpoint
	TokenFile string   `json:"token_file,omitempty"`  // default ~/.config/vapula/stolas-token
	Skip      []string `json:"skip_states,omitempty"` // default archived, abandoned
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
// scopes.go for what the scope fields allow.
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
	// hosts (`vapula pool disable|enable|prune`; server/compute_manage.go).
	MayManageCompute bool `json:"may_manage_compute,omitempty"`
	// MayWriteBeads lets a scoped client create and label beads in its
	// repositories (create_bead, add_label; vap-9hmq). Reading needs no flag.
	MayWriteBeads bool `json:"may_write_beads,omitempty"`
	// Mailboxes are standing vapula-mail mailbox names (for example
	// paperclip-supervisor) this scoped client reads, acks and sends as on
	// POST /mail-mcp; the owner's sessions mail them by name (vap-9z5x,
	// server/standing_mailbox.go). Without one, /mail-mcp is refused.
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
	// Power is the reading of the power supply the hosts share.
	Power VapulaPowerConfig `json:"power,omitzero"`
}

// VapulaComputeRunner describes one compute pool host runner.
type VapulaComputeRunner struct {
	Name         string `json:"name"`
	TokenSHA256  string `json:"token_sha256"`
	TicketSecret string `json:"ticket_secret"`
}

// VapulaPowerConfig is `compute.power` of config.json. With no source nothing is read or held.
type VapulaPowerConfig struct {
	// Source names the kind of reading (powerMeters in server/compute_power.go); URL and Query are what that kind needs.
	Source string `json:"source"`
	URL    string `json:"url"`
	Query  string `json:"query"`
	// StartMax is the highest load, in percent, at which a run may start.
	StartMax float64 `json:"start_max,omitempty"`
	// StopAbove is the load above which, after StopAfterSeconds, the newest run is stopped.
	StopAbove        float64 `json:"stop_above,omitempty"`
	StopAfterSeconds int     `json:"stop_after_seconds,omitempty"`
	// A run of HeavyCPUs cores or more starts HeavySpacingSeconds after the one before it.
	HeavyCPUs           float64 `json:"heavy_cpus,omitempty"`
	HeavySpacingSeconds int     `json:"heavy_spacing_seconds,omitempty"`
	ReadEverySeconds    int     `json:"read_every_seconds,omitempty"`
	// NeedReading names the hosts that are given no run while there is no reading.
	NeedReading []string `json:"hosts_that_need_a_reading,omitempty"`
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
