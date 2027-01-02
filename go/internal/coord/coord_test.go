package coord

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"vapula.dev/vapula/internal/store"
)

func TestCoordPresenceMailAndApprovalMCPFlow(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "coord.db"))
	if err != nil {
		t.Fatalf("store.Open: %v", err)
	}
	defer st.Close()

	now := time.Unix(1700000000, 0)
	svc := Service{Store: st, Now: func() time.Time { return now }}

	if err := st.UpsertCoordSession(ctx, store.CoordSession{
		ID: "sess-1", PrincipalID: "agent-a", InstanceID: "i1", Generation: 1,
		TokenHash: "h1", Runtime: "claude", Repo: "org/app", Status: "working",
		StartedAt: now.Unix(), LastHeartbeatAt: now.Unix(), ExpiresAt: now.Add(time.Minute).Unix(),
	}); err != nil {
		t.Fatalf("UpsertCoordSession: %v", err)
	}

	agents, err := svc.ListConnectedAgents(ctx)
	if err != nil || len(agents) != 1 || agents[0]["agentId"] != "agent-a" {
		t.Fatalf("ListConnectedAgents = (%+v, %v)", agents, err)
	}

	mail, err := svc.SendMail(ctx, "sess-1", "agent-a", "agent-b", "org/app", "hello peer", "normal")
	if err != nil || mail.Seq <= 0 {
		t.Fatalf("SendMail = (%+v, %v)", mail, err)
	}
	inbox, err := st.ListInboxMail(ctx, "agent-b", 0, now)
	if err != nil || len(inbox) != 1 || inbox[0].Body != "hello peer" {
		t.Fatalf("ListInboxMail = (%+v, %v)", inbox, err)
	}

	// MCP ask_owner -> owner answer -> mark_acted.
	askReply := svc.HandleMCP(ctx, MCPRequest{
		JSONRPC: "2.0", ID: 1, Method: "tools/call",
		Params: map[string]any{
			"name": "ask_owner",
			"arguments": map[string]any{
				"session_id": "sess-1", "principal_id": "agent-a", "repo": "org/app",
				"title": "Deploy now?", "body": "CI is green",
			},
		},
	})
	if askReply["error"] != nil {
		t.Fatalf("ask_owner error: %+v", askReply)
	}

	batches, err := st.ListApprovalBatches(ctx)
	if err != nil || len(batches) != 1 || len(batches[0].Items) != 1 {
		t.Fatalf("ListApprovalBatches = (%+v, %v)", batches, err)
	}
	itemID := batches[0].Items[0].ID
	note := "ship it"
	if result, err := st.AnswerApprovalItem(ctx, itemID, store.ApprovalChange{Note: &note}, now); err != nil || result != store.ApprovalAnswered {
		t.Fatalf("AnswerApprovalItem = (%q, %v)", result, err)
	}
	if err := st.MarkApprovalActed(ctx, itemID, "deployed"); err != nil {
		t.Fatalf("MarkApprovalActed: %v", err)
	}

	reply, err := svc.InboxReply(ctx)
	if err != nil {
		t.Fatalf("InboxReply: %v", err)
	}
	approvals := reply["approvals"].(map[string]any)
	if len(approvals["open"].([]map[string]any)) != 0 || len(approvals["answered"].([]map[string]any)) != 1 {
		t.Fatalf("unexpected approvals split: %+v", approvals)
	}

	// Regression test for vap-ea5s: every tool in tools/list MUST include an object inputSchema.
	const ownerRule = "a bot puts the question on its Orca item; a worker asks the bot that started it; a session outside Orca asks in its own chat; a background agent in Paperclip hands it to the Paperclip Orchestrator."
	if instr, _ := svc.HandleMCP(ctx, MCPRequest{JSONRPC: "2.0", ID: 98, Method: "initialize", Params: map[string]any{"protocolVersion": "2025-11-25"}})["result"].(map[string]any)["instructions"].(string); !strings.Contains(instr, ownerRule) || strings.Contains(instr, "ask_owner") {
		t.Fatalf("unexpected initialize instructions: %q", instr)
	}
	listResp := svc.HandleMCP(ctx, MCPRequest{JSONRPC: "2.0", ID: 99, Method: "tools/list"})
	tools := listResp["result"].(map[string]any)["tools"].([]map[string]any)
	if len(tools) != 7 {
		t.Fatalf("expected 7 tools, got %d", len(tools))
	}
	for _, tool := range tools {
		if d, _ := tool["description"].(string); tool["name"] == "ask_owner" && (!strings.Contains(d, ownerRule) || strings.Contains(d, "owner Inbox")) {
			t.Fatalf("unexpected ask_owner description: %q", d)
		}
		schema, ok := tool["inputSchema"].(map[string]any)
		if !ok || schema["type"] != "object" {
			t.Fatalf("tool %v missing object inputSchema: %+v", tool["name"], tool)
		}
		if _, ok := schema["properties"].(map[string]any); !ok {
			t.Fatalf("tool %v inputSchema missing properties map: %+v", tool["name"], schema)
		}
	}
}
