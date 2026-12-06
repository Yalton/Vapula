package coord

import (
	"context"
	"encoding/json"
	"fmt"

	"vapula.dev/vapula/internal/store"
)

// MCPRequest represents a JSON-RPC 2.0 MCP call payload.
type MCPRequest struct {
	JSONRPC string         `json:"jsonrpc"`
	ID      any            `json:"id"`
	Method  string         `json:"method"`
	Params  map[string]any `json:"params"`
}

// HandleMCP dispatches vapula-mail MCP methods (tools/list, tools/call).
func (s Service) HandleMCP(ctx context.Context, req MCPRequest) map[string]any {
	switch req.Method {
	case "tools/list":
		return mcpOK(req.ID, map[string]any{
			"tools": []map[string]any{
				{"name": "list_agents", "description": "List live connected agent sessions"},
				{"name": "send", "description": "Send a coordination message to another agent"},
				{"name": "inbox", "description": "Read unread messages for an agent"},
				{"name": "ack", "description": "Acknowledge a message by id"},
				{"name": "ask_owner", "description": "Queue questions for the owner Inbox"},
				{"name": "check_answers", "description": "Inspect answered owner approval items"},
				{"name": "mark_acted", "description": "Record action taken on an owner answer"},
			},
		})
	case "tools/call":
		name, _ := req.Params["name"].(string)
		args, _ := req.Params["arguments"].(map[string]any)
		res, err := s.callTool(ctx, name, args)
		if err != nil {
			return mcpErr(req.ID, -32000, err.Error())
		}
		raw, _ := json.Marshal(res)
		return mcpOK(req.ID, map[string]any{
			"content": []map[string]any{{"type": "text", "text": string(raw)}},
		})
	default:
		return mcpErr(req.ID, -32601, fmt.Sprintf("unknown method %q", req.Method))
	}
}

func (s Service) callTool(ctx context.Context, name string, args map[string]any) (any, error) {
	str := func(k string) string { v, _ := args[k].(string); return v }
	switch name {
	case "list_agents":
		return s.ListConnectedAgents(ctx)
	case "send":
		return s.SendMail(ctx, str("sender_session"), str("sender"), str("recipient"), str("repo"), str("body"), str("priority"))
	case "inbox":
		return s.Store.ListInboxMail(ctx, str("recipient"), 0, s.now())
	case "ack":
		if err := s.Store.AckCoordMail(ctx, str("id")); err != nil {
			return nil, err
		}
		return map[string]any{"ok": true}, nil
	case "ask_owner":
		batchID := "batch-" + randomHex(5)
		itemID := "item-" + randomHex(5)
		batch := store.ApprovalBatch{
			ID:           batchID,
			SessionID:    str("session_id"),
			PrincipalID:  str("principal_id"),
			Repo:         str("repo"),
			SessionLabel: str("session_label"),
			CreatedAt:    s.now().Unix(),
			Items: []store.ApprovalItem{
				{ID: itemID, BatchID: batchID, Position: 0, Title: str("title"), Body: []string{str("body")}},
			},
		}
		if err := s.Store.CreateApprovalBatch(ctx, batch); err != nil {
			return nil, err
		}
		return map[string]any{"batch_id": batchID, "item_id": itemID}, nil
	case "check_answers":
		return s.InboxReply(ctx)
	case "mark_acted":
		if err := s.Store.MarkApprovalActed(ctx, str("item_id"), str("acted")); err != nil {
			return nil, err
		}
		return map[string]any{"ok": true}, nil
	default:
		return nil, fmt.Errorf("unknown tool %q", name)
	}
}

func mcpOK(id, result any) map[string]any {
	return map[string]any{"jsonrpc": "2.0", "id": id, "result": result}
}

func mcpErr(id any, code int, msg string) map[string]any {
	return map[string]any{"jsonrpc": "2.0", "id": id, "error": map[string]any{"code": code, "message": msg}}
}
