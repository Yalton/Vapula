package harnesses

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	DefaultModelContext   = 131072
	DefaultModelMaxOutput = 16384
)

// ResolveModelLimits queries GET {baseURL}/models for modelID's context_length
// and max_output_tokens, falling back to DefaultModelContext / DefaultModelMaxOutput
// when absent or unreachable. Optional FLEET_OPENCODE_CONTEXT / FLEET_OPENCODE_MAX_OUTPUT
// env vars override the resolved values for non-Waygate endpoints.
func ResolveModelLimits(ctx context.Context, baseURL, apiKey, modelID string) (contextLen, maxOutput int) {
	contextLen = DefaultModelContext
	maxOutput = DefaultModelMaxOutput

	if base := strings.TrimRight(strings.TrimSpace(baseURL), "/"); base != "" && strings.TrimSpace(modelID) != "" {
		reqCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		if req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, base+"/models", nil); err == nil {
			if apiKey != "" {
				req.Header.Set("Authorization", "Bearer "+apiKey)
			}
			if resp, err := (&http.Client{Timeout: 3 * time.Second}).Do(req); err == nil {
				defer resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					var listing struct {
						Data []struct {
							ID              string `json:"id"`
							ContextLength   int    `json:"context_length"`
							MaxOutputTokens int    `json:"max_output_tokens"`
						} `json:"data"`
					}
					if json.NewDecoder(resp.Body).Decode(&listing) == nil {
						for _, m := range listing.Data {
							if m.ID == modelID {
								if m.ContextLength > 0 {
									contextLen = m.ContextLength
								}
								if m.MaxOutputTokens > 0 {
									maxOutput = m.MaxOutputTokens
								}
								break
							}
						}
					}
				}
			}
		}
	}

	if v := parsePositiveIntEnv("FLEET_OPENCODE_CONTEXT"); v > 0 {
		contextLen = v
	}
	if v := parsePositiveIntEnv("FLEET_OPENCODE_MAX_OUTPUT"); v > 0 {
		maxOutput = v
	}
	return contextLen, maxOutput
}

func parsePositiveIntEnv(key string) int {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return 0
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n <= 0 {
		return 0
	}
	return n
}
