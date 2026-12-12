package adapters

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// StolasClient reads a Stolas knowledge store over its MCP endpoint
// (Streamable HTTP; vap-yk2y.8). It only reads: things whose current
// statement under a key is known.
type StolasClient struct {
	URL   string // the /mcp endpoint
	Token string // bearer token
	HTTP  *http.Client
}

// Things is the current value under key of every thing that has one,
// by thing name (Stolas `things` with key).
func (c StolasClient) Things(ctx context.Context, key string) (map[string]string, error) {
	sid, err := c.initialize(ctx)
	if err != nil {
		return nil, err
	}
	raw, _, err := c.post(ctx, sid, map[string]any{
		"jsonrpc": "2.0", "id": 2, "method": "tools/call",
		"params": map[string]any{"name": "things", "arguments": map[string]any{"key": key}},
	})
	if err != nil {
		return nil, err
	}
	var resp struct {
		Result struct {
			IsError bool `json:"isError"`
			Content []struct {
				Text string `json:"text"`
			} `json:"content"`
		} `json:"result"`
		Error *struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal(raw, &resp); err != nil {
		return nil, fmt.Errorf("stolas: things: %w", err)
	}
	if resp.Error != nil {
		return nil, fmt.Errorf("stolas: things: %s", resp.Error.Message)
	}
	if resp.Result.IsError || len(resp.Result.Content) == 0 {
		return nil, errors.New("stolas: things: no result")
	}
	var list struct {
		Things []struct {
			Thing     string `json:"thing"`
			Statement struct {
				Value string `json:"value"`
			} `json:"statement"`
		} `json:"things"`
	}
	if err := json.Unmarshal([]byte(resp.Result.Content[0].Text), &list); err != nil {
		return nil, fmt.Errorf("stolas: things: %w", err)
	}
	out := make(map[string]string, len(list.Things))
	for _, t := range list.Things {
		out[t.Thing] = t.Statement.Value
	}
	return out, nil
}

func (c StolasClient) initialize(ctx context.Context) (string, error) {
	_, sid, err := c.post(ctx, "", map[string]any{
		"jsonrpc": "2.0", "id": 1, "method": "initialize",
		"params": map[string]any{"protocolVersion": "2025-03-26", "capabilities": map[string]any{},
			"clientInfo": map[string]any{"name": "vapulad", "version": "1"}},
	})
	if err != nil {
		return "", err
	}
	if _, _, err := c.post(ctx, sid, map[string]any{"jsonrpc": "2.0", "method": "notifications/initialized"}); err != nil {
		return "", err
	}
	return sid, nil
}

// post sends one JSON-RPC message and returns the response message (from a
// JSON body or the last data line of an event stream) and the session id.
func (c StolasClient) post(ctx context.Context, sid string, msg any) ([]byte, string, error) {
	body, _ := json.Marshal(msg)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.URL, bytes.NewReader(body))
	if err != nil {
		return nil, "", err
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	if sid != "" {
		req.Header.Set("Mcp-Session-Id", sid)
	}
	client := c.HTTP
	if client == nil {
		client = NewHTTPClient(20 * time.Second)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, "", fmt.Errorf("stolas: %w", err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return nil, "", fmt.Errorf("stolas: %w", err)
	}
	if resp.StatusCode >= 300 {
		return nil, "", fmt.Errorf("stolas: HTTP %d", resp.StatusCode)
	}
	if sid == "" {
		sid = resp.Header.Get("Mcp-Session-Id")
	}
	if strings.HasPrefix(resp.Header.Get("Content-Type"), "text/event-stream") {
		var last []byte
		sc := bufio.NewScanner(bytes.NewReader(raw))
		sc.Buffer(make([]byte, 0, 64<<10), 16<<20)
		for sc.Scan() {
			if data, ok := strings.CutPrefix(sc.Text(), "data:"); ok {
				last = []byte(strings.TrimSpace(data))
			}
		}
		raw = last
	}
	return raw, sid, nil
}
