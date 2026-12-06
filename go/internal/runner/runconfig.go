package runner

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/BurntSushi/toml"
)

// RunConfig is parsed from .vapula/run.toml or resolved from a --requires preset.
type RunConfig struct {
	Image          string            `toml:"image" json:"image"`
	Network        string            `toml:"network" json:"network"` // "none" (default) | "bridge"
	Setup          []string          `toml:"setup" json:"setup,omitempty"`
	Caches         map[string]string `toml:"caches" json:"caches,omitempty"` // name -> container mount path
	TimeoutSeconds int               `toml:"timeout_seconds" json:"timeout_seconds,omitempty"`
	Env            map[string]string `toml:"env" json:"env,omitempty"`
}

// PresetImages maps --requires preset names to default OCI images.
var PresetImages = map[string]string{
	"python":  "python:3.12-slim",
	"dotnet8": "mcr.microsoft.com/dotnet/sdk:8.0",
	"go":      "golang:1.23-bookworm",
	"node":    "node:22-slim",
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
	if cfg.TimeoutSeconds <= 0 {
		cfg.TimeoutSeconds = 900
	}
	return cfg, nil
}
