package coord

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
)

// MCPProtocolVersions lists the MCP revisions vapulad speaks, newest first.
// An initialize asking for any other revision is answered with the first.
var MCPProtocolVersions = []string{"2025-11-25", "2025-06-18", "2025-03-26"}

// MCPServer is one stateless MCP server over the Streamable HTTP transport:
// every POST carries one JSON-RPC message and gets one JSON reply, with no
// session id and no SSE stream. It answers the lifecycle methods (initialize,
// ping, notifications) itself and hands tools/list and tools/call to Tools and
// Call.
type MCPServer struct {
	Name         string
	Title        string
	Version      string
	Instructions string
	Tools        func() []map[string]any
	// Call runs one tool. An error becomes an isError tool result holding the
	// error text, so the calling model sees why the tool refused.
	Call func(ctx context.Context, name string, args map[string]any) (any, error)
}

// Handle answers one JSON-RPC message. It returns nil for a notification,
// which the HTTP layer answers with 202 Accepted and no body.
func (m MCPServer) Handle(ctx context.Context, req MCPRequest) map[string]any {
	if req.ID == nil && strings.HasPrefix(req.Method, "notifications/") {
		return nil
	}
	switch req.Method {
	case "initialize":
		version := MCPProtocolVersions[0]
		if asked, _ := req.Params["protocolVersion"].(string); asked != "" {
			for _, v := range MCPProtocolVersions {
				if v == asked {
					version = asked
				}
			}
		}
		result := map[string]any{
			"protocolVersion": version,
			"capabilities":    map[string]any{"tools": map[string]any{"listChanged": false}},
			"serverInfo":      map[string]any{"name": m.Name, "title": m.Title, "version": m.Version},
		}
		if m.Instructions != "" {
			result["instructions"] = m.Instructions
		}
		return mcpOK(req.ID, result)
	case "ping":
		return mcpOK(req.ID, map[string]any{})
	case "tools/list":
		return mcpOK(req.ID, map[string]any{"tools": m.Tools()})
	case "tools/call":
		name, _ := req.Params["name"].(string)
		args, _ := req.Params["arguments"].(map[string]any)
		if args == nil {
			args = map[string]any{}
		}
		res, err := m.Call(ctx, name, args)
		if err != nil {
			return mcpOK(req.ID, map[string]any{
				"content": []map[string]any{{"type": "text", "text": err.Error()}},
				"isError": true,
			})
		}
		raw, _ := json.Marshal(res)
		return mcpOK(req.ID, map[string]any{
			"content": []map[string]any{{"type": "text", "text": string(raw)}},
		})
	default:
		if req.ID == nil {
			return nil
		}
		return mcpErr(req.ID, -32601, fmt.Sprintf("unknown method %q", req.Method))
	}
}
