package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// JobClient talks to vapulad's direct job API for submit/status/stop CLI commands.
type JobClient struct {
	baseURL string
	token   string
	client  *http.Client
}

// NewJobClient constructs a JobClient for baseURL.
func NewJobClient(baseURL, token string) *JobClient {
	return &JobClient{
		baseURL: strings.TrimRight(baseURL, "/"),
		token:   strings.TrimSpace(token),
		client:  adapters.NewHTTPClient(30 * time.Second),
	}
}

// Submit creates a direct job thread on contact for repo.
func (c *JobClient) Submit(ctx context.Context, contact, repo, instruction string) (map[string]any, error) {
	return c.doJSON(ctx, http.MethodPost, "/api/contacts/"+contact+"/threads", map[string]any{
		"repo":        repo,
		"instruction": instruction,
	})
}

// Status fetches a thread's current state.
func (c *JobClient) Status(ctx context.Context, threadID string) (map[string]any, error) {
	return c.doJSON(ctx, http.MethodGet, "/api/threads/"+threadID, nil)
}

// Stop requests cancellation of a running thread.
func (c *JobClient) Stop(ctx context.Context, threadID string) (map[string]any, error) {
	return c.doJSON(ctx, http.MethodPost, "/api/threads/"+threadID+"/stop", map[string]any{})
}

func (c *JobClient) doJSON(ctx context.Context, method, path string, payload any) (map[string]any, error) {
	var body io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			return nil, err
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.baseURL+path, body)
	if err != nil {
		return nil, err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.token != "" {
		req.Header.Set("Authorization", "Bearer "+c.token)
	}
	resp, err := c.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 2048))
		return nil, fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}
	var out map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	return out, nil
}
