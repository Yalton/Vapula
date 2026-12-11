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
	"time"
)

// fakeACPServer answers initialize and session/new, then replies to each
// session/prompt with the next entry of replies: an error object, or nil for
// a completed turn. It records every prompt text and session id it saw.
type fakeACPServer struct {
	mu       sync.Mutex
	prompts  []string
	sessions []string
}

func (f *fakeACPServer) serve(r io.Reader, w io.Writer, replies []map[string]any) {
	sc := bufio.NewScanner(r)
	enc := json.NewEncoder(w)
	n := 0
	for sc.Scan() {
		var req map[string]any
		if json.Unmarshal(sc.Bytes(), &req) != nil {
			continue
		}
		id := req["id"]
		switch req["method"] {
		case "initialize":
			_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{}})
		case "session/new":
			_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"sessionId": "ses_1"}})
		case "session/prompt":
			params, _ := req["params"].(map[string]any)
			parts, _ := params["prompt"].([]any)
			text := ""
			if len(parts) > 0 {
				p, _ := parts[0].(map[string]any)
				text, _ = p["text"].(string)
			}
			sid, _ := params["sessionId"].(string)
			f.mu.Lock()
			f.prompts = append(f.prompts, text)
			f.sessions = append(f.sessions, sid)
			f.mu.Unlock()
			var reply map[string]any
			if n < len(replies) {
				reply = replies[n]
			} else {
				reply = replies[len(replies)-1]
			}
			n++
			if reply != nil {
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "error": reply})
			} else {
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"stopReason": "end_turn"}})
			}
		}
	}
}

func runFakeSession(t *testing.T, replies []map[string]any, window time.Duration) (*fakeACPServer, []Event, error) {
	t.Helper()
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	t.Cleanup(func() { srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() })
	f := &fakeACPServer{}
	go f.serve(srvR, srvW, replies)
	s := NewACPSession(cliR, cliW, nil)
	s.modelRetryWindow = window
	s.modelRetryBackoff = []time.Duration{5 * time.Millisecond}
	var events []Event
	_, err := s.RunPromptLoop(context.Background(), "/workspace", "do the task", func(ev Event) { events = append(events, ev) })
	return f, events, err
}

var shuttingDown = map[string]any{"code": -32603.0, "message": `Internal error: {"message":"server is shutting down","type":"upstream_error"}`}

func TestModelServerErrorContinuesTheSameSession(t *testing.T) {
	f, events, err := runFakeSession(t, []map[string]any{shuttingDown, shuttingDown, nil}, time.Minute)
	if err != nil {
		t.Fatalf("run failed after transient model errors: %v", err)
	}
	if len(f.prompts) != 3 || f.prompts[0] != "do the task" || f.prompts[2] != modelRetryPrompt {
		t.Fatalf("prompts = %q, want task then two continue prompts", f.prompts)
	}
	for _, sid := range f.sessions {
		if sid != "ses_1" {
			t.Fatalf("retry used session %q, want the same session ses_1", sid)
		}
	}
	retries := 0
	for _, ev := range events {
		if ev.Kind == "model_retry" {
			retries++
		}
	}
	if retries != 2 {
		t.Fatalf("model_retry events = %d, want 2 (they keep the idle timer alive)", retries)
	}
}

func TestTwoAssistantMessagesErrorIsRetried(t *testing.T) {
	twoAssistant := map[string]any{"code": -32603.0, "message": "Internal error: Cannot have 2 or more assistant messages at the end of the list."}
	if _, _, err := runFakeSession(t, []map[string]any{twoAssistant, nil}, time.Minute); err != nil {
		t.Fatalf("run failed: %v", err)
	}
}

func TestUnknownModelFailsWithoutRetry(t *testing.T) {
	unknown := map[string]any{"code": -32603.0, "message": `Internal error: unknown model role: "inkling-2-mini"`}
	f, _, err := runFakeSession(t, []map[string]any{unknown, nil}, time.Minute)
	if err == nil || errors.Is(err, ErrModelUnavailable) || len(f.prompts) != 1 {
		t.Fatalf("err=%v prompts=%d, want a plain failure after one prompt", err, len(f.prompts))
	}
}

func TestModelServerDownPastWindowIsUnavailable(t *testing.T) {
	_, _, err := runFakeSession(t, []map[string]any{shuttingDown}, 30*time.Millisecond)
	if !errors.Is(err, ErrModelUnavailable) {
		t.Fatalf("err = %v, want ErrModelUnavailable", err)
	}
	if res := failedRunResult(err); res.Outcome != OutcomeModelUnavailable || !strings.Contains(res.ErrorDetail, "server is shutting down") {
		t.Fatalf("result = %+v", res)
	}
}

// A turn that makes progress after a retry starts a fresh window: a later
// error is retried again, not treated as the old outage continuing.
func TestRetryWindowResetsAfterProgress(t *testing.T) {
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	t.Cleanup(func() { srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() })
	prompts := 0
	go func() {
		sc := bufio.NewScanner(srvR)
		enc := json.NewEncoder(srvW)
		for sc.Scan() {
			var req map[string]any
			if json.Unmarshal(sc.Bytes(), &req) != nil {
				continue
			}
			id := req["id"]
			switch req["method"] {
			case "initialize":
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{}})
			case "session/new":
				_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"sessionId": "ses_1"}})
			case "session/prompt":
				prompts++
				switch prompts {
				case 1:
					_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "error": shuttingDown})
				case 2:
					// Long productive turn (longer than the window), then a new failure.
					_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "method": "session/update", "params": map[string]any{"update": map[string]any{
						"sessionUpdate": "agent_message_chunk", "messageId": "m", "content": map[string]any{"type": "text", "text": "working"}}}})
					time.Sleep(60 * time.Millisecond)
					_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "error": shuttingDown})
				default:
					_ = enc.Encode(map[string]any{"jsonrpc": "2.0", "id": id, "result": map[string]any{"stopReason": "end_turn"}})
				}
			}
		}
	}()
	s := NewACPSession(cliR, cliW, nil)
	s.modelRetryWindow = 40 * time.Millisecond
	s.modelRetryBackoff = []time.Duration{time.Millisecond}
	if _, err := s.RunPromptLoop(context.Background(), "/workspace", "task", nil); err != nil {
		t.Fatalf("run failed: %v (window did not reset after progress)", err)
	}
}

// A failing check after a turn goes back into the same session as the next
// prompt, and the run ends once the check passes.
func TestAfterTurnFollowUpUsesTheSameSession(t *testing.T) {
	srvR, cliW := io.Pipe()
	cliR, srvW := io.Pipe()
	t.Cleanup(func() { srvR.Close(); cliW.Close(); cliR.Close(); srvW.Close() })
	f := &fakeACPServer{}
	go f.serve(srvR, srvW, []map[string]any{nil})
	s := NewACPSession(cliR, cliW, nil)
	checks := 0
	s.afterTurn = func(_ context.Context, emit func(Event)) string {
		checks++
		emit(Event{Kind: "verify_output", Text: "1 failed"})
		if checks == 1 {
			return "Tests failed: 1 failed. Fix them."
		}
		return ""
	}
	var verifyEvents int
	if _, err := s.RunPromptLoop(context.Background(), "/workspace", "do the task", func(ev Event) {
		if ev.Kind == "verify_output" {
			verifyEvents++
		}
	}); err != nil {
		t.Fatalf("run: %v", err)
	}
	if checks != 2 || verifyEvents != 2 {
		t.Fatalf("checks=%d verifyEvents=%d, want 2 and 2", checks, verifyEvents)
	}
	if len(f.prompts) != 2 || f.prompts[1] != "Tests failed: 1 failed. Fix them." || f.sessions[1] != "ses_1" {
		t.Fatalf("prompts=%q sessions=%q", f.prompts, f.sessions)
	}
}
