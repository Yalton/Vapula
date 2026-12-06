package coordclient

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// Client is a fast, bounded-timeout HTTP client for vapulad coordination hooks.
type Client struct {
	BaseURL string
	Token   string
	HTTP    *http.Client
}

// NewClient constructs a Client with a strict 2-second hook timeout so an
// unreachable server never stalls a local agent shell command.
func NewClient(baseURL, token string) *Client {
	return &Client{
		BaseURL: strings.TrimRight(baseURL, "/"),
		Token:   strings.TrimSpace(token),
		HTTP:    adapters.NewHTTPClient(2 * time.Second),
	}
}

// Heartbeat posts session presence and returns true if accepted.
func (c *Client) Heartbeat(ctx context.Context, payload map[string]any) bool {
	raw, _ := json.Marshal(payload)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/api/coordination/sessions", bytes.NewReader(raw))
	if err != nil {
		return false
	}
	req.Header.Set("Content-Type", "application/json")
	if c.Token != "" {
		req.Header.Set("Authorization", "Bearer "+c.Token)
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return false
	}
	resp.Body.Close()
	return resp.StatusCode >= 200 && resp.StatusCode < 300
}

// HookInput models a Claude/Codex/Antigravity stdin hook payload.
type HookInput struct {
	SessionID string `json:"session_id"`
	Event     string `json:"hook_event_name"`
	Cwd       string `json:"cwd"`
	Runtime   string `json:"runtime"`
}

// HandleHook processes one harness hook event quickly without ever blocking on failure.
func HandleHook(ctx context.Context, c *Client, in HookInput) map[string]any {
	hctx, cancel := context.WithTimeout(ctx, 1500*time.Millisecond)
	defer cancel()
	ok := c.Heartbeat(hctx, map[string]any{
		"session_id": in.SessionID,
		"event":      in.Event,
		"cwd":        in.Cwd,
		"runtime":    in.Runtime,
	})
	return map[string]any{"continue": true, "synced": ok}
}
