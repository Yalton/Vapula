package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"sync"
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
	ID                string         `json:"id"`
	Name              string         `json:"name"`
	Handle            string         `json:"handle"`
	Avatar            string         `json:"avatar"`
	Engine            EngineSettings `json:"engine"`
	Modes             []string       `json:"modes"`
	Archived          bool           `json:"archived"`
	MaxConcurrent     int            `json:"max_concurrent,omitempty"`
	IdleMinutes       *int           `json:"idle_minutes,omitempty"`
	MaxRuntimeMinutes *int           `json:"max_runtime_minutes,omitempty"`
	PastUsageGate     bool           `json:"past_usage_gate,omitempty"`
}

// FleetLimits mirrors controller/vapula-ui/src/api.ts FleetLimits.
type FleetLimits struct {
	UsageThreshold float64             `json:"usage_threshold"`
	LocalEndpoint  string              `json:"local_endpoint"`
	OrgOwners      map[string]string   `json:"org_owners,omitempty"`
	TrustedLabels  []string            `json:"trusted_labelers,omitempty"`
	RepoTrust      map[string][]string `json:"repo_trusted_labelers,omitempty"`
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
			return FleetSettings{
				Version: 1,
				Agents:  []AgentSettings{},
				Fleet:   FleetLimits{UsageThreshold: 80},
			}, nil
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
		contacts = append(contacts, Contact{
			ID:            a.ID,
			Name:          a.Name,
			Tier:          a.ID,
			Provider:      prov,
			Modes:         modes,
			Handle:        a.Handle,
			Avatar:        a.Avatar,
			Engine:        a.Engine.Runtime,
			EngineModel:   a.Engine.Model,
			Archived:      a.Archived,
			PastUsageGate: a.PastUsageGate,
		})
	}
	writeJSON(w, http.StatusOK, contacts)
}

func (s *Server) handleGetSettings(w http.ResponseWriter, r *http.Request) {
	cfg, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"settings": cfg,
		"version":  cfg.Version,
		"limits": map[string]any{
			"team": map[string]int{"repos": 5, "builders": 8, "max_parallel": 8, "instruction_length": 20000},
		},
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
	saved, curVer, err := s.settings.Save(body.Settings, body.Version)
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
		"warnings": []any{},
	})
}

func (s *Server) handleDeleteAgent(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	cfg, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	filtered := make([]AgentSettings, 0, len(cfg.Agents))
	found := false
	for _, a := range cfg.Agents {
		if a.ID == id {
			found = true
			continue
		}
		filtered = append(filtered, a)
	}
	if !found {
		writeError(w, r, http.StatusNotFound, "agent not found", "id", nil)
		return
	}
	cfg.Agents = filtered
	if _, _, err := s.settings.Save(cfg, cfg.Version); err != nil {
		writeError(w, r, http.StatusConflict, err.Error(), "", nil)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func (s *Server) handleGetAlerts(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, []any{})
}

func (s *Server) handleDismissAlerts(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *Server) handleTrackRecord(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"settled": 0, "open": 0, "since": nil,
		"by_risk": []any{}, "by_tier": []any{}, "by_model": []any{},
	})
}

func (s *Server) handleModels(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"models": []any{}, "error": ""})
}
