package runner

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/BurntSushi/toml"
)

var reFixtureAlias = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,31}$`)

// FixtureSpec declares one ephemeral sibling container spun up on a private
// --internal Docker network for isolated cross-service contract tests.
type FixtureSpec struct {
	Alias        string            `toml:"alias" json:"alias"`
	Image        string            `toml:"image" json:"image"`
	Command      []string          `toml:"command" json:"command,omitempty"`
	Env          map[string]string `toml:"env" json:"env,omitempty"`
	MountWork    bool              `toml:"mount_workspace" json:"mount_workspace,omitempty"`
	ReadyCommand []string          `toml:"ready_command" json:"ready_command,omitempty"`
}

// RunConfig is parsed from .vapula/run.toml or resolved from a --requires preset.
type RunConfig struct {
	Image          string            `toml:"image" json:"image"`
	Network        string            `toml:"network" json:"network"` // "none" (default) | "bridge"
	Setup          []string          `toml:"setup" json:"setup,omitempty"`
	Caches         map[string]string `toml:"caches" json:"caches,omitempty"` // name -> container mount path
	TimeoutSeconds  int               `toml:"timeout_seconds" json:"timeout_seconds,omitempty"`
	Timeout         int               `toml:"timeout" json:"timeout,omitempty"`
	ExplicitTimeout int               `toml:"-" json:"-"`
	Env             map[string]string `toml:"env" json:"env,omitempty"`
	Fixtures       []FixtureSpec     `toml:"fixtures" json:"fixtures,omitempty"`
}

// PresetImages maps --requires preset names to default OCI images.
var PresetImages = map[string]string{
	"python":  "python:3.12-slim",
	"dotnet8": "mcr.microsoft.com/dotnet/sdk:8.0",
	"go":      "golang:1.23-bookworm",
	"node":    "node:22-slim",
	"worker":  "fleet-worker:latest",
}

// LoadRunConfig loads .vapula/run.toml from repoDir if present, or resolves requires preset.
func LoadRunConfig(repoDir, requires string) (RunConfig, error) {
	cfg := RunConfig{Network: "none"}
	tomlPath := filepath.Join(repoDir, ".vapula", "run.toml")
	if raw, err := os.ReadFile(tomlPath); err == nil {
		if err := toml.Unmarshal(raw, &cfg); err != nil {
			return RunConfig{}, fmt.Errorf("parse .vapula/run.toml: %w", err)
		}
	} else if !os.IsNotExist(err) {
		return RunConfig{}, err
	}

	if cfg.Image == "" && requires != "" {
		img, ok := PresetImages[strings.ToLower(strings.TrimSpace(requires))]
		if !ok {
			return RunConfig{}, fmt.Errorf("unknown --requires preset %q", requires)
		}
		cfg.Image = img
	}
	if cfg.Image == "" {
		return RunConfig{}, errors.New("no container image in .vapula/run.toml and no --requires preset given")
	}
	if cfg.Network == "" {
		cfg.Network = "none"
	}
	if cfg.Network != "none" && cfg.Network != "bridge" {
		return RunConfig{}, fmt.Errorf("unsupported network mode %q", cfg.Network)
	}
	if cfg.TimeoutSeconds <= 0 && cfg.Timeout > 0 {
		cfg.TimeoutSeconds = cfg.Timeout
	}
	if cfg.TimeoutSeconds > 0 {
		cfg.ExplicitTimeout = cfg.TimeoutSeconds
	} else {
		cfg.TimeoutSeconds = 900
	}
	if len(cfg.Fixtures) == 0 {
		if raw, err := os.ReadFile(filepath.Join(repoDir, ".fleet.json")); err == nil {
			var fj struct {
				Fixtures []FixtureSpec `json:"fixtures"`
			}
			if json.Unmarshal(raw, &fj) == nil && len(fj.Fixtures) > 0 {
				cfg.Fixtures = fj.Fixtures
			}
		}
	}
	if err := validateFixtures(cfg.Fixtures); err != nil {
		return RunConfig{}, err
	}
	return cfg, nil
}

func validateFixtures(fixtures []FixtureSpec) error {
	seen := make(map[string]bool, len(fixtures))
	for _, f := range fixtures {
		if !reFixtureAlias.MatchString(f.Alias) {
			return fmt.Errorf("invalid fixture alias %q: must match ^[a-z0-9][a-z0-9-]{0,31}$", f.Alias)
		}
		if strings.TrimSpace(f.Image) == "" {
			return fmt.Errorf("fixture %q missing image", f.Alias)
		}
		if seen[f.Alias] {
			return fmt.Errorf("duplicate fixture alias %q", f.Alias)
		}
		seen[f.Alias] = true
	}
	return nil
}
