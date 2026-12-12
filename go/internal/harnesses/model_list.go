package harnesses

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"
)

// ModelInfo is one model an agent can be set to use.
type ModelInfo struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// Models lists provider's models (claude, codex) through the credential
// broker's models op, which asks the vendor with the broker's login.
func (c BrokerAdminClient) Models(provider string) ([]ModelInfo, error) {
	reply, err := c.call(map[string]any{"op": "models", "provider": provider})
	if err != nil {
		return nil, err
	}
	raw, _ := json.Marshal(reply["models"])
	var models []ModelInfo
	if err := json.Unmarshal(raw, &models); err != nil {
		return nil, fmt.Errorf("broker models reply: %w", err)
	}
	return models, nil
}

// ListLocalModels lists the models an OpenAI-compatible model server serves
// (GET {baseURL}/models).
func ListLocalModels(ctx context.Context, baseURL, apiKey string) ([]ModelInfo, error) {
	base := strings.TrimRight(strings.TrimSpace(baseURL), "/")
	if base == "" {
		return nil, fmt.Errorf("no local model endpoint is set (VAPULA_MODEL_BASE_URL)")
	}
	reqCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, base+"/models", nil)
	if err != nil {
		return nil, err
	}
	if apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+apiKey)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("local model server: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("local model server answered %d", resp.StatusCode)
	}
	var listing struct {
		Data []struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		} `json:"data"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&listing); err != nil {
		return nil, fmt.Errorf("local model server reply: %w", err)
	}
	models := make([]ModelInfo, 0, len(listing.Data))
	for _, m := range listing.Data {
		if m.ID == "" {
			continue
		}
		name := m.Name
		if name == "" {
			name = m.ID
		}
		models = append(models, ModelInfo{ID: m.ID, Name: name})
	}
	return models, nil
}

// WorkerName is the container and broker grant name of a work item's worker.
func WorkerName(externalID string) string {
	sum := sha256.Sum256([]byte(externalID))
	return "fleet-worker-" + hex.EncodeToString(sum[:8])
}

// LiveUsage is what a worker's broker grant has used so far.
type LiveUsage struct {
	Provider     string `json:"provider"`
	InputTokens  int64  `json:"input_tokens"`
	OutputTokens int64  `json:"output_tokens"`
	Requests     int64  `json:"requests"`
	Denied       int64  `json:"denied"`
	Budget       *int64 `json:"budget"`
	Active       int    `json:"active"`
}

// Usage is worker's live grant usage from the broker's usage op, or nil
// when the worker holds no grant (a local-model job).
func (c BrokerAdminClient) Usage(worker string) (*LiveUsage, error) {
	reply, err := c.call(map[string]any{"op": "usage"})
	if err != nil {
		return nil, err
	}
	grants, _ := reply["grants"].(map[string]any)
	g, ok := grants[worker]
	if !ok {
		return nil, nil
	}
	raw, _ := json.Marshal(g)
	var u LiveUsage
	if err := json.Unmarshal(raw, &u); err != nil {
		return nil, fmt.Errorf("broker usage reply: %w", err)
	}
	return &u, nil
}
