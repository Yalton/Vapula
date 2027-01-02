package coord

import (
	"context"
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

// HandleMCP answers one vapula-mail MCP message (served at POST /mail-mcp).
// It returns nil for a notification.
func (s Service) HandleMCP(ctx context.Context, req MCPRequest) map[string]any {
	return MCPServer{
		Name:    "vapula-mail",
		Title:   "Vapula agent mail",
		Version: "1.0.0",
		Instructions: "Mail other agent sessions through Vapula: list_agents, send, inbox, ack. " +
			"To ask the owner a question: a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.",
		Tools: mcpToolSpecs,
		Call:  s.callTool,
	}.Handle(ctx, req)
}

func (s Service) callTool(ctx context.Context, name string, args map[string]any) (any, error) {
	str := func(keys ...string) string {
		for _, k := range keys {
			if v, ok := args[k].(string); ok && v != "" {
				return v
			}
		}
		return ""
	}
	switch name {
	case "list_agents":
		return s.ListConnectedAgents(ctx)
	case "send":
		return s.SendMail(ctx, str("sender_session"), str("sender", "from_agent", "from"), str("recipient", "to_agent", "to"), str("repo"), str("body"), str("priority"))
	case "inbox":
		msgs, err := s.Store.ListInboxMail(ctx, str("recipient", "agent_id"), 0, s.now())
		if err != nil {
			return nil, err
		}
		if msgs == nil {
			msgs = []store.CoordMail{}
		}
		return msgs, nil
	case "ack":
		id := str("id", "message_id")
		if id == "" {
			return nil, fmt.Errorf("id or message_id is required")
		}
		if err := s.Store.AckCoordMail(ctx, id); err != nil {
			return nil, err
		}
		return map[string]any{"ok": true}, nil
	case "ask_owner":
		return s.handleAskOwner(ctx, args, str)
	case "check_answers":
		return s.InboxReply(ctx)
	case "mark_acted":
		if err := s.Store.MarkApprovalActed(ctx, str("item_id", "id"), str("acted", "action_summary")); err != nil {
			return nil, err
		}
		return map[string]any{"ok": true}, nil
	default:
		return nil, fmt.Errorf("unknown tool %q", name)
	}
}

func (s Service) handleAskOwner(ctx context.Context, args map[string]any, str func(...string) string) (any, error) {
	batchID := "batch-" + randomHex(5)
	var items []store.ApprovalItem
	if rawQs, ok := args["questions"].([]any); ok && len(rawQs) > 0 {
		for i, rq := range rawQs {
			qm, ok := rq.(map[string]any)
			if !ok {
				continue
			}
			title, _ := qm["title"].(string)
			prompt, _ := qm["prompt"].(string)
			if title == "" {
				title = prompt
			}
			var body []string
			if b, ok := qm["body"].(string); ok && b != "" {
				body = []string{b}
			} else if prompt != "" && prompt != title {
				body = []string{prompt}
			}
			opts := toOptionMaps(qm["options"])
			hands, _ := qm["hands"].(bool)
			items = append(items, store.ApprovalItem{
				ID: "item-" + randomHex(5), BatchID: batchID, Position: i,
				Title: title, Body: body, Hands: hands, Options: opts,
			})
		}
	}
	if len(items) == 0 {
		items = []store.ApprovalItem{{
			ID: "item-" + randomHex(5), BatchID: batchID, Position: 0,
			Title: str("title", "prompt"), Body: []string{str("body")}, Options: toOptionMaps(args["options"]),
		}}
	}
	batch := store.ApprovalBatch{
		ID: batchID, SessionID: str("session_id"), PrincipalID: str("principal_id"),
		Repo: str("repo"), SessionLabel: str("session_label"),
		CreatedAt: s.now().Unix(), Items: items,
	}
	if _, err := s.Store.CreateApprovalBatch(ctx, batch); err != nil {
		return nil, err
	}
	return map[string]any{"batch_id": batchID, "item_id": items[0].ID, "item_count": len(items)}, nil
}

func toOptionMaps(v any) []map[string]any {
	arr, ok := v.([]any)
	if !ok {
		return []map[string]any{}
	}
	out := make([]map[string]any, 0, len(arr))
	for _, x := range arr {
		switch opt := x.(type) {
		case string:
			out = append(out, map[string]any{"key": opt, "label": opt})
		case map[string]any:
			out = append(out, opt)
		}
	}
	return out
}

func mcpOK(id, result any) map[string]any {
	return map[string]any{"jsonrpc": "2.0", "id": id, "result": result}
}

func mcpToolSpecs() []map[string]any {
	return []map[string]any{
		{
			"name":        "list_agents",
			"description": "List live connected agent sessions",
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{}},
		},
		{
			"name":        "send",
			"description": "Send a coordination message to another agent",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"recipient": map[string]any{"type": "string", "description": "Recipient session or agent id"},
					"to":        map[string]any{"type": "string", "description": "Alias for recipient"},
					"body":      map[string]any{"type": "string", "description": "Message body text"},
					"sender":    map[string]any{"type": "string", "description": "Sender agent id"},
					"repo":      map[string]any{"type": "string", "description": "Repository full name"},
					"priority":  map[string]any{"type": "string", "description": "Message priority (normal or high)"},
				},
				"required": []string{"body"},
			},
		},
		{
			"name":        "inbox",
			"description": "Read unread messages for an agent",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"recipient": map[string]any{"type": "string", "description": "Recipient agent or session id"},
					"agent_id":  map[string]any{"type": "string", "description": "Alias for recipient"},
				},
			},
		},
		{
			"name":        "ack",
			"description": "Acknowledge a message by id",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"message_id": map[string]any{"type": "string", "description": "Message id to acknowledge"},
					"id":         map[string]any{"type": "string", "description": "Alias for message_id"},
				},
			},
		},
		{
			"name":        "ask_owner",
			"description": "Legacy tool; do not use for new questions. To ask the owner a question: a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator.",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"title":     map[string]any{"type": "string", "description": "Question title"},
					"repo":      map[string]any{"type": "string", "description": "Repository full name"},
					"questions": map[string]any{"type": "array", "description": "List of questions to queue"},
				},
			},
		},
		{
			"name":        "check_answers",
			"description": "Inspect answered owner approval items",
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{}},
		},
		{
			"name":        "mark_acted",
			"description": "Record action taken on an owner answer",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"item_id": map[string]any{"type": "string", "description": "Approval item id"},
					"id":      map[string]any{"type": "string", "description": "Alias for item_id"},
					"acted":   map[string]any{"type": "string", "description": "Summary of action taken"},
				},
			},
		},
	}
}

func mcpErr(id any, code int, msg string) map[string]any {
	return map[string]any{"jsonrpc": "2.0", "id": id, "error": map[string]any{"code": code, "message": msg}}
}
