package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"testing"
)

func TestACPSessionPromptAndLiveSteering(t *testing.T) {
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	defer srvR.Close()
	defer cliW.Close()
	defer cliR.Close()
	defer srvW.Close()

	var promptCount int
	go func() {
		sc := bufio.NewScanner(srvR)
		enc := json.NewEncoder(srvW)
		for sc.Scan() {
			var req map[string]any
			if err := json.Unmarshal(sc.Bytes(), &req); err != nil {
				continue
			}
			method, _ := req["method"].(string)
			id := req["id"]
			switch method {
			case "initialize":
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"protocolVersion": 1}})
			case "session/new":
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"sessionId": "ses_test_1"}})
			case "session/prompt":
				promptCount++
				if promptCount == 1 {
					_ = enc.Encode(map[string]any{
						"jsonrpc": "2.0", "method": "session/update",
						"params": map[string]any{"update": map[string]any{
							"sessionUpdate": "tool_call_update", "toolCallId": "c1", "kind": "bash",
							"title": "pytest", "status": "completed",
							"content": []map[string]any{{"type": "content", "content": map[string]any{"type": "text", "text": "3 passed"}}},
						}},
					})
					_ = enc.Encode(map[string]any{
						"jsonrpc": "2.0", "method": "session/update",
						"params": map[string]any{"update": map[string]any{
							"sessionUpdate": "agent_message_chunk", "messageId": "m1",
							"content": map[string]any{"type": "text", "text": "First "},
						}},
					})
					_ = enc.Encode(map[string]any{
						"jsonrpc": "2.0", "method": "session/update",
						"params": map[string]any{"update": map[string]any{
							"sessionUpdate": "agent_message_chunk", "messageId": "m1",
							"content": map[string]any{"type": "text", "text": "turn done."},
						}},
					})
				} else {
					_ = enc.Encode(map[string]any{
						"jsonrpc": "2.0", "method": "session/update",
						"params": map[string]any{"update": map[string]any{
							"sessionUpdate": "agent_message_chunk", "messageId": "m2",
							"content": map[string]any{"type": "text", "text": "Steered reply."},
						}},
					})
				}
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"stopReason": "end_turn"}})
			}
		}
	}()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	sess := NewACPSession(cliR, cliW, cancel)
	reg := NewSessionRegistry()
	reg.Register("thread-1", sess)
	defer reg.Unregister("thread-1")

	var events []Event
	steered := false
	last, err := sess.RunPromptLoop(ctx, "/workspace", "Initial task", func(ev Event) {
		events = append(events, ev)
		if !steered && ev.Kind == "acp_tool_call" {
			steered = reg.Steer("thread-1", "Also check edge cases")
		}
	})
	if err != nil {
		t.Fatalf("RunPromptLoop error: %v", err)
	}
	if !steered {
		t.Fatalf("expected live Steer to succeed")
	}
	if last != "Steered reply." {
		t.Fatalf("expected last=%q, got %q", "Steered reply.", last)
	}
	if len(events) != 3 {
		t.Fatalf("expected 3 events (tool_call, msg1, msg2), got %d: %#v", len(events), events)
	}
	if events[0].Kind != "acp_tool_call" || events[1].Kind != "acp_message" || events[1].Text != "First turn done." || events[2].Text != "Steered reply." {
		t.Fatalf("unexpected events: %#v", events)
	}
}
