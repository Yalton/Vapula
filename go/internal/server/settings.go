package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/maintenance"
)

// EngineSettings mirrors controller/vapula-ui/src/api.ts EngineSettings.
type EngineSettings struct {
	Runtime       string            `json:"runtime"`
	Provider      string            `json:"provider"`
	Model         string            `json:"model,omitempty"`
	Models        map[string]string `json:"models,omitempty"`
	FallbackModel string            `json:"fallback_model,omitempty"`
}

// AgentSettings mirrors controller/vapula-ui/src/api.ts AgentSettings plus idle/runtime limits.
type AgentSettings struct {
	ID            string         `json:"id"`
	Name          string         `json:"name"`
	Handle        string         `json:"handle"`
	Avatar        string         `json:"avatar"`
	Engine        EngineSettings `json:"engine"`
	Modes         []string       `json:"modes"`
	Archived      bool           `json:"archived"`
	MaxConcurrent int            `json:"max_concurrent,omitempty"`
	IdleMinutes   *int           `json:"idle_minutes,omitempty"`
	PastUsageGate bool           `json:"past_usage_gate,omitempty"`
	// Paused stops new jobs starting for the agent: its queued jobs wait,
	// and jobs already running carry on (for a model-server restart).
	Paused bool `json:"paused,omitempty"`
}

// FleetLimits mirrors controller/vapula-ui/src/api.ts FleetLimits.
type FleetLimits struct {
	// LegacyUsageThreshold is the one line from before the weekly and
	// five-hour lines; fillUsageGuard reads it and clears it.
	LegacyUsageThreshold *float64 `json:"usage_threshold,omitempty"`
	// UsageGuard is the usage guard's limits and providers (usage_guard.go).
	UsageGuard    *UsageGuardSettings `json:"usage_guard,omitempty"`
	LocalEndpoint string              `json:"local_endpoint"`
	OrgOwners     map[string]string   `json:"org_owners,omitempty"`
	// BotGrantSkip are repositories the bot is never added to; unset (nil)
	// means maintenance.DefaultBotGrantSkip, and a set empty list skips
	// none. A pointer, so an empty list survives a save: a bare slice with
	// omitempty dropped [] and fell back to the defaults.
	BotGrantSkip *[]string `json:"bot_grant_skip,omitempty"`
	// ExtraCollaborators are accounts given read or write on the owner's
	// new repositories alongside the bot, by the same rule (vap-vq55).
	ExtraCollaborators []maintenance.Collaborator `json:"extra_collaborators,omitempty"`
	// ReviewAgents names, per author agent ID, the agent that reviews the
	// PRs that agent's jobs open; "*" is the default for every other author.
	// An author with no entry, or one naming an unknown or archived agent,
	// is reviewed by its own agent in a fresh session (vap-fx5p).
	ReviewAgents map[string]string `json:"review_agents,omitempty"`
	// ReviewModels names, per frontier provider, the model reviews run on;
	// a provider with none uses its medium-tier model (review_models.go).
	ReviewModels map[string]string `json:"review_models,omitempty"`
	// FallbackOrder is the order of providers a job moves through when its
	// provider is out of usage; unset means defaultFallbackOrder (the
	// owner's decision of 2026-12-13, vap-vvgh).
	FallbackOrder []string `json:"fallback_order,omitempty"`
	// HeldReviewLabel is the label a PR the local model wrote gets while it
	// waits for a frontier or owner review; unset means
	// scheduler.DefaultHeldReviewLabel, "-" none.
	HeldReviewLabel string `json:"held_review_label,omitempty"`
	// FollowUpLabels are the labels of a bead Vapula files for a PR
	// reviewer's follow-up (vap-bc0j); unset means DefaultFollowUpLabels,
	// ["-"] none.
	FollowUpLabels []string `json:"follow_up_labels,omitempty"`
	// HandsOnLabel is added to a follow-up that needs a host, a credential
	// or another repository, so the agent with that access takes it, not
	// the fleet; unset means DefaultHandsOnLabel, "-" none.
	HandsOnLabel string `json:"hands_on_label,omitempty"`
	// HeldReviewAgent is the agent that reviews held local PRs once its
	// provider has usage; unset means the first active frontier agent in
	// FallbackOrder whose provider has usage.
	HeldReviewAgent string `json:"held_review_agent,omitempty"`
	// DrillFrontierOut names frontier providers to treat as out of usage
	// for a drill, "*" every one; empty (the default) is no drill
	// (drill.go, vap-htif).
	DrillFrontierOut []string `json:"drill_frontier_out,omitempty"`
	// WatchDefaultBranch names the repositories whose default branch is
	// watched for failing checks (vap-5d5n), empty (the default) for none;
	// RepairContact the agent that repairs one that stays red, unset for none.
	WatchDefaultBranch []string `json:"watch_default_branch,omitempty"`
	RepairContact      string   `json:"repair_contact,omitempty"`
}

// FleetSettings mirrors controller/vapula-ui/src/api.ts FleetSettings.
type FleetSettings struct {
	Version int             `json:"version"`
	Agents  []AgentSettings `json:"agents"`
	Fleet   FleetLimits     `json:"fleet"`
	Team    map[string]any  `json:"team"`
}

// Contact mirrors controller/vapula-ui/src/api.ts Contact.
type Contact struct {
	ID            string   `json:"id"`
	Name          string   `json:"name"`
	Tier          string   `json:"tier"`
	Provider      *string  `json:"provider"`
	Modes         []string `json:"modes"`
	Handle        string   `json:"handle,omitempty"`
	Avatar        string   `json:"avatar,omitempty"`
	Engine        string   `json:"engine,omitempty"`
	EngineModel   string   `json:"engine_model,omitempty"`
	Archived      bool     `json:"archived,omitempty"`
	PastUsageGate bool     `json:"past_usage_gate,omitempty"`
}

// SettingsStore persists FleetSettings atomically on disk with optimistic versioning.
type SettingsStore struct {
	path string
	mu   sync.Mutex
}

// NewSettingsStore creates a SettingsStore backed by path.
func NewSettingsStore(path string) *SettingsStore {
	return &SettingsStore{path: path}
}

// Path is the file the settings are read from and saved to.
func (ss *SettingsStore) Path() string { return ss.path }

// Load returns the current FleetSettings or sane defaults if the file does not exist yet.
func (ss *SettingsStore) Load() (FleetSettings, error) {
	ss.mu.Lock()
	defer ss.mu.Unlock()
	return ss.loadLocked()
}

func (ss *SettingsStore) loadLocked() (FleetSettings, error) {
	raw, err := os.ReadFile(ss.path)
	if err != nil {
		if os.IsNotExist(err) {
			cfg := FleetSettings{Version: 1, Agents: []AgentSettings{}}
			fillUsageGuard(&cfg.Fleet)
			return cfg, nil
		}
		return FleetSettings{}, err
	}
	var cfg FleetSettings
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return FleetSettings{}, err
	}
	if cfg.Agents == nil {
		cfg.Agents = []AgentSettings{}
	}
	if cfg.Version <= 0 {
		cfg.Version = 1
	}
	fillUsageGuard(&cfg.Fleet)
	return cfg, nil
}

// ErrVersionConflict indicates a stale settings version on PUT /api/settings.
var ErrVersionConflict = errors.New("settings version conflict")

// Save validates expectedVersion, bumps Version, and writes atomically.
func (ss *SettingsStore) Save(next FleetSettings, expectedVersion int) (FleetSettings, int, error) {
	ss.mu.Lock()
	defer ss.mu.Unlock()

	cur, err := ss.loadLocked()
	if err != nil {
		return FleetSettings{}, 0, err
	}
	if expectedVersion != cur.Version {
		return FleetSettings{}, cur.Version, ErrVersionConflict
	}
	if next.Agents == nil {
		next.Agents = []AgentSettings{}
	}
	next.Version = cur.Version + 1
	if err := os.MkdirAll(filepath.Dir(ss.path), 0o700); err != nil {
		return FleetSettings{}, cur.Version, err
	}
	data, err := json.MarshalIndent(next, "", "  ")
	if err != nil {
		return FleetSettings{}, cur.Version, err
	}
	tmp := ss.path + ".tmp"
	if err := os.WriteFile(tmp, append(data, '\n'), 0o600); err != nil {
		return FleetSettings{}, cur.Version, err
	}
	if err := os.Rename(tmp, ss.path); err != nil {
		return FleetSettings{}, cur.Version, err
	}
	return next, next.Version, nil
}

func (s *Server) handleContacts(w http.ResponseWriter, r *http.Request) {
	cfg, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	contacts := make([]Contact, 0, len(cfg.Agents))
	for _, a := range cfg.Agents {
		var prov *string
		if a.Engine.Provider != "" {
			p := a.Engine.Provider
			prov = &p
		}
		modes := a.Modes
		if modes == nil {
			modes = []string{}
		}
		avatar := a.Avatar
		if avatar != "" && avatar[0] != '/' {
			avatar = "/avatars/" + avatar
		}
		engineLabel := engineSummary(a.Engine)
		contacts = append(contacts, Contact{
			ID:            a.ID,
			Name:          a.Name,
			Tier:          a.ID,
			Provider:      prov,
			Modes:         modes,
			Handle:        a.Handle,
			Avatar:        avatar,
			Engine:        engineLabel,
			EngineModel:   a.Engine.Model,
			Archived:      a.Archived,
			PastUsageGate: a.PastUsageGate,
		})
	}
	writeJSON(w, http.StatusOK, contacts)
}

func (s *Server) defaultEngineOptions() map[string]any {
	localModel := s.cfg.ModelID
	if localModel == "" {
		localModel = "local-deep"
	}
	return map[string]any{
		"engines": []map[string]string{
			{"value": "opencode/local", "runtime": "opencode", "provider": "local", "model_field": "model", "label": "OpenCode (local)"},
			{"value": "claude-code/claude", "runtime": "claude-code", "provider": "claude", "model_field": "model", "label": "Claude Code"},
			{"value": "opencode/codex", "runtime": "opencode", "provider": "codex", "model_field": "model", "label": "OpenCode (Codex)"},
			{"value": "antigravity/antigravity", "runtime": "antigravity", "provider": "antigravity", "model_field": "model", "label": providerLabels["antigravity"]},
			{"value": "auto/frontier", "runtime": "auto", "provider": "frontier", "model_field": "models", "label": "Auto (frontier)"},
		},
		"default_models": map[string]string{
			"local": localModel,
			// What a new agent starts with comes from the install
			// (VAPULA_DEFAULT_MODELS); "frontier" is a provider, not a model.
			"claude":      s.cfg.DefaultModels["claude"],
			"codex":       s.cfg.DefaultModels["codex"],
			"antigravity": s.cfg.DefaultModels["antigravity"],
		},
		"default_max_concurrent": map[string]int{
			"local":       defaultMaxConcurrent("local"),
			"claude":      defaultMaxConcurrent("claude"),
			"codex":       defaultMaxConcurrent("codex"),
			"antigravity": defaultMaxConcurrent("antigravity"),
			"frontier":    defaultMaxConcurrent("frontier"),
		},
		"frontier_providers": []map[string]any{
			{"id": "claude", "label": "Claude", "builtin": true, "required": false},
			{"id": "codex", "label": "Codex", "builtin": true, "required": false},
			{"id": "antigravity", "label": providerLabels["antigravity"], "builtin": true, "required": false},
		},
	}
}

func (s *Server) handleGetSettings(w http.ResponseWriter, r *http.Request) {
	cfg, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	cfg.Fleet.LocalEndpoint = s.cfg.ModelBaseURL
	// An agent saved without a limit shows the one it runs with, so the page
	// can save it again unchanged.
	for i := range cfg.Agents {
		if cfg.Agents[i].MaxConcurrent <= 0 {
			cfg.Agents[i].MaxConcurrent = defaultMaxConcurrent(cfg.Agents[i].Engine.Provider)
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"settings": cfg,
		"version":  cfg.Version,
		"limits": map[string]any{
			"team": map[string]int{"repos": 5, "builders": 8, "max_parallel": 8, "instruction_length": 20000},
		},
		"engine_options": s.defaultEngineOptions(),
		// What a review runs on when the owner sets no review model (vap-52rg).
		"review_model_defaults": s.reviewModelDefaults(),
	})
}

func (s *Server) handlePutSettings(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Settings FleetSettings `json:"settings"`
		Version  int           `json:"version"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	// Local jobs reach the model through VAPULA_MODEL_BASE_URL; a different
	// endpoint saved here would be shown as in use and never be (vap-ygek.7).
	if ep := body.Settings.Fleet.LocalEndpoint; ep != s.cfg.ModelBaseURL {
		writeError(w, r, http.StatusBadRequest, localEndpointFixed(s.cfg.ModelBaseURL), "fleet.local_endpoint", nil)
		return
	}
	current, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if body.Version != current.Version {
		writeError(w, r, http.StatusConflict, "settings changed concurrently; reload and retry", "version", &current.Version)
		return
	}
	// A save from a client that does not know the guard keeps its settings.
	if body.Settings.Fleet.UsageGuard == nil {
		body.Settings.Fleet.UsageGuard = current.Fleet.UsageGuard
	}
	fillUsageGuard(&body.Settings.Fleet)
	prepared, bad := prepareAgents(body.Settings, current)
	if bad == nil {
		bad = validateAgents(prepared)
	}
	if bad == nil {
		bad = validateReviewModels(prepared.Fleet)
	}
	if bad == nil {
		bad = validateUsageGuard(prepared.Fleet.UsageGuard)
	}
	if bad == nil {
		if err := maintenance.ValidateCollaborators(prepared.Fleet.ExtraCollaborators); err != nil {
			bad = &settingsError{message: err.Error(), field: "fleet.extra_collaborators"}
		}
	}
	if bad == nil {
		bad = s.validateRepairSettings(r.Context(), &prepared, current)
	}
	if bad != nil {
		writeError(w, r, http.StatusBadRequest, bad.message, bad.field, nil)
		return
	}
	// Save refuses a version that moved since Load, so prepared stays valid.
	saved, curVer, err := s.settings.Save(prepared, body.Version)
	if errors.Is(err, ErrVersionConflict) {
		writeError(w, r, http.StatusConflict, "settings changed concurrently; reload and retry", "version", &curVer)
		return
	}
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"settings": saved,
		"version":  saved.Version,
		"warnings": append(modelWarnings(saved), reviewModelWarnings(saved.Fleet)...),
	})
}

// localEndpointFixed says where the local model endpoint is set.
func localEndpointFixed(current string) string {
	if current == "" {
		current = "not set"
	}
	return "The local model endpoint comes from VAPULA_MODEL_BASE_URL in vapulad's environment (now " +
		current + "); change it there and restart vapulad."
}

func (s *Server) handleDeleteAgent(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	cfg, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	filtered := make([]AgentSettings, 0, len(cfg.Agents))
	var gone *AgentSettings
	for i, a := range cfg.Agents {
		if a.ID == id {
			gone = &cfg.Agents[i]
			continue
		}
		filtered = append(filtered, a)
	}
	if gone == nil {
		writeError(w, r, http.StatusNotFound, "agent not found", "id", nil)
		return
	}
	// Deleting an agent with threads would orphan them; archiving keeps them
	// reachable.
	threads, err := s.store.ListThreadsByContact(r.Context(), id)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if len(threads) > 0 {
		writeError(w, r, http.StatusConflict, gone.Name+" has threads; archive it instead", "", nil)
		return
	}
	cfg.Agents = filtered
	if _, _, err := s.settings.Save(cfg, cfg.Version); err != nil {
		writeError(w, r, http.StatusConflict, err.Error(), "", nil)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

// handleGetAlerts lists the controller's alerts for the Settings page, newest first (vap-gu45).
func (s *Server) handleGetAlerts(w http.ResponseWriter, r *http.Request) {
	alerts, err := s.store.ListAlerts(r.Context())
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	orNil := func(v string) any {
		if v == "" {
			return nil
		}
		return v
	}
	// An alert about a job opens it: the job's thread and the contact it
	// sits under, with its title to name it (vap-wmv6). A thread since
	// deleted leaves the alert unlinked.
	out := make([]map[string]any, 0, len(alerts))
	for _, a := range alerts {
		var thread, contact, title any
		if a.Thread != "" {
			if th, err := s.store.GetThread(r.Context(), a.Thread); err == nil && th != nil {
				thread, contact, title = th.ID, orNil(th.Contact), orNil(th.Title)
			}
		}
		out = append(out, map[string]any{
			"text": a.Text, "time": a.Time, "first": a.First, "count": a.Count,
			"repo": orNil(a.Repo), "issue": nil, "thread": thread, "contact": contact, "job": title,
		})
	}
	writeJSON(w, http.StatusOK, out)
}

// handleDismissAlerts drops one alert, named by its text and its first or last time, or all.
func (s *Server) handleDismissAlerts(w http.ResponseWriter, r *http.Request) {
	var body struct {
		All  bool    `json:"all"`
		Text *string `json:"text"`
		Time *string `json:"time"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	if body.All {
		if err := s.store.DismissAllAlerts(r.Context()); err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
		return
	}
	if body.Text == nil || body.Time == nil {
		writeError(w, r, http.StatusBadRequest, "text and time must be strings", "", nil)
		return
	}
	found, err := s.store.DismissAlert(r.Context(), *body.Text, *body.Time)
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	if !found {
		writeError(w, r, http.StatusNotFound, "no such alert", "", nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// handleModels lists the models Settings offers for an agent: the local
// model server's for "local", the vendor's (through the credential broker)
// for claude and codex, agy's own Gemini models for antigravity
// (agy_models.go). A list that cannot be read comes back empty with
// the reason, so the owner can still type a model by hand.
func (s *Server) handleModels(w http.ResponseWriter, r *http.Request) {
	provider := strings.TrimSpace(r.URL.Query().Get("provider"))
	if provider == "" {
		provider = "local"
	}
	models, err := s.listModels(r.Context(), provider)
	reply := map[string]any{"models": models, "error": ""}
	if models == nil {
		reply["models"] = []harnesses.ModelInfo{}
	}
	if err != nil {
		reply["error"] = err.Error()
		// Settings shows the provider's sign-in button with the field.
		reply["signed_out"] = errors.Is(err, harnesses.ErrAgyNotSignedIn)
	}
	writeJSON(w, http.StatusOK, reply)
}

func (s *Server) listModels(ctx context.Context, provider string) ([]harnesses.ModelInfo, error) {
	switch provider {
	case "local":
		return harnesses.ListLocalModels(ctx, s.cfg.ModelBaseURL, s.cfg.ModelAPIKey)
	case "claude":
		models, err := s.broker.Models(provider)
		return withClaudeAliases(models), err
	case "codex":
		return s.broker.Models(provider)
	case "antigravity":
		if s.agyModels == nil {
			return nil, fmt.Errorf("Vapula has no model list for %s, so type the model name.", providerLabels[provider])
		}
		return s.agyModels.list(ctx)
	default:
		label := providerLabels[provider]
		if label == "" {
			label = provider
		}
		return nil, fmt.Errorf("Vapula has no model list for %s, so type the model name.", label)
	}
}

func (s *Server) handleAvatar(w http.ResponseWriter, r *http.Request) {
	name := filepath.Base(r.PathValue("name"))
	if name == "" || name == "." || name == ".." {
		http.NotFound(w, r)
		return
	}
	var candidates []string
	if avatarName.MatchString(name) && s.cfg.StateDir != "" {
		// An uploaded picture (vap-dqju.8): its name carries its hash, so it never changes.
		w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		candidates = append(candidates, filepath.Join(s.avatarDir(), name))
	}
	if s.cfg.UIDir != "" {
		candidates = append(candidates,
			filepath.Join(filepath.Dir(s.cfg.UIDir), "avatars", name),
			filepath.Join(s.cfg.UIDir, "avatars", name))
	}
	for _, p := range candidates {
		if st, err := os.Stat(p); err == nil && !st.IsDir() {
			http.ServeFile(w, r, p)
			return
		}
	}
	http.NotFound(w, r)
}

// handleOperatorCredentials says which secrets are set, never their values.
// POST changes them (credential_routes.go).
func (s *Server) handleOperatorCredentials(w http.ResponseWriter, r *http.Request) {
	// config.json as it is now, so a change made in Settings or with the
	// vapula command shows before vapulad restarts.
	cfg := s.rereadConfig(r.Context())
	clients := make([]map[string]any, 0, len(cfg.APIClients))
	for _, c := range cfg.APIClients {
		clients = append(clients, map[string]any{"name": c.Name, "owner": c.Owner, "from_policy_file": c.FromPolicyFile})
	}
	principals := make([]string, 0, len(cfg.Coordination.Principals))
	for _, p := range cfg.Coordination.Principals {
		principals = append(principals, p.ID)
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"password":                cfg.PasswordScrypt != "",
		"forge":                   map[string]any{"configured": tokenFileSet(s.cfg.ForgeTokenFile), "file": s.cfg.ForgeTokenFile},
		"owner_forge":             map[string]any{"configured": tokenFileSet(s.cfg.OwnerForgeTokenFile), "file": s.cfg.OwnerForgeTokenFile},
		"api_clients":             clients,
		"coordination_principals": principals,
		"forge_checkable":         s.cfg.ForgeURL != "",
		"pending_restart":         !sameAccess(cfg, s.vapulaCfg),
	})
}

// sameAccess reports whether two configs grant the same password, tokens
// and scopes, i.e. whether vapulad already runs with a.
func sameAccess(a, b hostconfig.VapulaConfig) bool {
	ja, _ := json.Marshal([]any{a.PasswordScrypt, a.APIClients, a.Coordination})
	jb, _ := json.Marshal([]any{b.PasswordScrypt, b.APIClients, b.Coordination})
	return string(ja) == string(jb)
}

// tokenFileSet reports whether path names a file with a token in it.
func tokenFileSet(path string) bool {
	if path == "" {
		return false
	}
	raw, err := os.ReadFile(path)
	return err == nil && strings.TrimSpace(string(raw)) != ""
}

func (s *Server) handleCoordBeads(w http.ResponseWriter, r *http.Request) {
	repoFilter := r.URL.Query().Get("repo")
	sessions, err := s.store.ListLiveCoordSessions(r.Context(), time.Now())
	if err != nil {
		writeJSON(w, http.StatusOK, map[string]any{"repositories": []any{}})
		return
	}
	seen := map[string]bool{}
	repos := make([]map[string]any, 0)
	for _, cs := range sessions {
		if cs.Repo == "" || seen[cs.Repo] || (repoFilter != "" && cs.Repo != repoFilter) {
			continue
		}
		seen[cs.Repo] = true
		repos = append(repos, map[string]any{
			"repository": cs.Repo,
			"state":      "ok",
			"counts":     map[string]any{"inProgress": 0, "ready": 0, "readyByPriority": map[string]int{}},
			"ready":      []any{},
			"inProgress": []any{},
		})
	}
	writeJSON(w, http.StatusOK, map[string]any{"repositories": repos})
}

// ResolveAgent looks up a configured agent's engine settings by ID or handle,
// without the providers that are out.
func (s *Server) ResolveAgent(agentID string) harnesses.AgentEngine {
	return s.resolveAgent(agentID, s.usageLines())
}

// ResolveMarkedAgent is ResolveAgent for a job with mark (store.UsageMark):
// when the lines leave no provider, those that do not hold the job are set
// aside.
func (s *Server) ResolveMarkedAgent(agentID, mark string) harnesses.AgentEngine {
	lines := s.usageLines()
	eng := s.resolveAgent(agentID, lines)
	if len(eng.Models) == 0 && mark != "" {
		return s.resolveAgent(agentID, lines.heldFor(mark))
	}
	return eng
}

func (s *Server) resolveAgent(agentID string, lines usageLines) harnesses.AgentEngine {
	cfg, err := s.settings.Load()
	if err != nil {
		return harnesses.AgentEngine{AgentID: agentID}
	}
	for _, a := range cfg.Agents {
		if a.ID == agentID || a.Handle == agentID {
			return s.withUsageLeft(harnesses.AgentEngine{
				AgentID:       a.ID,
				Name:          a.Name,
				Runtime:       a.Engine.Runtime,
				Provider:      a.Engine.Provider,
				Model:         a.Engine.Model,
				Models:        a.Engine.Models,
				FallbackModel: a.Engine.FallbackModel,
				Order:         fallbackOrder(cfg),
				IdleMinutes:   a.IdleMinutes,
			}, lines, len(cfg.Fleet.DrillFrontierOut) > 0)
		}
	}
	return harnesses.AgentEngine{AgentID: agentID}
}

// AgentSlots returns the live per-agent concurrency caps from settings.json,
// falling back to 1 for local/unknown agents and 4 for frontier runtimes.
// FallbackAgent names the agent a job moves to when agentID's provider is out
// of usage: the first active agent on a later provider of fleet.fallback_order
// (default Claude, then Antigravity, then Codex, then local: the owner,
// 2026-12-13), or "" when there is none. The local model is a step only for
// a job safe for it (localOK); its PR is then held for review. An agent that
// picks its provider (auto, frontier) is its own fallback; another agent on
// a provider the order does not name has none.
func (s *Server) FallbackAgent(agentID string, localOK bool) string {
	cfg, err := s.settings.Load()
	if err != nil {
		return ""
	}
	order := fallbackOrder(cfg)
	rank := func(provider string) int {
		p := strings.ToLower(strings.TrimSpace(provider))
		if p == "" {
			p = "local"
		}
		return slices.Index(order, p)
	}
	// engineRank is where an agent's engine sits in the order; an agent that
	// picks its provider (auto runtime or frontier provider) sits nowhere.
	engineRank := func(runtime, provider string) int {
		if rt := strings.TrimSpace(runtime); rt == "" || rt == "auto" || strings.TrimSpace(provider) == "frontier" {
			return -1
		}
		return rank(provider)
	}
	// An agent that picks its provider runs the job again itself: the
	// provider that refused it is out for a while (provider_refusals.go), so
	// it picks the next one, or its local fallback for a job safe for it,
	// and an unsafe job waits (frontierOutHold).
	for _, a := range cfg.Agents {
		if (a.ID == agentID || a.Handle == agentID) && !a.Archived && picksProvider(a.Engine) {
			return a.ID
		}
	}
	eng := s.ResolveAgent(agentID)
	cur := engineRank(eng.Runtime, eng.Provider)
	if cur < 0 {
		return ""
	}
	best, bestRank := "", len(order)
	for _, a := range cfg.Agents {
		r := engineRank(a.Engine.Runtime, a.Engine.Provider)
		if a.Archived || r <= cur || r >= bestRank {
			continue
		}
		if order[r] == "local" && !localOK {
			continue
		}
		best, bestRank = a.ID, r
	}
	return best
}

// ReviewAgent names the agent that reviews a PR opened by author's job:
// fleet.review_agents[author], else fleet.review_agents["*"], when that
// names an active agent; else author itself.
func (s *Server) ReviewAgent(author string) string {
	cfg, err := s.settings.Load()
	if err != nil {
		return author
	}
	active := func(id string) bool {
		for _, a := range cfg.Agents {
			if (a.ID == id || a.Handle == id) && !a.Archived {
				return true
			}
		}
		return false
	}
	for _, key := range []string{author, "*"} {
		if r := strings.TrimSpace(cfg.Fleet.ReviewAgents[key]); r != "" && active(r) {
			return r
		}
	}
	return author
}

func (s *Server) AgentSlots() map[string]int {
	slots := map[string]int{
		"local":       1,
		"claude":      4,
		"codex":       4,
		"antigravity": 4,
		"*":           1,
	}
	cfg, err := s.settings.Load()
	if err != nil {
		return slots
	}
	for _, a := range cfg.Agents {
		limit := a.MaxConcurrent
		if limit <= 0 {
			limit = defaultMaxConcurrent(a.Engine.Provider)
		}
		if a.Paused {
			limit = store.SlotsPaused
		}
		if a.ID != "" {
			slots[a.ID] = limit
		}
		if a.Handle != "" {
			slots[a.Handle] = limit
		}
	}
	return slots
}

// BotGrantConfig is what the bot-access pass reads from settings.
type BotGrantConfig struct {
	// OrgOwners is fleet.org_owners, each organisation's owner login.
	OrgOwners map[string]string
	// Skip is fleet.bot_grant_skip, nil when unset.
	Skip []string
	// Extra is fleet.extra_collaborators.
	Extra []maintenance.Collaborator
}

// BotGrantSettings reads the bot-access pass's settings; all fields are
// empty when the settings cannot be read.
func (s *Server) BotGrantSettings() BotGrantConfig {
	cfg, err := s.settings.Load()
	if err != nil {
		return BotGrantConfig{}
	}
	out := BotGrantConfig{OrgOwners: cfg.Fleet.OrgOwners, Extra: append([]maintenance.Collaborator{}, cfg.Fleet.ExtraCollaborators...)}
	if cfg.Fleet.BotGrantSkip != nil {
		out.Skip = append([]string{}, *cfg.Fleet.BotGrantSkip...)
	}
	return out
}
