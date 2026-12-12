package broker

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
)

// The admin "models" op, ported from the retired Python controller's
// controller/broker/admin.py (vap-4tf6.3): the vendor's model list for a
// provider, trimmed to the models the proxy allows. Only ids and display
// names leave here, never headers, tokens or the raw reply.

const (
	claudeModelsPath = "/v1/models?limit=100"
	// codexModelsURL is the list the Codex CLI reads with a ChatGPT login;
	// Headroom does not route it. The backend hides models from clients
	// older than they need, so the version is any current one.
	codexModelsURL = "https://chatgpt.com/backend-api/codex/models?client_version=1.0.0"
)

// Model is one entry of the models op's reply.
type Model struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

// ListModels returns provider's models; claude's come through upstream.
func ListModels(creds *CredentialStore, provider, upstream string) ([]Model, error) {
	if provider != "claude" && provider != "codex" {
		return nil, fmt.Errorf("models are only listed for claude and codex")
	}
	url := codexModelsURL
	if provider == "claude" {
		if upstream == "" {
			return nil, fmt.Errorf("no upstream configured")
		}
		url = strings.TrimRight(upstream, "/") + claudeModelsPath
	}
	get := func() (int, []byte, string, error) {
		headers, err := creds.Headers(provider)
		if err != nil {
			return 0, nil, "", err
		}
		if provider == "claude" {
			headers["anthropic-version"] = "2023-06-01"
			headers["anthropic-beta"] = oauthBeta
		}
		status, raw, err := creds.http(http.MethodGet, url, headers, nil)
		return status, raw, strings.TrimPrefix(headers["Authorization"], "Bearer "), err
	}
	status, raw, sent, err := get()
	if err == nil && status == http.StatusUnauthorized {
		if err = creds.Refresh(provider, sent); err == nil {
			status, raw, _, err = get()
		}
	}
	if err != nil {
		return nil, fmt.Errorf("model list: %s", Redact(err.Error()))
	}
	if status != http.StatusOK {
		return nil, fmt.Errorf("upstream returned %d", status)
	}
	var doc map[string]json.RawMessage
	var items []map[string]any
	key := "data"
	if provider == "codex" {
		key = "models"
	}
	if json.Unmarshal(raw, &doc) != nil || json.Unmarshal(doc[key], &items) != nil || items == nil {
		return nil, fmt.Errorf("no model list in the reply")
	}
	models := []Model{}
	for _, item := range items {
		id, _ := item["id"].(string)
		if provider == "codex" {
			// "hide" marks models the CLI keeps off its picker.
			if item["visibility"] != "list" {
				continue
			}
			id, _ = item["slug"].(string)
		}
		if !ModelAllowed(provider, id) {
			continue
		}
		name, _ := item["display_name"].(string)
		if name == "" {
			name = id
		}
		models = append(models, Model{ID: id, Name: name})
	}
	return models, nil
}

// ModelAllowed reports whether the proxy lets provider's workers ask for id.
func ModelAllowed(provider, id string) bool {
	for _, pre := range modelPrefixes[provider] {
		if strings.HasPrefix(id, pre) {
			return true
		}
	}
	return false
}

// ModelPrefixes lists the model id prefixes the proxy allows for provider.
func ModelPrefixes(provider string) []string {
	return append([]string(nil), modelPrefixes[provider]...)
}
