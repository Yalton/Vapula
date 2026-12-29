package config

import (
	_ "embed"
	"fmt"
	"os"
)

// defaultModelTiers is the model tier table Vapula ships (model_tiers.yaml),
// taken from the vendors' model pages; VAPULA_MODEL_TIERS names a file that
// replaces it (vap-m8ue).
//
//go:embed model_tiers.yaml
var defaultModelTiers []byte

// ModelTiersYAML is the model tier table in force (YAML): the file c.ModelTiersFile
// names, else the one Vapula ships.
func (c Config) ModelTiersYAML() ([]byte, error) {
	if c.ModelTiersFile == "" {
		return defaultModelTiers, nil
	}
	data, err := os.ReadFile(c.ModelTiersFile)
	if err != nil {
		return nil, fmt.Errorf("model tiers: %w", err)
	}
	return data, nil
}
