package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"strings"
	"sync"
	"testing"
	"time"
)

// subagentACP is an OpenCode-like agent: one turn starts a subagent in
// session "child", and session/load of "child" replays the subagent's own
// tool calls. canLoad is the loadSession capability it advertises.
func subagentACP(t *testing.T, canLoad bool, streamChild bool) (*ACPSession, *[]string, func()) {
	t.Helper()
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	var loads []string
	go func() {
		sc := bufio.NewScanner(srvR)
		enc := json.NewEncoder(srvW)
		for sc.Scan() {
			var req struct {
				ID     any    `json:"id"`
				Method string `json:"method"`
				Params struct {
					SessionID string `json:"sessionId"`
				} `json:"params"`
			}
			if json.Unmarshal(sc.Bytes(), &req) != nil {
				continue
			}
			reply := func(result map[string]any) {
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": result})
			}
			switch req.Method {
			case "initialize":
				reply(map[string]any{"protocolVersion": 1, "agentCapabilities": map[string]any{"loadSession": canLoad}})
			case "session/new":
				reply(map[string]any{"sessionId": "parent"})
			case "session/prompt":
				sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call", "toolCallId": "sub-1", "title": "subagent", "kind": "think", "status": "pending"})
				sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "sub-1", "title": "subagent", "kind": "think", "status": "completed",
					"content":   []any{map[string]any{"type": "content", "content": map[string]any{"type": "text", "text": "The subagent is working in the background (sessionID: child)."}}},
					"rawOutput": map[string]any{"metadata": map[string]any{"sessionID": "child", "status": "running", "truncated": false}}})
				if streamChild {
					// OpenCode streams the child's calls while the agent waits.
					sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call", "toolCallId": "child:child-glob", "title": "Scan: glob", "status": "pending"})
					sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "child:child-glob", "status": "completed"})
				}
				say(enc, "m1", "calc/ops.py defines add and sub.")
				reply(map[string]any{"stopReason": "end_turn"})
			case "session/load":
				loads = append(loads, req.Params.SessionID)
				for _, tool := range []string{"glob", "grep", "write"} {
					sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call", "toolCallId": "child-" + tool, "title": tool, "status": "pending"})
					sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "child-" + tool, "title": tool, "status": "completed"})
				}
				say(enc, "c1", "the subagent's own report")
				reply(map[string]any{})
			}
		}
	}()
	sess := NewACPSession(cliR, cliW, func() {})
	return sess, &loads, func() { srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() }
}

// A subagent's tool calls run in a session the agent does not stream; after
// the run they are read back with session/load and recorded under the call
// that started the subagent (vap-wbar.5).
func TestASubagentsToolCallsAreRecordedUnderItsCall(t *testing.T) {
	sess, loads, done := subagentACP(t, true, false)
	defer done()
	var calls []map[string]any
	var messages []string
	last, err := sess.RunPromptLoop(context.Background(), "/workspace", "Look around", func(ev Event) {
		switch ev.Kind {
		case "acp_tool_call":
			var m map[string]any
			_ = json.Unmarshal([]byte(ev.Text), &m)
			calls = append(calls, m)
		case "acp_message":
			messages = append(messages, ev.Text)
		}
	})
	if err != nil {
		t.Fatal(err)
	}
	if last != "calc/ops.py defines add and sub." || strings.Join(*loads, ",") != "child" {
		t.Fatalf("last %q, loads %v", last, *loads)
	}
	var nested []string
	for _, c := range calls {
		switch c["callId"] {
		case "sub-1":
			if _, ok := c["parentCallId"]; ok || c["messageId"] != "parent" {
				t.Fatalf("the subagent call itself: %v", c)
			}
		default:
			if c["parentCallId"] != "sub-1" || c["messageId"] != "child" {
				t.Fatalf("subagent call not nested: %v", c)
			}
			if c["status"] == "completed" {
				nested = append(nested, c["tool"].(string))
			}
		}
	}
	if strings.Join(nested, ",") != "glob,grep,write" {
		t.Fatalf("nested calls %v", nested)
	}
	// The subagent's own words are not the agent's messages.
	if len(messages) != 1 {
		t.Fatalf("messages %q", messages)
	}
}

// An agent that cannot load sessions is not asked to; the subagent call is
// shown alone.
func TestNoSessionLoadWithoutTheCapability(t *testing.T) {
	sess, loads, done := subagentACP(t, false, false)
	defer done()
	if _, err := sess.RunPromptLoop(context.Background(), "/workspace", "Look around", func(Event) {}); err != nil {
		t.Fatal(err)
	}
	if len(*loads) != 0 {
		t.Fatalf("loaded %v", *loads)
	}
}

// An agent that never answers session/load does not hold the run open.
func TestASessionLoadWithNoAnswerIsGivenUp(t *testing.T) {
	old := subagentLoadTimeout
	subagentLoadTimeout = 200 * time.Millisecond
	defer func() { subagentLoadTimeout = old }()
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	defer func() { srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() }()
	go func() {
		sc := bufio.NewScanner(srvR)
		enc := json.NewEncoder(srvW)
		for sc.Scan() {
			var req struct {
				ID     any    `json:"id"`
				Method string `json:"method"`
			}
			_ = json.Unmarshal(sc.Bytes(), &req)
			reply := func(r map[string]any) { _ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": r}) }
			switch req.Method {
			case "initialize":
				reply(map[string]any{"agentCapabilities": map[string]any{"loadSession": true}})
			case "session/new":
				reply(map[string]any{"sessionId": "parent"})
			case "session/prompt":
				sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "sub-1", "title": "subagent", "status": "completed",
					"rawOutput": map[string]any{"metadata": map[string]any{"sessionID": "child"}}})
				say(enc, "m1", "done")
				reply(map[string]any{"stopReason": "end_turn"})
			}
		}
	}()
	sess := NewACPSession(cliR, cliW, func() {})
	start := time.Now()
	var notes []string
	var mu sync.Mutex
	last, err := sess.RunPromptLoop(context.Background(), "/workspace", "go", func(ev Event) {
		mu.Lock()
		defer mu.Unlock()
		if ev.Kind == "subagent_load" {
			notes = append(notes, ev.Text)
		}
	})
	if err != nil || last != "done" || time.Since(start) > 5*time.Second {
		t.Fatalf("last %q err %v after %s", last, err, time.Since(start))
	}
	mu.Lock()
	defer mu.Unlock()
	if len(notes) != 1 || !strings.Contains(notes[0], "no answer") {
		t.Fatalf("notes %q", notes)
	}
}

// Calls the agent streamed for its subagent are nested as they arrive and
// not replayed a second time.
func TestStreamedSubagentCallsAreNestedOnce(t *testing.T) {
	sess, _, done := subagentACP(t, true, true)
	defer done()
	var completed []string
	_, err := sess.RunPromptLoop(context.Background(), "/workspace", "Look around", func(ev Event) {
		if ev.Kind != "acp_tool_call" {
			return
		}
		var c map[string]any
		_ = json.Unmarshal([]byte(ev.Text), &c)
		if c["callId"] != "sub-1" && c["parentCallId"] != "sub-1" {
			t.Errorf("not nested: %v", c)
		}
		if c["status"] == "completed" && c["callId"] != "sub-1" {
			completed = append(completed, c["callId"].(string))
		}
	})
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(completed, ",") != "child:child-glob,child-grep,child-write" {
		t.Fatalf("completed calls %v", completed)
	}
}

// OpenCode's ACP kind is a category: glob and grep are both "search", a
// subagent is "think". Events carry the tool's name, from the call's first
// title, and keep the kind beside it, even once later updates retitle the
// call with its command (shapes from live OpenCode 2.5 captures; vap-9vfc).
func TestToolCallsAreNamedByTheToolNotTheKind(t *testing.T) {
	var n toolNames
	tool := func(u map[string]any) (string, string) {
		var m map[string]any
		_ = json.Unmarshal([]byte(n.event(u, "s1", "").Text), &m)
		k, _ := m["kind"].(string)
		return m["tool"].(string), k
	}
	steps := []struct {
		u          map[string]any
		tool, kind string
	}{
		{map[string]any{"sessionUpdate": "tool_call", "toolCallId": "a", "kind": "execute", "title": "shell"}, "shell", "execute"},
		{map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "a", "kind": "execute", "title": "cd /workspace && npx vitest run"}, "shell", "execute"},
		{map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "a", "status": "completed"}, "shell", ""},
		{map[string]any{"sessionUpdate": "tool_call", "toolCallId": "b", "kind": "search", "title": "glob"}, "glob", "search"},
		{map[string]any{"sessionUpdate": "tool_call", "toolCallId": "c", "kind": "search", "title": "grep"}, "grep", "search"},
		{map[string]any{"sessionUpdate": "tool_call", "toolCallId": "d", "kind": "think", "title": "subagent"}, "subagent", "think"},
		{map[string]any{"sessionUpdate": "tool_call", "toolCallId": "e", "kind": "search", "title": "Explore repo top-level files: glob"}, "glob", "search"},
		{map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "f", "kind": "read", "title": "src/app.ts"}, "read", "read"},
	}
	for i, s := range steps {
		if got, kind := tool(s.u); got != s.tool || kind != s.kind {
			t.Fatalf("step %d: tool %q kind %q, want %q %q", i, got, kind, s.tool, s.kind)
		}
	}
}
