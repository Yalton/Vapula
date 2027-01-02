package harnesses

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"sync"
	"testing"
)

// fakeACPServer answers initialize and session/new, and each prompt with
// turns[n](enc) followed by end_turn. It records the prompts it got.
func scriptedACP(t *testing.T, turns []func(*json.Encoder)) (*ACPSession, *[]string, func()) {
	t.Helper()
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	var mu sync.Mutex
	var prompts []string
	go func() {
		sc := bufio.NewScanner(srvR)
		enc := json.NewEncoder(srvW)
		n := 0
		for sc.Scan() {
			var req struct {
				ID     any    `json:"id"`
				Method string `json:"method"`
				Params struct {
					Prompt []struct {
						Text string `json:"text"`
					} `json:"prompt"`
				} `json:"params"`
			}
			if json.Unmarshal(sc.Bytes(), &req) != nil {
				continue
			}
			switch req.Method {
			case "initialize":
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": map[string]any{"protocolVersion": 1}})
			case "session/new":
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": map[string]any{"sessionId": "s1"}})
			case "session/prompt":
				mu.Lock()
				prompts = append(prompts, req.Params.Prompt[0].Text)
				mu.Unlock()
				if n < len(turns) {
					turns[n](enc)
				}
				n++
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": req.ID, "result": map[string]any{"stopReason": "end_turn"}})
			}
		}
	}()
	ctx, cancel := context.WithCancel(context.Background())
	sess := NewACPSession(cliR, cliW, cancel)
	_ = ctx
	return sess, &prompts, func() { cancel(); srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() }
}

func sendUpdate(enc *json.Encoder, u map[string]any) {
	_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{"update": u}})
}

func say(enc *json.Encoder, id, text string) {
	sendUpdate(enc, map[string]any{"sessionUpdate": "agent_message_chunk", "messageId": id, "content": map[string]any{"type": "text", "text": text}})
}

// OpenCode's shell tool reporting a command it left running.
func startBackground(enc *json.Encoder, pid int) {
	sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "c1", "kind": "execute", "title": "shell", "status": "completed",
		"rawOutput": map[string]any{"metadata": map[string]any{"status": "running", "truncated": false, "shellID": "sh_1", "pid": pid}}})
}

// A turn that ends with a background command still running gets another
// turn to wait for it (vap-ygek.31): the answer is the agent's final one.
func TestATurnThatLeftACommandRunningIsAskedToWaitForIt(t *testing.T) {
	sess, prompts, done := scriptedACP(t, []func(*json.Encoder){
		func(enc *json.Encoder) {
			startBackground(enc, 2431)
			say(enc, "m1", "The verify run is underway in the background; I'll report as soon as it completes.")
		},
		func(enc *json.Encoder) { say(enc, "m2", "All five suites passed.") },
	})
	defer done()
	var kinds []string
	last, err := sess.RunPromptLoop(context.Background(), "/workspace", "Fix it", func(ev Event) { kinds = append(kinds, ev.Kind) })
	if err != nil {
		t.Fatal(err)
	}
	if last != "All five suites passed." || len(*prompts) != 2 || !strings.Contains((*prompts)[1], "pid 2431") {
		t.Fatalf("last %q, prompts %q", last, *prompts)
	}
	if !strings.Contains(strings.Join(kinds, ","), "background_wait") {
		t.Fatalf("events %v", kinds)
	}
}

// The nudges stop after maxBackgroundNudges, so an agent that keeps
// backgrounding cannot hold the session forever.
func TestBackgroundNudgesAreBounded(t *testing.T) {
	again := func(enc *json.Encoder) { startBackground(enc, 7); say(enc, "m", "still running") }
	sess, prompts, done := scriptedACP(t, []func(*json.Encoder){again, again, again, again})
	defer done()
	if _, err := sess.RunPromptLoop(context.Background(), "/workspace", "Fix it", nil); err != nil {
		t.Fatal(err)
	}
	if len(*prompts) != 1+maxBackgroundNudges {
		t.Fatalf("%d prompts, want %d", len(*prompts), 1+maxBackgroundNudges)
	}
}

// A command that finished in the foreground asks nothing more.
func TestAFinishedCommandNeedsNoExtraTurn(t *testing.T) {
	sess, prompts, done := scriptedACP(t, []func(*json.Encoder){func(enc *json.Encoder) {
		sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "c1", "title": "shell", "status": "completed",
			"rawOutput": map[string]any{"metadata": map[string]any{"status": "completed", "exit": 0}}})
		say(enc, "m1", "Done.")
	}})
	defer done()
	if _, err := sess.RunPromptLoop(context.Background(), "/workspace", "Fix it", nil); err != nil || len(*prompts) != 1 {
		t.Fatalf("prompts %q err %v", *prompts, err)
	}
}

func think(enc *json.Encoder, text string) {
	sendUpdate(enc, map[string]any{"sessionUpdate": "agent_thought_chunk", "content": map[string]any{"type": "text", "text": text}})
}

// Seen 2027-01-01 on d-fbeaf0b1e746: a reasoning turn cut off mid-thought
// ended with end_turn and no reply or tool call, so Vapula kept the stale
// opening sentence from before earlier tool calls and reported "changed
// nothing" (vap-dtcsx). The session must nudge once to finish briefly.
func TestATurnEndingMidThoughtIsNudgedToFinish(t *testing.T) {
	sess, prompts, done := scriptedACP(t, []func(*json.Encoder){
		func(enc *json.Encoder) {
			say(enc, "m1", "Let me examine the working tree changes and related files.")
			sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "c1", "kind": "execute", "title": "shell", "status": "completed"})
			think(enc, "Checking all three review findings... ")
			think(enc, "visit https://example.com and read v1.2.3 of ")
		},
		func(enc *json.Encoder) { say(enc, "m2", "Applied the review fixes.") },
	})
	defer done()
	var kinds []string
	last, err := sess.RunPromptLoop(context.Background(), "/workspace", "Fix PR #978", func(ev Event) { kinds = append(kinds, ev.Kind) })
	if err != nil {
		t.Fatal(err)
	}
	if last != "Applied the review fixes." || len(*prompts) != 2 || !strings.Contains((*prompts)[1], "mid-reasoning") {
		t.Fatalf("last %q, prompts %q", last, *prompts)
	}
	if !strings.Contains(strings.Join(kinds, ","), "thought_cutoff") {
		t.Fatalf("events %v", kinds)
	}
}

// If the nudge also ends mid-reasoning with no reply or tool call, the run
// fails cleanly and drops the stale earlier message instead of reporting
// "changed nothing" with the agent's opening sentence.
func TestRepeatedMidThoughtCutoffFailsWithoutStaleMessage(t *testing.T) {
	sess, prompts, done := scriptedACP(t, []func(*json.Encoder){
		func(enc *json.Encoder) {
			say(enc, "m1", "Let me examine the working tree changes and related files.")
			sendUpdate(enc, map[string]any{"sessionUpdate": "tool_call_update", "toolCallId": "c1", "kind": "execute", "title": "shell", "status": "completed"})
			think(enc, "Still analyzing...")
		},
		func(enc *json.Encoder) { think(enc, "Still analyzing again...") },
	})
	defer done()
	last, err := sess.RunPromptLoop(context.Background(), "/workspace", "Fix PR #978", nil)
	if !errors.Is(err, errMidThoughtEnd) {
		t.Fatalf("err = %v, want errMidThoughtEnd", err)
	}
	if last != "" || len(*prompts) != 2 {
		t.Fatalf("last %q, prompts %q", last, *prompts)
	}
}

// Reattaching after a restart while the mid-thought nudge is already in flight
// counts that prior nudge, so another cutoff fails instead of nudging again.
func TestReattachAfterThoughtNudgeDoesNotNudgeAgain(t *testing.T) {
	thought := func(text string) string {
		b, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{
			"update": map[string]any{"sessionUpdate": "agent_thought_chunk", "content": map[string]any{"type": "text", "text": text}}}})
		return string(b) + "\n"
	}
	log := `{"jsonrpc":"2.0","id":1,"result":{}}` + "\n" +
		`{"jsonrpc":"2.0","id":2,"result":{"sessionId":"ses-1"}}` + "\n" +
		thought("first reasoning") +
		`{"jsonrpc":"2.0","id":3,"result":{"stopReason":"end_turn"}}` + "\n" +
		thought("second reasoning") +
		`{"jsonrpc":"2.0","id":4,"result":{"stopReason":"end_turn"}}` + "\n"
	var wrote strings.Builder
	s := NewACPSession(strings.NewReader(log), &wrote, nil)
	s.sent = []map[string]any{
		{"id": 1.0, "method": "initialize"},
		{"id": 2.0, "method": "session/new"},
		{"id": 3.0, "method": "session/prompt", "params": map[string]any{"prompt": []any{map[string]any{"text": "Fix PR #978"}}}},
		{"id": 4.0, "method": "session/prompt", "params": map[string]any{"prompt": []any{map[string]any{"text": thoughtCutoffPrompt}}}},
	}
	last, err := s.RunPromptLoop(context.Background(), "/workspace", "unused", nil)
	if !errors.Is(err, errMidThoughtEnd) || last != "" || wrote.Len() != 0 {
		t.Fatalf("RunPromptLoop = %q, %v; wrote %q", last, err, wrote.String())
	}
}
