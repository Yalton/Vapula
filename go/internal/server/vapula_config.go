package server

import (
	"encoding/json"
	"os"
	"path/filepath"
)

// VapulaConfig mirrors ~/.config/vapula/config.json for seamless drop-in cutover.
type VapulaConfig struct {
	PasswordScrypt string              `json:"password_scrypt"`
	APIClients     []VapulaAPIClient   `json:"api_clients"`
	Repos          []string            `json:"repos"`
	Compute        VapulaComputeConfig `json:"compute"`
	Coordination   CoordPrincipalsCfg  `json:"coordination"`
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

// VapulaAPIClient is one bearer-token API client entry in config.json.
type VapulaAPIClient struct {
	Name        string `json:"name"`
	TokenSHA256 string `json:"token_sha256"`
}

// VapulaComputeConfig holds compute-pool runner registrations and policy.
type VapulaComputeConfig struct {
	Enabled         bool                  `json:"enabled"`
	Images          []string              `json:"images"`
	ExclusiveLabels []string              `json:"exclusive_labels"`
	Runners         []VapulaComputeRunner `json:"runners"`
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
	return cfg, true
}
